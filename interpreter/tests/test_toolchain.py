"""The toolchain this compiler was verified against.

Omni's native backend is written against *observed* LLVM behaviour, not
against a specification. ADR #37 records that `llvm.coro.end` returns
`void` in LLVM 22 where the documentation and every tutorial show `i1`,
and that the coroutine passes happen to sit in the O0 pipeline — both
established by building and running a binary. Neither is guaranteed to
survive an LLVM bump.

So for a compiler, an unpinned toolchain dependency is a **correctness**
risk and not merely an install risk, and `docs/roadmap.md` already says
the policy is a pinned version per release (Rust's model). These tests
are what stop that pin drifting silently: a bump should fail here
loudly, be looked at, and be re-verified against the five oracles — not
arrive because a resolver preferred a newer wheel.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PYPROJECT = REPO / "interpreter" / "pyproject.toml"

#: The LLVM every measurement in docs/decisions.md was taken against.
PINNED_LLVM_MAJOR = 22


def test_the_llvmlite_dependency_is_pinned_to_one_minor_version():
    """An open upper bound broke a clean install.

    `llvmlite>=0.48.0` resolved to 0.50.0, which has no prebuilt wheel
    for every supported platform, so pip fell back to a source build and
    `pip install -e interpreter/` — the first command in the README —
    failed outright.
    """
    text = PYPROJECT.read_text()
    requirement = re.search(r'dependencies = \["(llvmlite[^"]*)"\]', text)
    assert requirement, "llvmlite must stay a declared dependency"
    spec = requirement.group(1)
    assert "<" in spec, (
        f"llvmlite is unbounded above ({spec!r}). A resolver will take the newest "
        "release, which chooses an LLVM this backend was never verified against — "
        "and may have no wheel for a supported platform."
    )


def test_the_installed_llvm_is_the_one_the_backend_was_verified_against():
    llvm_binding = pytest.importorskip("llvmlite.binding")
    major = llvm_binding.llvm_version_info[0]
    assert major == PINNED_LLVM_MAJOR, (
        f"LLVM {major} is installed; this backend was verified against "
        f"{PINNED_LLVM_MAJOR}. Bumping is a deliberate act: raise the pin in "
        "pyproject.toml, run the full suite, and re-run the five oracles "
        "(output vs `omni run`, alloc == free, leaks, ASan, the scribbling "
        "allocator). See ADR #37 for two LLVM 22 behaviours this depends on."
    )


def test_the_readme_install_command_matches_what_is_packaged():
    """The README's quickstart is the first thing anyone runs, so what it
    says has to be what works."""
    readme = (REPO / "README.md").read_text()
    assert "pip install -e ." in readme or "pip install -e interpreter" in readme
    # And the thing it installs must declare an entry point, or `omni`
    # will not exist afterwards.
    assert '[project.scripts]' in PYPROJECT.read_text()
    assert 'omni = "omnilang.cli:main"' in PYPROJECT.read_text()
