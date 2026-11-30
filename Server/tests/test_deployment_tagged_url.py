from __future__ import annotations

import importlib.util
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def load_module(name, relative_path):
    spec = importlib.util.spec_from_file_location(name, ROOT / relative_path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


deploy = load_module("deployment_orchestrator_tagged", "scripts/deployment_orchestrator.py")


def test_verify_worker_derives_service_url_from_tagged_url(monkeypatch):
    captured = {"mint": None}
    monkeypatch.setattr(deploy, "mint_identity_token", lambda a: (captured.update({"mint": a}) or "tok"))
    monkeypatch.setattr(deploy, "http_ok", lambda url, timeout=5.0, headers=None: (
        True, {"status": "ok", "worker_enabled": True, "gemini_queue_backend": "shared_supabase"}
        if url.endswith("/livez") else (True, {"status": "ready"})
    ))
    deploy.verify_worker("https://deploy-check---multi-agents-research-worker-fb6yf43ula-an.a.run.app", timeout=5.0)
    assert captured["mint"] == "https://multi-agents-research-worker-fb6yf43ula-an.a.run.app"


def test_verify_worker_uses_explicit_audience_for_tagged_url(monkeypatch):
    captured = {"mint": None}
    monkeypatch.setattr(deploy, "mint_identity_token", lambda a: (captured.update({"mint": a}) or "tok"))
    monkeypatch.setattr(deploy, "http_ok", lambda url, timeout=5.0, headers=None: (
        True, {"status": "ok", "worker_enabled": True, "gemini_queue_backend": "shared_supabase"}
        if url.endswith("/livez") else (True, {"status": "ready"})
    ))
    deploy.verify_worker(
        "https://deploy-check---multi-agents-research-worker-fb6yf43ula-an.a.run.app",
        timeout=5.0,
        audience="https://multi-agents-research-worker-fb6yf43ula-an.a.run.app",
    )
    assert captured["mint"] == "https://multi-agents-research-worker-fb6yf43ula-an.a.run.app"


def test_verify_worker_normal_service_url_no_tag(monkeypatch):
    captured = {"mint": None}
    monkeypatch.setattr(deploy, "mint_identity_token", lambda a: (captured.update({"mint": a}) or "tok"))
    monkeypatch.setattr(deploy, "http_ok", lambda url, timeout=5.0, headers=None: (
        True, {"status": "ok", "worker_enabled": True, "gemini_queue_backend": "shared_supabase"}
        if url.endswith("/livez") else (True, {"status": "ready"})
    ))
    deploy.verify_worker("https://multi-agents-research-worker-fb6yf43ula-an.a.run.app", timeout=5.0)
    assert captured["mint"] == "https://multi-agents-research-worker-fb6yf43ula-an.a.run.app"
