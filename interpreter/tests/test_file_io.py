"""M44 — the rest of the filesystem, and bytes.

`exists`, `is_dir`, `file_size`, `mkdir`, `append_file`, `list_dir`,
plus `byte_at`/`from_byte`. Every one is a **builtin**, which means two
implementations — Python in `builtins.py`, LLVM in `llvm_runtime.py` —
so unlike a module written in Omni these genuinely can disagree. Every
case here therefore runs through both runtimes and compares, and where
the operating system is the authority (`os.listdir`, `os.path.getsize`)
it is compared against that too.

**Why these exist at all**: file I/O was whole-file `read_file`/
`write_file` only, so a program could not ask whether a path was there,
walk a directory, or add a line to a log. And an Omni String is a byte
array with no conversion to or from a number in either direction, which
made UTF-8, hex, base64 and hashing unwritable in Omni — `std/json.om`
found that needing `\\uXXXX`.

The `list_dir` tests carry more weight than their size suggests:
`readdir` is the one call here whose result is a C structure, and the
offset of `d_name` inside it differs by platform *and*, on Darwin, by
which `readdir` symbol is linked. Getting it wrong returns plausible
garbage — `bcdef.txt` for `abcdef.txt` — which is why the names below
are several different lengths and why the runtime refuses an empty one.
"""

from __future__ import annotations

import os
import pathlib
import subprocess
import sys
import tempfile
import textwrap

import pytest

import two_runtimes

ROOT = pathlib.Path(__file__).resolve().parents[2]


def _run(body: str, *, native: bool) -> str:
    return two_runtimes.output(body, native=native)


RUNTIMES = two_runtimes.RUNTIMES


def om(path) -> str:
    """A path as Omni source spells it.

    `str(tmp_path)` on Windows is `C:\\Users\\...`, and pasted into a
    program that is a string literal full of escape sequences — the
    lexer's answer is `unknown escape sequence '\\U'`, which is right.
    Windows accepts `/` in every filesystem call, so the separator that
    is also not an escape character is the one to write.
    """
    return pathlib.Path(path).as_posix()


@pytest.fixture
def tree(tmp_path):
    """A directory with names of several lengths, plus a subdirectory.

    The lengths matter: a `d_name` offset that is wrong by one truncates
    every name by one character, and a single short name can look
    plausible on its own.
    """
    (tmp_path / "a").write_text("1")
    (tmp_path / "bb.txt").write_text("22")
    (tmp_path / "ccc-longer-name.json").write_text("333")
    (tmp_path / ".hidden").write_text("")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "inner").write_text("x")
    return tmp_path


# -- exists / is_dir -----------------------------------------------------


@RUNTIMES
def test_exists_and_is_dir_answer_without_a_result(tree, native):
    """A `Bool`, not a `Result`. "It is not there" *is* the answer to
    both questions, and wrapping it would make every caller unwrap an
    `Err` that only ever means what the `false` already means."""
    body = f"""let base = "{om(tree)}"
println(to_string(exists(base + "/a")))
println(to_string(exists(base + "/nope")))
println(to_string(exists(base + "/sub")))
println(to_string(is_dir(base)))
println(to_string(is_dir(base + "/sub")))
println(to_string(is_dir(base + "/a")))
println(to_string(is_dir(base + "/nope")))
"""
    assert _run(body, native=native) == "true\nfalse\ntrue\ntrue\ntrue\nfalse\nfalse\n"


# -- file_size -----------------------------------------------------------


@RUNTIMES
def test_file_size_matches_the_operating_system(tree, native):
    body = f"""let base = "{om(tree)}"
def size_of(path: String) -> String {{
    match file_size(path) {{
        case Ok(n) => return to_string(n)
        case Err(e) => return "ERR " + e
    }}
}}
println(size_of(base + "/a"))
println(size_of(base + "/bb.txt"))
println(size_of(base + "/ccc-longer-name.json"))
println(size_of(base + "/.hidden"))
"""
    expected = "".join(
        f"{os.path.getsize(tree / name)}\n"
        for name in ("a", "bb.txt", "ccc-longer-name.json", ".hidden")
    )
    assert _run(body, native=native) == expected


