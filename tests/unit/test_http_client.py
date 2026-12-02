from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.utils.http_client import (
    ProxyAuthenticationError,
    ScrapeDoQuotaExhausted,
    StealthHttpClient,
    UpstreamHTTPStatusError,
    _first_webshare_proxy_url,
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
async def test_scrape_do_401_is_classified_as_quota_exhaustion():
    response = Mock(status_code=401, headers={})
    client = StealthHttpClient()

    with (
        patch(
            "src.utils.http_client.AsyncSession",
            return_value=_FakeAsyncSession(response),
        ),
        patch.object(client, "_build_headers", return_value={}),
    ):
        with pytest.raises(ScrapeDoQuotaExhausted):
            await client._curl_request(
                "https://example.test/feed",
                "chrome",
                proxy="http://proxy.example.test:8080",
                proxy_provider="scrape_do",
            )


@pytest.mark.asyncio
async def test_scrape_do_uses_current_proxy_gateway_and_escapes_token():
    client = StealthHttpClient()
    request = AsyncMock(return_value=None)

    with (
        patch.object(client, "_curl_request", new=request),
        patch("src.utils.http_client.settings.scrape_do_api_key", "test token"),
    ):
        await client._scrape_do_request("https://example.test/feed")

    assert request.await_args.kwargs == {
        "proxy": "http://test%20token:customHeaders=false@pm.scrape.do:8080",
        "proxy_provider": "scrape_do",
    }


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


def test_webshare_proxy_parser_uses_first_entry_and_encodes_credentials():
    proxy_url = _first_webshare_proxy_url(
        "proxy-one.example:6014:user@name:pass:word,"
        "proxy-two.example:6015:other:secret"
    )

    assert proxy_url == (
        "http://user%40name:pass%3Aword@proxy-one.example:6014"
    )


@pytest.mark.asyncio
async def test_scrape_do_quota_exhaustion_uses_first_webshare_proxy():
    response = Mock(status_code=200)
    direct_request = AsyncMock(side_effect=[None, response])
    scrape_do_request = AsyncMock(side_effect=ScrapeDoQuotaExhausted())
    client = StealthHttpClient(max_retries=1)
    webshare_proxies = (
        "proxy-one.example:6014:user:pass,"
        "proxy-two.example:6015:other:secret"
    )

    with (
        patch.object(client, "_curl_request", new=direct_request),
        patch.object(client, "_scrape_do_request", new=scrape_do_request),
        patch.object(client, "_backoff", new=AsyncMock()),
        patch("src.utils.http_client.settings.scrape_do_api_key", "test-token"),
        patch(
            "src.utils.http_client.settings.webshare_proxies",
            webshare_proxies,
        ),
    ):
        result = await client.get("https://example.test/feed")

    assert result is response
    assert direct_request.await_args_list[1].kwargs == {
        "proxy": "http://user:pass@proxy-one.example:6014",
        "proxy_provider": "webshare",
    }


@pytest.mark.asyncio
async def test_scrape_do_concurrency_limit_does_not_switch_to_webshare():
    direct_request = AsyncMock(return_value=None)
    scrape_do_request = AsyncMock(
        side_effect=UpstreamHTTPStatusError(429)
    )
    client = StealthHttpClient(max_retries=1)

    with (
        patch.object(client, "_curl_request", new=direct_request),
        patch.object(client, "_scrape_do_request", new=scrape_do_request),
        patch.object(client, "_backoff", new=AsyncMock()),
        patch("src.utils.http_client.settings.scrape_do_api_key", "test-token"),
        patch(
            "src.utils.http_client.settings.webshare_proxies",
            "proxy-one.example:6014:user:pass",
        ),
    ):
        with pytest.raises(UpstreamHTTPStatusError) as error:
            await client.get("https://example.test/feed")

    assert error.value.status_code == 429
    scrape_do_request.assert_awaited_once()
    direct_request.assert_awaited_once()
