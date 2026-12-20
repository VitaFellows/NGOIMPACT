"""Server-side fetching of user-supplied website URLs (security findings F1, F3, F5, F8, F17).

No test opens a real connection or makes a real DNS query: names resolve through a stub, and
"connections" are in-memory streams serving canned HTTP responses (or httpx.MockTransport).
"""

import asyncio
import gzip
import socket
import time
import zlib

import httpcore
import httpx
import pytest

from app.services import safe_fetch
from app.services.safe_fetch import (
    FetchError,
    FetchRefused,
    FetchedPage,
    VettedNetworkBackend,
    fetch_page,
    is_public_address,
    make_transport,
)
from app.services.website_extractor import WebsiteData, read_website_for_about
from tests.helpers import auth, user_token

PUBLIC_IP = "93.184.216.34"
OTHER_PUBLIC_IP = "93.184.216.35"
PAGE = (
    b'<html><head><title>Shanti Water Trust</title>'
    b'<meta name="description" content="Clean water for rural schools since 2009."></head>'
    b"<body><p>We restore borewells.</p></body></html>"
)


# ------------------------------------------------------------------ fake network plumbing


def http_response(status: int = 200, headers: list[tuple[str, str]] | None = None, body: bytes = b"") -> bytes:
    lines = [f"HTTP/1.1 {status} X"]
    lines += [f"{k}: {v}" for k, v in (headers if headers is not None else [("Content-Type", "text/html")])]
    lines += [f"Content-Length: {len(body)}", "Connection: close"]
    return ("\r\n".join(lines) + "\r\n\r\n").encode() + body


class FakeStream(httpcore.AsyncNetworkStream):
    def __init__(self, response: bytes, server_addr=None):
        self._chunks = [response[i : i + 4096] for i in range(0, len(response), 4096)]
        self.written = bytearray()
        self.sni = None
        self._server_addr = server_addr
        self.closed = False

    async def read(self, max_bytes, timeout=None):
        return self._chunks.pop(0) if self._chunks else b""

    async def write(self, buffer, timeout=None):
        self.written += buffer

    async def aclose(self):
        self.closed = True

    async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
        self.sni = server_hostname
        return self

    def get_extra_info(self, info):
        return self._server_addr if info == "server_addr" else None


class FakeDialer(httpcore.AsyncNetworkBackend):
    """Stands in for the socket layer: 'connects' only to IP literals it has a response for."""

    def __init__(self, responses: dict[str, bytes], server_addr=None):
        self.responses = responses
        self.server_addr = server_addr
        self.dialled: list[tuple[str, int]] = []
        self.streams: list[FakeStream] = []

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        self.dialled.append((host, port))
        if host not in self.responses:
            raise httpcore.ConnectError("connection refused")
        stream = FakeStream(self.responses[host], self.server_addr)
        self.streams.append(stream)
        return stream

    async def connect_unix_socket(self, path, timeout=None, socket_options=None):
        raise AssertionError("never reached")

    async def sleep(self, seconds):
        pass


def stub_resolver(mapping: dict[str, list[str]]):
    calls: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        if host in mapping:
            return list(mapping[host])
        raise socket.gaierror(socket.EAI_NONAME, "unknown host")

    resolve.calls = calls
    return resolve


@pytest.fixture()
def fake_net(monkeypatch):
    """Route the production code path (make_transport with its defaults) through the fakes."""

    def install(resolve: dict[str, list[str]], responses: dict[str, bytes]) -> FakeDialer:
        dialer = FakeDialer(responses)
        monkeypatch.setattr(safe_fetch, "system_resolve", stub_resolver(resolve))
        monkeypatch.setattr(safe_fetch, "dial_backend", lambda: dialer)
        return dialer

    return install


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------------ address policy


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "127.8.9.10", "10.0.0.5", "172.16.0.1", "172.31.255.255", "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1", "100.127.255.254",  # carrier-grade NAT
        "192.0.0.1", "192.0.0.9", "192.0.0.170", "192.0.2.1", "198.18.0.1", "198.51.100.1", "203.0.113.1",
        "0.0.0.0", "0.1.2.3", "224.0.0.1", "239.255.255.250", "240.0.0.1", "255.255.255.255",
        "::", "::1", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "::ffff:10.0.0.1", "::ffff:100.64.0.1",
        "::127.0.0.1",  # IPv4-compatible
        "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b::808:808", "64:ff9b:1::1",  # NAT64
        "2002:7f00:1::1", "2002:808:808::1",  # 6to4
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "2001:db8::1", "3fff::1", "fe80::1", "fe80::1%eth0", "fc00::1", "fd12:3456::1", "fec0::1",
        "ff02::1", "100::1", "not-an-address", "",
    ],
)
def test_non_public_addresses_are_refused(address):
    assert is_public_address(address) is False


