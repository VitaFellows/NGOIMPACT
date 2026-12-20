"""Fetch a web page whose URL a user typed in, without letting that URL reach our own network.

Every server-side fetch of a user-supplied website goes through `fetch_page`. It:

- accepts https on port 443 only, with no credentials in the URL, on the first request and on
  every redirect hop;
- resolves the host itself each time it opens a connection, refuses the connection if any
  address is not globally routable, and dials the vetted IP literal, so DNS rebinding cannot
  swap a private address in between the check and the connect. TLS SNI, certificate checks and
  the Host header still use the hostname;
- takes nothing from the environment (no proxy, no CA override) and never opens a unix socket;
- follows at most MAX_REDIRECTS redirects itself, without reading their bodies;
- accepts only 2xx responses whose Content-Type is HTML (or absent);
- removes gzip or deflate itself with a bounded inflate, refuses stacked or other encodings,
  and stops reading at MAX_WIRE_BYTES received or MAX_BODY_BYTES decoded, keeping what it has;
- runs the whole exchange under one deadline, DEADLINE_SECONDS, on top of per-step timeouts.

Every failure raises FetchError. Callers report one generic failure, so a response does not say
why a fetch failed (that would tell the caller how an internal hostname resolves).
"""

from __future__ import annotations

import asyncio
import codecs
import ipaddress
import socket
import zlib
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass

import httpcore
import httpx

MAX_REDIRECTS = 5
MAX_WIRE_BYTES = 1024 * 1024  # bytes received, before Content-Encoding is removed
MAX_BODY_BYTES = 512 * 1024  # bytes kept, after Content-Encoding is removed
DEADLINE_SECONDS = 10.0  # the whole exchange: DNS, connects, TLS, redirects and body
STEP_TIMEOUT_SECONDS = 5.0  # each connect, read, write or pool wait
HTTPS_PORT = 443

_HTML_MEDIA_TYPES = frozenset({"text/html", "application/xhtml+xml"})

# Text codecs whose decoders are pathologically slow on large input (punycode is quadratic;
# idna runs punycode per label). A page or header naming one of them is decoded as UTF-8.
_SLOW_CODECS = frozenset({"punycode", "idna"})


class FetchError(Exception):
    """The page could not be fetched. The message is for logs, not for the caller."""


class FetchRefused(FetchError):
    """The URL, an address it resolved to, or the response broke the fetch policy."""


# ------------------------------------------------------------------------- address policy

_BLOCKED_V4 = tuple(
    ipaddress.IPv4Network(n)
    for n in (
        "0.0.0.0/8",  # "this network"
        "10.0.0.0/8",  # private
        "100.64.0.0/10",  # carrier-grade NAT
        "127.0.0.0/8",  # loopback
        "169.254.0.0/16",  # link-local, including cloud metadata at 169.254.169.254
        "172.16.0.0/12",  # private
        "192.0.0.0/24",  # IETF protocol assignments
        "192.0.2.0/24",  # documentation
        "192.88.99.0/24",  # 6to4 relay anycast
        "192.168.0.0/16",  # private
        "198.18.0.0/15",  # benchmarking
        "198.51.100.0/24",  # documentation
        "203.0.113.0/24",  # documentation
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved, including 255.255.255.255
    )
)
# Only global unicast IPv6 (2000::/3) is dialled. That already excludes loopback, unspecified,
# IPv4-compatible and IPv4-translated forms, NAT64 (64:ff9b::/96 and 64:ff9b:1::/48), unique
# local, link-local, site-local and multicast. Inside 2000::/3 these are refused as well:
_BLOCKED_V6 = tuple(
    ipaddress.IPv6Network(n)
    for n in (
        "2001::/32",  # Teredo: tunnels to an IPv4 address chosen by whoever built it
        "2001:db8::/32",  # documentation
        "2002::/16",  # 6to4: likewise embeds an arbitrary IPv4 address
        "3fff::/20",  # documentation
    )
)
_GLOBAL_UNICAST_V6 = ipaddress.IPv6Network("2000::/3")


