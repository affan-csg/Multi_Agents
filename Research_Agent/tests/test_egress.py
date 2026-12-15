"""The browser's egress proxy: every connection it makes is resolved once, checked, and sent to the checked address.

Nothing here leaves this machine: names are answered by a fake resolver, and "public" addresses are answered by
small servers on 127.0.0.1 through a fake opener. The proxy itself never connects to a private address."""

from __future__ import annotations

import asyncio
from typing import Optional

import pytest

from csg import js_render
from csg.egress import REFUSED_HEADER, EgressProxy, name_allowed, public_ip

PUBLIC = "8.8.8.8"
PUBLIC_2 = "1.1.1.1"


# --------------------------------------------------------------------------
# which addresses and names are public
# --------------------------------------------------------------------------

@pytest.mark.parametrize("address", [
    "10.0.0.1", "172.16.5.4", "192.168.1.1", "127.0.0.1", "127.8.9.10", "169.254.169.254", "0.0.0.0",
    "100.64.0.1", "198.18.0.1", "192.0.0.1", "192.0.2.10", "224.0.0.1", "255.255.255.255", "240.0.0.1",
    "::1", "::", "fe80::1", "fe80::1%eth0", "fc00::1", "fd12:3456::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.1", "::ffff:169.254.169.254",          # IPv4 written as IPv6
    "64:ff9b::a00:1", "64:ff9b::7f00:1", "64:ff9b:1::a00:1",                  # NAT64 forms of internal IPv4
    "2002:7f00:1::", "2002:a00:1::",                                          # 6to4 forms of internal IPv4
    "[::1]", "not an address", "",
])
def test_internal_reserved_and_disguised_addresses_are_not_public(address):
    assert public_ip(address) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "151.101.1.69", "2606:4700::1111", "2001:4860:4860::8888",
                                     "::ffff:8.8.8.8", "64:ff9b::808:808"])
def test_public_addresses_are_public(address):
    assert public_ip(address) is True


@pytest.mark.parametrize("host,allowed", [
    ("acme.com", True), ("careers.acme.co.uk", True), ("8.8.8.8", True), ("2606:4700::1", True),
    ("localhost", False), ("LOCALHOST.", False), ("intranet", False), ("printer.local", False),
    ("metadata.google.internal", False), ("db.corp", False), ("router.home.arpa", False), ("app.localhost", False),
    ("", False),
])
def test_names_that_are_never_a_public_website_are_refused_before_any_lookup(host, allowed):
    assert name_allowed(host) is allowed


# --------------------------------------------------------------------------
# a tiny fake internet
# --------------------------------------------------------------------------

class Net:
    """Names to addresses, and addresses to local servers. Records every lookup and every connection."""

    def __init__(self, names: dict[str, list[str]], servers: dict[str, int]):
        self.names, self.servers = names, servers
        self.lookups: list[str] = []
        self.opened: list[tuple[str, int]] = []

    async def resolve(self, host: str, port: int) -> list[str]:
        self.lookups.append(host)
        answer = self.names.get(host)
        if answer is None:
            raise OSError("no such name")
        return answer

    async def open(self, ip: str, port: int):
        self.opened.append((ip, port))
        if ip not in self.servers:
            raise ConnectionRefusedError(ip)
        return await asyncio.open_connection("127.0.0.1", self.servers[ip])


