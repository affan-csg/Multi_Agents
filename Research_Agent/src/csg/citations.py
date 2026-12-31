"""Sources cited by number instead of by address (``RESEARCH_V2_CITE_BY_NUMBER``; off by default).

Every page and search result Gemini reads is numbered (``=== RESULT 7: https://... ===``), yet each fact it
returns copies the whole address: 13-17% of what it writes, paid at the output rate, and a misspelt copy loses
the fact. With the switch on it writes the number, and the JSON on one line.

``addresses`` turns the numbers back into the exact addresses as soon as a reply is read
(``research._interpret_response``), so nothing after that can tell the difference: the same addresses are
stored, and every evidence rule applies to them as before. An address given anyway is kept. A number no source
has is no source. A number whose source does not hold the quoted sentence, while another source given to the
model does, is corrected to that one: a slip of the number, where a slip of an address was dropped.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable, Optional

SWITCH = "RESEARCH_V2_CITE_BY_NUMBER"
# Shorter quotes ("CEO", "About us") stand on many pages and prove no slip.
MIN_QUOTE_WORDS = 5

_ADDRESS_LINE = re.compile(r'("(?:\w+_)?source_url": )"[^"\n]*"')
_NUMBER = re.compile(r"\W*(?:(?:page|result|source)s?\W*)?(\d{1,3})\W*", re.I)
# The rules the prompts give about addresses, and what replaces them.
_RULES = (
    ("- <field>_source_url must be the exact URL on the PAGE line of the page that states the value.",
     "- <field>_source_url is the number of the PAGE that states the value, for example 3. Never write an address there."),
    ("- Every <field>_source_url, and every source_url in a list, must be exactly the address on the RESULT line of\n"
     "  the result that states the value. A value with any other address is thrown away.",
     "- Every <field>_source_url, and every source_url in a list, is the number of the RESULT that states the value,\n"
     "  for example 3. Never write an address there. A value with any other number is thrown away."),
    ("- Every source_url must be exactly the address on the RESULT line of the result that states it. Anyone with\n"
     "  another address is thrown away.",
     "- Every source_url is the number of the RESULT that states it, for example 3. Never write an address there.\n"
     "  Anyone with another number is thrown away."),
)
_ONE_LINE = "- Write the JSON on one line, without line breaks, indentation or spaces between keys and values."


def enabled() -> bool:
    return os.environ.get(SWITCH, "").strip().lower() in {"1", "true", "yes"}


def by_number(instructions: str) -> str:
    """The request's own words (never its pages or results) asking for numbers. Unchanged when switched off."""
    if not enabled():
        return instructions
    text = _ADDRESS_LINE.sub(r"\1<number>", instructions)
    for old, new in _RULES:
        text = text.replace(old, f"{new}\n{_ONE_LINE}")
    return text


def sources(given: Iterable[tuple[str, str]]) -> Optional[list[tuple[str, str]]]:
    """What the request's numbers stand for: (address, text) in the order given. None when switched off."""
    return list(given) if enabled() else None


def _flat(text: Any) -> str:
    return re.sub(r"\W+", " ", str(text or "").casefold()).strip()


def addresses(data: Any, given: Optional[list[tuple[str, str]]]) -> Any:
    """The answer with each number replaced by the address it stands for."""
    if given is None or not isinstance(data, dict):
        return data
    texts: dict[int, str] = {}

    def holds(n: int, quote: str) -> bool:
        if n not in texts:
            texts[n] = f" {_flat(given[n][1])} "
        return f" {quote} " in texts[n]

    def address(value: Any, quote: Any) -> Any:
        if isinstance(value, list):         # "[3, 7]": the first one named
            value = value[0] if value else None
        if isinstance(value, bool) or value is None:
            return None
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        found = _NUMBER.fullmatch(str(value))
        if found is None:
            return value if isinstance(value, str) else None
        n, words = int(found[1]) - 1, _flat(quote)
        if not 0 <= n < len(given):
            return None
        if len(words.split()) >= MIN_QUOTE_WORDS and not holds(n, words):
            n = next((other for other in range(len(given)) if holds(other, words)), n)
        return given[n][0]

    def walk(value: Any) -> Any:
        if isinstance(value, list):
            return [walk(item) for item in value]
        if not isinstance(value, dict):
            return value
        out = {}
        for key, item in value.items():
            if key == "source_url" or key.endswith("_source_url"):
                quote = value.get("excerpt" if key == "source_url" else f"{key[:-len('_source_url')]}_excerpt")
                out[key] = address(item, quote or (value.get("statement") if key == "source_url" else None))
            else:
                out[key] = walk(item)
        return out

    return walk(data)
