"""Every model reply is saved the moment it arrives, before anything reads it.

A reply is paid for when it comes back. If the process, the database or the
lease fails between that moment and the stage being recorded, a resumed attempt
takes the saved reply instead of buying another. Replies are kept after use,
including ones that arrived without search grounding, so the reason can be
examined afterwards. A saved reply goes through exactly the same grounding
validation as a fresh one.
"""

from __future__ import annotations

import contextvars
import hashlib
import re
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator, Optional

RECEIVED = "received"   # saved; the stage that asked has not been recorded yet
CONSUMED = "consumed"   # its stage is recorded; kept for the record only

Load = Callable[[str], Optional[dict[str, Any]]]
Save = Callable[[str, str, dict[str, Any]], Any]

_current: contextvars.ContextVar[Optional["ReplyJournal"]] = contextvars.ContextVar(
    "gemini_reply_journal", default=None)


def current() -> Optional["ReplyJournal"]:
    return _current.get()


@contextmanager
def use(journal: Optional["ReplyJournal"]) -> Iterator[None]:
    token = _current.set(journal)
    try:
        yield
    finally:
        _current.reset(token)


# A prompt states today's date and dated search terms. Resuming the next day
# (for example after a daily quota stop) asks the same question, so those do not
# make it a new one that has to be bought again.
_DATED = re.compile(r"today is \d{4}-\d{2}-\d{2}|since (?:[A-Z][a-z]+ )?20\d\d")
_DATED_LINE = re.compile(r"^- (?:Searches worth running|The company's own website could not be read).*$", re.M)


def _digest(prompt: str) -> str:
    text = _DATED.sub("<date>", prompt)
    text = _DATED_LINE.sub(lambda line: re.sub(r"\b20\d\d\b", "<year>", line.group(0)), text)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _dump(response: Any) -> Optional[dict[str, Any]]:
    dump = getattr(response, "model_dump", None)
    if not callable(dump):
        return None
    saved = dump(mode="json", exclude_none=True, exclude={"sdk_http_response", "parsed",
                                                          "automatic_function_calling_history"})
    return _compact(saved)


def _compact(saved: dict[str, Any]) -> dict[str, Any]:
    """Keep what a replay and a diagnosis need; drop what only inflates the record.

    The model's opaque thought signatures and the search widget's rendered HTML
    were 80% of a saved reply (about 100 KB each) and are never read back: the
    answer text, the search queries, the grounding chunks and their support
    segments are untouched.
    """
    for candidate in saved.get("candidates") or []:
        for part in (candidate.get("content") or {}).get("parts") or []:
            part.pop("thought_signature", None)
        entry = (candidate.get("grounding_metadata") or {}).get("search_entry_point")
        if isinstance(entry, dict):
            entry.pop("rendered_content", None)
    return saved


def _rebuild(saved: dict[str, Any]) -> Any:
    from google.genai import types

    return types.GenerateContentResponse.model_validate(saved)


class ReplyJournal:
    def __init__(self, domain: str, load: Load, save: Save, request_version: str) -> None:
        self.domain, self.load, self.save, self.request_version = domain, load, save, request_version
        self._taken: set[tuple[str, int]] = set()  # replies this attempt already has

    def key(self, stage: str) -> str:
        return f"reply:{self.domain}:{stage}"

    def entries(self, stage: str) -> list[dict[str, Any]]:
        saved = self.load(self.key(stage))
        return list(((saved or {}).get("payload") or {}).get("replies") or [])

    def take(self, stage: str, prompt: str) -> Any:
        """The oldest unused saved reply to exactly this question, or None."""
        wanted = _digest(prompt)
        try:
            for entry in self.entries(stage):
                if (entry.get("status") == RECEIVED and entry.get("prompt_sha256") == wanted
                        and entry.get("request_version") == self.request_version
                        and (stage, entry["seq"]) not in self._taken):
                    response = _rebuild(entry["response"])
                    self._taken.add((stage, entry["seq"]))
                    return response
        except Exception as exc:  # an unreadable journal costs a request, never a stage
            print(f"  [WARN] saved replies for {self.domain} could not be read: {type(exc).__name__}: {exc}")
        return None

    def keep(self, stage: str, prompt: str, response: Any, sources: Any = None) -> None:
        """``sources``: what the numbers in the reply stand for, when it cites by number (csg/citations.py)."""
        try:
            saved = _dump(response)
            if saved is None:
                return
            entries = self.entries(stage)
            seq = len(entries) + 1
            entries.append({"seq": seq, "status": RECEIVED, "prompt_sha256": _digest(prompt),
                            "request_version": self.request_version, "response": saved,
                            **({"sources": [url for url, _text in sources]} if sources else {}),
                            "received_at": datetime.now(timezone.utc).isoformat()})
            self._taken.add((stage, seq))
            self._write(stage, RECEIVED, entries)
        except Exception as exc:  # the reply in hand is still used
            print(f"  [WARN] a reply for {self.domain} could not be saved: {type(exc).__name__}: {exc}")

    def settle(self, stage: str) -> None:
        """The stage is recorded: its replies are spent, so a retry asks again."""
        try:
            entries = self.entries(stage)
            if any(entry.get("status") == RECEIVED for entry in entries):
                self._write(stage, CONSUMED, [{**entry, "status": CONSUMED} for entry in entries])
        except Exception as exc:
            print(f"  [WARN] saved replies for {self.domain} could not be settled: {type(exc).__name__}: {exc}")

    def _write(self, stage: str, status: str, entries: list[dict[str, Any]]) -> None:
        if self.save(self.key(stage), status, {"domain": self.domain, "stage": stage,
                                               "replies": entries}) is False:
            print(f"  [WARN] saved replies for {self.domain} were not accepted by the checkpoint store")
