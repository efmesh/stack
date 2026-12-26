# SPDX-License-Identifier: GPL-3.0-or-later
"""Logins that go on a radio must fit the firmware's MQTTConfig.password (31 usable bytes)."""
import importlib.util
import secrets
from pathlib import Path

INIT = Path(__file__).resolve().parents[1] / "scripts" / "init.py"


def test_radio_login_length_fits_firmware():
    src = INIT.read_text()
    assert 'secret_file(u + ".pw", 18)' in src
    for _ in range(200):
        assert len(secrets.token_urlsafe(18)) <= 31
