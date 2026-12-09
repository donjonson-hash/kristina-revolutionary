"""Services that write personal or customer data create private files (UMask 0077)."""

from configparser import ConfigParser
from pathlib import Path

import pytest

DEPLOY = Path(__file__).resolve().parents[1] / "deploy"


@pytest.mark.parametrize("unit", ["kristina-bot.service", "kristina-observatory.service", "kristina-pg-backup.service"])
def test_data_writing_services_use_a_private_umask(unit):
    parser = ConfigParser(strict=False, interpolation=None)
    parser.read(DEPLOY / unit)
    assert parser["Service"].get("UMask") == "0077", unit
    assert parser["Service"]["User"] == "kristina"