def is_public_address(address: str) -> bool:
    """True only for an address it is safe to let a user point the backend at."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id:
            return False  # zone-scoped addresses are link-local by definition
        if ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped  # ::ffff:a.b.c.d reaches a.b.c.d; judge that address
    if isinstance(ip, ipaddress.IPv4Address):
        return ip.is_global and not any(ip in net for net in _BLOCKED_V4)
    return (
        ip in _GLOBAL_UNICAST_V6
        and ip.is_global
        and not any(ip in net for net in _BLOCKED_V6)
    )


Resolver = Callable[[str, int], Awaitable[list[str]]]


async def system_resolve(host: str, port: int) -> list[str]:
    """Every address the system resolver returns for host, in its order."""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP)
    return [str(info[4][0]) for info in infos]


def dial_backend() -> httpcore.AsyncNetworkBackend:
    """What actually opens sockets, given an IP literal. Tests replace this."""
    return httpcore.AnyIOBackend()


class VettedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Opens TCP connections only to public addresses, resolving and checking on every connect.

    httpcore hands this the hostname from the URL. It resolves the name, refuses if any answer is
    not public, then asks the inner backend to dial the vetted IP literal, so no second lookup
    happens between check and connect. httpcore then starts TLS on the returned stream with the
    original hostname as SNI, and certificate verification checks that hostname.
    """

    def __init__(
        self,
        resolve: Resolver | None = None,
        inner: httpcore.AsyncNetworkBackend | None = None,
    ) -> None:
        # Defaults are looked up when the backend is built, so tests can stub DNS and dialling.
        self._resolve = resolve if resolve is not None else system_resolve
        self._inner = inner if inner is not None else dial_backend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        if port != HTTPS_PORT:
            raise FetchRefused(f"port {port} is not allowed")
        try:
            addresses = await self._resolve(host, port)
        except OSError as exc:
            raise httpcore.ConnectError(f"could not resolve {host!r}") from exc
        if not addresses:
            raise httpcore.ConnectError(f"{host!r} has no addresses")
        if not all(is_public_address(a) for a in addresses):
            raise FetchRefused(f"{host!r} resolves to a non-public address")

        last_error: Exception | None = None
        for address in dict.fromkeys(addresses):
            try:
                stream = await self._inner.connect_tcp(
                    address,
                    port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
                last_error = exc
                continue
            peer = stream.get_extra_info("server_addr")
            if peer is not None and ipaddress.ip_address(peer[0]) != ipaddress.ip_address(address):
                await stream.aclose()
                raise FetchRefused("connected to an address other than the vetted one")
            return stream
        raise last_error if last_error is not None else httpcore.ConnectError(f"could not reach {host!r}")

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        raise FetchRefused("unix sockets are not allowed")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def make_transport(
    resolve: Resolver | None = None,
    inner: httpcore.AsyncNetworkBackend | None = None,
) -> httpx.AsyncHTTPTransport:
    """An httpx transport whose every connection goes through VettedNetworkBackend."""
    transport = httpx.AsyncHTTPTransport(
        http1=True,
        http2=False,
        retries=0,
        trust_env=False,
        limits=httpx.Limits(max_connections=4, max_keepalive_connections=2),
    )
    pool = getattr(transport, "_pool", None)
    # httpx 0.27 builds an httpcore.AsyncConnectionPool when no proxy is given and has no public
    # way to pass a network backend. Refuse to run if that ever changes, rather than fetch
    # through an unchecked backend.
    if not isinstance(pool, httpcore.AsyncConnectionPool) or not hasattr(pool, "_network_backend"):
        raise RuntimeError("httpx transport internals changed; safe_fetch cannot pin its backend")
    pool._network_backend = VettedNetworkBackend(resolve, inner)
    return transport


# ------------------------------------------------------------------------------- the fetch


@dataclass(frozen=True)
class FetchedPage:
    url: str  # the final URL, after redirects
    status_code: int
    content: bytes  # Content-Encoding removed; at most MAX_BODY_BYTES
    charset: str | None  # from the Content-Type header, if any
    truncated: bool  # True if the body was cut at a size cap

    def text(self) -> str:
        """The body decoded as httpx's `Response.text` decodes it.

        That is the Content-Type charset if it names a known codec, otherwise UTF-8, with
        undecodable bytes replaced. Codecs that cannot decode text, or decode it in worse than
        linear time, are treated as unknown.
        """
        encoding = self.charset if usable_text_codec(self.charset) else "utf-8"
        decoder = codecs.getincrementaldecoder(encoding)(errors="replace")
        return decoder.decode(self.content) + decoder.decode(b"", True)


def usable_text_codec(name: str | None) -> bool:
    if not name:
        return False
    try:
        info = codecs.lookup(name)
    except LookupError:
        return False
    return getattr(info, "_is_text_encoding", True) and info.name not in _SLOW_CODECS


def _check_url(url: httpx.URL) -> None:
    if url.scheme != "https":
        raise FetchRefused("only https URLs are fetched")
    if not url.host:
        raise FetchRefused("the URL has no host")
    if url.userinfo:
        raise FetchRefused("URLs with credentials are not fetched")
    if url.port not in (None, HTTPS_PORT):
        raise FetchRefused("only the default https port is fetched")


def _check_content_type(value: str | None) -> None:
    if value is None:
        return
    media_type = value.split(";", 1)[0].strip().lower()
    if media_type and media_type not in _HTML_MEDIA_TYPES:
        raise FetchRefused(f"content type {media_type!r} is not HTML")


class _Identity:
    finished = False

    def decode(self, data: bytes, room: int) -> bytes:
        return data[:room]

    def flush(self, room: int) -> bytes:
        return b""


class _Inflate:
    """zlib inflate that never produces more than `room` bytes per call."""

    def __init__(self, wbits: int, raw_fallback: bool = False) -> None:
        self._d = zlib.decompressobj(wbits)
        self._raw_fallback = raw_fallback
        self._first = True

    @property
    def finished(self) -> bool:
        return self._d.eof

    def decode(self, data: bytes, room: int) -> bytes:
        if room <= 0:  # max_length=0 would mean "unlimited"
            return b""
        try:
            out = self._d.decompress(data, room)
        except zlib.error:
            # Some servers send raw deflate without the zlib header (httpx tolerates this too).
            if self._first and self._raw_fallback:
                self._d = zlib.decompressobj(-zlib.MAX_WBITS)
                self._first = False
                return self.decode(data, room)
            raise
        self._first = False
        return out

    def flush(self, room: int) -> bytes:
        # Only reached when the last call stayed under its limit, so no input is left over and
        # this returns at most what zlib still holds internally.
        if room <= 0 or self._d.unconsumed_tail:
            return b""
        return self._d.flush()[:room]


def _content_decoder(values: list[str]) -> _Identity | _Inflate:
    codings = [v.strip().lower() for v in values]
    codings = [c for c in codings if c and c != "identity"]
    if not codings:
        return _Identity()
    if len(codings) > 1:
        raise FetchRefused("stacked content encodings are not accepted")
    if codings[0] in ("gzip", "x-gzip"):
        return _Inflate(zlib.MAX_WBITS | 16)
    if codings[0] == "deflate":
        return _Inflate(zlib.MAX_WBITS, raw_fallback=True)
    raise FetchRefused(f"content encoding {codings[0]!r} is not accepted")


async def _read_body(
    response: httpx.Response, max_body_bytes: int, max_wire_bytes: int
) -> tuple[bytes, bool]:
    decoder = _content_decoder(response.headers.get_list("content-encoding", split_commas=True))
    body = bytearray()
    received = 0
    async for chunk in response.aiter_raw():
        chunk = chunk[: max_wire_bytes - received]
        received += len(chunk)
        body += decoder.decode(chunk, max_body_bytes - len(body))
        if len(body) >= max_body_bytes:
            return bytes(body[:max_body_bytes]), True
        if decoder.finished:
            return bytes(body), False
        if received >= max_wire_bytes:
            return bytes(body), True
    body += decoder.flush(max_body_bytes - len(body))
    return bytes(body), False


async def _fetch(
    client: httpx.AsyncClient,
    url: httpx.URL,
    max_redirects: int,
    max_body_bytes: int,
    max_wire_bytes: int,
) -> FetchedPage:
    request = client.build_request("GET", url)
    for _ in range(max_redirects + 1):
        _check_url(request.url)
        response = await client.send(request, stream=True)
        try:
            if response.next_request is not None:
                # A redirect. Its body is never read; the next hop is checked at the top.
                request = response.next_request
                continue
            if not 200 <= response.status_code < 300:
                raise FetchError(f"HTTP {response.status_code}")
            _check_content_type(response.headers.get("content-type"))
            content, truncated = await _read_body(response, max_body_bytes, max_wire_bytes)
            return FetchedPage(
                url=str(request.url),
                status_code=response.status_code,
                content=content,
                charset=response.charset_encoding,
                truncated=truncated,
            )
        finally:
            await response.aclose()
    raise FetchError("too many redirects")


async def fetch_page(
    url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    deadline: float = DEADLINE_SECONDS,
    max_redirects: int = MAX_REDIRECTS,
    max_body_bytes: int = MAX_BODY_BYTES,
    max_wire_bytes: int = MAX_WIRE_BYTES,
) -> FetchedPage:
    """Fetch one HTML page under the policy in the module docstring. Raises FetchError.

    `transport` exists for tests; production code leaves it out so make_transport() is used.
    """
    try:
        target = httpx.URL(url)
    except Exception as exc:
        raise FetchRefused("not a valid URL") from exc
    _check_url(target)

    try:
        async with asyncio.timeout(deadline):
            async with httpx.AsyncClient(
                transport=transport if transport is not None else make_transport(),
                trust_env=False,
                follow_redirects=False,
                timeout=httpx.Timeout(STEP_TIMEOUT_SECONDS),
            ) as client:
                return await _fetch(client, target, max_redirects, max_body_bytes, max_wire_bytes)
    except FetchError:
        raise
    except TimeoutError as exc:
        raise FetchError("deadline exceeded") from exc
    except Exception as exc:  # network, TLS, protocol and decoding errors alike
        raise FetchError(f"{type(exc).__name__}: {exc}") from exc

