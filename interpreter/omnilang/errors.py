from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Severity(Enum):
    """How much a diagnostic matters.

    Two levels, not five. An `ERROR` is something the compiler refuses
    to proceed past; a `WARNING` is legal Omni that is probably a
    mistake. Omni has no third thing — "info" and "hint" exist in LSP
    because editors wanted them, and inventing them here before anything
    emits them would be guessing at a consumer.
    """

    ERROR = "error"
    WARNING = "warning"


@dataclass(frozen=True)
class Span:
    """Where a diagnostic points.

    `end_line`/`end_column` are optional because Omni's parser records
    *statement-start* positions only (`Parser.positions`), so most
    diagnostics genuinely know one point and not a range. Saying so with
    `None` is better than fabricating an end: an editor underlining the
    wrong extent is worse than one placing a caret.
    """

    line: int
    column: int
    end_line: int | None = None
    end_column: int | None = None


@dataclass(frozen=True)
class Note:
    """Related information attached to a diagnostic.

    This is the `related-info` the roadmap's linter item has been
    waiting on, and it carries two different things on purpose:

    - a **secondary location**, for "the binding it shadows is here";
    - a **suggestion**, the text a quick-fix would insert, so an editor
      can offer the edit rather than only describe it.

    Either may be absent. A note with neither is an ordinary `help:`
    line, which is most of them.
    """

    message: str
    span: Span | None = None
    suggestion: str | None = None


@dataclass(frozen=True)
class Diagnostic:
    """One thing the compiler has to say about a program.

    **This is the structured object `docs/roadmap.md` and ADR's open
    items have described since M6 as already built.** It was not: until
    now `errors.py` held `OmniError`, an exception carrying a message,
    a line and a column — no severity (an exception is always fatal),
    no code, and no related information. That was fine while the only
    consumer was a compiler that refuses bad programs, and it is not
    enough for a linter, whose entire output is non-fatal and whose
    value is in the suggested fix.

    `OmniError` is unchanged and still renders byte-identically — every
    error message in the test suite is pinned to its exact text — and
    now also converts to one of these, so a future language server has
    one type to serve rather than two.
    """

    message: str
    span: Span
    severity: Severity = Severity.ERROR
    #: A stable kebab-case identifier, so a diagnostic can be referred
    #: to, suppressed or documented without quoting its wording.
    code: str = ""
    notes: tuple[Note, ...] = ()
    source_line: str = ""
    #: The file this came from, for a multi-file report. Omni's `import`
    #: is a textual include (ADR #12), so this is usually the one file
    #: being checked.
    filename: str = ""

    def render(self) -> str:
        """The terminal form, matching `OmniError.render()`'s shape so
        that a warning and an error look like siblings rather than like
        output from two different tools."""
        label = self.severity.value
        if self.code:
            label = f"{label}[{self.code}]"
        lines = [f"{label}: {self.message}"]
        where = f"  --> line {self.span.line}, column {self.span.column}"
        if self.filename:
            where = f"  --> {self.filename}:{self.span.line}:{self.span.column}"
        lines.append(where)
        if self.source_line:
            lines.append(self.source_line)
            lines.append(" " * (self.span.column - 1) + "^")
        for note in self.notes:
            lines.append(f"  help: {note.message}")
            if note.span is not None:
                lines.append(
                    f"        (line {note.span.line}, column {note.span.column})"
                )
            if note.suggestion is not None:
                lines.append(f"        suggested: {note.suggestion}")
        return "\n".join(lines)


class OmniError(Exception):
    """Base class for all Omni compiler/interpreter diagnostics.

    Kept as a simple message+line+column exception through M1-M5; grows into
    a structured Diagnostic (span, severity, related-info) at M6 so it can
    back a future LSP without reworking every call site.
    """

    #: The file this error is *about*, when that is not the file being
    #: compiled. An import splices another module's statements into this
    #: program, so a type error inside a dependency surfaces while
    #: checking the entry file — and reporting it at the entry file's
    #: name and line number puts a squiggle on an unrelated line that
    #: may not even exist. Set by the type checker when it knows.
    origin: "object | None" = None

    def __init__(self, message: str, line: int, column: int, source_line: str = ""):
        self.message = message
        self.line = line
        self.column = column
        self.source_line = source_line
        super().__init__(self.render())

    def render(self) -> str:
        header = f"error: {self.message}"
        if self.origin is not None:
            # Another file's error. Its source line is not available here
            # — and the entry file's line of the same number would be
            # actively misleading — so the location carries the file and
            # stands alone.
            return f"{header}\n  --> {self.origin}:{self.line}:{self.column}"
        location = f"  --> line {self.line}, column {self.column}"
        if not self.source_line:
            return f"{header}\n{location}"
        pointer = " " * (self.column - 1) + "^"
        return f"{header}\n{location}\n{self.source_line}\n{pointer}"

    def to_diagnostic(self) -> Diagnostic:
        """The same error as a `Diagnostic`, so one consumer serves both.

        Deliberately *not* the other way around — `OmniError` keeps its
        own `render` rather than delegating, because every error string
        in the test suite is pinned to its exact text and routing them
        through a second formatter would be a chance to change one by
        accident.
        """
        return Diagnostic(
            message=self.message,
            span=Span(self.line, self.column),
            severity=Severity.ERROR,
            source_line=self.source_line,
        )


class LexError(OmniError):
    pass


class ParseError(OmniError):
    pass


class OmniTypeError(OmniError):
    pass


class ResolveNameError(OmniError):
    """A name that cannot be resolved to a module symbol.

    Distinct from `ParseError` because the program parsed, and from
    `OmniTypeError` because nothing about types is involved: the
    question is only which declaration a name refers to. Reported at the
    position of the enclosing *statement*, which is the granularity
    `Parser.positions` records and the one the type checker already uses.
    """


class OmniRuntimeError(Exception):
    """Runtime evaluation errors (M3+).

    Not yet wired to source spans — AST nodes don't carry position info
    until M6's structured Diagnostic overhaul reaches the interpreter too.
    """

    def __init__(self, message: str):
        self.message = message
        super().__init__(message)

    def __str__(self) -> str:
        return f"error: {self.message}"
