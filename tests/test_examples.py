import subprocess
import sys
from pathlib import Path

import pytest

EXAMPLES = Path(__file__).parent.parent / "examples"


@pytest.mark.parametrize(
    "name,expected", [("quickstart", "refunded_pence"), ("release_gate", "gate passed")]
)
def test_offline_examples_run(name, expected):
    done = subprocess.run(
        [sys.executable, str(EXAMPLES / f"{name}.py")], capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert expected in done.stdout
