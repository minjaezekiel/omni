import io
from contextlib import redirect_stderr
from pathlib import Path

import pytest

from omnilang.cli import cmd_check

ERRORS_DIR = Path(__file__).resolve().parent.parent.parent / "examples" / "errors"


def _error_pairs() -> list[tuple[Path, Path]]:
    return [(p, p.with_suffix(".expected")) for p in sorted(ERRORS_DIR.glob("*.om"))]


@pytest.mark.parametrize("om_file,expected_file", _error_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p)
def test_error_example_fails_with_expected_diagnostic(om_file: Path, expected_file: Path):
    assert expected_file.exists(), f"missing expected diagnostic file: {expected_file}"
    buf = io.StringIO()
    with redirect_stderr(buf):
        exit_code = cmd_check(str(om_file))
    assert exit_code == 1, f"{om_file.name} was expected to fail type-checking but passed"
    assert buf.getvalue() == expected_file.read_text()
