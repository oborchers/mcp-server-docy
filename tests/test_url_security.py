"""Verify URL restrictions without contacting external hosts or launching a browser."""

import asyncio
import socket
from unittest.mock import AsyncMock, MagicMock

import pytest
from diskcache import Cache

from mcp_server_docy import server

PUBLIC_IP = "93.184.215.14"
SOURCE = "https://docs.example.com"


def dns_answer(*addresses):
    """Build IPv4 and IPv6 getaddrinfo answers."""
    return [
        (
            socket.AF_INET6 if ":" in ip else socket.AF_INET,
            socket.SOCK_STREAM,
            socket.IPPROTO_TCP,
            "",
            (ip, 443),
        )
        for ip in addresses
    ]


@pytest.fixture(autouse=True)
def security_policy(monkeypatch):
    """Use a known source and deterministic DNS, without network access."""
    monkeypatch.setattr(
        server,
        "settings",
        server.Settings(
            docy_documentation_urls=SOURCE,
            docy_documentation_urls_file=None,
        ),
    )
    monkeypatch.setattr(server, "cache", None)
    resolver = AsyncMock(return_value=dns_answer(PUBLIC_IP))
    monkeypatch.setattr(asyncio.BaseEventLoop, "getaddrinfo", resolver)
    return resolver


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://unlisted.example.com",
        "https://sub.docs.example.com",
        "https://docs.example.com.attacker.example",
        "https://docs.example.com@attacker.example",
        "file:///etc/passwd",
        "ftp://docs.example.com/file",
        "raw:<html>content</html>",
        "https://user:password@docs.example.com",
        "https://docs.example.com:invalid",
        "https://%64ocs.example.com",
        "https://faß.de/",
        "https://docs.example.com\\@attacker.example",
        "https://docs.example.com/\nother",
        "https://docs.example.com/\x00other",
    ],
)
async def test_invalid_or_unlisted_url_never_starts_browser(
    url, monkeypatch, security_policy
):
    """Both tools must refuse unknown or ambiguous URLs before any browser work."""
    crawler = MagicMock()
    monkeypatch.setattr(server, "AsyncWebCrawler", crawler)
    for tool in (server.fetch_documentation_page, server.fetch_document_links):
        assert "Error retrieving" in await tool(url)
    crawler.assert_not_called()
    security_policy.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "100.64.0.1",
        "192.0.2.1",
        "224.0.0.1",
        "240.0.0.1",
        "::1",
        "::",
        "fc00::1",
        "fec0::1",
        "64:ff9b::7f00:1",
        "64:ff9b::a00:1",
        "64:ff9b:1::5db8:d70e",
        "fe80::1",
        "2001:db8::1",
        "ff02::1",
        "::ffff:127.0.0.1",
    ],
)
async def test_non_public_dns_answers_are_rejected(ip, security_policy, monkeypatch):
    """An allowed hostname cannot grant access to non-public networks."""
    security_policy.return_value = dns_answer(ip)
    crawler = MagicMock()
    monkeypatch.setattr(server, "AsyncWebCrawler", crawler)
    for tool in (server.fetch_documentation_page, server.fetch_document_links):
        assert "non-public address" in await tool(SOURCE)
    crawler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("literal", ["127.0.0.1", "[::1]", "2130706433", "127.1"])
async def test_even_configured_loopback_literals_are_rejected(
    literal, monkeypatch, security_policy
):
    """Source configuration must not bypass IP restrictions."""
    url = f"http://{literal}/"
    monkeypatch.setattr(server.settings, "docy_documentation_urls", url)
    security_policy.return_value = dns_answer("127.0.0.1")
    with pytest.raises(ValueError, match="non-public"):
        await server.validate_documentation_url(url)


@pytest.mark.asyncio
async def test_mixed_public_private_answers_fail_closed(security_policy):
    """Every address in a DNS answer must be public."""
    security_policy.return_value = dns_answer(PUBLIC_IP, "::1")
    with pytest.raises(ValueError, match="non-public"):
        await server.validate_documentation_url(SOURCE)