@RUNTIMES
def test_file_size_of_something_missing_is_an_err(tree, native):
    """The message is the platform's own `strerror`, so the test asserts
    that it *is* one rather than which: Windows says "The system cannot
    find the file specified" where POSIX says "No such file or
    directory", and pinning either would be asserting the C library's
    wording. That both runtimes produce the *same* message is the
    property that matters, and `two_runtimes` checks it."""
    body = f"""match file_size("{om(tree)}/nope") {{
    case Ok(n) => println("size " + to_string(n))
    case Err(e) => println("ERR " + e)
}}
"""
    answer = _run(body, native=native)
    assert answer.startswith("ERR "), answer
    assert answer.rstrip() != "ERR", "an empty strerror is not a message"


# -- mkdir ---------------------------------------------------------------


@RUNTIMES
def test_mkdir_creates_parents_and_is_idempotent(tmp_path, native):
    """`mkdir -p`, not `mkdir(2)`. Both choices are what the caller
    wanted anyway: one level at a time is a loop every caller writes,
    and treating an existing directory as failure makes every caller
    write `if !exists(p) { mkdir(p) }` — which is a race as well as
    noise."""
    target = tmp_path / "x" / "y" / "z"
    body = f"""def make(path: String) -> String {{
    match mkdir(path) {{
        case Ok(b) => return "ok"
        case Err(e) => return "ERR " + e
    }}
}}
println(make("{om(target)}"))
println(to_string(is_dir("{om(target)}")))
println(make("{om(target)}"))
"""
    assert _run(body, native=native) == "ok\ntrue\nok\n"
    assert target.is_dir()


@RUNTIMES
def test_mkdir_over_a_file_is_an_err(tmp_path, native):
    """An existing *directory* is success; an existing file is not, and
    the difference is what `is_dir` is consulted for after the attempt
    rather than before it."""
    clash = tmp_path / "taken"
    clash.write_text("not a directory")
    body = f"""match mkdir("{om(clash)}") {{
    case Ok(b) => println("ok")
    case Err(e) => println("ERR")
}}
"""
    assert _run(body, native=native) == "ERR\n"
    assert clash.read_text() == "not a directory"


# -- append_file ---------------------------------------------------------