@pytest.mark.parametrize("address", [PUBLIC_IP, "8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(address):
    assert is_public_address(address) is True


# ------------------------------------------------------------------------- the backend


def test_backend_refuses_a_name_that_resolves_to_a_private_address_without_dialling():
    dialer = FakeDialer({})
    backend = VettedNetworkBackend(stub_resolver({"intranet.example": ["10.0.0.5"]}), dialer)
    with pytest.raises(FetchRefused):
        run(backend.connect_tcp("intranet.example", 443))
    assert dialer.dialled == []


def test_backend_refuses_when_any_answer_is_private():
    dialer = FakeDialer({PUBLIC_IP: b""})
    backend = VettedNetworkBackend(stub_resolver({"mixed.example": [PUBLIC_IP, "127.0.0.1"]}), dialer)
    with pytest.raises(FetchRefused):
        run(backend.connect_tcp("mixed.example", 443))
    assert dialer.dialled == []


def test_backend_dials_the_vetted_ip_literal_not_the_name():
    dialer = FakeDialer({PUBLIC_IP: b""})
    backend = VettedNetworkBackend(stub_resolver({"ngo.example": [PUBLIC_IP]}), dialer)
    run(backend.connect_tcp("ngo.example", 443))
    assert dialer.dialled == [(PUBLIC_IP, 443)]


def test_backend_resolves_again_for_every_connection_so_rebinding_is_caught():
    answers = iter([[PUBLIC_IP], ["127.0.0.1"]])

    async def rebinding(host, port):
        return next(answers)

    dialer = FakeDialer({PUBLIC_IP: b""})
    backend = VettedNetworkBackend(rebinding, dialer)
    run(backend.connect_tcp("rebind.example", 443))
    with pytest.raises(FetchRefused):
        run(backend.connect_tcp("rebind.example", 443))
    assert dialer.dialled == [(PUBLIC_IP, 443)]


def test_backend_tries_the_next_vetted_address_when_one_refuses():
    dialer = FakeDialer({OTHER_PUBLIC_IP: b""})
    backend = VettedNetworkBackend(stub_resolver({"ngo.example": [PUBLIC_IP, OTHER_PUBLIC_IP]}), dialer)
    run(backend.connect_tcp("ngo.example", 443))
    assert dialer.dialled == [(PUBLIC_IP, 443), (OTHER_PUBLIC_IP, 443)]


def test_backend_refuses_a_connection_that_lands_on_another_address():
    dialer = FakeDialer({PUBLIC_IP: b""}, server_addr=("10.0.0.5", 443))
    backend = VettedNetworkBackend(stub_resolver({"ngo.example": [PUBLIC_IP]}), dialer)
    with pytest.raises(FetchRefused):
        run(backend.connect_tcp("ngo.example", 443))
    assert dialer.streams[0].closed


def test_backend_refuses_other_ports_and_unix_sockets():
    backend = VettedNetworkBackend(stub_resolver({"ngo.example": [PUBLIC_IP]}), FakeDialer({PUBLIC_IP: b""}))
    with pytest.raises(FetchRefused):
        run(backend.connect_tcp("ngo.example", 8443))
    with pytest.raises(FetchRefused):
        run(backend.connect_unix_socket("/var/run/docker.sock"))


def test_unresolvable_names_fail_as_connect_errors():
    backend = VettedNetworkBackend(stub_resolver({}), FakeDialer({}))
    with pytest.raises(httpcore.ConnectError):
        run(backend.connect_tcp("nope.invalid", 443))


# ------------------------------------------------- the full fetch through the real transport


def test_fetch_keeps_the_hostname_for_tls_and_the_host_header():
    dialer = FakeDialer({PUBLIC_IP: http_response(body=PAGE)})
    transport = make_transport(stub_resolver({"ngo.example": [PUBLIC_IP]}), dialer)
    page = run(fetch_page("https://ngo.example/about", transport=transport))
    assert page.content == PAGE and page.status_code == 200
    assert dialer.dialled == [(PUBLIC_IP, 443)]
    assert dialer.streams[0].sni == "ngo.example"
    assert b"Host: ngo.example\r\n" in dialer.streams[0].written


def test_default_transport_goes_through_the_vetted_backend(fake_net):
    """The production path (no transport passed) refuses a private name before any dial."""
    dialer = fake_net({"intranet.example": ["10.1.2.3"]}, {"10.1.2.3": http_response(body=PAGE)})
    with pytest.raises(FetchRefused):
        run(fetch_page("https://intranet.example/"))
    assert dialer.dialled == []


def test_proxy_settings_in_the_environment_are_ignored(monkeypatch, fake_net):
    for name in ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, "http://10.9.9.9:3128")
    dialer = fake_net({"ngo.example": [PUBLIC_IP]}, {PUBLIC_IP: http_response(body=PAGE)})
    assert run(fetch_page("https://ngo.example/")).content == PAGE
    assert dialer.dialled == [(PUBLIC_IP, 443)]


def test_redirect_to_a_private_host_is_refused_before_dialling_it(fake_net):
    dialer = fake_net(
        {"ngo.example": [PUBLIC_IP], "metadata.example": ["169.254.169.254"]},
        {
            PUBLIC_IP: http_response(302, [("Location", "https://metadata.example/latest/meta-data/")]),
            "169.254.169.254": http_response(body=b"secret"),
        },
    )
    with pytest.raises(FetchRefused):
        run(fetch_page("https://ngo.example/"))
    assert dialer.dialled == [(PUBLIC_IP, 443)]


def test_redirect_to_an_ip_literal_is_checked_too(fake_net):
    dialer = fake_net(
        {"ngo.example": [PUBLIC_IP], "127.0.0.1": ["127.0.0.1"]},
        {PUBLIC_IP: http_response(301, [("Location", "https://127.0.0.1/admin")])},
    )
    with pytest.raises(FetchRefused):
        run(fetch_page("https://ngo.example/"))
    assert dialer.dialled == [(PUBLIC_IP, 443)]


# ------------------------------------------------ fetch policy (MockTransport, no backend)


def mock(handler):
    seen: list[str] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return handler(request)

    transport = httpx.MockTransport(wrapped)
    transport.seen = seen
    return transport


def html(body: bytes = PAGE, status: int = 200, **headers) -> httpx.Response:
    h = {"content-type": "text/html; charset=utf-8"}
    h.update({k.replace("_", "-"): v for k, v in headers.items()})
    # A stream, as from a real connection (content= would hand back an already-read body).
    return httpx.Response(status, headers=h, stream=httpx.ByteStream(body))


@pytest.mark.parametrize(
    "url",
    [
        "http://ngo.example/",
        "ftp://ngo.example/",
        "file:///etc/passwd",
        "https://user:pass@ngo.example/",
        "https://ngo.example:8443/",
        "https:///nohost",
        "not a url",
    ],
)
def test_only_plain_https_urls_on_the_default_port_are_fetched(url):
    transport = mock(lambda r: html())
    with pytest.raises(FetchRefused):
        run(fetch_page(url, transport=transport))
    assert transport.seen == []


@pytest.mark.parametrize(
    "location",
    [
        "http://ngo.example/",  # https -> http downgrade
        "https://ngo.example:8080/",
        "https://admin:pw@ngo.example/",
        "ftp://ngo.example/",
    ],
)
def test_every_redirect_hop_must_be_plain_https(location):
    transport = mock(lambda r: httpx.Response(302, headers={"location": location}))
    with pytest.raises(FetchError):
        run(fetch_page("https://ngo.example/start", transport=transport))
    assert transport.seen == ["https://ngo.example/start"]


def test_relative_and_cross_host_https_redirects_are_followed():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(301, headers={"location": "/home"})
        if request.url.host == "ngo.example":
            return httpx.Response(302, headers={"location": "https://www.ngo.example/home"})
        return html()

    transport = mock(handler)
    page = run(fetch_page("https://ngo.example/", transport=transport))
    assert page.url == "https://www.ngo.example/home"
    assert transport.seen == ["https://ngo.example/", "https://ngo.example/home", "https://www.ngo.example/home"]


def test_redirect_chains_are_capped():
    transport = mock(lambda r: httpx.Response(302, headers={"location": f"/{len(transport.seen)}"}))
    with pytest.raises(FetchError):
        run(fetch_page("https://ngo.example/", transport=transport))
    assert len(transport.seen) == safe_fetch.MAX_REDIRECTS + 1


class ExplodingStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        raise AssertionError("a redirect body was read")
        yield b""  # pragma: no cover


def test_redirect_bodies_are_never_read():
    def handler(request):
        if request.url.path == "/":
            return httpx.Response(302, headers={"location": "/next"}, stream=ExplodingStream())
        return html()

    assert run(fetch_page("https://ngo.example/", transport=mock(handler))).content == PAGE


@pytest.mark.parametrize("status", [404, 500, 304, 302])
def test_non_success_responses_fail(status):
    with pytest.raises(FetchError):
        run(fetch_page("https://ngo.example/", transport=mock(lambda r: httpx.Response(status))))


@pytest.mark.parametrize("content_type", ["application/json", "image/png", "application/pdf", "text/plain"])
def test_non_html_content_is_refused(content_type):
    with pytest.raises(FetchRefused):
        run(fetch_page("https://ngo.example/", transport=mock(lambda r: html(content_type=content_type))))


@pytest.mark.parametrize("content_type", [None, "text/html", "TEXT/HTML; charset=ISO-8859-1", "application/xhtml+xml"])
def test_html_or_unlabelled_content_is_accepted(content_type):
    def handler(request):
        headers = {} if content_type is None else {"content-type": content_type}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(PAGE))

    assert run(fetch_page("https://ngo.example/", transport=mock(handler))).content == PAGE