@pytest.mark.asyncio
async def test_dns_failure_and_empty_answers_fail_closed(security_policy):
    """Unresolvable hosts never reach the crawler."""
    security_policy.return_value = []
    with pytest.raises(ValueError, match="no public addresses"):
        await server.validate_documentation_url(SOURCE)
    security_policy.side_effect = socket.gaierror("not found")
    with pytest.raises(ValueError, match="Unable to resolve"):
        await server.validate_documentation_url(SOURCE)


@pytest.mark.asyncio
async def test_normalization_and_public_ipv6(security_policy):
    """Keep scheme-less input and case-insensitive DNS host matching."""
    security_policy.return_value = dns_answer(PUBLIC_IP, "2606:4700:4700::1111")
    assert await server.validate_documentation_url("DOCS.EXAMPLE.COM/guide") == (
        "https://DOCS.EXAMPLE.COM/guide"
    )
    assert await server.validate_documentation_url(SOURCE + ".") == SOURCE + "."


@pytest.mark.asyncio
async def test_empty_configuration_denies_every_host(monkeypatch):
    """No sources means no fetch access."""
    monkeypatch.setattr(server.settings, "docy_documentation_urls", None)
    with pytest.raises(ValueError, match="not a configured"):
        await server.validate_documentation_url(SOURCE)


@pytest.fixture
def crawler_result(monkeypatch):
    """Provide realistic crawler output with an explicit final navigation URL."""
    result = MagicMock(
        url=SOURCE,
        redirected_url=SOURCE + "/guide",
        success=True,
        markdown="PUBLIC_DOCUMENTATION",
        metadata={"title": "Guide"},
        links={"internal": [{"href": "/guide", "text": "Guide"}]},
    )
    crawler = AsyncMock()
    crawler.arun.return_value = result
    factory = MagicMock()
    factory.return_value.__aenter__.return_value = crawler
    monkeypatch.setattr(server, "AsyncWebCrawler", factory)
    return result, crawler


@pytest.mark.asyncio
async def test_allowed_browser_fetch_keeps_content_and_links(crawler_result):
    """Valid public documentation still uses crawl4ai and both result formats."""
    _, crawler = crawler_result
    assert "PUBLIC_DOCUMENTATION" in await server.fetch_documentation_page(SOURCE)
    assert "[Guide](/guide)" in await server.fetch_document_links(SOURCE)
    assert crawler.arun.call_args.kwargs["url"] == SOURCE
    assert crawler.arun.call_args.kwargs["config"].cache_mode == server.CacheMode.BYPASS


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "final_url", ["https://unlisted.example.com/", "http://127.0.0.1/"]
)
async def test_disallowed_final_redirect_returns_no_content(final_url, crawler_result):
    """Reject crawl4ai's reported final URL before returning content or links."""
    result, _ = crawler_result
    result.redirected_url = final_url
    for tool in (server.fetch_documentation_page, server.fetch_document_links):
        response = await tool(SOURCE)
        assert "Error retrieving" in response
        assert "PUBLIC_DOCUMENTATION" not in response
        assert "[Guide]" not in response


@pytest.mark.asyncio
async def test_final_redirect_dns_is_checked(
    crawler_result, security_policy, monkeypatch
):
    """Even another configured redirect host must resolve to public addresses."""
    result, _ = crawler_result
    result.redirected_url = "https://redirect.example.com/"
    monkeypatch.setattr(
        server.settings, "docy_documentation_urls", SOURCE + "," + result.redirected_url
    )

    async def resolve(host, *args, **kwargs):
        return dns_answer("10.0.0.1" if host == "redirect.example.com" else PUBLIC_IP)

    security_policy.side_effect = resolve
    with pytest.raises(ValueError, match="non-public"):
        await server.fetch_documentation_content(SOURCE)


