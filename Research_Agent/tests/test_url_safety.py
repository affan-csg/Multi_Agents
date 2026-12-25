"""A malformed address from a page or a model reply must never end a company's research."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import httpx
import pytest

from csg import ats
from csg.http import Fetcher
from csg.urls import safe_urljoin, safe_urlparse

# What terminus.com's stored grounding trace holds: a markdown link glued into one address.
GLUED = "https://demandscience.com...](https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
BAD = [GLUED, "https://[bad/careers", "//[oops", "https://acme.com:abc/careers", "https://acme.com:99999/x"]


@pytest.mark.parametrize("url", BAD)
def test_parsing_and_joining_never_raise(url):
    safe_urlparse(url).hostname
    safe_urljoin("https://acme.com/careers", url)
    safe_urljoin(url, "/jobs")


def test_an_unparseable_address_reads_as_empty():
    assert safe_urlparse(GLUED).netloc == "" and safe_urljoin("https://acme.com", GLUED) == ""


@pytest.mark.parametrize("url", BAD)
def test_the_fetcher_reports_it_as_unreachable(url):
    async def read():
        async with Fetcher(user_agent="test", use_cache=False, per_host_delay=0, timeout=3) as fetcher:
            return await fetcher.get(url), await fetcher.get_page(url), await fetcher.post_json(url, {})

    text, page, posted = asyncio.run(read())
    assert text[0] == 0 and page[0] == 0 and posted[0] == 0


@pytest.mark.parametrize("port", ["99999", "65536", "0"])
def test_an_impossible_port_is_refused_before_any_connection(port):
    """Linux raises OverflowError in an ExceptionGroup for it, which no httpx handler catches."""
    asked = []

    def answer(request):
        asked.append(str(request.url))
        if request.url.path == "/moved":
            return httpx.Response(302, headers={"location": f"https://acme.com:{port}/x"})
        return httpx.Response(200, text="ok")

    async def read():
        async with Fetcher(user_agent="test", use_cache=False, per_host_delay=0) as fetcher:
            hooks = fetcher._client.event_hooks
            await fetcher._client.aclose()
            fetcher._client = httpx.AsyncClient(
                transport=httpx.MockTransport(answer), follow_redirects=True, event_hooks=hooks)
            bad = f"https://acme.com:{port}/x"
            return [(await fetcher.get(bad))[0], (await fetcher.post_json(bad, {}))[0],
                    (await fetcher.get("https://acme.com/moved"))[0],
                    (await fetcher.get("https://acme.com:8443/ok"))[0]]

    assert asyncio.run(read()) == [0, 0, 0, 200]
    assert asked == ["https://acme.com/moved", "https://acme.com:8443/ok"]


def test_detection_skips_a_glued_address_in_a_research_source():
    assert ats._is_own_jobs_page(GLUED, {"terminus.com"}) is False
    assert ats._is_own_jobs_page("https://terminus.com/careers", {"terminus.com"}) is True


def test_every_module_takes_the_parsers_from_csg_urls():
    """Importing urlparse/urljoin from the standard library brings the crash back."""
    root = Path(ats.__file__).resolve().parents[1]
    direct = []
    for path in root.rglob("*.py"):
        if path == root / "urls.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and node.module == "urllib.parse":
                direct += [f"{path.name}: {a.name}" for a in node.names if a.name in ("urlparse", "urljoin")]
            elif isinstance(node, ast.Attribute) and node.attr in ("urlparse", "urljoin"):
                direct.append(f"{path.name}: .{node.attr}")
    assert direct == []
