"""Keep unit tests away from a BeoSound 5c running on the same machine.

Code under test posts to fixed localhost ports. Where the real services are
running (a development PC), a missed stub would pause the music and switch the
speakers off. Refuse those connections, as if nothing were listening. Its
settings folder is off limits too, so a test can't overwrite real settings.
"""

import atexit
import os
import shutil
import socket
import tempfile

import pytest

# Before any service module is imported: they read this at import time.
_config_dir = tempfile.mkdtemp(prefix="bs5c-tests-")
atexit.register(shutil.rmtree, _config_dir, ignore_errors=True)
os.environ["BS5C_CONFIG_DIR"] = _config_dir

# http, go-librespot, and the beo-* services (services/lib/endpoints.py)
LIVE_PORTS = {80, 3678, *range(8760, 8800)}
LOOPBACK = {"localhost", "127.0.0.1", "::1"}


def _is_live_service(address):
    return (isinstance(address, tuple) and address[0] in LOOPBACK
            and address[1] in LIVE_PORTS)


@pytest.fixture(autouse=True)
def _no_live_services(monkeypatch):
    real_connect, real_connect_ex = socket.socket.connect, socket.socket.connect_ex

    def connect(self, address):
        if _is_live_service(address):
            raise ConnectionRefusedError(f"unit test tried to reach live service {address}")
        return real_connect(self, address)

    def connect_ex(self, address):
        if _is_live_service(address):
            raise ConnectionRefusedError(f"unit test tried to reach live service {address}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
