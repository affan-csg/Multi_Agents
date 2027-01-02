"""One awkward page must not stop the worker: the page patterns stay fast, and a frozen worker ends itself."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from csg import ats, worker

SRC = str(Path(__file__).resolve().parents[1] / "src")
# What a page drawn by a browser can carry in one piece: an embedded font or picture, a long name, a wall of blanks.
RUNS = ("aB3x", "a1-", "_-", "aB3x/+", " ", "\n")


@pytest.mark.parametrize("run", RUNS)
def test_board_links_are_read_quickly_from_a_page_with_one_unbroken_run(run):
    body = (run * 400_000)[:400_000]
    started = time.perf_counter()
    found = ats.board_links(f'<a href="https://a1.workable.com/">x</a>{body}<a href="https://b2.bamboohr.com/jobs">y</a>')
    assert time.perf_counter() - started < 5      # it took minutes, with every other thread stopped
    assert found == [("workable", "a1"), ("bamboohr", "b2")]


@pytest.mark.parametrize("host, provider", [
    ("workable.com", "workable"), ("bamboohr.com", "bamboohr"), ("recruitee.com", "recruitee"),
    ("breezy.hr", "breezy"), ("pinpointhq.com", "pinpoint"), ("applicantpro.com", "applicantpro")])
def test_a_tenant_address_is_found_wherever_it_stands(host, provider):
    old = re.compile(r"([a-zA-Z0-9_-]+)\." + re.escape(host), re.I)
    pages = [f"https://acme.{host}/x", f"//ACME-1_b.{host}", f"acme.{host}", f"(acme.{host})", f"x.acme.{host}",
             f"%2F%2Facme.{host}", f"https:\\/\\/acme.{host}", f".{host}", f"https://{host}/acme",
             f"a.{host} b.{host},c.{host}", f"\u00e9acme.{host}"]
    for page in pages:
        now = [m.group(1) for p in ats.BOARD_LINK_PATTERNS[provider] for m in p.finditer(page)
               if p.pattern.startswith("(?<!")]
        assert now == old.findall(page), page


_FROZEN = """
import re, sys, threading, time
from csg import worker
worker.FREEZE_SECONDS = {seconds}
threading.Thread(target=worker._end_if_frozen, args=(threading.Event(),), daemon=True).start()
time.sleep(1.5)
print("awake", flush=True)
{then}
print("end", flush=True)
"""


def _run(seconds: float, then: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-c", _FROZEN.format(seconds=seconds, then=then)], capture_output=True,
                          text=True, timeout=90, env={**os.environ, "PYTHONPATH": SRC})


def test_a_frozen_worker_says_where_it_stands_and_ends():
    started = time.monotonic()
    done = _run(3, "def stuck_here(): re.match(r'(a+)+$', 'a' * 60 + '!')\nstuck_here()")
    assert done.returncode != 0 and time.monotonic() - started < 60
    assert "awake" in done.stdout and "end" not in done.stdout
    assert "Timeout" in done.stderr and "stuck_here" in done.stderr


def test_a_worker_that_is_only_busy_or_waiting_is_left_alone():
    done = _run(2, "until = time.monotonic() + 5\nwhile time.monotonic() < until: sum(range(1000))\ntime.sleep(3)")
    assert done.returncode == 0 and "end" in done.stdout and "Timeout" not in done.stderr


def test_the_guard_is_taken_down_with_the_worker(monkeypatch):
    calls = []
    monkeypatch.setattr(worker.faulthandler, "dump_traceback_later", lambda *a, **k: calls.append((a, k)))
    monkeypatch.setattr(worker.faulthandler, "cancel_dump_traceback_later", lambda: calls.append("off"))
    stop = threading.Event()
    guard = threading.Thread(target=worker._end_if_frozen, args=(stop,))
    guard.start()
    time.sleep(0.2)
    stop.set()
    guard.join(5)
    assert not guard.is_alive() and calls[-1] == "off"
    assert calls[0] == ((worker.FREEZE_SECONDS,), {"exit": True})


def test_the_countdown_is_longer_than_any_real_step_and_shorter_than_a_lease():
    from csg import jobs
    assert 60 <= worker.FREEZE_SECONDS < jobs.LEASE_SECONDS
