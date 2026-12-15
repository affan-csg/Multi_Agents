"""Checks, inside the built Research Worker image, that its Chromium renders pages and fails safely.

Run by the CI job "Research Worker image: Chromium check" (.github/workflows/ci.yml) as the image's own user:

    docker run --rm -v "$PWD/scripts/ci:/ci:ro" research-worker:ci python /ci/worker_browser_smoke.py

It makes no request outside this container and no research, Gemini or Hunter call. Pages are served by small
servers on 127.0.0.1. The browser itself may not reach 127.0.0.1, so the egress proxy is given a stand-in name
lookup that answers the test names with public addresses, and a stand-in connector that sends
those addresses to the local servers. The proxy's own checks are the real ones. Exit 0 when every check passes.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time

from csg import js_render
from csg.egress import EgressProxy

PUBLIC, INTERNAL = "8.8.8.8", "10.0.0.7"
TLS_INTERNAL = "10.0.0.8"

PAGES = {
    # Drawn by script: the job link and the text exist only after the script runs.
    "/careers": ("200 OK", {"Content-Type": "text/html"},
                 b"<html><head><title>Careers</title></head><body><div id=jobs></div><script>"
                 b"document.getElementById('jobs').innerHTML='<a href=\"/jobs/data-engineer\">Senior Data Engineer</a>"
                 b"<p id=drawn>rendered-by-script</p>';"
                 b"fetch('/api/jobs').then(r=>r.json()).then(j=>{document.body.insertAdjacentHTML('beforeend',"
                 b"'<p id=api>'+j.count+' open roles</p>')});"
                 b"fetch('http://internal.example.com/secret').then(r=>r.text())"
                 b".then(t=>document.body.insertAdjacentHTML('beforeend','<p>'+t+'</p>')).catch(()=>{});"
                 b"</script></body></html>"),
    "/api/jobs": ("200 OK", {"Content-Type": "application/json"}, b'{"count": 3}'),
    "/jump": ("302 Found", {"Location": "http://internal.example.com/admin"}, b""),
    "/jump-metadata": ("302 Found", {"Location": "http://169.254.169.254/computeMetadata/v1/"}, b""),
    "/jump-tls": ("302 Found", {"Location": "https://internal-tls.example.com/"}, b""),
}


async def serve(answer) -> asyncio.base_events.Server:
    async def one(reader, writer):
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            status, headers, body = answer(head.split(" ", 2)[1])
            extra = "".join(f"{k}: {v}\r\n" for k, v in headers.items())
            writer.write(f"HTTP/1.1 {status}\r\n{extra}Content-Length: {len(body)}\r\n\r\n".encode() + body)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()
    return await asyncio.start_server(one, "127.0.0.1", 0)


async def silent() -> asyncio.base_events.Server:
    """Accepts a connection and never answers: a page that hangs."""
    async def one(reader, writer):
        await asyncio.sleep(3600)
    return await asyncio.start_server(one, "127.0.0.1", 0)


class Net:
    def __init__(self, ports: dict[str, int]):
        self.ports = ports
        self.names = {"acme.com": [PUBLIC], "hang.acme.com": ["9.9.9.9"], "internal.example.com": [INTERNAL],
                      "internal-tls.example.com": [TLS_INTERNAL]}
        self.opened: list[str] = []

    async def resolve(self, host, port):
        if host not in self.names:
            raise OSError("no such name")
        return self.names[host]

    async def open(self, ip, port):
        self.opened.append(ip)
        return await asyncio.open_connection("127.0.0.1", self.ports[ip])


FAILURES: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"{'PASS' if ok else 'FAIL'}  {name}{('  (' + detail + ')') if detail else ''}", flush=True)
    if not ok:
        FAILURES.append(name)


async def browser_checks() -> None:
    site, secret, hang = await serve(lambda p: PAGES.get(p, ("404 Not Found", {}, b""))), \
        await serve(lambda p: ("200 OK", {}, b"SECRET-FROM-INTERNAL")), await silent()
    net = Net({PUBLIC: site.sockets[0].getsockname()[1], INTERNAL: secret.sockets[0].getsockname()[1],
               TLS_INTERNAL: secret.sockets[0].getsockname()[1], "9.9.9.9": hang.sockets[0].getsockname()[1]})
    renderer = js_render.Renderer(egress=EgressProxy(resolver=net.resolve, opener=net.open))
    try:
        started = await renderer._start()
        check("Chromium starts as the image's user, through the egress proxy", started, renderer.failure)
        if not started:
            return

        result = await renderer.render("http://acme.com/careers")
        check("a script-drawn page renders", result.state == js_render.RENDERED, result.state)
        check("text drawn by the script is readable", "rendered-by-script" in result.html)
        check("a link drawn by the script is readable", 'href="/jobs/data-engineer"' in result.html)
        check("the page's own data call answered", "3 open roles" in result.html)
        check("the page's data call is recorded", any(u.endswith("/api/jobs") for u in result.requests))
        check("a page script's call to an internal name never connects",
              INTERNAL not in net.opened and "SECRET-FROM-INTERNAL" not in result.html)

        for path, what in (("/jump", "an internal name"), ("/jump-metadata", "the cloud metadata address"),
                           ("/jump-tls", "an internal name over HTTPS")):
            before = list(net.opened)
            result = await renderer.render(f"http://acme.com{path}")
            new = net.opened[len(before):]
            check(f"a redirect to {what} is refused", result.state == js_render.REFUSED_HOST and not result.html,
                  result.state)
            check(f"a redirect to {what} never connects", all(ip == PUBLIC for ip in new), ",".join(new))

        os.environ["RESEARCH_JS_RENDER_TIMEOUT_SECONDS"] = "3"
        began = time.monotonic()
        result = await renderer.render("http://hang.acme.com/careers")
        took = time.monotonic() - began
        check("a page that never answers times out without a crash",
              result.state in (js_render.TIMEOUT, js_render.ERROR) and took < 30, f"{result.state} in {took:.1f}s")
        os.environ.pop("RESEARCH_JS_RENDER_TIMEOUT_SECONDS", None)

        result = await renderer.render("http://acme.com/careers")
        check("the browser still works after a failure", result.state == js_render.RENDERED, result.state)

        # Pages at once (two run together, the rest wait their turn): each keeps its own outcome.
        urls = ["http://acme.com/careers", "http://acme.com/jump", "http://acme.com/jump-tls",
                "http://acme.com/careers", "http://acme.com/jump-metadata", "http://acme.com/careers"]
        want = [js_render.RENDERED, js_render.REFUSED_HOST, js_render.REFUSED_HOST, js_render.RENDERED,
                js_render.REFUSED_HOST, js_render.RENDERED]
        got = [r.state for r in await asyncio.gather(*(renderer.render(u) for u in urls))]
        check("simultaneous pages each keep their own outcome", got == want, ",".join(got))
    finally:
        await renderer.close()
        for server in (site, secret, hang):
            server.close()

    # The real name lookup: this machine and the metadata address are refused however they are written.
    real = js_render.Renderer()
    try:
        if await real._start():
            for url in ("http://127.0.0.1/", "http://localhost/", "http://2130706433/", "http://[::1]/",
                        "http://169.254.169.254/", "https://127.0.0.1/"):
                result = await real.render(url)
                check(f"{url} is refused by the real resolver", result.state == js_render.REFUSED_HOST, result.state)
        else:
            check("Chromium starts with the real resolver", False, real.failure)
    finally:
        await real.close()


def startup_failure_checks() -> None:
    """A browser that cannot start is reported as unavailable, not raised: run in a child with no browser."""
    code = ("import asyncio\nfrom csg import js_render\n"
            "r = js_render.Renderer()\nres = asyncio.run(r.render('http://acme.com/'))\n"
            "print(res.state, '|', res.detail)\n")
    env = dict(os.environ, PLAYWRIGHT_BROWSERS_PATH="/nonexistent-browsers")
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=180)
    line = (done.stdout.strip().splitlines() or [""])[-1]
    check("a missing browser is reported as unavailable, not a crash",
          done.returncode == 0 and line.startswith(js_render.UNAVAILABLE), line or done.stderr[-300:])

    env = dict(os.environ, RESEARCH_JS_RENDER_LAUNCH_TIMEOUT_SECONDS="0.001")
    done = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=180)
    line = (done.stdout.strip().splitlines() or [""])[-1]
    check("a browser too slow to start is reported as unavailable, not a crash",
          done.returncode == 0 and line.startswith(js_render.UNAVAILABLE), line or done.stderr[-300:])


def main() -> int:
    print(f"running as uid {os.getuid()}, browsers at {os.environ.get('PLAYWRIGHT_BROWSERS_PATH')}", flush=True)
    if not js_render.importable():
        check("Playwright is installed in the image", False)
        return 1
    asyncio.run(browser_checks())
    startup_failure_checks()
    print(f"\n{len(FAILURES)} failed" if FAILURES else "\nall checks passed")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
