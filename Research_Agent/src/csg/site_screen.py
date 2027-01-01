"""Free checks on a discovered domain before anything is paid for it.

One ordinary request for the home page. A domain that has permanently moved to another
domain's front page is either a company under a new name or one that is now part of
somebody else:

* the new site states the change of name (``aliases.renamed_to``): the company is
  researched, and ``resolve_identity`` records the new name as it always has;
* nothing states it: it is left out of this run and reported with where it went, so a
  search is not paid for a company that may no longer exist on its own.

A front page that does not redirect but only points to a site under a longer form of its
name (``aliases.signposted``) is treated like a rename: the company is left out when that
site is already stored, and otherwise researched as before.

Either way the new domain is returned, so a candidate that is already stored under it
is recognised as the same company. A page that cannot be read says nothing.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Optional

from . import aliases

_SECONDS = 20.0
_PROOF_SECONDS = 60.0


@dataclass(frozen=True)
class Move:
    target: str            # the domain the home page now lives on, or points to
    renamed: bool          # the new site states that this company took that name, or the old one points to it
    new_name: Optional[str] = None


async def _check(fetcher: Any, domain: str, name: Optional[str]) -> Optional[Move]:
    def unread(page: Any) -> bool:
        return bool(getattr(page, "error", None)) and not getattr(page, "redirects", None)

    page = await fetcher.fetch(f"https://{domain}")
    if unread(page) and not getattr(page, "status", 0) and not domain.startswith("www."):
        page = await fetcher.fetch(f"https://www.{domain}")     # some sites answer only under "www."
    if unread(page):
        return None
    target = aliases.moved_permanently_to_front_page(domain, page)
    if not target:
        other = aliases.signposted(domain, page)
        return Move(other, True) if other else None
    if aliases.rebrand_alias(domain, name, page.url, page.body):
        return Move(target, True)          # the new name visibly continues the old one
    try:
        rename = await asyncio.wait_for(aliases.renamed_to(fetcher, domain, name, page), _PROOF_SECONDS)
    except Exception:
        rename = None                      # the move is certain; only its explanation is missing
    return Move(target, bool(rename), rename["new_name"] if rename else None)


async def screen(candidates: list[Any], fetcher: Any = None) -> dict[str, Move]:
    """domain -> where it moved, for the candidates that did. Never raises."""
    own = fetcher is None
    try:
        if own:
            from .discovery import site_profile

            fetcher = site_profile.SafeSiteFetcher()

        async def one(candidate: Any) -> tuple[str, Optional[Move]]:
            try:
                return candidate.domain, await asyncio.wait_for(
                    _check(fetcher, candidate.domain, candidate.name), _SECONDS + _PROOF_SECONDS)
            except Exception:
                return candidate.domain, None

        found = await asyncio.gather(*(one(c) for c in candidates))
        return {domain: move for domain, move in found if move}
    except Exception:
        return {}
    finally:
        if own and fetcher is not None:
            try:
                await fetcher.__aexit__(None, None, None)
            except Exception:
                pass