async def http_server(handler) -> asyncio.base_events.Server:
    async def serve(reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            status, headers, body = handler(head.decode("latin-1"))
            extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            writer.write(f"HTTP/1.1 {status}\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
        finally:
            writer.close()
    return await asyncio.start_server(serve, "127.0.0.1", 0)


async def via_proxy(proxy: EgressProxy, request: str) -> tuple[int, dict[str, str], bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    writer.write(request.encode("latin-1"))
    await writer.drain()
    data = await asyncio.wait_for(reader.read(), timeout=10)
    writer.close()
    head, _, body = data.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (h.partition(":") for h in lines[1:])}
    return int(lines[0].split(" ")[1]), headers, body


def get(url: str, host: str) -> str:
    return f"GET {url} HTTP/1.1\r\nHost: {host}\r\nProxy-Connection: keep-alive\r\n\r\n"


def run(coro):
    return asyncio.run(coro)


async def with_proxy(net: Optional[Net], body, **kwargs):
    proxy = EgressProxy(resolver=net.resolve, opener=net.open, **kwargs) if net else EgressProxy(**kwargs)
    await proxy.start()
    try:
        return await body(proxy)
    finally:
        await proxy.close()


def page(text: bytes = b"hello"):
    return lambda head: ("200 OK", {"Content-Type": "text/html"}, text)


# --------------------------------------------------------------------------
# the proxy
# --------------------------------------------------------------------------

def test_a_public_name_is_fetched_from_the_address_that_was_checked():
    async def go():
        server = await http_server(page(b"public page"))
        net = Net({"acme.com": [PUBLIC]}, {PUBLIC: server.sockets[0].getsockname()[1]})
        try:
            status, _, body = await with_proxy(net, lambda p: via_proxy(p, get("http://acme.com/careers", "acme.com")))
        finally:
            server.close()
        return status, body, net
    status, body, net = run(go())
    assert status == 200 and body == b"public page"
    assert net.lookups == ["acme.com"] and net.opened == [(PUBLIC, 80)]


@pytest.mark.parametrize("answer", [["10.0.0.5"], ["127.0.0.1"], ["169.254.169.254"], ["::1"], ["fd00::5"],
                                    ["::ffff:10.0.0.5"], ["64:ff9b::a00:5"], [PUBLIC, "10.0.0.5"], []])
def test_a_public_looking_name_that_resolves_to_an_internal_address_is_refused_without_connecting(answer):
    async def go():
        net = Net({"evil.example.com": answer}, {})
        result = await with_proxy(net, lambda p: _and_refusals(p, via_proxy(p, get("http://evil.example.com/", "evil.example.com"))))
        return result, net
    ((status, headers, _), refusals), net = run(go())
    assert status == 403 and _is_token(headers.get(REFUSED_HEADER.lower()))
    assert net.opened == []                                   # no connection to any address
    assert refusals and refusals[0].host == "evil.example.com"


async def _and_refusals(proxy, coro):
    result = await coro
    return result, proxy.refusals


def test_the_name_is_looked_up_once_so_a_second_answer_cannot_switch_it_to_an_internal_address():
    """DNS rebinding: the first lookup is public, any later one would be internal. Only the first is ever made, and
    the connection goes to the address that lookup gave, not to the name."""
    answers = [[PUBLIC], ["10.0.0.5"], ["10.0.0.5"]]

    async def go():
        server = await http_server(page())
        net = Net({}, {PUBLIC: server.sockets[0].getsockname()[1]})

        async def rebinding(host, port):
            net.lookups.append(host)
            return answers[len(net.lookups) - 1]
        proxy = EgressProxy(resolver=rebinding, opener=net.open)
        await proxy.start()
        try:
            status, _, _ = await via_proxy(proxy, get("http://rebind.example.com/", "rebind.example.com"))
        finally:
            await proxy.close()
            server.close()
        return status, net
    status, net = run(go())
    assert status == 200
    assert net.lookups == ["rebind.example.com"] and net.opened == [(PUBLIC, 80)]


def test_each_new_connection_is_checked_again_so_a_name_that_turns_internal_later_is_refused():
    answers = [[PUBLIC], ["10.0.0.5"]]

    async def go():
        server = await http_server(page())
        net = Net({}, {PUBLIC: server.sockets[0].getsockname()[1]})

        async def rebinding(host, port):
            net.lookups.append(host)
            return answers[len(net.lookups) - 1]
        proxy = EgressProxy(resolver=rebinding, opener=net.open)
        await proxy.start()
        try:
            first = await via_proxy(proxy, get("http://rebind.example.com/", "rebind.example.com"))
            second = await via_proxy(proxy, get("http://rebind.example.com/", "rebind.example.com"))
        finally:
            await proxy.close()
            server.close()
        return first[0], second[0], net
    first, second, net = run(go())
    assert (first, second) == (200, 403)
    assert net.opened == [(PUBLIC, 80)]


def test_every_redirect_hop_is_a_new_request_and_is_checked_on_its_own():
    """A public page that redirects to an internal one: the first hop is fetched, the second is refused."""
    async def go():
        server = await http_server(lambda head: ("302 Found", {"Location": "http://internal.example.com/admin"}, b""))
        net = Net({"acme.com": [PUBLIC], "internal.example.com": ["10.1.2.3"]}, {PUBLIC: server.sockets[0].getsockname()[1]})

        async def chain(proxy):
            first = await via_proxy(proxy, get("http://acme.com/careers", "acme.com"))
            second = await via_proxy(proxy, get(first[1]["location"], "internal.example.com"))
            return first, second
        try:
            return await with_proxy(net, chain), net
        finally:
            server.close()
    (first, second), net = run(go())
    assert first[0] == 302 and second[0] == 403 and _is_token(second[1].get(REFUSED_HEADER.lower()))
    assert net.opened == [(PUBLIC, 80)]


@pytest.mark.parametrize("target", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "[::1]", "[::ffff:127.0.0.1]",
                                    "0.0.0.0", "[fe80::1]"])
def test_an_internal_address_written_directly_is_refused(target):
    async def go():
        net = Net({}, {})

        async def literal(host, port):         # an IP literal resolves to itself
            net.lookups.append(host)
            return [host]
        proxy = EgressProxy(resolver=literal, opener=net.open)
        await proxy.start()
        try:
            return await via_proxy(proxy, get(f"http://{target}/", target)), net
        finally:
            await proxy.close()
    (status, _, _), net = run(go())
    assert status == 403 and net.opened == []


@pytest.mark.parametrize("spelling", ["2130706433", "0x7f000001", "0x7f.1", "017700000001", "127.1", "0177.0.0.1",
                                      "0", "localhost", "localhost.", "[::1]", "[0:0:0:0:0:ffff:7f00:1]"])
def test_other_spellings_of_this_machine_are_refused_by_the_real_resolver(spelling):
    """Decimal, hex, octal and shortened forms of 127.0.0.1 are resolved by the system and judged by the answer."""
    async def go():
        proxy = EgressProxy()                      # the real resolver; the real opener is never reached
        await proxy.start()
        try:
            return await via_proxy(proxy, get(f"http://{spelling}/", spelling)), proxy.refusals
        finally:
            await proxy.close()
    (status, headers, _), refusals = run(go())
    assert status == 403 and _is_token(headers.get(REFUSED_HEADER.lower())) and refusals


@pytest.mark.parametrize("target", ["metadata.google.internal", "localhost", "printer.local", "intranet"])
def test_internal_names_are_refused_without_a_lookup(target):
    async def go():
        net = Net({target: [PUBLIC]}, {})
        return await with_proxy(net, lambda p: via_proxy(p, get(f"http://{target}/", target))), net
    (status, _, _), net = run(go())
    assert status == 403 and net.lookups == [] and net.opened == []


@pytest.mark.parametrize("port", [22, 25, 3306, 5432, 6379, 9200, 8000, 1])
def test_ports_other_than_web_ports_are_refused(port):
    async def go():
        net = Net({"acme.com": [PUBLIC]}, {})
        return await with_proxy(net, lambda p: via_proxy(p, get(f"http://acme.com:{port}/", "acme.com"))), net
    (status, _, _), net = run(go())
    assert status == 403 and net.opened == []


def test_credentials_in_the_address_are_refused():
    async def go():
        net = Net({"acme.com": [PUBLIC]}, {})
        return await with_proxy(net, lambda p: via_proxy(p, get("http://user:pw@acme.com/", "acme.com"))), net
    (status, _, _), net = run(go())
    assert status == 403 and net.opened == []


def test_only_http_and_tunnels_are_proxied():
    async def go():
        net = Net({"acme.com": [PUBLIC]}, {})
        return await with_proxy(net, lambda p: via_proxy(p, "GET ftp://acme.com/x HTTP/1.1\r\nHost: acme.com\r\n\r\n")), net
    (status, _, _), net = run(go())
    assert status == 400 and net.opened == []


def test_a_sites_own_refusal_header_is_dropped_so_it_cannot_pass_for_ours():
    async def go():
        server = await http_server(lambda head: ("200 OK", {REFUSED_HEADER: "refused"}, b"ok"))
        net = Net({"acme.com": [PUBLIC]}, {PUBLIC: server.sockets[0].getsockname()[1]})
        try:
            return await with_proxy(net, lambda p: via_proxy(p, get("http://acme.com/", "acme.com")))
        finally:
            server.close()
    status, headers, body = run(go())
    assert status == 200 and REFUSED_HEADER.lower() not in headers and body == b"ok"


def test_the_upstream_is_told_to_close_so_one_connection_never_serves_a_second_host():
    seen: list[str] = []

    def handler(head):
        seen.append(head)
        return "200 OK", {"Connection": "keep-alive", "Keep-Alive": "timeout=5"}, b"x"

    async def go():
        server = await http_server(handler)
        net = Net({"acme.com": [PUBLIC]}, {PUBLIC: server.sockets[0].getsockname()[1]})
        try:
            return await with_proxy(net, lambda p: via_proxy(p, get("http://acme.com/a?b=1", "acme.com")))
        finally:
            server.close()
    status, headers, _ = run(go())
    assert status == 200 and headers.get("connection") == "close" and "keep-alive" not in headers
    assert seen[0].startswith("GET /a?b=1 HTTP/1.1") and "Connection: close" in seen[0]
    assert "Proxy-Connection" not in seen[0]


def test_https_tunnels_are_checked_the_same_way():
    async def go():
        echo = await asyncio.start_server(_echo, "127.0.0.1", 0)
        net = Net({"acme.com": [PUBLIC], "evil.example.com": ["10.0.0.9"]}, {PUBLIC: echo.sockets[0].getsockname()[1]})

        async def both(proxy):
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(b"CONNECT acme.com:443 HTTP/1.1\r\nHost: acme.com:443\r\n\r\n")
            await writer.drain()
            established = await reader.readuntil(b"\r\n\r\n")
            writer.write(b"ping")
            await writer.drain()
            echoed = await asyncio.wait_for(reader.readexactly(4), timeout=5)
            writer.close()
            refused = await via_proxy(proxy, "CONNECT evil.example.com:443 HTTP/1.1\r\nHost: evil.example.com:443\r\n\r\n")
            internal_literal = await via_proxy(proxy, "CONNECT [::1]:443 HTTP/1.1\r\nHost: [::1]:443\r\n\r\n")
            return established, echoed, refused, internal_literal
        try:
            return await with_proxy(net, both), net
        finally:
            echo.close()
    (established, echoed, refused, internal_literal), net = run(go())
    assert established.startswith(b"HTTP/1.1 200") and echoed == b"ping"
    assert refused[0] == 403 and internal_literal[0] == 403
    assert net.opened == [(PUBLIC, 443)]


async def _echo(reader, writer):
    try:
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


def test_a_name_that_does_not_resolve_is_refused_and_recorded():
    async def go():
        net = Net({}, {})
        proxy = EgressProxy(resolver=net.resolve, opener=net.open)
        await proxy.start()
        try:
            from time import monotonic
            mark = monotonic()
            status = (await via_proxy(proxy, get("http://nowhere.example.com/", "nowhere.example.com")))[0]
            return status, proxy.refused_since(mark), proxy.refused_since(monotonic() + 1)
        finally:
            await proxy.close()
    status, recent, later = run(go())
    assert status == 403 and len(recent) == 1 and later == []


# --------------------------------------------------------------------------
# many connections at once: each gets its own lookup and its own answer
# --------------------------------------------------------------------------

def test_simultaneous_requests_each_get_their_own_check_and_never_anothers_answer():
    import random
    hosts = [f"good{i}.example.com" for i in range(15)] + [f"bad{i}.example.com" for i in range(15)]
    random.Random(7).shuffle(hosts)

    async def go():
        lookups: dict[str, int] = {}
        opened: list[str] = []

        async def resolve(host, port):
            lookups[host] = lookups.get(host, 0) + 1
            await asyncio.sleep(random.random() / 50)            # interleave the lookups
            return [PUBLIC] if host.startswith("good") else ["10.0.0.9"]

        def echo_host(head):
            host = next(h.split(":", 1)[1].strip() for h in head.split("\r\n") if h.lower().startswith("host:"))
            return "200 OK", {}, host.encode()
        server = await http_server(echo_host)

        async def open_(ip, port):
            opened.append(ip)
            await asyncio.sleep(random.random() / 50)
            return await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
        proxy = EgressProxy(resolver=resolve, opener=open_)
        await proxy.start()
        try:
            results = await asyncio.gather(*(via_proxy(proxy, get(f"http://{h}/", h)) for h in hosts))
            return results, lookups, opened, proxy.refused_hosts(0)
        finally:
            await proxy.close()
            server.close()
    results, lookups, opened, refused = run(go())
    for host, (status, headers, body) in zip(hosts, results):
        if host.startswith("good"):
            assert status == 200 and body == host.encode(), host
        else:
            assert status == 403 and _is_token(headers.get(REFUSED_HEADER.lower())), host
    assert all(count == 1 for count in lookups.values()) and len(lookups) == len(hosts)
    assert set(opened) == {PUBLIC} and len(opened) == 15
    assert refused == {h for h in hosts if h.startswith("bad")}


def test_the_proxy_listens_on_this_machine_only_and_cannot_be_used_to_reach_this_machine():
    async def go():
        proxy = EgressProxy()
        await proxy.start()
        try:
            bound = [sock.getsockname()[0] for sock in proxy._server.sockets]
            to_itself = await via_proxy(proxy, get(f"http://127.0.0.1:{proxy.port}/", "127.0.0.1"))
            to_the_app = await via_proxy(proxy, get("http://127.0.0.1:8080/", "127.0.0.1"))
            tunnel_to_itself = await via_proxy(
                proxy, f"CONNECT 127.0.0.1:{proxy.port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
            return bound, to_itself[0], to_the_app[0], tunnel_to_itself[0], proxy.url
        finally:
            await proxy.close()
    bound, to_itself, to_the_app, tunnel_to_itself, url = run(go())
    assert bound == ["127.0.0.1"] and url.startswith("http://127.0.0.1:")
    assert (to_itself, to_the_app, tunnel_to_itself) == (403, 403, 403)


def test_the_refusal_mark_is_secret_to_each_proxy():
    first, second = EgressProxy(), EgressProxy()
    assert _is_token(first.token) and first.token != second.token
    assert first.is_own_refusal(first.token) and not first.is_own_refusal(second.token)
    assert not first.is_own_refusal("refused") and not first.is_own_refusal(None) and not first.is_own_refusal("")


def _is_token(value) -> bool:
    import re
    return bool(value) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


# --------------------------------------------------------------------------
# the renderer's reading of a refusal (a stand-in browser; the real one is below)
# --------------------------------------------------------------------------

class _Frame:
    pass


class _Request:
    def __init__(self, url, frame, navigation=True):
        self.url, self.frame, self._navigation = url, frame, navigation
        self.resource_type = "document" if navigation else "xhr"

    def is_navigation_request(self):
        return self._navigation


class _Route:
    def __init__(self, request):
        self.request, self.aborted = request, False

    async def abort(self):
        self.aborted = True

    async def continue_(self):
        pass


class _Response:
    def __init__(self, status, headers, url):
        self.status, self._headers, self.url = status, headers, url

    async def all_headers(self):
        return self._headers


class _Page:
    """Plays a list of steps when navigated: the requests it makes, what the proxy refuses, and how it ends."""

    def __init__(self, plan, proxy):
        self.plan, self.proxy, self.url = plan, proxy, "about:blank"
        self.main_frame, self._listeners, self._gate = _Frame(), [], None
        self.connected = []                               # requests the gate let through to the network

    def on(self, event, handler):
        if event == "request":
            self._listeners.append(handler)

    async def route(self, pattern, handler):
        self._gate = handler

    async def goto(self, url, **_):
        from csg.egress import Refusal
        for step in self.plan[url]:
            kind = step[0]
            if kind in ("navigate", "subresource"):
                request = _Request(step[1], self.main_frame, navigation=kind == "navigate")
                for listener in self._listeners:
                    listener(request)
                route = _Route(request)
                if self._gate is not None:
                    await self._gate(route)
                if route.aborted:
                    if kind == "navigate":                # Chromium fails the navigation the gate stopped
                        raise RuntimeError("net::ERR_FAILED")
                else:
                    self.connected.append(step[1])
            elif kind == "refused":                       # the proxy refused a connection to this host
                self.proxy.refusals.append(Refusal(step[1], 443, "resolves to a non-public address"))
            elif kind == "wait":
                await asyncio.sleep(step[1])
            elif kind == "fail":
                raise RuntimeError(step[1])
            elif kind == "answer":
                status, headers, final = step[1], step[2], step[3]
                if callable(headers):
                    headers = headers(self.proxy)
                self.url = final
                return _Response(status, headers, final)
        raise AssertionError("the step list has no ending")

    async def wait_for_load_state(self, *a, **k):
        pass

    async def wait_for_timeout(self, *_):
        pass

    async def content(self):
        return "<html>drawn</html>"


class _Context:
    def __init__(self, page):
        self.page = page

    async def new_page(self):
        return self.page

    async def close(self):
        pass


class _Browser:
    """A new stand-in page per render; each plays the steps planned for the address it is sent to."""

    def __init__(self, plan, proxy):
        self.plan, self.proxy = plan, proxy

    async def new_context(self, **_):
        return _Context(_Page(self.plan, self.proxy))


def _renderer(proxy, plan):
    renderer = js_render.Renderer(egress=proxy)
    renderer._browser = _Browser(plan, proxy)
    return renderer


OURS = lambda proxy: {REFUSED_HEADER.lower(): proxy.token}          # noqa: E731
REDIRECT_TO_INTERNAL = [("navigate", "http://acme.com/careers"), ("navigate", "http://internal.example.com/admin"),
                        ("refused", "internal.example.com"), ("answer", 403, OURS, "http://internal.example.com/admin")]
HTTPS_TUNNEL_REFUSED = [("navigate", "http://acme.com/careers"), ("navigate", "https://internal.example.com/"),
                        ("refused", "internal.example.com"), ("fail", "net::ERR_TUNNEL_CONNECTION_FAILED")]
FINE = [("navigate", "http://acme.com/careers"), ("answer", 200, {}, "http://acme.com/careers")]


def _one(steps):
    async def go():
        proxy = EgressProxy()
        return await _renderer(proxy, {"http://acme.com/careers": steps}).render("http://acme.com/careers")
    return run(go())


def test_a_redirect_to_an_internal_address_is_reported_as_a_refused_address_not_as_the_site_refusing():
    result = _one(REDIRECT_TO_INTERNAL)
    assert result.state == js_render.REFUSED_HOST and result.html == ""
    assert result.final_url == "http://internal.example.com/admin"


def test_an_https_page_whose_tunnel_was_refused_is_reported_as_a_refused_address():
    result = _one(HTTPS_TUNNEL_REFUSED)
    assert result.state == js_render.REFUSED_HOST and result.html == ""


@pytest.mark.parametrize("value", ["refused", "0" * 32])
def test_a_site_that_sends_our_header_itself_is_still_read_as_the_site_answered(value):
    result = _one([("navigate", "http://acme.com/careers"), ("refused", "acme.com"),
                   ("answer", 403, {REFUSED_HEADER.lower(): value}, "http://acme.com/careers")])
    assert result.state == js_render.REFUSED and result.status == 403       # the site's own 403, not ours


def test_a_failure_after_only_a_script_call_was_refused_is_not_called_a_refused_address():
    """The page itself loads slowly; only a script on it asked for an internal address. That is a timeout."""
    result = _one([("navigate", "http://acme.com/careers"), ("subresource", "http://internal.example.com/x"),
                   ("refused", "internal.example.com"), ("fail", "Timeout 20000ms exceeded")])
    assert result.state == js_render.ERROR and "Timeout" in result.detail


def test_other_navigation_failures_are_not_called_refusals():
    result = _one([("navigate", "http://acme.com/careers"), ("fail", "net::ERR_NAME_NOT_RESOLVED")])
    assert result.state == js_render.ERROR


@pytest.mark.parametrize("hop", ["http://127.0.0.1/", "http://localhost/", "http://[::1]/",
                                 "http://169.254.169.254/latest/meta-data/", "https://10.0.0.7/",
                                 "http://metadata.google.internal/"])
def test_a_redirect_hop_the_browser_gate_stops_is_reported_as_a_refused_address(hop):
    """A hop to a bare IP address, localhost or an internal name is stopped by the browser's own gate before any
    connection, so the proxy never sees it; the page is still a refused address, not a generic error."""
    async def go():
        proxy = EgressProxy()
        renderer = _renderer(proxy, {"http://acme.com/careers": [
            ("navigate", "http://acme.com/careers"), ("navigate", hop), ("answer", 200, {}, hop)]})
        result = await renderer.render("http://acme.com/careers")
        return result, renderer._browser
    result, _ = run(go())
    assert result.state == js_render.REFUSED_HOST and result.html == ""


@pytest.mark.parametrize("start", ["http://127.0.0.1/", "http://localhost/", "http://2130706433/",
                                   "http://169.254.169.254/", "https://127.0.0.1/"])
def test_a_page_the_browser_gate_stops_outright_is_reported_as_a_refused_address(start):
    async def go():
        proxy = EgressProxy()
        page_plan = {start: [("navigate", start), ("answer", 200, {}, start)]}
        return await _renderer(proxy, page_plan).render(start)
    result = run(go())
    assert result.state == js_render.REFUSED_HOST and result.html == ""


def test_a_script_call_the_gate_stops_does_not_make_the_page_a_refused_address():
    result = _one([("navigate", "http://acme.com/careers"), ("subresource", "http://127.0.0.1/api"),
                   ("answer", 200, {}, "http://acme.com/careers")])
    assert result.state == js_render.RENDERED


def test_a_failure_after_only_a_script_call_was_gated_is_not_called_a_refused_address():
    result = _one([("navigate", "http://acme.com/careers"), ("subresource", "http://169.254.169.254/x"),
                   ("fail", "Timeout 20000ms exceeded")])
    assert result.state == js_render.ERROR


def test_simultaneous_pages_never_take_each_others_gate_refusals(monkeypatch):
    monkeypatch.setattr(js_render, "RENDER_CONCURRENCY", 4)

    async def go():
        proxy = EgressProxy()
        slow_failure = [("navigate", "http://acme.com/careers"), ("wait", 0.05), ("fail", "Timeout 20000ms exceeded")]
        gated_now = [("navigate", "http://other.example.com/jobs"), ("navigate", "http://127.0.0.1/"),
                     ("answer", 200, {}, "http://127.0.0.1/")]
        renderer = _renderer(proxy, {"http://acme.com/careers": slow_failure,
                                     "http://other.example.com/jobs": gated_now})
        return await asyncio.gather(renderer.render("http://acme.com/careers"),
                                    renderer.render("http://other.example.com/jobs"))
    slow, gated = run(go())
    assert slow.state == js_render.ERROR
    assert gated.state == js_render.REFUSED_HOST


def test_a_normal_page_still_renders():
    result = _one(FINE)
    assert result.state == js_render.RENDERED and "drawn" in result.html


def test_simultaneous_pages_never_take_each_others_refusals(monkeypatch):
    """Page A fails slowly on its own; page B is refused at the same moment. Before this was fixed, A's failure was
    read against any refusal in that window and called a refused address."""
    monkeypatch.setattr(js_render, "RENDER_CONCURRENCY", 4)

    async def go():
        proxy = EgressProxy()
        slow_failure = [("navigate", "http://acme.com/careers"), ("wait", 0.05), ("fail", "Timeout 20000ms exceeded")]
        refused_now = [("navigate", "http://other.example.com/jobs"), ("navigate", "https://internal.example.com/"),
                       ("refused", "internal.example.com"), ("fail", "net::ERR_TUNNEL_CONNECTION_FAILED")]
        renderer = _renderer(proxy, {"http://acme.com/careers": slow_failure,
                                     "http://other.example.com/jobs": refused_now})
        return await asyncio.gather(renderer.render("http://acme.com/careers"),
                                    renderer.render("http://other.example.com/jobs"))
    slow, refused = run(go())
    assert slow.state == js_render.ERROR
    assert refused.state == js_render.REFUSED_HOST


def test_many_simultaneous_pages_each_get_their_own_outcome(monkeypatch):
    monkeypatch.setattr(js_render, "RENDER_CONCURRENCY", 8)
    import random
    kinds = (["redirect"] * 6 + ["tunnel"] * 6 + ["fine"] * 6 + ["script_refused_then_ok"] * 6
             + ["slow_failure"] * 6)
    random.Random(3).shuffle(kinds)

    def steps(kind, i):
        delay = ("wait", random.Random(i).random() / 40)
        own = f"http://site{i}.example.com/careers"
        return {
            "redirect": [("navigate", own), delay, ("navigate", f"http://inner{i}.example.com/"),
                         ("refused", f"inner{i}.example.com"), ("answer", 403, OURS, f"http://inner{i}.example.com/")],
            "tunnel": [("navigate", own), delay, ("navigate", f"https://inner{i}.example.com/"),
                       ("refused", f"inner{i}.example.com"), ("fail", "net::ERR_TUNNEL_CONNECTION_FAILED")],
            "fine": [("navigate", own), delay, ("answer", 200, {}, own)],
            "script_refused_then_ok": [("navigate", own), ("subresource", f"http://inner{i}.example.com/api"),
                                       ("refused", f"inner{i}.example.com"), delay, ("answer", 200, {}, own)],
            "slow_failure": [("navigate", own), delay, delay, ("fail", "Timeout 20000ms exceeded")],
        }[kind]
    expected = {"redirect": js_render.REFUSED_HOST, "tunnel": js_render.REFUSED_HOST, "fine": js_render.RENDERED,
                "script_refused_then_ok": js_render.RENDERED, "slow_failure": js_render.ERROR}

    async def go():
        proxy = EgressProxy()
        renderer = _renderer(proxy, {f"http://site{i}.example.com/careers": steps(kind, i)
                                     for i, kind in enumerate(kinds)})
        return await asyncio.gather(*(renderer.render(f"http://site{i}.example.com/careers")
                                      for i in range(len(kinds))))
    results = run(go())
    assert [r.state for r in results] == [expected[k] for k in kinds]


def test_the_browser_is_launched_through_the_proxy_with_loopback_proxied_too(monkeypatch):
    launched: dict = {}

    class _Chromium:
        async def launch(self, **kwargs):
            launched.update(kwargs)
            return _Browser({}, None)

    class _PW:
        chromium = _Chromium()

        async def stop(self):
            pass

    class _Starter:
        async def start(self):
            return _PW()

    import types
    fake = types.ModuleType("playwright.async_api")
    fake.async_playwright = lambda: _Starter()
    monkeypatch.setitem(__import__("sys").modules, "playwright.async_api", fake)

    async def go():
        renderer = js_render.Renderer()
        try:
            ok = await renderer._start()
            return ok, renderer._egress.url
        finally:
            renderer._browser = None
            await renderer.close()
    ok, proxy_url = run(go())
    assert ok
    assert launched["proxy"] == {"server": proxy_url, "bypass": "<-loopback>"}
    assert proxy_url.startswith("http://127.0.0.1:")
    assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in launched["args"]


# --------------------------------------------------------------------------
# a real browser (skipped where Chromium is not installed; the CI image check runs it)
# --------------------------------------------------------------------------

def _chromium() -> bool:
    if not js_render.importable():
        return False

    async def probe():
        renderer = js_render.Renderer()
        try:
            return await renderer._start()
        finally:
            await renderer.close()
    try:
        return asyncio.run(probe())
    except Exception:
        return False


needs_chromium = pytest.mark.skipif(not _chromium(), reason="Playwright and its Chromium are not installed")

_SITE = {
    "/careers": ("200 OK", {"Content-Type": "text/html"},
                 b"<html><body><script>document.body.insertAdjacentHTML('beforeend','<p id=j>drawn by script</p>');"
                 b"fetch('http://internal.example.com/secret').then(r=>r.text()).then(t=>document.title=t)"
                 b".catch(()=>document.title='blocked');</script></body></html>"),
    "/jump": ("302 Found", {"Location": "http://internal.example.com/admin"}, b""),
    "/jump-literal": ("302 Found", {"Location": "http://169.254.169.254/latest/meta-data/"}, b""),
}


def _site(head):
    path = head.split(" ", 2)[1]
    return _SITE.get(path, ("404 Not Found", {}, b""))


def _browser_render(url):
    async def go():
        server = await http_server(_site)
        secret = await http_server(lambda head: ("200 OK", {}, b"SECRET"))
        net = Net({"acme.com": [PUBLIC], "internal.example.com": ["10.0.0.7"]},
                  {PUBLIC: server.sockets[0].getsockname()[1], "10.0.0.7": secret.sockets[0].getsockname()[1]})
        renderer = js_render.Renderer(egress=EgressProxy(resolver=net.resolve, opener=net.open))
        try:
            return await renderer.render(url), net
        finally:
            await renderer.close()
            server.close()
            secret.close()
    return run(go())


@needs_chromium
def test_real_browser_renders_a_public_page_but_its_call_to_an_internal_name_never_connects():
    result, net = _browser_render("http://acme.com/careers")
    assert result.state == js_render.RENDERED and "drawn by script" in result.html
    assert "SECRET" not in result.html
    assert ("10.0.0.7", 80) not in net.opened


@needs_chromium
@pytest.mark.parametrize("path", ["/jump", "/jump-literal"])
def test_real_browser_following_a_redirect_to_an_internal_address_is_refused(path):
    result, net = _browser_render(f"http://acme.com{path}")
    assert result.state == js_render.REFUSED_HOST and result.html == ""
    assert all(ip == PUBLIC for ip, _ in net.opened)


@needs_chromium
def test_real_browser_cannot_reach_this_machine_directly_even_by_loopback():
    result, net = _browser_render("http://acme.com/careers")
    assert result.ok

    async def started():
        renderer = js_render.Renderer()
        assert await renderer._start()
        try:
            return await renderer._render("http://127.0.0.1/", 5)
        finally:
            await renderer.close()
    outcome = run(started())
    assert outcome.state == js_render.REFUSED_HOST
