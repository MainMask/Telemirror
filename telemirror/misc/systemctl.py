import subprocess
from typing import Dict


def show(unit: str, *props: str, timeout: float = 10) -> Dict[str, str]:
    """``{prop: value}`` of ``unit`` in one ``systemctl show`` call."""
    out = subprocess.run(
        ["systemctl", "show", unit, *(f"-p{p}" for p in props)],
        capture_output=True, text=True, timeout=timeout, check=False,
    ).stdout
    return dict(line.partition("=")[::2] for line in out.splitlines() if "=" in line)
