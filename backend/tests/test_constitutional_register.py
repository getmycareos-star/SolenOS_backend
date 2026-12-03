from pathlib import Path
import subprocess
import sys


def test_constitutional_governance_register_is_structurally_valid():
    backend_root = Path(__file__).resolve().parents[1]
    repository_root = backend_root.parent
    validator = backend_root / "scripts" / "validate_constitutional_register.py"

    result = subprocess.run(
        [sys.executable, str(validator)],
        cwd=repository_root,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, (
        f"Constitutional governance validation failed.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    assert "not a behavioral compliance certification" in result.stdout.lower()
