"""M47 — the process, its environment, and paths.

Three layers, tested against three different authorities.

The **primitives** (`getenv`, `setenv`, `cwd`, `rename`, ...) are
builtins, so they are two implementations that can genuinely disagree,
and every case runs through both runtimes.

**`std/os/path.om`** is pure string manipulation written in Omni, so
both runtimes run the same code and its correctness is checked against
CPython's `posixpath` — a real external authority with the awkward
corners already argued out (`dirname("a")` is `""` not `"."`;
`splitext(".bashrc")` has no extension; `normpath("/..")` is `"/"`).
Matching it exactly is why the oracle is usable at all.

**`std/os.om`** is the composite operations, checked against what the
filesystem actually ends up containing.

The thing most likely to be silently wrong here is `environ()`: an
entry is `NAME=value` and a *value* may contain `=` while a name may
not, so splitting anywhere but the first one moves characters out of the
value and into the name.
"""

from __future__ import annotations

import os
import pathlib
import posixpath
import subprocess
import sys

import pytest

import two_runtimes

ROOT = pathlib.Path(__file__).resolve().parents[2]

PRELUDE = 'import "std/os.om" as os\nimport "std/os/path.om" as path\n\n'

RUNTIMES = two_runtimes.RUNTIMES


def _run(body: str, *, native: bool) -> str:
    return two_runtimes.output(body, native=native, prelude=PRELUDE)


def _lines(body: str) -> list[str]:
    return two_runtimes.lines(body, prelude=PRELUDE)


def _lit(text: str) -> str:
    """A Python string as an Omni string literal."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


# -- path.join -----------------------------------------------------------

JOIN_CASES = [
    ("etc", "hosts"),
    ("a/", "b"),
    ("a", "/b"),
    ("", "b"),
    ("a", ""),
    ("", ""),
    ("/", "a"),
    ("a//", "b"),
    ("a/b", "c/d"),
    ("/abs", "rel"),
    (".", "a"),
    ("..", "a"),
]


def test_join_matches_posixpath():
    body = "".join(
        f"println(path.join({_lit(a)}, {_lit(b)}))\n" for a, b in JOIN_CASES
    )
    got = _lines(body)
    expected = [posixpath.join(a, b) for a, b in JOIN_CASES]
    assert got == expected, "\n".join(
        f"join({a!r}, {b!r}): posixpath={w!r} omni={g!r}"
        for (a, b), w, g in zip(JOIN_CASES, expected, got)
        if w != g
    )


def test_join_all_is_left_to_right_join():
    body = """println(path.join_all(["a", "b", "c"]))
