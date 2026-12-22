"""Home Assistant discovery and connection test run on the device.

The config page used to fetch http://homeassistant.local:8123/api/ from the
browser. That is cross-origin and HA's CORS policy blocks it, so "Discover"
said "Not found" (and "Test" said "Unreachable") for every install.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch

from aiohttp.test_utils import make_mocked_request

REPO_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO_ROOT / "services"))
sys.modules.setdefault("hid", type(sys)("hid"))

import input as beo_input  # noqa: E402  (services/input.py)

AVAHI = (
    '+;eth0;IPv4;Home;_home-assistant._tcp;local\n'
    '=;eth0;IPv4;Home;_home-assistant._tcp;local;homeassistant.local;192.168.1.20;8123;'
    '"location_name=Home" "uuid=abc" "base_url=http://192.168.1.20:8123" '
    '"internal_url=http://homeassistant.local:8123" "requires_api_password=True"\n'
    '=;eth0;IPv6;Home;_home-assistant._tcp;local;homeassistant.local;fe80::1;8123;""\n'
)


class _Proc:
    def __init__(self, out):
        self._out = out

    async def communicate(self):
        return self._out.encode(), b""


def _discover(avahi_out, reachable):
    probed = []

    async def fake_exec(*args, **kwargs):
        if avahi_out is None:
            raise FileNotFoundError
        return _Proc(avahi_out)

    async def fake_status(session, url, token=""):
        probed.append(url)
        return 401 if url in reachable else None

    with patch.object(beo_input.asyncio, "create_subprocess_exec", fake_exec), \
            patch.object(beo_input, "_ha_api_status", fake_status):
        resp = asyncio.run(beo_input.handle_discover_ha(
            make_mocked_request("GET", "/discover/ha")))
    return json.loads(resp.body), probed


def test_mdns_advert_prefers_its_own_url():
    found, _ = _discover(AVAHI, {"http://homeassistant.local:8123"})
    assert found == [{"name": "Home", "url": "http://homeassistant.local:8123"}]


def test_falls_back_to_the_ip_when_the_hostname_does_not_resolve():
    found, probed = _discover(AVAHI, {"http://192.168.1.20:8123"})
    assert found == [{"name": "Home", "url": "http://192.168.1.20:8123"}]
    assert probed[0] == "http://homeassistant.local:8123"


def test_without_avahi_the_usual_hostnames_are_tried():
    found, probed = _discover(None, {"http://homeassistant.local:8123"})
    assert found == [{"name": "homeassistant.local", "url": "http://homeassistant.local:8123"}]
    assert "http://hass.local:8123" in probed


def test_nothing_found_is_an_empty_list():
    assert _discover(AVAHI, set())[0] == []


def _test(body, env_token=""):
    seen = {}

    async def fake_status(session, url, token=""):
        seen.update(url=url, token=token)
        return 200

    req = make_mocked_request("POST", "/config/test-ha")

    async def run():
        async def body_json():
            return body
        req.json = body_json
        return await beo_input.handle_ha_test(req)

    with patch.object(beo_input, "_ha_api_status", fake_status), \
            patch.dict("os.environ", {"HA_TOKEN": env_token}):
        resp = asyncio.run(run())
    return resp.status, json.loads(resp.body), seen


def test_blank_token_tests_the_saved_one():
    status, out, seen = _test({"url": "http://ha:8123", "token": ""}, env_token="saved")
    assert (status, out) == (200, {"status": 200, "token_used": True})
    assert seen["token"] == "saved"


def test_typed_token_wins():
    _, _, seen = _test({"url": "http://ha:8123", "token": "typed"}, env_token="saved")
    assert seen["token"] == "typed"


def test_rejects_a_non_http_url():
    status, _, seen = _test({"url": "file:///etc/passwd"})
    assert status == 400 and not seen