def test_gzip_and_deflate_bodies_are_decoded():
    raw_deflate = zlib.compressobj(wbits=-zlib.MAX_WBITS)
    raw = raw_deflate.compress(PAGE) + raw_deflate.flush()
    for encoding, body in (("gzip", gzip.compress(PAGE)), ("deflate", zlib.compress(PAGE)), ("deflate", raw)):
        transport = mock(lambda r, e=encoding, b=body: html(b, content_encoding=e))
        page = run(fetch_page("https://ngo.example/", transport=transport))
        assert page.content == PAGE and not page.truncated


@pytest.mark.parametrize("encoding", ["gzip, gzip", "gzip, deflate", "br", "zstd", "compress"])
def test_stacked_or_unsupported_encodings_are_refused(encoding):
    transport = mock(lambda r: html(gzip.compress(PAGE), content_encoding=encoding))
    with pytest.raises(FetchRefused):
        run(fetch_page("https://ngo.example/", transport=transport))


class CountingStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks
        self.sent = 0

    async def __aiter__(self):
        for chunk in self._chunks:
            self.sent += len(chunk)
            yield chunk


def test_a_decompression_bomb_stops_at_the_decoded_cap():
    bomb = gzip.compress(b"<p>" + b" " * 10 * safe_fetch.MAX_BODY_BYTES)  # about 5 KB on the wire
    stream = CountingStream([bomb[i : i + 1024] for i in range(0, len(bomb), 1024)])
    transport = mock(lambda r: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=stream))
    page = run(fetch_page("https://ngo.example/", transport=transport))
    assert len(page.content) == safe_fetch.MAX_BODY_BYTES and page.truncated
    assert stream.sent < len(bomb)  # stopped reading once the cap was reached


