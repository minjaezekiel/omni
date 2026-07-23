import io
from contextlib import redirect_stdout
from pathlib import Path

import pytest

from omnilang.cli import cmd_check, cmd_run

EXAMPLES_DIR = Path(__file__).resolve().parent.parent.parent / "examples"


def _example_pairs() -> list[tuple[Path, Path]]:
    pairs = []
    for om_file in sorted(EXAMPLES_DIR.glob("*.om")):
        expected_file = EXAMPLES_DIR / "expected" / f"{om_file.stem}.expected"
        pairs.append((om_file, expected_file))
    return pairs


@pytest.mark.parametrize("om_file,expected_file", _example_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p)
def test_example_matches_expected_output(om_file: Path, expected_file: Path):
    assert expected_file.exists(), f"missing expected output file: {expected_file}"
    buf = io.StringIO()
    with redirect_stdout(buf):
        exit_code = cmd_run(str(om_file))
    assert exit_code == 0, f"{om_file.name} exited with an error:\n{buf.getvalue()}"
    assert buf.getvalue() == expected_file.read_text()


@pytest.mark.parametrize("om_file,_", _example_pairs(), ids=lambda p: p.name if isinstance(p, Path) else p)
def test_example_type_checks_cleanly(om_file: Path, _):
    buf = io.StringIO()
    with redirect_stdout(buf):
        exit_code = cmd_check(str(om_file))
    assert exit_code == 0, f"{om_file.name} failed to type-check:\n{buf.getvalue()}"
