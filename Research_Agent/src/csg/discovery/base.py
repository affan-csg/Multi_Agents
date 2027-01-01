from abc import ABC, abstractmethod
from typing import List, Optional
from datetime import datetime
from pydantic import BaseModel

# ``source`` of a company found by plain Serper searches (discovery/serper_search.py).
SERPER_SEARCH = "serper_search"


class CompanyCandidate(BaseModel):
    domain: str
    name: Optional[str] = None
    source: str
    source_url: Optional[str] = None
    location: Optional[str] = None        # the region that was searched; says nothing about where the company is
    headquarters: Optional[str] = None    # as the search stated it ("Orlando, FL"); a claim, checked in csg/hq_screen.py
    refresh_fields: List[str] = []        # stored facts the check on the company's own site contradicts
    other_industry: Optional[str] = None    # what says its business is not technology; a claim, checked in csg/fit_screen.py
    technical_opening: Optional[str] = None # an open IT job a search result showed
    industry: Optional[str] = None
    employee_count: Optional[int] = None
    discovered_at: datetime

class DiscoveryProvider(ABC):
    @property
    @abstractmethod
    def name(self) -> str:
        pass

    @abstractmethod
    async def discover(self, region: str, limit: int = 10) -> List[CompanyCandidate]:
        """Discover companies matching criteria."""
        pass