def test_compressed_data_that_never_produces_output_stops_at_the_wire_cap():
    compressor = zlib.compressobj(wbits=31)
    start = compressor.compress(b"<p>hi</p>") + compressor.flush(zlib.Z_SYNC_FLUSH)
    empty_block = b"\x00\x00\x00\xff\xff"  # a stored deflate block of length 0: no output at all
    chunk = empty_block * 2000
    stream = CountingStream([start] + [chunk] * 1000)  # about 10 MB of nothing
    transport = mock(lambda r: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=stream))
    page = run(fetch_page("https://ngo.example/", transport=transport))
    assert page.content == b"<p>hi</p>" and page.truncated
    assert stream.sent <= safe_fetch.MAX_WIRE_BYTES + len(chunk)


def test_uncompressed_bodies_are_capped_too():
    big = b"<p>" + b"x" * (3 * safe_fetch.MAX_BODY_BYTES)
    page = run(fetch_page("https://ngo.example/", transport=mock(lambda r: html(big))))
    assert page.content == big[: safe_fetch.MAX_BODY_BYTES] and page.truncated


class DripStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.05)
            yield b"<"


def test_a_slow_drip_response_is_cut_off_by_the_overall_deadline():
    transport = mock(lambda r: httpx.Response(200, headers={"content-type": "text/html"}, stream=DripStream()))
    started = time.monotonic()
    with pytest.raises(FetchError):
        run(fetch_page("https://ngo.example/", transport=transport, deadline=0.5))
    assert time.monotonic() - started < 2.0


