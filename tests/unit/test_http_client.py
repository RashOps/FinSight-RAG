from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.utils.http_client import (
    ProxyAuthenticationError,
    StealthHttpClient,
    UpstreamHTTPStatusError,
)


class _FakeAsyncSession:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc_value, traceback):
        return None

    async def get(self, *args, **kwargs):
        return self.response


@pytest.mark.asyncio
async def test_curl_request_reports_proxy_authentication_failure():
    response = Mock(status_code=407, headers={})
    client = StealthHttpClient()

    with (
        patch(
            "src.utils.http_client.AsyncSession",
            return_value=_FakeAsyncSession(response),
        ),
        patch.object(client, "_build_headers", return_value={}),
    ):
        with pytest.raises(ProxyAuthenticationError, match="HTTP 407"):
            await client._curl_request(
                "https://example.test/feed",
                "chrome",
                proxy="http://proxy.example.test:8080",
            )


@pytest.mark.asyncio
async def test_get_does_not_switch_routes_after_rate_limit():
    client = StealthHttpClient(max_retries=1)
    direct_request = AsyncMock(side_effect=UpstreamHTTPStatusError(429))
    scrape_do_request = AsyncMock()

    with (
        patch.object(client, "_curl_request", new=direct_request),
        patch.object(client, "_scrape_do_request", new=scrape_do_request),
        patch("src.utils.http_client.settings.scrape_do_api_key", "test-token"),
    ):
        with pytest.raises(UpstreamHTTPStatusError) as error:
            await client.get("https://example.test/feed")

    assert error.value.status_code == 429
    scrape_do_request.assert_not_awaited()