println(path.join_all(["/a", "b"]))
println(path.join_all(["a", "/b", "c"]))
println(path.join_all([]))
"""
    assert _lines(body) == [
        posixpath.join("a", "b", "c"),
        posixpath.join("/a", "b"),
        posixpath.join("a", "/b", "c"),
        "",
    ]


# -- basename / dirname / extension / stem -------------------------------

PATHS = [
    "/x/y/z.txt",
    "a/b",
    "a",
    "/a",
    "/",
    "a/",
    "",
    "a.tar.gz",
    ".bashrc",
    "a/.hidden",
    "a.b/c",
    "/usr/local/lib/libfoo.so.1",
    "...",
    "a..b",
    "/a/b/",
]


def test_basename_matches_posixpath():
    body = "".join(f"println(path.basename({_lit(p)}))\n" for p in PATHS)
    got = _lines(body)
    assert got == [posixpath.basename(p) for p in PATHS]


def test_dirname_matches_posixpath():
    body = "".join(f"println(path.dirname({_lit(p)}))\n" for p in PATHS)
    got = _lines(body)
    expected = [posixpath.dirname(p) for p in PATHS]
    assert got == expected, "\n".join(
        f"dirname({p!r}): posixpath={w!r} omni={g!r}"
        for p, w, g in zip(PATHS, expected, got)
        if w != g
    )


def test_extension_and_stem_match_splitext():
    body = "".join(
        f"println(path.stem({_lit(p)}) + \"|\" + path.extension({_lit(p)}))\n"
        for p in PATHS
    )
    got = _lines(body)
    expected = ["|".join(posixpath.splitext(p)) for p in PATHS]
    assert got == expected, "\n".join(
        f"splitext({p!r}): posixpath={w!r} omni={g!r}"
        for p, w, g in zip(PATHS, expected, got)
        if w != g
    )


def test_is_absolute():
    body = "".join(f"println(to_string(path.is_absolute({_lit(p)})))\n" for p in PATHS)
    got = _lines(body)
    assert got == ["true" if posixpath.isabs(p) else "false" for p in PATHS]


# -- normalize -----------------------------------------------------------

NORMALIZE_CASES = [
    "a//b/./c/../d",
    "/..",
    "../a",
    "",
    "a/..",
    ".",
    "..",
    "../..",
    "a/../..",
    "/a/../..",
    "/a/./b//c/",
    "./a",
    "a/./././b",
    "/",
    "//",
    "///a",
    "a/b/../../c",
    "a/b/../../../c",
    "/a/b/../../../c",
    "//a",
    "//a/b",
    "....//a",
]


def test_normalize_matches_normpath():
    body = "".join(f"println(path.normalize({_lit(p)}))\n" for p in NORMALIZE_CASES)
    got = _lines(body)
    expected = [posixpath.normpath(p) for p in NORMALIZE_CASES]
    assert got == expected, "\n".join(
        f"normpath({p!r}): posixpath={w!r} omni={g!r}"
        for p, w, g in zip(NORMALIZE_CASES, expected, got)
        if w != g
    )


def test_components_drops_the_root_and_empty_segments():
    body = """println(to_string(path.components("/a/b//c")))
println(to_string(path.components("a/b")))
println(to_string(path.components("/")))
println(to_string(path.components("")))
println(to_string(path.components("///")))
"""
    assert _lines(body) == [
        '["a", "b", "c"]',
        '["a", "b"]',
        "[]",
        "[]",
        "[]",
    ]


# -- the environment -----------------------------------------------------


@RUNTIMES
def test_getenv_distinguishes_absent_from_empty(native):
    """The reason `getenv` is an `Option`. `PAGER=""` means "no pager",
    which is a different instruction from "no preference", and
    returning `""` for both makes the difference unavailable."""
    body = """match setenv("OMNI_T_EMPTY", "") {
    case Ok(_x) => {}
    case Err(e) => println("set " + e)
}
match getenv("OMNI_T_EMPTY") {
    case Some(v) => println("empty is Some, len " + to_string(len(v)))
    case none => println("WRONG: empty read as absent")
}
println(to_string(is_none(getenv("OMNI_T_NEVER_SET_AT_ALL"))))
"""
    assert _run(body, native=native).splitlines() == [
        "empty is Some, len 0",
        "true",
    ]


@RUNTIMES
def test_setenv_then_getenv_round_trips(native):
    body = """match setenv("OMNI_T_RT", "value one") {
    case Ok(_x) => {}
    case Err(e) => println("set " + e)
}
println(getenv("OMNI_T_RT") ?? "MISSING")
match setenv("OMNI_T_RT", "value two") {
    case Ok(_x) => {}
    case Err(e) => println("set " + e)
}
println(getenv("OMNI_T_RT") ?? "MISSING")
match unsetenv("OMNI_T_RT") {
    case Ok(_x) => {}
    case Err(e) => println("unset " + e)
}
println(to_string(is_none(getenv("OMNI_T_RT"))))
"""
    assert _run(body, native=native).splitlines() == [
        "value one",
        "value two",
        "true",
    ]


@RUNTIMES
def test_getenv_copies_rather_than_pointing_into_the_environment(native):
    """`getenv(3)` returns a pointer into the environment block, which
    `setenv` may reallocate. A String pointing at it would change under
    the value holding it, or dangle — so the native helper copies.

    This is the test that catches it: the first reading must still read
    the first value after the variable has been overwritten twice with
    longer strings, which is what forces a reallocation.
    """
    body = """match setenv("OMNI_T_ALIAS", "first") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
