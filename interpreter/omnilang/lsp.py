"""`omni lsp` — the language server, over JSON-RPC on stdin/stdout.

**Every answer comes from a module the CLI already uses.** Diagnostics
are `diagnostics.analyze` and `diagnostics.to_lsp`, the outline is
`symbols.document_symbols`, formatting is `fmt.format_source`. That is
deliberate: an editor showing a different error than `omni check`, or
formatting a buffer differently than `omni fmt`, is worse than an
editor with no support at all, because the disagreement is invisible
until someone's CI rejects a file their editor said was fine. Nothing
here re-implements an answer; it only carries one.

**Why a server rather than the commands it wraps.** The VS Code
extension shelled out to `omni analyze` and `omni symbols`, paying a
Python interpreter's startup on every keystroke. A warm process also
holds the unsaved buffer, which is the thing an editor actually needs
analysed -- the CLI can only ever see the file on disk.

The protocol is not abstracted over. LSP is a wire format, and a thin
dict-in/dict-out handler is easier to check against the specification
than a layer that renames its fields.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import unquote, urlparse

from .diagnostics import analyze, to_lsp, utf16_column
from .errors import OmniError
from .lexer import tokenize
from .parser import Parser
from .symbols import document_symbols

#: Full text on every change. Incremental sync is an optimisation that
#: buys nothing here: a change triggers a re-parse of the whole
#: document anyway, since the parser has no incremental mode, and
#: applying ranges by hand is a way to desynchronise from the editor
#: and then report errors against text the person cannot see.
_SYNC_FULL = 1


def uri_to_path(uri: str) -> Path:
    r"""`file:///a/b.om` -> `/a/b.om`, percent-escapes undone.

    An editor sends a URI, and a path with a space in it arrives as
    `%20`. Passing that through to `open()` looks like a missing file,
    which an editor renders as "no diagnostics" -- silence, not an
    error.

    Two of those shapes only exist on Windows, and both arrive from
    editors that run there rather than from anything this repository
    writes:

    - `file:///c:/x.om` parses to the path `/c:/x.om`. That leading
      slash belongs to the URI grammar, not to the file name, and
      `open()` on it fails.
    - `file://server/share/x.om` is a UNC path, which Windows spells
      `\\server\share\x.om`.
    """
    parsed = urlparse(uri)
    if parsed.scheme and parsed.scheme != "file":
        return Path(unquote(parsed.path or uri))
    if parsed.scheme != "file":
        return Path(uri)
    path = unquote(parsed.path)
    host = unquote(parsed.netloc)
    if host and host.lower() != "localhost":
        return Path(f"//{host}{path}")
    if re.match(r"^/[A-Za-z]:", path):
        path = path[1:]
    return Path(path)


def _from_utf16(line_text: str, offset: int) -> int:
    """A UTF-16 offset the client sent, as a Python index.

    The inverse of `utf16_column`. A client counts in UTF-16 code
    units, so after an astral character its idea of "character 12" is
    not this process's `text[12]` -- and hover would read the word
    beside the one under the cursor.
    """
    if offset <= 0:
        return 0
    units = 0
    for index, ch in enumerate(line_text):
        if units >= offset:
            return index
        units += 2 if ord(ch) > 0xFFFF else 1
    return len(line_text)


def _word_at(source: str, line: int, character: int) -> str:
    """The identifier under a zero-based LSP position, or ``""``."""
    lines = source.splitlines()
    if not 0 <= line < len(lines):
        return ""
    text = lines[line]
    character = _from_utf16(text, character)
    if not 0 <= character <= len(text):
        return ""
    start = character
    while start > 0 and (text[start - 1].isalnum() or text[start - 1] == "_"):
        start -= 1
    end = character
    while end < len(text) and (text[end].isalnum() or text[end] == "_"):
        end += 1
    word = text[start:end]
    return word if word and not word[0].isdigit() else ""


def _flatten(symbols: "list[dict]") -> "list[dict]":
    out: list[dict] = []
    for symbol in symbols:
        out.append(symbol)
        out.extend(_flatten(symbol.get("children", []) or []))
    return out


def _name_span(source: str, symbol: dict) -> dict:
    """The range covering a declaration's *name*.

    `Parser.positions` records where a statement starts, which is the
    `def`/`class` keyword -- so a range of `len(name)` from there
    highlights the keyword instead of the name, and go-to-definition
    lands the cursor four characters to the left of what it said it
    was finding. The name is found on that line instead, which is
    exact whenever it is there and falls back to the recorded
    position when it is not.
    """
    line = max(symbol["line"] - 1, 0)
    start = max(symbol["column"] - 1, 0)
    name = symbol["name"]
    end = start + len(name)
    lines = source.splitlines()
    if 0 <= line < len(lines):
        text = lines[line]
        # A *whole word*, not a substring: `line.find("f")` on
        # `def f() ...` matches the `f` of `def`, so a one-letter
        # function pointed three characters left of itself. Checked,
        # not assumed -- `def e()` did the same with `e`.
        match = re.search(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", text[start:])
        if match is not None:
            start += match.start()
            end = start + len(name)
        start, end = (
            utf16_column(text, start),
            utf16_column(text, end),
        )
    return {
        "start": {"line": line, "character": start},
        "end": {"line": line, "character": end},
    }


def _to_lsp_symbol(symbol: dict, source: str = "") -> dict:
    """One `symbols.document_symbols` entry as an LSP `DocumentSymbol`.

    The `range` is the declaration's own line rather than its whole
    body. An editor uses `selectionRange` for the cursor and `range`
    for the breadcrumb's extent, and a range that lied about where a
    declaration ended would make the breadcrumb wrong for everything
    after it. Claiming only the line we actually know is honest and
    renders correctly.
    """
    span = _name_span(source, symbol)
    out = {
        "name": symbol["name"],
        "kind": symbol["kind"],
        "range": span,
        "selectionRange": span,
    }
    if symbol.get("detail"):
        out["detail"] = symbol["detail"]
    children = [_to_lsp_symbol(child, source) for child in symbol.get("children", []) or []]
    if children:
        out["children"] = children
    return out


class Server:
    """One editor session. Holds the open buffers and answers requests."""

    def __init__(self, write: "Any" = None):
        #: uri -> the editor's current text, which is not the file on
        #: disk and is the whole reason this process exists.
        self.documents: dict[str, str] = {}
        self.shutdown_requested = False
        self._write = write

    # -- documents -----------------------------------------------------

    def _symbols(self, uri: str) -> "list[dict]":
        source = self.documents.get(uri, "")
        try:
            parser = Parser(tokenize(source), source, file_path=uri_to_path(uri))
            module = parser.parse_module()
        except OmniError:
            # An editor asks on every keystroke, including mid-token.
            # An empty outline is the right answer for a file that does
            # not parse; the diagnostics say why.
            return []
        # `parse_module`, not `parse_program`: an outline is about the
        # open document. Following imports returned the library's
        # declarations too, each positioned against a line in another
        # file. Same reason as `cmd_symbols`.
        return document_symbols(module, parser.positions)

    def diagnostics_for(self, uri: str) -> dict:
        source = self.documents.get(uri, "")
        path = uri_to_path(uri)
        try:
            found = analyze(source, path)
        except Exception as exc:  # pragma: no cover - defensive
            # A crash in analysis must not take the session down: the
            # editor would show stale diagnostics forever with no sign
            # that anything went wrong.
            found = []
            print(f"omni lsp: analysis failed: {exc}", file=sys.stderr)
        return {"uri": uri, "diagnostics": [to_lsp(d, source) for d in found]}

    # -- requests ------------------------------------------------------

    def initialize(self, _params: dict) -> dict:
        return {
            "capabilities": {
                "textDocumentSync": {"openClose": True, "change": _SYNC_FULL, "save": True},
                "documentSymbolProvider": True,
                "documentFormattingProvider": True,
                "hoverProvider": True,
                "definitionProvider": True,
            },
            "serverInfo": {"name": "omni", "version": _version()},
        }

    def document_symbol(self, params: dict) -> "list[dict]":
        uri = params["textDocument"]["uri"]
        return [
            _to_lsp_symbol(s, self.documents.get(uri, "")) for s in self._symbols(uri)
        ]

    def formatting(self, params: dict) -> "list[dict]":
        """The whole buffer, replaced.

        One edit spanning the document rather than a minimal diff: the
        formatter answers with a whole file, and reconstructing a diff
        from it would be this module's own answer to a question
        `omni fmt` already answers.
        """
        uri = params["textDocument"]["uri"]
        source = self.documents.get(uri, "")
        from .fmt import format_source

        try:
            formatted = format_source(source, uri_to_path(uri))
        except OmniError:
            # Same rule as `omni fmt`: a file that does not parse is
            # left alone. Format-on-save firing mid-edit must never
            # rewrite a buffer from a half-parsed guess.
            return []
        if formatted == source:
            return []
        lines = source.splitlines(keepends=True)
        return [
            {
                "range": {
                    "start": {"line": 0, "character": 0},
                    "end": {"line": len(lines), "character": 0},
                },
                "newText": formatted,
            }
        ]

    def hover(self, params: dict) -> "dict | None":
        symbol = self._symbol_at(params)
        if symbol is None:
            return None
        detail = symbol.get("detail") or ""
        text = f"{symbol['name']}{detail}" if detail.startswith("(") else (
            f"{detail} {symbol['name']}".strip()
        )
        return {"contents": {"kind": "markdown", "value": f"```omni\n{text}\n```"}}

    def definition(self, params: dict) -> "dict | None":
        symbol = self._symbol_at(params)
        if symbol is None:
            return None
        uri = params["textDocument"]["uri"]
        return {
            "uri": uri,
            "range": _name_span(self.documents.get(uri, ""), symbol),
        }

    def _symbol_at(self, params: dict) -> "dict | None":
        """The declaration named by the identifier under the cursor.

        Resolved by name against this document's own declarations, not
        by scope. That is a real limit and worth stating: a local
        variable shadowing a top-level function will point at the
        function. It is still the answer a reader wants the large
        majority of the time, and the alternative was shipping neither
        hover nor go-to-definition until a resolver exists.
        """
        uri = params["textDocument"]["uri"]
        position = params["position"]
        word = _word_at(
            self.documents.get(uri, ""), position["line"], position["character"]
        )
        if not word:
            return None
        for symbol in _flatten(self._symbols(uri)):
            if symbol["name"] == word:
                return symbol
        return None

    # -- dispatch ------------------------------------------------------

    def handle(self, message: dict) -> "dict | None":
        """One message in, one response out (or None for a notification)."""
        method = message.get("method")
        params = message.get("params") or {}
        is_request = "id" in message

        if method == "initialize":
            return _result(message["id"], self.initialize(params))
        if method == "shutdown":
            self.shutdown_requested = True
            return _result(message["id"], None)
        if method in ("textDocument/didOpen", "textDocument/didChange"):
            document = params["textDocument"]
            uri = document["uri"]
            if method.endswith("didOpen"):
                self.documents[uri] = document.get("text", "")
            else:
                changes = params.get("contentChanges") or []
                if changes:
                    self.documents[uri] = changes[-1].get("text", "")
            self._publish(uri)
            return None
        if method == "textDocument/didSave":
            uri = params["textDocument"]["uri"]
            if "text" in params:
                self.documents[uri] = params["text"]
            self._publish(uri)
            return None
        if method == "textDocument/didClose":
            uri = params["textDocument"]["uri"]
            self.documents.pop(uri, None)
            # Cleared explicitly: a closed file's diagnostics otherwise
            # stay in the editor's problem panel, pointing into a
            # buffer that is no longer open.
            self._send({"uri": uri, "diagnostics": []})
            return None
        if method == "textDocument/documentSymbol":
            return _result(message["id"], self.document_symbol(params))
        if method == "textDocument/formatting":
            return _result(message["id"], self.formatting(params))
        if method == "textDocument/hover":
            return _result(message["id"], self.hover(params))
        if method == "textDocument/definition":
            return _result(message["id"], self.definition(params))
        if not is_request:
            # `initialized`, `$/cancelRequest`, `exit` and anything else
            # a client sends that needs no answer.
            return None
        # A request this server does not implement gets a null result
        # rather than an error: an editor that asked for, say, code
        # actions should show none, not a popup on every keystroke.
        return _result(message["id"], None)

    def _publish(self, uri: str) -> None:
        self._send(self.diagnostics_for(uri))

    def _send(self, params: dict) -> None:
        if self._write is not None:
            self._write(
                {
                    "jsonrpc": "2.0",
                    "method": "textDocument/publishDiagnostics",
                    "params": params,
                }
            )


def _result(request_id: Any, result: Any) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, message: str) -> dict:
    """JSON-RPC InternalError. A *request* that failed must be answered
    one way or the other, or the client waits on it forever."""
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32603, "message": message},
    }


def _version() -> str:
    from . import __version__

    return __version__


# -- the wire ----------------------------------------------------------


def read_message(stream: BinaryIO) -> "dict | None":
    """One `Content-Length`-framed JSON-RPC message, or None at EOF.

    Framed by byte count, and the body is read as exactly that many
    bytes rather than by decoding until the JSON looks complete: a
    source file in a `didChange` can hold any character at all, and a
    length in bytes is not a length in characters.
    """
    length = 0
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        name, _, value = line.decode("ascii", "replace").partition(":")
        if name.strip().lower() == "content-length":
            try:
                length = int(value.strip())
            except ValueError:
                return None
    if length <= 0:
        return None
    body = stream.read(length)
    if body is None or len(body) < length:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def write_message(stream: BinaryIO, message: dict) -> None:
    body = json.dumps(message).encode("utf-8")
    stream.write(f"Content-Length: {len(body)}\r\n\r\n".encode("ascii"))
    stream.write(body)
    stream.flush()


def serve(stdin: "BinaryIO | None" = None, stdout: "BinaryIO | None" = None) -> int:
    """Read messages until the client closes the connection.

    Binary streams, not text: the framing is a byte count, and a text
    wrapper would translate newlines on Windows and desynchronise the
    stream from the header it just promised.
    """
    source = stdin if stdin is not None else sys.stdin.buffer
    sink = stdout if stdout is not None else sys.stdout.buffer
    server = Server(write=lambda message: write_message(sink, message))
    while True:
        message = read_message(source)
        if message is None:
            return 0
        if message.get("method") == "exit":
            return 0 if server.shutdown_requested else 1
        try:
            response = server.handle(message)
        except Exception as exc:
            # One malformed or unexpected message must not end the
            # session. An editor whose server died shows stale
            # diagnostics with no sign anything is wrong, and the
            # person restarts their editor rather than reporting it.
            print(f"omni lsp: {message.get('method')!r} failed: {exc}", file=sys.stderr)
            response = (
                _error(message["id"], f"{type(exc).__name__}: {exc}")
                if "id" in message
                else None
            )
        if response is not None:
            write_message(sink, response)