@pytest.mark.asyncio
async def test_source_file_hot_reload_blocks_cached_content(
    tmp_path, monkeypatch, crawler_result
):
    """Removing a source revokes access even when its content is cached."""
    sources = tmp_path / "urls"
    sources.write_text(SOURCE)
    monkeypatch.setattr(server.settings, "docy_documentation_urls", None)
    monkeypatch.setattr(server.settings, "docy_documentation_urls_file", str(sources))
    with Cache(str(tmp_path / "cache")) as cache:
        monkeypatch.setattr(server, "cache", cache)
        assert "PUBLIC_DOCUMENTATION" in await server.fetch_documentation_page(SOURCE)
        sources.write_text("https://other.example.com")
        assert "not a configured" in await server.fetch_documentation_page(SOURCE)
    assert crawler_result[1].arun.await_count == 1


@pytest.mark.asyncio
async def test_cached_redirect_is_revalidated(tmp_path, monkeypatch, crawler_result):
    """Cached redirects cannot outlive changes to the source policy."""
    result, crawler = crawler_result
    result.redirected_url = "https://redirect.example.com/"
    monkeypatch.setattr(
        server.settings, "docy_documentation_urls", SOURCE + "," + result.redirected_url
    )
    with Cache(str(tmp_path / "cache")) as cache:
        monkeypatch.setattr(server, "cache", cache)
        assert "PUBLIC_DOCUMENTATION" in await server.fetch_documentation_page(SOURCE)
        monkeypatch.setattr(server.settings, "docy_documentation_urls", SOURCE)
        response = await server.fetch_document_links(SOURCE)
        assert "not a configured" in response
        assert "[Guide]" not in response
    assert crawler.arun.await_count == 1


@pytest.mark.asyncio
async def test_dns_change_blocks_cache_hit(
    tmp_path, monkeypatch, crawler_result, security_policy
):
    """A cache hit must not skip the public-address check."""
    with Cache(str(tmp_path / "cache")) as cache:
        monkeypatch.setattr(server, "cache", cache)
        await server.cached_fetch_documentation_content(SOURCE)
        security_policy.return_value = dns_answer("127.0.0.1")
        with pytest.raises(ValueError, match="non-public"):
            await server.cached_fetch_documentation_content(SOURCE)
    assert crawler_result[1].arun.await_count == 1


@pytest.mark.asyncio
async def test_legacy_cache_entry_is_not_served(tmp_path, monkeypatch, crawler_result):
    """Old cache data may contain unvalidated redirect content."""
    with Cache(str(tmp_path / "cache")) as cache:
        monkeypatch.setattr(server, "cache", cache)
        cache.set(
            f"cached_fetch_documentation_content:{str((SOURCE,))}:{{}}",
            {
                "success": True,
                "markdown": "LEGACY_PRIVATE_CONTENT",
            },
        )
        response = await server.fetch_documentation_page(SOURCE)
        assert "LEGACY_PRIVATE_CONTENT" not in response
        assert "PUBLIC_DOCUMENTATION" in response
    assert crawler_result[1].arun.await_count == 1


@pytest.mark.asyncio
async def test_unicode_source_host_cannot_change_browser_destination(monkeypatch):
    """Python and Chromium must not interpret a configured Unicode host differently."""
    monkeypatch.setattr(
        server.settings, "docy_documentation_urls", "https://fass.de,https://faß.de"
    )
    with pytest.raises(ValueError, match="ASCII or Punycode"):
        await server.validate_documentation_url("https://faß.de/")


@pytest.mark.asyncio
@pytest.mark.parametrize("ip", ["::ffff:93.184.215.14", "64:ff9b::5db8:d70e"])
async def test_embedded_public_ipv4_is_classified_consistently(ip, security_policy):
    """Classify mapped IPv4 and well-known NAT64 using the embedded destination."""
    security_policy.return_value = dns_answer(ip)
    assert await server.validate_documentation_url(SOURCE) == SOURCE