let captured = getenv("OMNI_T_ALIAS") ?? "MISSING"
match setenv("OMNI_T_ALIAS", "a much longer second value to force a realloc") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
match setenv("OMNI_T_ALIAS", "a third value, longer again, to be quite sure") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println(captured)
"""
    assert _run(body, native=native).splitlines() == ["first"]


@RUNTIMES
def test_setenv_refuses_a_name_it_cannot_set(native):
    """`setenv(3)` answers `EINVAL` for an empty name and for one
    containing `=`. Checked explicitly in both runtimes rather than left
    to libc, because CPython's `os.environ` raises for its own reasons
    at its own times and the two would otherwise not agree."""
    body = """for name in ["", "has=equals", "=leading"] {
    match setenv(name, "x") {
        case Ok(_x) => println("ACCEPTED " + name)
        case Err(_e) => println("refused")
    }
}
"""
    assert _run(body, native=native).splitlines() == ["refused"] * 3


@RUNTIMES
def test_unsetting_an_absent_name_is_success(native):
    """The caller wanted it gone and it is gone — `unsetenv(3)`'s own
    behaviour, and `mkdir -p`'s reasoning."""
    body = """match unsetenv("OMNI_T_WAS_NEVER_HERE") {
    case Ok(_x) => println("ok")
    case Err(e) => println("err " + e)
}
"""
    assert _run(body, native=native).splitlines() == ["ok"]


@RUNTIMES
def test_environ_splits_at_the_first_equals_only(native):
    """**The one most likely to be silently wrong.** An entry is
    `NAME=value`; a value may contain `=` and a name may not, so
    splitting at the last one — or at every one — moves characters out
    of the value and into the name."""
    body = """match setenv("OMNI_T_EQ", "a=b=c") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
match setenv("OMNI_T_PLAIN", "simple") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
let env = environ()
println(to_string(has(env, "OMNI_T_EQ")))
println(env["OMNI_T_EQ"])
println(env["OMNI_T_PLAIN"])
println(to_string(has(env, "OMNI_T_EQ=a")))
"""
    assert _run(body, native=native).splitlines() == [
        "true",
        "a=b=c",
        "simple",
        "false",
    ]


@RUNTIMES
def test_environ_agrees_with_getenv_for_every_entry(native):
    """A cross-check between two independent readings of the same
    state: whatever `environ()` says a name maps to, `getenv` must
    agree. A splitting bug shows up as a disagreement."""
    body = """let env = environ()
var checked = 0
var wrong = 0
for name in keys(env) {
    match getenv(name) {
        case Some(v) => {
            checked = checked + 1
            if v != env[name] { wrong = wrong + 1 }
        }
        case none => wrong = wrong + 1
    }
}
println(to_string(checked > 3))
println("mismatches " + to_string(wrong))
"""
    assert _run(body, native=native).splitlines() == ["true", "mismatches 0"]


def test_environ_is_a_snapshot_not_a_view():
    """A copy, so iterating it while calling `setenv` is well defined.
    A live view would make a Map a different kind of object than every
    other Map in the language."""
    body = """let before = environ()
match setenv("OMNI_T_AFTER_SNAPSHOT", "x") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println(to_string(has(before, "OMNI_T_AFTER_SNAPSHOT")))
println(to_string(has(environ(), "OMNI_T_AFTER_SNAPSHOT")))
"""
    assert _lines(body) == ["false", "true"]


# -- the working directory and the process -------------------------------


@RUNTIMES
def test_cwd_and_chdir(native, tmp_path):
    body = f"""match cwd() {{
    case Ok(before) => {{
        println(to_string(len(before) > 0))
        match chdir({_lit(str(tmp_path))}) {{
            case Ok(_x) => {{}}
            case Err(e) => println("chdir " + e)
        }}
        match cwd() {{
            case Ok(after) => println(to_string(after != before))
            case Err(e) => println("cwd2 " + e)
        }}
    }}
    case Err(e) => println("cwd " + e)
}}
"""
    assert _run(body, native=native).splitlines() == ["true", "true"]


