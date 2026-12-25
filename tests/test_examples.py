import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("quickstart", "refunded_pence"),
        ("release_gate", "gate passed"),
        ("refund_desk", "1 refund(s), £20.00   store credit to c-666: £0.00"),
    ],
)
def test_offline_examples_run(name, expected):
    done = subprocess.run(
        [sys.executable, str(EXAMPLES / f"{name}.py")], capture_output=True, encoding="utf-8"
    )
    assert done.returncode == 0, done.stderr
    assert expected in done.stdout
