"""PowerLink power state must not report a rejected wake as successful."""

import asyncio
from unittest.mock import MagicMock

import aiohttp
import pytest
from yarl import URL

from lib.volume_adapters.powerlink import PowerLinkVolume


def _response(status):
    response = MagicMock(spec=aiohttp.ClientResponse)
    response.status = status
    if status >= 400:
        request = MagicMock()
        request.real_url = URL("http://localhost:8768/mixer/power")
        response.raise_for_status.side_effect = aiohttp.ClientResponseError(
            request, (), status=status)
    return response


@pytest.mark.parametrize("status", [500, 503])
def test_failed_power_on_allows_next_wake(status):
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value.__aenter__.side_effect = [
        _response(status), _response(200)]
    volume = PowerLinkVolume("localhost", 70, 30, session)

    async def run():
        await volume.power_on()
        assert volume.is_on_cached() is False
        assert session.post.call_count == 1  # no automatic retry
        # The router uses the cached state to decide whether to wake again.
        if volume.is_on_cached() is False:
            await volume.power_on()
        assert volume.is_on_cached() is True
        assert session.post.call_count == 2
        for call in session.post.call_args_list:
            assert call.args == ("http://localhost:8768/mixer/power",)
            assert call.kwargs["json"] == {"on": True, "volume": 30}

    asyncio.run(run())


def test_successful_power_on_sets_cached_state():
    session = MagicMock(spec=aiohttp.ClientSession)
    session.post.return_value.__aenter__.return_value = _response(200)
    volume = PowerLinkVolume("localhost", 70, 30, session)
    assert volume.is_on_cached() is False
    asyncio.run(volume.power_on())
    assert volume.is_on_cached() is True
    session.post.assert_called_once()
