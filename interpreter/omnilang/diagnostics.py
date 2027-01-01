"""One place that answers "what is wrong with this file?"

Every tool that reports on Omni source — `omni check`, `omni lint`, and
anything an editor runs — needs the same answer, and before this they
could not have got it: the type checker raised an exception (so one
error, then nothing), the linter returned `Diagnostic`s, and there was
no machine-readable form of either. An editor extension would have had
to regex-parse human-readable text, which is the wrong architecture and
breaks the first time a message is reworded.

So: `analyze()` returns every `Diagnostic` for a source string, and
`to_lsp()` renders them in the shape the Language Server Protocol
specifies — which is also the shape the VS Code extension consumes.
Using LSP's own JSON rather than inventing a format means the output is
already right for any editor, and that `omni lsp` and
`omni check --json` cannot drift apart.

**Errors stop the pipeline; warnings do not.** A parse error means there
is no AST, so nothing else can run. A type error means the program is
rejected, but linting it is still useful — an unused variable is worth
knowing about in a file that does not yet compile, and withholding it
until the types resolve would withhold it exactly when it is wanted.
"""

from __future__ import annotations

from pathlib import Path

from .ast_nodes import Program
from .errors import Diagnostic, OmniError, Severity, Span
from .lexer import tokenize
from .lint import class_info_from, lint_program
from .parser import Parser

#: LSP's `DiagnosticSeverity`: 1 = Error, 2 = Warning.
_LSP_SEVERITY = {Severity.ERROR: 1, Severity.WARNING: 2}


def analyze(source: str, path: "Path | None" = None, lint: bool = True) -> list[Diagnostic]:
    """Every diagnostic for `source`, ordered by position.

    `path` is needed only for a file that imports — Omni resolves an
    import path relative to the importing file — and is used as the
    reported filename when given.
    """
    filename = str(path) if path is not None else ""

    try:
        parser = Parser(tokenize(source), source, file_path=path)
        program = parser.parse_program()
    except OmniError as exc:
        # No AST, so nothing further is possible. One diagnostic, and it
        # is the only honest answer.
        return [_from_error(exc, filename)]

    diagnostics: list[Diagnostic] = []

    from .infer import TypeChecker

    checker = TypeChecker()
    try:
        checker.check_program(
            program,
            parser.positions,
            source,
            collect_errors=True,
            owners=parser.statement_files,
        )
    except OmniError as exc:
        # Raised rather than collected: an error outside the two
        # statement loops `collect_errors` guards — a duplicate class
        # name, say, found while registering signatures. There is no
        # meaningful recovery from one, so it is reported alone.
        diagnostics.append(_from_error(exc, filename))
    else:
        diagnostics.extend(_from_error(e, filename) for e in checker.errors)

    if lint:
        # This file's own statements — see `cli.cmd_lint`. An editor
        # draws these as squiggles in the open document, so a warning
        # about an imported module would appear on whichever line of
        # *this* file happened to share its number.
        diagnostics.extend(
            lint_program(
                Program(parser.own_statements),
                source,
                parser.positions,
                parser.imports,
                filename,
                # **Not passed**, so the shared-container audit stays
                # off here too: an editor draws these as squiggles, and
                # 47 of them across a working repository is noise in the
                # place noise is least welcome. `omni lint
                # --audit-shared-containers` is how you ask for it. See
                # `cmd_lint` for the measurement behind that choice.
                class_info=None,
            )
        )

    diagnostics.sort(key=lambda d: (d.span.line, d.span.column, d.severity.value, d.code))
    return diagnostics


def _from_error(exc: OmniError, filename: str) -> Diagnostic:
    diagnostic = exc.to_diagnostic()
    return Diagnostic(
        message=diagnostic.message,
        span=diagnostic.span,
        severity=diagnostic.severity,
        code=_error_code(exc),
        notes=diagnostic.notes,
        source_line=diagnostic.source_line,
        filename=filename,
    )


def _error_code(exc: OmniError) -> str:
    """A stable code per error class, so a tool can group or filter
    without matching on wording. Deliberately coarse — the checker does
    not classify its own errors beyond the exception type, and inventing
    finer codes here would be inventing a taxonomy nothing enforces."""
    from .errors import LexError, OmniTypeError, ParseError

    if isinstance(exc, LexError):
        return "lex-error"
    if isinstance(exc, ParseError):
        return "parse-error"
    if isinstance(exc, OmniTypeError):
        return "type-error"
    return "error"