def test_page_text_decodes_like_httpx_and_skips_slow_codecs():
    body = "Café".encode("latin-1")
    assert FetchedPage("u", 200, body, "iso-8859-1", False).text() == "Café"
    assert FetchedPage("u", 200, "Café".encode(), None, False).text() == "Café"
    assert FetchedPage("u", 200, "Café".encode(), "no-such-codec", False).text() == "Café"
    # punycode is quadratic, and bytes-to-bytes codecs are not text: both fall back to UTF-8.
    assert FetchedPage("u", 200, b"abc-xyz", "punycode", False).text() == "abc-xyz"
    assert FetchedPage("u", 200, b"abc", "zlib_codec", False).text() == "abc"


# ------------------------------------------------------------------------------- routes


def _ngo(client, token, name="Shanti Trust"):
    r = client.post("/orgs", json={"name": name, "org_type": "NGO"}, headers=auth(token))
    assert r.status_code == 201, r.text
    return r.json()["id"]


@pytest.fixture()
def stub_fetch(monkeypatch):
    calls: list[str] = []

    async def fake(url):
        calls.append(url)
        return WebsiteData(title="Shanti Water Trust", description="Clean water", sectors=["Water"])

    monkeypatch.setattr("app.routers.profiles.fetch_website", fake)
    monkeypatch.setattr("app.routers.campaigns.fetch_website", fake)
    return calls


def test_extract_website_requires_a_signed_in_user(client, stub_fetch):
    token = user_token(client, "owner@ngo.org")
    org = _ngo(client, token)
    r = client.post(f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example"})
    assert r.status_code == 401, r.text
    assert stub_fetch == []


def test_extract_website_hides_the_org_from_non_members(client, stub_fetch):
    owner = user_token(client, "owner@ngo.org")
    org = _ngo(client, owner)
    stranger = user_token(client, "stranger@example.com")
    for org_id in (org, "no-such-org"):
        r = client.post(
            f"/orgs/{org_id}/profile/extract-website",
            json={"website_url": "https://ngo.example"},
            headers=auth(stranger),
        )
        assert r.status_code == 404, r.text
    assert stub_fetch == []


def test_extract_website_needs_owner_or_admin(client, stub_fetch):
    owner = user_token(client, "owner@ngo.org")
    org = _ngo(client, owner)
    member = user_token(client, "member@ngo.org")
    added = client.post(f"/orgs/{org}/members", json={"email": "member@ngo.org", "role": "MEMBER"}, headers=auth(owner))
    assert added.status_code == 202, added.text
    r = client.post(
        f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example"}, headers=auth(member)
    )
    assert r.status_code == 403, r.text
    assert stub_fetch == []


def test_extract_website_works_for_an_owner(client, stub_fetch):
    token = user_token(client, "owner@ngo.org")
    org = _ngo(client, token)
    r = client.post(
        f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example"}, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Shanti Water Trust" and r.json()["sectors"] == ["Water"]
    assert stub_fetch == ["https://ngo.example"]


def test_extract_website_refuses_private_targets_with_the_generic_error(client, fake_net):
    dialer = fake_net(
        {"intranet.example": ["10.0.0.5"], "127.0.0.1": ["127.0.0.1"]},
        {"10.0.0.5": http_response(body=PAGE), "127.0.0.1": http_response(body=PAGE)},
    )
    token = user_token(client, "owner@ngo.org")
    org = _ngo(client, token)
    for url in ("https://intranet.example/", "http://ngo.example/", "https://127.0.0.1/"):
        r = client.post(f"/orgs/{org}/profile/extract-website", json={"website_url": url}, headers=auth(token))
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "Could not fetch or parse the website"
    assert dialer.dialled == []


def test_extract_website_end_to_end_through_the_safe_fetcher(client, fake_net):
    fake_net({"ngo.example": [PUBLIC_IP]}, {PUBLIC_IP: http_response(body=PAGE)})
    token = user_token(client, "owner@ngo.org")
    org = _ngo(client, token)
    r = client.post(
        f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example/"}, headers=auth(token)
    )
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Shanti Water Trust"
    assert r.json()["description"] == "Clean water for rural schools since 2009."


def test_website_fetches_are_rate_limited_per_user_across_routes(client, stub_fetch):
    token = user_token(client, "owner@ngo.org")
    org = _ngo(client, token)
    for _ in range(10):
        r = client.post(
            f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example"}, headers=auth(token)
        )
        assert r.status_code == 200, r.text
    again = client.post(
        f"/orgs/{org}/profile/extract-website", json={"website_url": "https://ngo.example"}, headers=auth(token)
    )
    assert again.status_code == 429 and "Retry-After" in again.headers
    suggest = client.post(
        "/ngo/campaigns/suggest-from-website", json={"website_url": "https://ngo.example"}, headers=auth(token)
    )
    assert suggest.status_code == 429
    about = client.post(
        "/ngo/generate-about",
        json={"mission": "Clean water", "sectors": ["Water"], "website_url": "https://ngo.example"},
        headers=auth(token),
    )
    assert about.status_code == 429
    # Without a website nothing is fetched, so nothing is counted.
    plain = client.post("/ngo/generate-about", json={"mission": "Clean water", "sectors": ["Water"]}, headers=auth(token))
    assert plain.status_code == 200
    # Another user has their own budget.
    other = user_token(client, "other@ngo.org")
    org2 = _ngo(client, other, name="Other Trust")
    r = client.post(
        f"/orgs/{org2}/profile/extract-website", json={"website_url": "https://ngo.example"}, headers=auth(other)
    )
    assert r.status_code == 200
    assert len(stub_fetch) == 11


def test_suggest_from_website_goes_through_the_safe_fetcher(client, fake_net):
    dialer = fake_net({"intranet.example": ["192.168.0.10"]}, {})
    token = user_token(client, "owner@ngo.org")
    _ngo(client, token)
    r = client.post(
        "/ngo/campaigns/suggest-from-website", json={"website_url": "https://intranet.example/"}, headers=auth(token)
    )
    assert r.status_code == 400, r.text
    assert dialer.dialled == []


@pytest.fixture()
def llm(monkeypatch):
    """Configure an LLM key and capture the prompt generate-about would send."""
    from app.config import settings

    prompts: list[str] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        prompts.append(json["messages"][0]["content"])
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "Generated about."}}]}, request=httpx.Request("POST", url)
        )

    monkeypatch.setattr(settings, "llm_api_key", "test-key")
    monkeypatch.setattr(httpx, "post", fake_post)
    return prompts


