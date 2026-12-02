"""The deploy files the droplet applies after every update."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DEPLOY = ROOT / "deploy"


def test_every_service_listed_has_a_unit_or_is_switched_off():
    units = {p.name for p in (DEPLOY / "units").iterdir()}
    for line in (DEPLOY / "services.conf").read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        unit, state = line.split()[:2]
        assert state in ("on", "off"), line
        if state == "on":
            assert unit in units, f"{unit} is on but has no file in deploy/units"
    conf = (DEPLOY / "services.conf").read_text(encoding="utf-8")
    assert "btc5m-update.timer       on" in conf          # updates keep arriving
    assert "btc5m-paper.service      off" in conf          # the losing strategy stays off


def test_units_never_start_live_trading():
    for p in (DEPLOY / "units").iterdir():
        text = p.read_text(encoding="utf-8")
        assert " live" not in text and "i-accept-real-money-risk" not in text, p.name


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_scripts_parse():
    for name in ("update.sh", "apply.sh"):
        script = (DEPLOY / name).read_bytes()
        assert b"\r\n" not in script, f"{name} has Windows line endings"
        subprocess.run(["bash", "-n", str(DEPLOY / name)], check=True)
