"""`omni lsp` — the language server.

The claim worth testing hardest is not any single feature: it is that
every answer comes from the module the CLI already uses, so an editor
can never disagree with `omni check` or `omni fmt`. A disagreement
there is invisible until someone's CI rejects a file their editor said
was fine.
"""

from __future__ import annotations

import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from omnilang.lsp import Server, read_message, uri_to_path, write_message

INTERPRETER = Path(__file__).resolve().parents[1]

PROGRAM = 'def add(a: Int, b: Int) -> Int { return a + b }\nprintln(add(1, 2))\n'
BROKEN = 'def add(a: Int, b: Int) -> Int { return a + b }\nprintln(add(1, "x"))\n'
URI = "file:///tmp/x.om"


def _server() -> tuple[Server, list]:
    sent: list = []
    return Server(write=sent.append), sent


def _open(server: Server, text: str = PROGRAM, uri: str = URI) -> None:
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didOpen",
            "params": {"textDocument": {"uri": uri, "text": text}},
        }
    )


def _request(server: Server, method: str, params: dict, request_id: int = 1):
    return server.handle(
        {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    )["result"]


# -- the wire ----------------------------------------------------------


def test_a_message_is_framed_by_byte_count_not_character_count():
    """A source file can hold any character; a `Content-Length` is in
    bytes. Reading by characters truncates the body on any non-ASCII
    program and desynchronises every message after it."""
    message = {"jsonrpc": "2.0", "id": 1, "method": "x", "params": {"s": "héllo — ✓"}}
    buffer = io.BytesIO()
    write_message(buffer, message)
    raw = buffer.getvalue()
    header, body = raw.split(b"\r\n\r\n", 1)
    assert int(header.split(b":")[1]) == len(body)
    assert read_message(io.BytesIO(raw)) == message


def test_eof_ends_the_session_rather_than_hanging():
    assert read_message(io.BytesIO(b"")) is None


def test_a_truncated_body_is_not_treated_as_a_message():
    """Short read at EOF: returning a partial parse would act on a
    message the editor never finished sending."""
    assert read_message(io.BytesIO(b"Content-Length: 99\r\n\r\n{}")) is None


def test_a_header_without_a_length_is_refused():
    assert read_message(io.BytesIO(b"X-Thing: 1\r\n\r\n{}")) is None


@pytest.mark.parametrize(
    "uri,expected",
    [
        ("file:///a/b.om", "/a/b.om"),
        ("file:///a/my%20file.om", "/a/my file.om"),
    ],
)
def test_a_uri_becomes_the_path_it_names(uri, expected):
    r"""A path with a space arrives percent-escaped. Passing `%20`
    through to `open()` looks like a missing file, which an editor
    renders as silence rather than an error.

    Compared as paths, not as strings: `str(Path("/a/b.om"))` is
    `\\a\\b.om` on Windows, which would make this assert the
    separator rather than the parse.
    """
    assert uri_to_path(uri) == Path(expected)


def test_a_windows_uri_does_not_keep_the_slash_before_the_drive():
    """`file:///c:/x.om` parses to `/c:/x.om`, and `open()` on that
    fails. The slash is URI grammar, not part of the name -- so this
    holds on every platform, because the URI an editor sends does not
    depend on where this server runs."""
    assert uri_to_path("file:///c:/Users/a/x.om").as_posix() == "c:/Users/a/x.om"
    assert uri_to_path("file:///C:/Users/a/my%20file.om").as_posix() == "C:/Users/a/my file.om"


def test_a_unc_uri_keeps_its_host():
    r"""`file://server/share/x.om` names `\\\\server\\share\\x.om`.
    Dropping the host silently reads a different file."""
    assert uri_to_path("file://server/share/x.om").as_posix() == "//server/share/x.om"


# -- lifecycle ---------------------------------------------------------


def test_initialize_advertises_only_what_is_implemented():
    server, _ = _server()
    capabilities = server.initialize({})["capabilities"]
    for advertised in (
        "documentSymbolProvider",
        "documentFormattingProvider",
        "hoverProvider",
        "definitionProvider",
    ):
        assert capabilities[advertised] is True
    assert capabilities["textDocumentSync"]["openClose"] is True


def test_exit_without_shutdown_is_a_failure(tmp_path):
    """The specification says so: a client that exits without asking
    for shutdown lost the connection, and the exit code is how a
    supervising editor can tell."""

    def frame(message):
        body = json.dumps(message).encode()
        return f"Content-Length: {len(body)}\r\n\r\n".encode() + body

    def run(messages):
        return subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
                "lsp",
            ],
            input=b"".join(frame(m) for m in messages),
            capture_output=True,
            cwd=str(INTERPRETER),
        ).returncode

    assert run([{"jsonrpc": "2.0", "method": "exit"}]) == 1
    assert (
        run(
            [
                {"jsonrpc": "2.0", "id": 1, "method": "shutdown"},
                {"jsonrpc": "2.0", "method": "exit"},
            ]
        )
        == 0
    )


