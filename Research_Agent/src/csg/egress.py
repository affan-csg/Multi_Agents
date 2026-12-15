"""Where the headless browser may connect: public internet addresses only, checked on every connection.

The browser's request filter (``js_render.admit_request``) sees only the first address of a redirect chain
(Playwright's ``page.route`` is not called for the hops after it) and checks names, not the addresses they resolve
to. So every connection the browser makes goes through this small forward proxy instead, on the loopback
interface, and the proxy decides:

* the host is resolved here, once, and **every** address it resolves to must be public (a name with one private
  answer among public ones is refused); the connection is then made to the address that was checked, so a second,
  different DNS answer (rebinding) is never used;
* an address written as an IP literal, in any spelling the resolver accepts (``2130706433``, ``0x7f.1``,
  ``::ffff:127.0.0.1``, NAT64 or 6to4 forms of a private IPv4 address), is judged by the address it means;
* only the usual web ports are reachable;
* redirects are new requests from the browser, so each hop, page load and script/sub-resource request passes the
  same check. HTTPS is tunnelled (``CONNECT``) and never decrypted.

A refused request is answered ``403`` with ``X-CSG-Egress: <token>``, a random value per proxy that no website can
know, so it is never mistaken for the site itself refusing us (which ``ats.diagnostics`` would remember as a blocked
host). Every refusal is recorded with its host, so a page is told only of refusals for its own navigation.

Access: the proxy listens on 127.0.0.1 only, so nothing outside the container can reach it, and a page cannot use
it to reach this machine (loopback addresses are refused like any other private address). It has no password: a
process in the container could use it, but it reaches only public addresses, which that process could reach
directly anyway.

Only the browser uses this proxy. The ordinary page fetcher (``csg/http.py``, httpx) connects directly and follows
redirects without an address check; that is outside this module.
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import secrets
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

ALLOWED_PORTS = frozenset({80, 443, 8080, 8443})
REFUSED_HEADER = "X-CSG-Egress"
MAX_HEAD_BYTES = 64 * 1024
CONNECT_TIMEOUT = 10.0
IDLE_TIMEOUT = 60.0
_INTERNAL_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home.arpa", ".corp", ".intranet")
_NAT64 = (ipaddress.ip_network("64:ff9b::/96"), ipaddress.ip_network("64:ff9b:1::/48"))

Resolver = Callable[[str, int], Awaitable[list[str]]]
Opener = Callable[[str, int], Awaitable[tuple[asyncio.StreamReader, asyncio.StreamWriter]]]


class Refused(Exception):
    """A connection this proxy will not make; the message says why (no address of ours is in it)."""


def public_ip(value: str) -> bool:
    """Whether an address is a public internet address, including the IPv4 address embedded in an IPv6 form."""
    try:
        address = ipaddress.ip_address(str(value).split("%", 1)[0].strip("[]"))
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        embedded = address.ipv4_mapped or address.sixtofour or (address.teredo[1] if address.teredo else None)
        if embedded is None and any(address in net for net in _NAT64):
            embedded = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
        if embedded is not None:
            return public_ip(str(embedded))
    if (address.is_private or address.is_loopback or address.is_link_local or address.is_multicast
            or address.is_reserved or address.is_unspecified):
        return False
    return address.is_global


def name_allowed(host: str) -> bool:
    """Names that are never a public website, whatever they resolve to."""
    host = (host or "").strip().strip("[]").rstrip(".").lower()
    if not host or host == "localhost":
        return False
    try:
        ipaddress.ip_address(host)
        return True                       # a literal is judged by its address
    except ValueError:
        pass
    return "." in host and not host.endswith(_INTERNAL_SUFFIXES)


async def system_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def system_open(ip: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    return await asyncio.open_connection(ip, port)


def host_key(host: str) -> str:
    """One spelling of a host, for matching a refusal to the page that asked for it."""
    return (host or "").strip().strip("[]").rstrip(".").lower()


@dataclass
class Refusal:
    host: str
    port: int
    reason: str
    at: float = field(default_factory=time.monotonic)

    def __post_init__(self) -> None:
        self.host = host_key(self.host)


class EgressProxy:
    """A forward HTTP proxy on 127.0.0.1 that connects only to public addresses (see the module docstring).

    ``resolver`` and ``opener`` are for tests: a test maps a name to an address and an address to a local server,
    without letting the browser itself reach a local address."""

    def __init__(self, *, resolver: Optional[Resolver] = None, opener: Optional[Opener] = None,
                 ports: Optional[frozenset[int]] = ALLOWED_PORTS, ip_allowed: Callable[[str], bool] = public_ip,
                 name_check: Callable[[str], bool] = name_allowed) -> None:
        self._resolve = resolver or system_resolve
        self._open = opener or system_open
        self._ports = ports
        self._ip_allowed = ip_allowed
        self._name_check = name_check
        self._server: Optional[asyncio.base_events.Server] = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self.refusals: list[Refusal] = []
        self.port = 0
        # Sent as the value of REFUSED_HEADER on this proxy's own refusals, so no website can pass for one.
        self.token = secrets.token_hex(16)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    async def start(self) -> "EgressProxy":
        if self._server is None:
            self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
            self.port = self._server.sockets[0].getsockname()[1]
        return self

    async def close(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for task in list(self._tasks):
            task.cancel()
        if server is not None:
            try:
                await asyncio.wait_for(server.wait_closed(), timeout=5)
            except Exception:
                pass

    def refused_since(self, mark: float) -> list[Refusal]:
        return [r for r in self.refusals if r.at >= mark]

    def refused_hosts(self, mark: float) -> set[str]:
        return {r.host for r in self.refused_since(mark)}

    def is_own_refusal(self, header_value: Optional[str]) -> bool:
        """Whether a response's REFUSED_HEADER value is this proxy's own (a site cannot know the token)."""
        return bool(header_value) and hmac.compare_digest(str(header_value).strip(), self.token)

    async def connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """Resolve once, check every answer, and connect to the checked address (never resolving again)."""
        host = (host or "").strip().strip("[]").rstrip(".")
        if self._ports is not None and port not in self._ports:
            raise Refused(f"port {port} is not a web port")
        if not self._name_check(host):
            raise Refused("not a public website name")
        try:
            addresses = await asyncio.wait_for(self._resolve(host, port), timeout=CONNECT_TIMEOUT)
        except Refused:
            raise
        except Exception as exc:
            raise Refused(f"name did not resolve ({type(exc).__name__})") from exc
        if not addresses:
            raise Refused("name did not resolve")
        if not all(self._ip_allowed(a) for a in addresses):
            raise Refused("resolves to a non-public address")
        last: Optional[BaseException] = None
        for address in addresses:
            try:
                return await asyncio.wait_for(self._open(address, port), timeout=CONNECT_TIMEOUT)
            except Exception as exc:     # the next checked address, never a fresh lookup
                last = exc
        raise ConnectionError(f"no checked address answered ({type(last).__name__ if last else 'none'})")

    # -- the proxy protocol ---------------------------------------------------------------------------------------

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            await self._one(reader, writer)
        except Exception:
            logger.debug("egress proxy connection ended with an error", exc_info=True)
        finally:
            if task is not None:
                self._tasks.discard(task)
            _close(writer)

    async def _one(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=IDLE_TIMEOUT)
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, asyncio.TimeoutError):
            return
        if len(head) > MAX_HEAD_BYTES:
            return await _answer(writer, 431, "Request Header Fields Too Large")
        lines = head.decode("latin-1").split("\r\n")
        try:
            method, target, version = lines[0].split(" ", 2)
        except ValueError:
            return await _answer(writer, 400, "Bad Request")
        if method.upper() == "CONNECT":
            host, port = _split_host_port(target, 443)
            upstream = await self._checked(writer, host, port)
            if upstream is None:
                return
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            await _pipe(reader, writer, *upstream)
            return
        if not target.lower().startswith("http://"):
            return await _answer(writer, 400, "Bad Request")
        rest = target[len("http://"):]
        authority, _, path = rest.partition("/")
        if "@" in authority:
            return await self._refuse(writer, authority, 80, "credentials in the address")
        host, port = _split_host_port(authority, 80)
        upstream = await self._checked(writer, host, port)
        if upstream is None:
            return
        up_reader, up_writer = upstream
        headers = [h for h in lines[1:] if h and not h.lower().startswith(("proxy-", "connection:", "keep-alive:"))]
        request = f"{method} /{path} {version}\r\n" + "".join(f"{h}\r\n" for h in headers) + "Connection: close\r\n\r\n"
        up_writer.write(request.encode("latin-1"))
        await up_writer.drain()
        # The answer's own head, told to close, so the browser never sends a second request (for any host) down
        # this connection to the address checked for the first.
        try:
            reply = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=IDLE_TIMEOUT)
        except Exception:
            _close(up_writer)
            return
        reply_lines = [h for h in reply.decode("latin-1").split("\r\n") if h]
        # A site's own header of our name is dropped, so only this proxy can mark a refusal.
        kept = [reply_lines[0]] + [h for h in reply_lines[1:] if not h.lower().startswith(
            ("connection:", "keep-alive:", REFUSED_HEADER.lower() + ":"))]
        writer.write(("\r\n".join(kept) + "\r\nConnection: close\r\n\r\n").encode("latin-1"))
        await writer.drain()
        await _pipe(reader, writer, up_reader, up_writer)

    async def _checked(self, writer: asyncio.StreamWriter, host: str, port: int) -> Optional[tuple[Any, Any]]:
        try:
            return await self.connect(host, port)
        except Refused as exc:
            await self._refuse(writer, host, port, str(exc))
        except Exception:
            await _answer(writer, 502, "Bad Gateway")
        return None

    async def _refuse(self, writer: asyncio.StreamWriter, host: str, port: int, reason: str) -> None:
        self.refusals.append(Refusal(host, port, reason))
        del self.refusals[:-200]
        logger.info("browser connection refused: %s:%s (%s)", host, port, reason)
        await _answer(writer, 403, "Forbidden", extra=f"{REFUSED_HEADER}: {self.token}\r\n")


def _split_host_port(authority: str, default: int) -> tuple[str, int]:
    authority = authority.strip()
    if authority.startswith("["):
        host, _, rest = authority[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else ""
    elif authority.count(":") == 1:
        host, port = authority.split(":", 1)
    else:
        host, port = authority, ""
    try:
        return host, int(port) if port else default
    except ValueError:
        return host, -1


async def _answer(writer: asyncio.StreamWriter, status: int, text: str, extra: str = "") -> None:
    body = f"{status} {text}\n".encode()
    writer.write(f"HTTP/1.1 {status} {text}\r\n{extra}Content-Type: text/plain\r\nContent-Length: {len(body)}\r\n"
                 f"Connection: close\r\n\r\n".encode("latin-1") + body)
    try:
        await writer.drain()
    except Exception:
        pass


async def _copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await asyncio.wait_for(source.read(65536), timeout=IDLE_TIMEOUT)
            if not chunk:
                break
            sink.write(chunk)
            await sink.drain()
    except Exception:
        pass
    finally:
        _close(sink)


async def _pipe(client_reader: Any, client_writer: Any, up_reader: Any, up_writer: Any) -> None:
    await asyncio.gather(_copy(client_reader, up_writer), _copy(up_reader, client_writer))


def _close(writer: Any) -> None:
    try:
        writer.close()
    except Exception:
        pass
