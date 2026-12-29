"""One paid request: does this key serve gemini-3.8-flash, with Google Search, as Flex?

Sends ONE request (about a cent, never retried) through the client and request shape research
uses, with Flex switched on. It asks about a public fact, touches no database and stores nothing.
Run: python scripts/probe_flex.py
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from csg import config as _config, cost, model_guard      # noqa: E402  (loads .env)
from csg.discovery import research                          # noqa: E402
from csg.discovery.gemini_keys import GeminiKeyPool, make_gemini_client   # noqa: E402


def main() -> int:
    os.environ[research.FLEX_SWITCH] = "true"
    attempt = next(iter(GeminiKeyPool.from_env().attempts()), None)
    if attempt is None:
        print("No GEMINI_API_KEY.")
        return 2
    model_guard.enforce(model_guard.GEMINI_MODEL, where="scripts.probe_flex")
    request = research._request_config()
    request["max_output_tokens"] = 4000          # bounds the cost of the one request
    started = time.monotonic()
    try:
        response = make_gemini_client(attempt.key).models.generate_content(
            model=model_guard.GEMINI_MODEL, config=request,
            contents="Run one Google Search and answer in one sentence: in what year was the Python"
                     " programming language first released?")
    except Exception as exc:
        print(f"FAILED after {time.monotonic() - started:.1f}s: {type(exc).__name__}: {str(exc)[:600]}")
        return 1
    meta = response.usage_metadata
    counts = cost.extract_tokens(meta, response)
    traffic = getattr(meta, "traffic_type", None)
    standard = cost.estimate_cost(counts, model_guard.GEMINI_MODEL)
    charged = cost.estimate_cost(counts, model_guard.GEMINI_MODEL, traffic)
    searches = (counts.grounding_requests or 0) * 0.014
    print(f"traffic_type: {getattr(traffic, 'value', traffic)}")
    print(f"model: {response.model_version}   seconds: {time.monotonic() - started:.1f}")
    print(f"tokens: {counts.as_row()}")
    print(f"token cost: standard ${standard:.6f}, this reply ${charged:.6f}; searches ${searches:.3f} (list)")
    print(f"answer: {(response.text or '').strip()[:300]}")
    return 0 if cost.is_flex(traffic) else 1


if __name__ == "__main__":
    raise SystemExit(main())