def test_an_unimplemented_request_answers_null_rather_than_erroring():
    """An editor that asked for code actions should show none, not a
    popup on every keystroke."""
    server, _ = _server()
    assert _request(server, "textDocument/codeAction", {}) is None


# -- diagnostics -------------------------------------------------------


def test_diagnostics_are_published_on_open():
    server, sent = _server()
    _open(server, BROKEN)
    assert len(sent) == 1
    assert sent[0]["method"] == "textDocument/publishDiagnostics"
    diagnostics = sent[0]["params"]["diagnostics"]
    assert diagnostics and "argument 2 expects Int, got String" in diagnostics[0]["message"]


def test_diagnostics_come_from_the_buffer_not_the_file_on_disk(tmp_path):
    """The whole reason the server exists: the CLI can only see what
    was saved, and the editor needs the text being typed analysed."""
    path = tmp_path / "x.om"
    path.write_text(PROGRAM)  # valid on disk
    server, sent = _server()
    _open(server, BROKEN, uri=path.as_uri())  # broken in the buffer
    assert sent[0]["params"]["diagnostics"], "the unsaved text was not analysed"


def test_a_change_replaces_the_buffer_and_republishes():
    server, sent = _server()
    _open(server, BROKEN)
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didChange",
            "params": {
                "textDocument": {"uri": URI},
                "contentChanges": [{"text": PROGRAM}],
            },
        }
    )
    assert sent[-1]["params"]["diagnostics"] == [], "fixing the error must clear it"


def test_closing_a_document_clears_its_diagnostics():
    """Otherwise they sit in the problem panel pointing into a buffer
    that is no longer open."""
    server, sent = _server()
    _open(server, BROKEN)
    server.handle(
        {
            "jsonrpc": "2.0",
            "method": "textDocument/didClose",
            "params": {"textDocument": {"uri": URI}},
        }
    )
    assert sent[-1]["params"] == {"uri": URI, "diagnostics": []}
    assert URI not in server.documents


def test_diagnostics_agree_with_omni_check(tmp_path):
    """The claim this module is built on, asserted rather than stated."""
    from omnilang.diagnostics import analyze, to_lsp

    path = tmp_path / "x.om"
    path.write_text(BROKEN)
    server, sent = _server()
    _open(server, BROKEN, uri=path.as_uri())
    expected = [to_lsp(d) for d in analyze(BROKEN, path)]
    assert sent[0]["params"]["diagnostics"] == expected


# -- symbols, hover, definition ----------------------------------------


def test_the_outline_is_this_document_only():
    """`parse_module`, not `parse_program`: following imports returned
    the library's declarations, each positioned against a line in
    another file."""
    source = 'import "std/json.om" as json\ndef mine() -> Int { return 1 }\nprintln(mine())\n'
    server, _ = _server()
    _open(server, source)
    names = [s["name"] for s in _request(server, "textDocument/documentSymbol", {"textDocument": {"uri": URI}})]
    assert names == ["mine"]