@RUNTIMES
def test_append_adds_to_the_end_and_creates_what_is_missing(tmp_path, native):
    log = tmp_path / "log.txt"
    body = f"""def add(line: String) -> String {{
    match append_file("{om(log)}", line) {{
        case Ok(b) => return "ok"
        case Err(e) => return "ERR " + e
    }}
}}
println(add("one\\n"))
println(add("two\\n"))
println(add("three\\n"))
match read_file("{om(log)}") {{
    case Ok(text) => println("[" + text + "]")
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == "ok\nok\nok\n[one\ntwo\nthree\n]\n"


@RUNTIMES
def test_append_does_not_truncate_what_write_file_wrote(tmp_path, native):
    """The bug `O_TRUNC` instead of `O_APPEND` would cause, and the one
    thing an append must never do."""
    target = tmp_path / "kept.txt"
    body = f"""match write_file("{om(target)}", "first") {{
    case Ok(b) => println("wrote")
    case Err(e) => println("ERR " + e)
}}
match append_file("{om(target)}", "-second") {{
    case Ok(b) => println("appended")
    case Err(e) => println("ERR " + e)
}}
match read_file("{om(target)}") {{
    case Ok(text) => println(text)
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == "wrote\nappended\nfirst-second\n"


@RUNTIMES
def test_appending_into_a_missing_directory_is_an_err(tmp_path, native):
    body = f"""match append_file("{om(tmp_path)}/no/such/dir/f.txt", "x") {{
    case Ok(b) => println("ok")
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == "ERR No such file or directory\n"


# -- list_dir ------------------------------------------------------------


@RUNTIMES
def test_list_dir_matches_os_listdir(tree, native):
    """**The test that catches a wrong `d_name` offset.**

    `readdir` is the one call here that returns a C structure, and the
    offset of the name inside it differs by platform and, on Darwin, by
    which `readdir` symbol is linked. A wrong offset returns *plausible*
    garbage — this exact tree returned `bcdef.txt`, `ub` and three empty
    strings — so the names here are deliberately several lengths, and
    the comparison is against the operating system rather than a
    literal.
    """
    body = f"""match list_dir("{om(tree)}") {{
    case Ok(names) => println(join(names, ","))
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == ",".join(sorted(os.listdir(tree))) + "\n"


@RUNTIMES
def test_list_dir_is_sorted_so_both_runtimes_can_agree(tree, native):
    """Sorted is not a convenience. `readdir(3)` returns entries in
    whatever order the filesystem keeps them and `os.listdir` returns
    whatever order it got; those are not the same order, so an unsorted
    answer would make the two runtimes print different things for the
    same directory. Sorting makes the result a function of the
    directory's contents."""
    body = f"""match list_dir("{om(tree)}") {{
    case Ok(names) => {{
        var ordered = true
        var i = 1
        while i < len(names) {{
            if names[i] < names[i - 1] {{ ordered = false }}
            i = i + 1
        }}
        println(to_string(ordered) + " " + to_string(len(names)))
    }}
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == f"true {len(os.listdir(tree))}\n"


@RUNTIMES
def test_list_dir_omits_dot_and_dotdot(tree, native):
    """Matching `os.listdir` and every high-level API: a caller walking
    a tree does not want them, and forgetting to skip them is how a walk
    becomes infinite."""
    body = f"""match list_dir("{om(tree)}") {{
    case Ok(names) => {{
        var found = ""
        var i = 0
        while i < len(names) {{
            if names[i] == "." {{ found = found + "dot " }}
            if names[i] == ".." {{ found = found + "dotdot " }}
            i = i + 1
        }}
        println("[" + found + "]")
    }}
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == "[]\n"


@RUNTIMES
def test_list_dir_keeps_a_dotfile(tree, native):
    """`.hidden` starts with a dot and is not `.` or `..`. A dot check
    that matched any leading dot would drop it."""
    body = f"""match list_dir("{om(tree)}") {{
    case Ok(names) => println(to_string(has_name(names, ".hidden")))
    case Err(e) => println("ERR " + e)
}}
"""
    helper = """def has_name(names: Array<String>, wanted: String) -> Bool {
    var i = 0
    while i < len(names) {
        if names[i] == wanted { return true }
        i = i + 1
    }
    return false
}
"""
    assert _run(helper + body, native=native) == "true\n"


@RUNTIMES
def test_list_dir_of_an_empty_directory_is_an_empty_array(tmp_path, native):
    empty = tmp_path / "empty"
    empty.mkdir()
    body = f"""match list_dir("{om(empty)}") {{
    case Ok(names) => println("count=" + to_string(len(names)))
    case Err(e) => println("ERR " + e)
}}
"""
    assert _run(body, native=native) == "count=0\n"


@RUNTIMES
def test_list_dir_of_a_file_or_a_missing_path_is_an_err(tree, native):
    body = f"""def listed(path: String) -> String {{
    match list_dir(path) {{
        case Ok(names) => return "ok " + to_string(len(names))
        case Err(e) => return "ERR"
    }}
}}
println(listed("{om(tree)}/nope"))
println(listed("{om(tree)}/a"))
"""
    assert _run(body, native=native) == "ERR\nERR\n"


@RUNTIMES
def test_list_dir_handles_many_entries(tmp_path, native):
    """Enough entries to grow the array several times, with names long
    enough that a one-byte offset error cannot look like a short name."""
    for index in range(50):
        (tmp_path / f"entry-{index:03d}-with-a-long-name.dat").write_text("x")
    body = f"""match list_dir("{om(tmp_path)}") {{
    case Ok(names) => println(to_string(len(names)) + " " + names[0] + " " + names[49])
    case Err(e) => println("ERR " + e)
}}
"""
    names = sorted(os.listdir(tmp_path))
    assert _run(body, native=native) == f"50 {names[0]} {names[49]}\n"


# -- bytes ---------------------------------------------------------------


@RUNTIMES
def test_byte_at_and_from_byte_are_inverses(native):
    """The gap `std/json.om` found: an Omni String is a byte array and
    there was no conversion in either direction, so UTF-8, hex, base64
    and hashing were unwritable in Omni."""
    body = """var ok = true
var v = 1
while v < 256 {
    if byte_at(from_byte(v), 0) != v { ok = false }
    v = v + 1
}
println("inverse over 1..255: " + to_string(ok))
println(to_string(byte_at("A", 0)))
println(to_string(len(from_byte(65))) + from_byte(65))
"""
    assert _run(body, native=native) == "inverse over 1..255: true\n65\n1A\n"


@RUNTIMES
def test_byte_at_reads_utf8_bytes_not_characters(native):
    """A String is bytes, so a three-byte character is three indices —
    the same byte semantics `len` and `s[i]` already have."""
    body = """let euro = "€"
println(to_string(len(euro)))
println(to_string(byte_at(euro, 0)) + "," + to_string(byte_at(euro, 1)) + "," + to_string(byte_at(euro, 2)))
println(from_byte(226) + from_byte(130) + from_byte(172))
"""
    assert _run(body, native=native) == "3\n226,130,172\n€\n"


@pytest.mark.parametrize(
    "call, message",
    [
        ("from_byte(0)", "cannot make a String from byte 0"),
        ("from_byte(256)", "from 1 to 255"),
        ("from_byte(0 - 5)", "from 1 to 255"),
        ('byte_at("ab", 5)', "out of range for String of length 2"),
        ('byte_at("ab", 0 - 1)', "out of range for String of length 2"),
    ],
)
def test_a_refused_byte_says_the_same_thing_in_both_runtimes(call, message, tmp_path):
    """Two implementations of one contract, so the *refusals* have to
    match as exactly as the answers do — including the exit status.

    `from_byte(0)` is refused rather than encoded because an Omni String
    is NUL-terminated and cannot hold a NUL, so a String made from byte
    0 would be one whose `len` disagreed between the runtimes.
    """
    from omnilang.cli import main as omni_main

    source = tmp_path / "bad.om"
    source.write_text(f"println({call})\n")
    binary = tmp_path / "bad"
    assert omni_main(["build", str(source), "-o", str(binary)]) == 0
    native = subprocess.run([str(binary)], capture_output=True, text=True)
    interpreted = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from omnilang.cli import main; sys.exit(main(sys.argv[1:]))",
            "run",
            str(source),
        ],
        capture_output=True,
        text=True,
        cwd=str(ROOT / "interpreter"),
    )
    assert native.returncode == 1
    assert interpreted.returncode == 1
    assert message in native.stderr
    assert native.stderr == interpreted.stderr


# -- the mechanisms, so they cannot silently revert ----------------------


def _declared_symbols(source: str) -> set[str]:
    """The external symbols `omni build` declares for `source`.

    Goes through the same route `compile_to_object` does, so an
    assertion about this set is an assertion about what actually gets
    linked -- which a grep of the runtime's Python is not.
    """
    from omnilang.infer import TypeChecker
    from omnilang.llvm_from_ir import compile_typed_program
    from omnilang.parser import parse

    program = parse(textwrap.dedent(source).strip())
    module = compile_typed_program(TypeChecker().check_program(program, {}, ""))
    return {
        line.split("@", 1)[1].split("(", 1)[0].strip().strip('"')
        for line in str(module).splitlines()
        if line.startswith("declare") and "@" in line
    }


def test_the_filesystem_calls_avoid_struct_stat():
    """**`struct stat`'s layout differs between Darwin and glibc**, so
    reading `st_mode` or `st_size` would mean a hardcoded field offset
    per platform — silently wrong when wrong, rather than a link error.

    `exists` uses `access`, `is_dir` uses `opendir` (whose `DIR*` is
    opaque) and `file_size` uses `lseek`. Pinned, because "just call
    stat" is the obvious change for someone to make later.
    """
    declared = _declared_symbols(
        """
        let a = exists(".")
        let b = is_dir(".")
        let c = file_size(".")
        let d = list_dir(".")
        """
    )
    assert "access" in declared
    # Windows' plain `lseek` takes a 32-bit offset, so the backend names
    # `_lseeki64` there; see `RuntimeHelpers._lseek`. The point of this
    # test is the *absence* of `stat` below, which holds everywhere, so
    # the presence half names each platform's spelling rather than
    # asserting POSIX on a platform that has none.
    assert ("_lseeki64" if sys.platform == "win32" else "lseek") in declared
    assert any(name.startswith("opendir") for name in declared)
    # Checked against what the module actually declares rather than by
    # grepping the runtime's source: a grep both breaks on a harmless
    # rewording and passes when the call is renamed out from under it.
    for forbidden in ("stat", "fstat", "lstat", "stat64", "fstatat"):
        assert forbidden not in declared, (
            f"{forbidden} is declared: struct stat's layout differs "
            "between Darwin and glibc"
        )


@pytest.mark.skipif(
    sys.platform == "win32",
    reason="ctypes.CDLL(None) is POSIX-only; test_list_dir_matches_os_listdir "
    "is the measurement there",
)
def test_the_dirent_name_offset_matches_this_platforms_libc(tmp_path):
    """**Measured, not asserted.** Calls the very symbols the generated
    IR declares, through this machine's own libc, and checks that the
    name really is where `_dirent_name_offset` says it is.

    Not on Windows: `ctypes.CDLL(None)` means "this process's symbols",
    which has no meaning there, so the test cannot run rather than
    reporting something about mingw-w64's `struct dirent`. The offset
    is still measured there — by `test_list_dir_matches_os_listdir`,
    over names of several lengths, which is what this fixture exists
    for and what a wrong offset truncates.

    This replaced a test that grepped the source for `readdir$INODE64`.
    A grep cannot fail on the platform that matters: it passes on a
    machine whose libc disagrees, which is precisely the bug it was
    meant to guard. It also recorded the wrong offset for the legacy
    ABI (8, not 20) and so would have confirmed a wrong fix.

    On Darwin the *symbol* decides the struct. Plain `readdir` fills the
    legacy record (name at 8); `readdir$INODE64`, which the C header
    renames the call to, fills the 64-bit-inode one (name at 21). IR
    that declares plain `readdir` and reads at 21 reads past the record
    into the next packed entry: for a directory holding `abcdef.txt`,
    the `..` entry yielded `bcdef.txt` and the real entry yielded "".
    """
    import ctypes

    from omnilang.llvm_runtime import RuntimeHelpers

    offset = RuntimeHelpers._dirent_name_offset()
    libc = ctypes.CDLL(None)
    try:
        opendir = libc[RuntimeHelpers._inode64("opendir")]
        readdir = libc[RuntimeHelpers._inode64("readdir")]
        closedir = libc["closedir"]
    except (AttributeError, KeyError) as exc:  # pragma: no cover
        pytest.skip(f"libc does not expose the dirent symbols: {exc}")

    opendir.restype = ctypes.c_void_p
    opendir.argtypes = [ctypes.c_char_p]
    readdir.restype = ctypes.POINTER(ctypes.c_ubyte * 1024)
    readdir.argtypes = [ctypes.c_void_p]
    closedir.argtypes = [ctypes.c_void_p]

    # Names long enough, and numerous enough, that the library refills
    # its internal buffer more than once -- where a mismatched
    # opendir/readdir pair would show up if it were going to.
    expected = {f"entry_{i:03d}_{'n' * 40}.txt" for i in range(200)}
    for name in expected:
        (tmp_path / name).write_text("x")

    handle = opendir(str(tmp_path).encode())
    assert handle, "opendir failed"
    seen = set()
    try:
        while True:
            entry = readdir(handle)
            if not entry:
                break
            raw = bytes(entry.contents)
            name = raw[offset : raw.index(0, offset)].decode()
            assert name, "empty entry name: the offset is wrong for this libc"
            if name not in (".", ".."):
                seen.add(name)
    finally:
        closedir(handle)

    assert seen == expected


def test_the_emitted_ir_declares_the_symbol_that_test_measured():
    """The measuring test above calls `_inode64("readdir")`. This one
    checks the **compiler declares that same symbol**, which is the
    other half and the half that was missing: with only the first test,
    changing the IR back to plain `readdir` still passed, because the
    test went on asking `_inode64` what to call. Measuring the right
    symbol proves nothing if the generated code names another one.
    """
    from omnilang.llvm_runtime import RuntimeHelpers

    declared = _declared_symbols('let names = list_dir(".")')
    for call in ("opendir", "readdir"):
        assert RuntimeHelpers._inode64(call) in declared, (
            f"{call} is declared as "
            f"{sorted(n for n in declared if n.startswith(call))}, not as "
            f"{RuntimeHelpers._inode64(call)}"
        )
    # `closedir` has no `$INODE64` alias anywhere -- it never touches a
    # `dirent` -- so it must stay unqualified or the link fails.
    assert "closedir" in declared


def test_a_wrong_dirent_offset_would_be_loud():
    """No directory entry has an empty name, so an empty one means the
    offset is wrong for this platform. That was a silent corruption
    once; it panics now."""
    source = (ROOT / "interpreter" / "omnilang" / "llvm_runtime.py").read_text()
    assert "list_dir read an empty directory entry name" in source


def test_from_byte_allocates_nothing():
    """The 256 one-byte Strings were already interned for `s[i]` (ADR
    #68), and `from_byte` reaches the same table from the other side —
    so building a UTF-8 sequence byte by byte costs the appends and not
    one allocation per byte."""
    sys.path.insert(0, str(ROOT / "interpreter" / "tests"))
    from test_llvm_codegen import _allocations

    source = """def build() -> Int {
    var out = ""
    var i = 1
    while i < 200 { out = out + from_byte(i) i = i + 1 }
    return len(out)
}
println(build())
"""
    # A handful for the accumulator's geometric growth, and none at all
    # for the 199 bytes themselves.
    assert _allocations(source) < 40