def test_generate_about_reads_a_public_https_site_through_the_safe_fetcher(client, fake_net, llm):
    fake_net({"ngo.example": [PUBLIC_IP]}, {PUBLIC_IP: http_response(body=PAGE)})
    token = user_token(client, "owner@ngo.org")
    r = client.post(
        "/ngo/generate-about",
        json={"mission": "Clean water", "sectors": ["Water"], "website_url": "ngo.example"},  # https:// is added
        headers=auth(token),
    )
    assert r.status_code == 200 and r.json() == {"about": "Generated about."}
    assert "Meta description: Clean water for rural schools since 2009.\n" in llm[0]
    assert "We restore borewells." in llm[0]


@pytest.mark.parametrize(
    "website_url",
    ["http://ngo.example/", "https://intranet.example/", "https://127.0.0.1:8000/", "http://169.254.169.254/latest/"],
)
def test_generate_about_never_fetches_http_or_private_sites(client, fake_net, llm, website_url):
    dialer = fake_net(
        {"ngo.example": [PUBLIC_IP], "intranet.example": ["10.0.0.5"]},
        {PUBLIC_IP: http_response(body=PAGE), "10.0.0.5": http_response(body=PAGE)},
    )
    token = user_token(client, "owner@ngo.org")
    r = client.post(
        "/ngo/generate-about",
        json={"mission": "Clean water", "sectors": ["Water"], "website_url": website_url},
        headers=auth(token),
    )
    assert r.status_code == 200 and r.json() == {"about": "Generated about."}
    assert "Website content" not in llm[0]
    assert dialer.dialled == []


def test_generate_about_honours_a_charset_declared_only_in_a_meta_tag(fake_net):
    page = '<meta charset="windows-1251"><title>Привет</title><p>Чистая вода</p>'.encode("windows-1251")
    fake_net({"ngo.example": [PUBLIC_IP]}, {PUBLIC_IP: http_response(200, [("Content-Type", "text/html")], page)})
    assert run(read_website_for_about("https://ngo.example/")) == "Привет Чистая вода"