def test_a_class_outline_nests_its_members():
    source = (
        "class Point {\n    x: Int\n    def magnitude() -> Int { return self.x }\n}\n"
        "println(Point { x: 1 }.magnitude())\n"
    )
    server, _ = _server()
    _open(server, source)
    (point,) = _request(
        server, "textDocument/documentSymbol", {"textDocument": {"uri": URI}}
    )
    assert point["name"] == "Point"
    assert "magnitude" in [child["name"] for child in point["children"]]


def test_an_unparseable_buffer_gives_an_empty_outline_not_a_crash():
    """An editor asks on every keystroke, including mid-token."""
    server, _ = _server()
    _open(server, "def broken(")
    assert _request(server, "textDocument/documentSymbol", {"textDocument": {"uri": URI}}) == []


def test_hover_over_a_call_shows_the_signature():
    server, _ = _server()
    _open(server)
    hover = _request(
        server,
        "textDocument/hover",
        {"textDocument": {"uri": URI}, "position": {"line": 1, "character": 9}},
    )
    assert "add(a: Int, b: Int) -> Int" in hover["contents"]["value"]


def test_hover_over_nothing_is_nothing():
    server, _ = _server()
    _open(server)
    for position in ({"line": 1, "character": 0}, {"line": 99, "character": 0}):
        assert (
            _request(
                server,
                "textDocument/hover",
                {"textDocument": {"uri": URI}, "position": position},
            )
            is None
        )


def test_definition_points_at_the_declaration():
    server, _ = _server()
    _open(server)
    location = _request(
        server,
        "textDocument/definition",
        {"textDocument": {"uri": URI}, "position": {"line": 1, "character": 9}},
    )
    assert location["uri"] == URI
    # The *name*, not the `def` keyword that `Parser.positions`
    # records: `add` starts at character 4 of line 0.
    assert location["range"]["start"] == {"line": 0, "character": 4}
    assert location["range"]["end"] == {"line": 0, "character": 7}


# -- formatting --------------------------------------------------------


def test_formatting_replaces_the_buffer_with_what_omni_fmt_would_write():
    from omnilang.fmt import format_source

    source = "let  x=1\nprintln( x )\n"
    server, _ = _server()
    _open(server, source)
    (edit,) = _request(
        server, "textDocument/formatting", {"textDocument": {"uri": URI}}
    )
    assert edit["newText"] == format_source(source, uri_to_path(URI))
    assert edit["range"]["start"] == {"line": 0, "character": 0}


def test_formatting_an_already_formatted_buffer_is_no_edits():
    server, _ = _server()
    _open(server)
    assert _request(server, "textDocument/formatting", {"textDocument": {"uri": URI}}) == []


def test_formatting_an_unparseable_buffer_changes_nothing():
    """Format-on-save fires mid-edit. Rewriting a buffer from a
    half-parsed guess is how a formatter loses someone's work."""
    server, _ = _server()
    _open(server, "def broken(")
    assert _request(server, "textDocument/formatting", {"textDocument": {"uri": URI}}) == []


def test_a_malformed_message_does_not_end_the_session(tmp_path):
    """An editor whose server died shows stale diagnostics with no sign
    anything is wrong, and the person restarts their editor rather than
    reporting it. So a bad message is answered, not fatal."""
    import io as _io

    from omnilang.lsp import serve

    def frame(message):
        body = json.dumps(message).encode()
        return f"Content-Length: {len(body)}\r\n\r\n".encode() + body

    stdin = _io.BytesIO(
        b"".join(
            frame(m)
            for m in [
                # `textDocument` missing entirely.
                {"jsonrpc": "2.0", "id": 1, "method": "textDocument/hover", "params": {}},
                {"jsonrpc": "2.0", "id": 2, "method": "shutdown"},
                {"jsonrpc": "2.0", "method": "exit"},
            ]
        )
    )
    stdout = _io.BytesIO()
    assert serve(stdin, stdout) == 0, "the session survived to a clean shutdown"
    replies = [
        json.loads(part.split("\r\n\r\n", 1)[1])
        for part in stdout.getvalue().decode().split("Content-Length: ")[1:]
    ]
    assert replies[0]["id"] == 1 and "error" in replies[0]
    assert replies[1] == {"jsonrpc": "2.0", "id": 2, "result": None}