def utf16_column(line_text: str, column: int) -> int:
    """A zero-based code-point column as a zero-based UTF-16 offset.

    **LSP measures character positions in UTF-16 code units**, not in
    characters and not in bytes. Omni's lexer counts code points, and
    the two agree until a program contains one character outside the
    Basic Multilingual Plane -- an emoji in a string literal is
    enough. Each of those is one code point and *two* UTF-16 units, so
    every position after it on that line is reported short, and an
    editor draws the squiggle ending before the text it is about.

    Found by checking rather than by reasoning: `println("🎉🎉" + 1)`
    reported an end column of 17 on a line that is 19 UTF-16 units
    long.
    """
    if column <= 0:
        return 0
    prefix = line_text[:column]
    # Two units for anything above the BMP, one for everything else.
    return len(prefix) + sum(1 for ch in prefix if ord(ch) > 0xFFFF)


def _line_of(source: "str | None", line: int) -> str:
    """Zero-based line `line` of `source`, or `""`."""
    if not source:
        return ""
    lines = source.splitlines()
    return lines[line] if 0 <= line < len(lines) else ""


def to_lsp(diagnostic: Diagnostic, source: "str | None" = None) -> dict:
    """One diagnostic in LSP's own JSON shape.

    LSP positions are **zero-based**; Omni's are one-based, which is the
    single most likely thing to get wrong here and the reason this
    conversion lives in one function rather than at each call site.

    `source` is the document's text, and without it the columns are
    code-point columns -- correct for any line that is entirely within
    the Basic Multilingual Plane, and short by one per astral
    character otherwise. Callers that have the text should pass it;
    see `utf16_column`.

    The end of the range is the end of the line when the length is not
    known — Omni records statement-start positions only, so a range
    covering the rest of the line is the honest extent. An editor
    underlining one character where the statement is at fault reads as a
    tool that does not know what it is pointing at.
    """
    line = max(diagnostic.span.line - 1, 0)
    start = max(diagnostic.span.column - 1, 0)
    end_line = (diagnostic.span.end_line - 1) if diagnostic.span.end_line else line
    if diagnostic.span.end_column is not None:
        end = diagnostic.span.end_column - 1
    elif diagnostic.source_line:
        end = len(diagnostic.source_line)
    else:
        end = start + 1
    end = max(end, start + 1)
    if source is not None:
        start = utf16_column(_line_of(source, line), start)
        end = utf16_column(_line_of(source, end_line), end)
    payload = {
        "range": {
            "start": {"line": line, "character": start},
            "end": {"line": end_line, "character": end},
        },
        "severity": _LSP_SEVERITY[diagnostic.severity],
        "source": "omni",
        "message": diagnostic.message,
    }
    if diagnostic.code:
        payload["code"] = diagnostic.code
    if diagnostic.notes:
        # LSP's `relatedInformation` needs a location, so a note without
        # one becomes part of the message instead of being dropped —
        # the suggested fix is the most useful thing a diagnostic
        # carries and losing it to a schema detail would be perverse.
        related = []
        extra = []
        for note in diagnostic.notes:
            text = note.message
            if note.suggestion is not None:
                text = f"{text} (suggested: {note.suggestion})"
            if note.span is not None:
                related.append(
                    {
                        "location": {
                            "uri": Path(diagnostic.filename).as_uri()
                            if diagnostic.filename
                            else "",
                            "range": {
                                "start": {
                                    "line": max(note.span.line - 1, 0),
                                    "character": max(note.span.column - 1, 0),
                                },
                                "end": {
                                    "line": max(note.span.line - 1, 0),
                                    "character": max(note.span.column, 1),
                                },
                            },
                        },
                        "message": text,
                    }
                )
            else:
                extra.append(text)
        if related:
            payload["relatedInformation"] = related
        if extra:
            payload["message"] = payload["message"] + "\n" + "\n".join(f"help: {t}" for t in extra)
    return payload


def to_json(
    diagnostics: "list[Diagnostic]",
    path: "Path | None" = None,
    source: "str | None" = None,
) -> dict:
    """The whole report, for `--json`. Shaped as an LSP
    `PublishDiagnosticsParams` so the same payload serves a one-shot CLI
    call and a language server's notification."""
    return {
        "uri": Path(path).resolve().as_uri() if path is not None else "",
        "diagnostics": [to_lsp(d, source) for d in diagnostics],
    }