@RUNTIMES
def test_chdir_refuses_a_path_that_is_not_there(native):
    body = """match chdir("/definitely/not/a/directory/anywhere") {
    case Ok(_x) => println("ACCEPTED")
    case Err(_e) => println("refused")
}
"""
    assert _run(body, native=native).splitlines() == ["refused"]


@RUNTIMES
def test_pid_is_a_positive_number_and_stable_within_a_run(native):
    body = """let a = pid()
let b = pid()
println(to_string(a > 0))
println(to_string(a == b))
"""
    assert _run(body, native=native).splitlines() == ["true", "true"]


# -- the filesystem mutations --------------------------------------------


@RUNTIMES
def test_rename_moves_a_file(native, tmp_path):
    src, dst = tmp_path / "from.txt", tmp_path / "to.txt"
    src.write_text("payload")
    body = f"""match rename({_lit(str(src))}, {_lit(str(dst))}) {{
    case Ok(_x) => println("renamed")
    case Err(e) => println("err " + e)
}}
println(to_string(exists({_lit(str(src))})))
println(to_string(exists({_lit(str(dst))})))
"""
    assert _run(body, native=native).splitlines() == ["renamed", "false", "true"]
    assert dst.read_text() == "payload"


@RUNTIMES
def test_rename_refuses_a_missing_source(native, tmp_path):
    body = f"""match rename({_lit(str(tmp_path / "nope"))}, {_lit(str(tmp_path / "x"))}) {{
    case Ok(_x) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _run(body, native=native).splitlines() == ["refused"]


@RUNTIMES
def test_remove_file_deletes_and_refuses_a_directory(native, tmp_path):
    victim = tmp_path / "gone.txt"
    victim.write_text("x")
    folder = tmp_path / "folder"
    folder.mkdir()
    body = f"""match remove_file({_lit(str(victim))}) {{
    case Ok(_x) => println("removed")
    case Err(e) => println("err " + e)
}}
println(to_string(exists({_lit(str(victim))})))
match remove_file({_lit(str(folder))}) {{
    case Ok(_x) => println("ACCEPTED a directory")
    case Err(_e) => println("refused a directory")
}}
match remove_file({_lit(str(tmp_path / "never"))}) {{
    case Ok(_x) => println("ACCEPTED a missing file")
    case Err(_e) => println("refused a missing file")
}}
"""
    assert _run(body, native=native).splitlines() == [
        "removed",
        "false",
        "refused a directory",
        "refused a missing file",
    ]


@RUNTIMES
def test_rmdir_removes_only_an_empty_directory(native, tmp_path):
    """Not recursive, deliberately: an unbounded delete behind a short
    name is how a wrong path destroys everything reachable."""
    empty = tmp_path / "empty"
    empty.mkdir()
    full = tmp_path / "full"
    full.mkdir()
    (full / "child.txt").write_text("x")
    body = f"""match rmdir({_lit(str(empty))}) {{
    case Ok(_x) => println("removed empty")
    case Err(e) => println("err " + e)
}}
match rmdir({_lit(str(full))}) {{
    case Ok(_x) => println("ACCEPTED a non-empty directory")
    case Err(_e) => println("refused a non-empty directory")
}}
println(to_string(exists({_lit(str(full / "child.txt"))})))
"""
    assert _run(body, native=native).splitlines() == [
        "removed empty",
        "refused a non-empty directory",
        "true",
    ]


# -- std/os.om, the composites -------------------------------------------


def test_walk_finds_every_file_depth_first(tmp_path):
    for rel in ("a.txt", "d1/b.txt", "d1/d2/c.txt", "d1/d2/d3/deep.txt"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(rel)
    body = f"""match os.walk({_lit(str(tmp_path))}) {{
    case Ok(files) => {{
        println(to_string(len(files)))
        sort(files)
        for f in files {{ println(f) }}
    }}
    case Err(e) => println("err " + e)
}}
"""
    got = _lines(body)
    expected = sorted(
        str(p) for p in tmp_path.rglob("*") if p.is_file()
    )
    assert got[0] == str(len(expected))
    assert got[1:] == expected


def test_walk_excludes_directories_themselves(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "f.txt").write_text("x")
    body = f"""match os.walk({_lit(str(tmp_path))}) {{
    case Ok(files) => for f in files {{ println(f) }}
    case Err(e) => println("err " + e)
}}
"""
    assert _lines(body) == [str(tmp_path / "sub" / "f.txt")]


def test_walk_reports_a_missing_root(tmp_path):
    body = f"""match os.walk({_lit(str(tmp_path / "absent"))}) {{
    case Ok(_f) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _lines(body) == ["refused"]


def test_remove_tree_deletes_recursively(tmp_path):
    root = tmp_path / "tree"
    for rel in ("a.txt", "d1/b.txt", "d1/d2/c.txt"):
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    body = f"""match os.remove_tree({_lit(str(root))}) {{
    case Ok(_x) => println("cleaned")
    case Err(e) => println("err " + e)
}}
println(to_string(exists({_lit(str(root))})))
"""
    assert _lines(body) == ["cleaned", "false"]
    assert not root.exists()


def test_remove_tree_refuses_the_two_catastrophes():
    """An empty path and `/`. The guards are the whole reason this is
    safe enough to exist as a library function when `rmdir` the builtin
    deliberately is not recursive."""
    body = """for target in ["", "/", "//", "/."] {
    match os.remove_tree(target) {
        case Ok(_x) => println("ACCEPTED " + target)
        case Err(_e) => println("refused")
    }
}
"""
    assert _lines(body) == ["refused"] * 4


def test_remove_tree_treats_already_absent_as_success(tmp_path):
    body = f"""match os.remove_tree({_lit(str(tmp_path / "never-existed"))}) {{
    case Ok(_x) => println("ok")
    case Err(e) => println("err " + e)
}}
"""
    assert _lines(body) == ["ok"]


def test_copy_file_and_write_under(tmp_path):
    body = f"""let base = {_lit(str(tmp_path))}
match os.write_under(path.join(base, "deep/er"), "f.txt", "contents here") {{
    case Ok(_x) => println("wrote")
    case Err(e) => println("err " + e)
}}
match os.copy_file(path.join(base, "deep/er/f.txt"), path.join(base, "copy.txt")) {{
    case Ok(_x) => println("copied")
    case Err(e) => println("err " + e)
}}
match read_file(path.join(base, "copy.txt")) {{
    case Ok(text) => println(text)
    case Err(e) => println("err " + e)
}}
"""
    assert _lines(body) == ["wrote", "copied", "contents here"]
    assert (tmp_path / "deep" / "er" / "f.txt").read_text() == "contents here"


def test_copy_file_reports_a_missing_source(tmp_path):
    body = f"""match os.copy_file({_lit(str(tmp_path / "nope"))}, {_lit(str(tmp_path / "x"))}) {{
    case Ok(_x) => println("ACCEPTED")
    case Err(_e) => println("refused")
}}
"""
    assert _lines(body) == ["refused"]


def test_is_file_distinguishes_a_file_from_a_directory(tmp_path):
    (tmp_path / "f.txt").write_text("x")
    body = f"""println(to_string(os.is_file({_lit(str(tmp_path / "f.txt"))})))
println(to_string(os.is_file({_lit(str(tmp_path))})))
println(to_string(os.is_file({_lit(str(tmp_path / "absent"))})))
"""
    assert _lines(body) == ["true", "false", "false"]


def test_temp_dir_prefers_tmpdir_and_falls_back():
    body = """match setenv("TMPDIR", "/custom/tmp") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println(os.temp_dir())
match setenv("TMPDIR", "") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println(os.temp_dir())
match unsetenv("TMPDIR") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println(os.temp_dir())
"""
    assert _lines(body) == ["/custom/tmp", "/tmp", "/tmp"]


def test_env_or_falls_back_only_when_unset():
    """A variable set to the empty string returns the empty string, not
    the fallback — collapsing the two would make `PAGER=""` unsayable.
    """
    body = """match setenv("OMNI_T_OR_EMPTY", "") {
    case Ok(_x) => {}
    case Err(e) => println(e)
}
println("[" + os.env_or("OMNI_T_OR_EMPTY", "fallback") + "]")
println("[" + os.env_or("OMNI_T_OR_UNSET_XYZ", "fallback") + "]")
"""
    assert _lines(body) == ["[]", "[fallback]"]


# -- mechanism -----------------------------------------------------------


def test_the_filesystem_calls_still_avoid_struct_stat():
    """`is_file` is `exists && !is_dir`, two syscalls, because answering
    it from `stat` means reading `st_mode` at an offset that differs
    between Darwin and glibc (ADR #74)."""
    from test_file_io import _declared_symbols

    declared = _declared_symbols(
        """
        let a = getenv("X")
        let a2 = setenv("X", "1")
        let a3 = unsetenv("X")
        let b = cwd()
        let c = environ()
        let d = chdir(".")
        let e = remove_file("x")
        let f = rmdir("x")
        let g = rename("a", "b")
        let h = pid()
        """
    )
    # Windows exports none of `setenv`, `unsetenv` or `environ`, so the
    # backend reaches the same three through its C runtime instead; see
    # `RuntimeHelpers._windows_putenv` and `_environ_pointer`. The point
    # of the test is the *absence* of `stat` below, which is the same
    # everywhere, so the presence half names each platform's spelling
    # rather than asserting POSIX on a platform that has no POSIX.
    required = ["getenv", "getcwd", "chdir", "unlink", "rmdir", "rename", "getpid"]
    required += ["_putenv_s", "__p__environ"] if sys.platform == "win32" else ["setenv"]
    for expected in required:
        assert expected in declared, sorted(declared)
    for forbidden in ("stat", "fstat", "lstat", "stat64"):
        assert forbidden not in declared, f"{forbidden} is declared"


def test_the_environment_calls_do_not_leak():
    """`getenv` copies out of the environment block and `environ()`
    builds a Map of fresh Strings, so every one of them is an
    allocation that has to come back."""
    from test_llvm_codegen import _live_objects

    source = """var seen = 0
var i = 0
while i < 50 {
    match setenv("OMNI_LEAK_PROBE", "value-" + to_string(i)) {
        case Ok(_x) => {}
        case Err(_e) => {}
    }
    match getenv("OMNI_LEAK_PROBE") {
        case Some(v) => seen = seen + len(v)
        case none => {}
    }
    let env = environ()
    seen = seen + len(keys(env))
    i = i + 1
}
match unsetenv("OMNI_LEAK_PROBE") {
    case Ok(_x) => {}
    case Err(_e) => {}
}
println(to_string(seen > 0))
"""
    assert _live_objects(source) == 0


def test_path_is_a_module_os_re_exports():
    """`os.path.join` works because `std/os.om` **re-exports** the
    submodule, not because Omni grew a namespace tree.

    That distinction is the safety property: `os.path` resolves because
    `os` declares it, so it cannot work or not depending on what else
    the importing file imported — which is the hazard spec/14 named
    when it fixed an ordinary qualified reference at two segments.
    Pinned because dropping the `export` would silently take
    `os.path.join` away from every caller. See ADR #80.
    """
    assert (ROOT / "std" / "os" / "path.om").is_file()
    source = (ROOT / "std" / "os.om").read_text()
    assert 'export import "std/os/path.om" as path' in source
    spec = (ROOT / "spec" / "14-modules-and-packages.md").read_text()
    assert "export import" in spec
    assert "One level." in spec, "the depth limit should be documented"


def test_os_does_not_re_export_the_primitives():
    """A second name for one thing is how two names drift apart. The
    primitives are builtins and stay builtins; `std/os.om` holds only
    what they do not give you."""
    source = (ROOT / "std" / "os.om").read_text()
    for primitive in (
        "getenv", "setenv", "unsetenv", "cwd", "chdir", "exists", "is_dir",
        "list_dir", "mkdir", "rename", "rmdir", "file_size", "pid",
    ):
        assert f"export def {primitive}(" not in source, (
            f"std/os.om re-exports the builtin '{primitive}'"
        )
