"""The browser's start-up, with a stand-in for Playwright: every way a worker image can be missing its
browser ends as a recorded reason, never an exception, and a slow start is cut off rather than waited on.

Nothing here starts a real browser or reaches the network (``test_js_render.py`` has the real-browser test)."""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from csg import js_render


class _Playwright:
    def __init__(self, launch):
        self._launch = launch
        self.chromium = types.SimpleNamespace(launch=self._record)
        self.launched: list[dict] = []
        self.stopped = False

    async def _record(self, **kwargs):
        self.launched.append(kwargs)
        return await self._launch(**kwargs)

    async def stop(self):
        self.stopped = True


def _install(monkeypatch, launch, start=None):
    """Put a stand-in ``playwright.async_api`` in place; returns the Playwright object it hands out."""
    made = _Playwright(launch)

    class _Starter:
        async def start(self):
            if start is not None:
                await start()
            return made

    package = types.ModuleType("playwright")
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = lambda: _Starter()
    package.async_api = api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)
    return made


def _raises(exc):
    async def launch(**_kwargs):
        raise exc
    return launch


def _start(renderer):
    async def go():
        try:
            return await renderer._start()
        finally:
            await renderer.close()
    return asyncio.run(go())


class PlaywrightError(Exception):
    """Named like Playwright's own error class."""


@pytest.mark.parametrize("exc,kind", [
    (PlaywrightError("BrowserType.launch: Executable doesn't exist at /ms-playwright/chromium_headless_shell-1/chrome"
                     "\nLooks like Playwright was just installed or updated. Please run: playwright install"),
     js_render.STARTUP_NO_BROWSER),
    (PlaywrightError("BrowserType.launch: Host system is missing dependencies to run browsers.\nPlease install them"),
     js_render.STARTUP_MISSING_LIBRARIES),
    (PlaywrightError("chrome: error while loading shared libraries: libnss3.so: cannot open shared object file"),
     js_render.STARTUP_MISSING_LIBRARIES),
    (Exception("Connection closed while reading from the driver"), js_render.STARTUP_DRIVER),
    (PlaywrightError("BrowserType.launch: Target page, context or browser has been closed"), js_render.STARTUP_ERROR),
    (MemoryError("cannot allocate"), js_render.STARTUP_ERROR),
])
def test_a_browser_that_cannot_start_says_why(monkeypatch, exc, kind):
    made = _install(monkeypatch, _raises(exc))
    renderer = js_render.Renderer()
    assert _start(renderer) is False
    assert renderer.failure.startswith(f"{kind}: ")
    assert "\n" not in renderer.failure and len(renderer.failure) < 260
    assert made.stopped                                             # Playwright's driver is not left running


def test_playwright_not_installed_is_named(monkeypatch):
    monkeypatch.setitem(sys.modules, "playwright", None)          # import fails as if the package were absent
    monkeypatch.setitem(sys.modules, "playwright.async_api", None)
    renderer = js_render.Renderer()
    assert _start(renderer) is False
    assert renderer.failure.startswith(f"{js_render.STARTUP_NOT_INSTALLED}: ")


def test_a_browser_that_hangs_on_start_is_cut_off(monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER_LAUNCH_TIMEOUT_SECONDS", "0.2")

    async def hang(**_kwargs):
        await asyncio.sleep(30)
    made = _install(monkeypatch, hang)
    renderer = js_render.Renderer()
    assert _start(renderer) is False
    assert renderer.failure.startswith(js_render.STARTUP_TIMEOUT)
    assert made.stopped


def test_a_driver_that_hangs_on_start_is_cut_off(monkeypatch):
    monkeypatch.setenv("RESEARCH_JS_RENDER_LAUNCH_TIMEOUT_SECONDS", "0.2")

    async def slow_start():
        await asyncio.sleep(30)
    _install(monkeypatch, _raises(AssertionError("never launched")), start=slow_start)
    renderer = js_render.Renderer()
    assert _start(renderer) is False
    assert renderer.failure.startswith(js_render.STARTUP_TIMEOUT)


def test_the_browser_is_launched_headless_for_a_container_with_a_bounded_wait(monkeypatch):
    async def launch(**_kwargs):
        return types.SimpleNamespace(close=lambda: asyncio.sleep(0))
    made = _install(monkeypatch, launch)
    renderer = js_render.Renderer()
    assert _start(renderer) is True
    kwargs = made.launched[0]
    assert kwargs["headless"] is True
    assert "--disable-dev-shm-usage" in kwargs["args"]
    assert kwargs["timeout"] == js_render.DEFAULT_LAUNCH_TIMEOUT_SECONDS * 1000
    # Nothing that would loosen what a page may do: no flag that turns off web security or opens a debug port.
    assert not any("web-security" in a or "remote-debugging" in a or "sandbox" in a for a in kwargs["args"])


def test_a_failed_start_is_not_retried_and_every_render_reports_it(monkeypatch):
    made = _install(monkeypatch, _raises(PlaywrightError("Executable doesn't exist at /x")))
    renderer = js_render.Renderer()

    async def go():
        try:
            return [await renderer.render("https://acme.com/careers") for _ in range(3)]
        finally:
            await renderer.close()
    results = asyncio.run(go())
    assert [r.state for r in results] == [js_render.UNAVAILABLE] * 3
    assert all(r.detail.startswith(js_render.STARTUP_NO_BROWSER) for r in results)
    assert len(made.launched) == 1


@pytest.mark.parametrize("value", ["", "abc", "0", "-3"])
def test_a_bad_launch_timeout_setting_falls_back_to_the_default(monkeypatch, value):
    monkeypatch.setenv("RESEARCH_JS_RENDER_LAUNCH_TIMEOUT_SECONDS", value)
    assert js_render._launch_timeout() == js_render.DEFAULT_LAUNCH_TIMEOUT_SECONDS


def test_the_image_check_fails_plainly_without_playwright(monkeypatch, capsys):
    monkeypatch.setattr(js_render, "importable", lambda: False)
    assert js_render._main() == 1
    assert "FAILED: playwright not installed" in capsys.readouterr().out


def test_the_image_check_fails_plainly_when_the_browser_cannot_start(monkeypatch, capsys):
    _install(monkeypatch, _raises(PlaywrightError("Executable doesn't exist at /ms-playwright/x")))
    monkeypatch.setattr(js_render, "importable", lambda: True)
    assert js_render._main() == 1
    assert "FAILED: browser not installed" in capsys.readouterr().out


@pytest.mark.skipif(not js_render.importable(), reason="Playwright is not installed")
def test_the_image_check_passes_with_a_real_browser_when_one_is_installed():
    ok, detail = asyncio.run(js_render.self_check())
    if not ok and detail.startswith((js_render.STARTUP_NO_BROWSER, js_render.STARTUP_MISSING_LIBRARIES)):
        pytest.skip(f"no usable Chromium here: {detail}")
    assert ok, detail