# -- positions ---------------------------------------------------------
#
# Two bugs found by reading the spec rather than the code: an LSP
# position is a UTF-16 code unit offset, and a declaration's name is a
# whole word. Both were confirmed by probe before either was fixed.


def test_a_name_is_matched_as_a_whole_word_not_a_substring():
    """`line.find("f")` on `def f() ...` finds the `f` of `def`, so
    go-to-definition on a one-letter function landed three characters
    to its left and the editor highlighted the keyword."""
    server, _ = _server()
    source = "def f() -> Int { return 1 }\nprintln(f())\n"
    _open(server, source)
    span = _request(
        server,
        "textDocument/definition",
        {"textDocument": {"uri": URI}, "position": {"line": 1, "character": 8}},
    )["range"]
    assert span["start"] == {"line": 0, "character": 4}, "the `f` after `def`"
    assert span["end"] == {"line": 0, "character": 5}


def test_a_modifier_does_not_shift_a_name_either():
    """`export def id()` has the name's letters in neither keyword, but
    a short name hiding inside a longer word is the general case: the
    match has to respect identifier boundaries on both sides."""
    server, _ = _server()
    source = "export def ident() -> Int { return 1 }\nprintln(ident())\n"
    _open(server, source)
    span = _request(
        server,
        "textDocument/definition",
        {"textDocument": {"uri": URI}, "position": {"line": 1, "character": 8}},
    )["range"]
    assert source.splitlines()[0][span["start"]["character"] : span["end"]["character"]] == "ident"


def test_a_squiggle_after_an_astral_character_is_measured_in_utf16():
    """An editor counts characters in UTF-16 code units; Python counts
    code points. An emoji is one Python character and two UTF-16 units,
    so every squiggle after one sat a unit to the left per emoji --
    far enough, on a line of them, to underline the wrong token."""
    server, _ = _server()
    emoji = 'println("\U0001f389\U0001f389" + 1)\n'
    ascii_ = 'println("ab" + 1)\n'
    _open(server, emoji)
    spans = [d["range"] for d in server.diagnostics_for(URI)["diagnostics"]]
    assert spans, "the program is a type error"
    _open(server, ascii_)
    plain = [d["range"] for d in server.diagnostics_for(URI)["diagnostics"]]
    # Each emoji is one code point wider in UTF-16 than in Python, so the
    # same column in the same program shifts by exactly two units.
    assert spans[0]["end"]["character"] == plain[0]["end"]["character"] + 2


def test_an_incoming_position_after_an_astral_character_is_read_as_utf16():
    """The conversion has to run both ways. A client asking to hover
    the word after an emoji sends a UTF-16 offset; indexing Python's
    string with it reads the character before the one under the
    cursor."""
    from omnilang.lsp import _word_at

    source = '// \U0001f389\U0001f389 totally\ndef totally() -> Int { return 1 }\n'
    # "// " is 3 units, the two emoji are 4, the space 1: `totally`
    # starts at UTF-16 offset 8 but at Python index 6.
    assert _word_at(source, 0, 8) == "totally"
    assert source.splitlines()[0][6] == "t", "and it is NOT index 8"


def test_utf16_column_counts_surrogate_pairs():
    """The helper itself, at the boundary: a BMP character is one unit,
    an astral character two, and column 0 is column 0 in both."""
    from omnilang.diagnostics import utf16_column

    assert utf16_column("abc", 0) == 0
    assert utf16_column("abc", 3) == 3
    assert utf16_column("\u00e9\u4e2d", 2) == 2, "both are single UTF-16 units"
    assert utf16_column("\U0001f389x", 2) == 3, "the emoji is a surrogate pair"


def test_the_utf16_conversion_round_trips():
    """`_from_utf16` is `utf16_column`'s inverse, so a position this
    server sends and a client sends back must name the same character."""
    from omnilang.diagnostics import utf16_column
    from omnilang.lsp import _from_utf16

    line = 'a\U0001f389b\u00e9\U0001f680c'
    for index in range(len(line) + 1):
        assert _from_utf16(line, utf16_column(line, index)) == index, index
