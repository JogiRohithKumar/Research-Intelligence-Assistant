"""Free public scholarly metadata APIs. Evidence is limited to supplied abstracts."""
import re
from html import unescape

from app.core.config import get_settings
from app.models.domain import NormalizedPaper
from app.search.base import SearchProvider
from app.search.resilience import SEMANTIC_GATE, CROSSREF_GATE, ProviderError


def clean(value):
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", value or "")).split())


class SemanticScholarProvider(SearchProvider):
    name = "semantic_scholar"

    def is_available(self):
        return True

    def search(self, query, limit=10, filters=None):
        settings = get_settings()
        headers = {"User-Agent": f"ResearchIntelligenceAssistant/{settings.APP_VERSION}"}
        if settings.SEMANTIC_SCHOLAR_API_KEY:
            headers["x-api-key"] = settings.SEMANTIC_SCHOLAR_API_KEY
        response = SEMANTIC_GATE.request(
            "https://api.semanticscholar.org/graph/v1/paper/search",
            params={"query": query, "limit": min(limit, 100),
                    "fields": "paperId,title,abstract,year,authors,url,externalIds"},
            headers=headers, timeout=settings.SEARCH_TIMEOUT_SECONDS)
        try:
            data = response.json()["data"]
            if not isinstance(data, list):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ProviderError("invalid_semantic_scholar_payload") from None
        papers = []
        for row in data:
            pid = row.get("paperId")
            title, abstract = clean(row.get("title")), clean(row.get("abstract"))
            if not pid or not title or not abstract:
                continue
            external = row.get("externalIds") or {}
            canonical = f"arxiv:{external['ArXiv']}" if external.get("ArXiv") else f"s2:{pid}"
            papers.append(NormalizedPaper(id=canonical, paper_id=canonical,
                source=self.name, source_id=pid, title=title, abstract=abstract,
                authors=[a["name"] for a in row.get("authors") or [] if a.get("name")],
                year=row.get("year"), doi=external.get("DOI"),
                paper_url=row.get("url") or f"https://www.semanticscholar.org/paper/{pid}",
                provenance={"provider": self.name, "external_id": pid, "content_type": "abstract"}))
        return papers


class CrossrefProvider(SearchProvider):
    name = "crossref"

    def is_available(self):
        return True

    def search(self, query, limit=10, filters=None):
        settings = get_settings()
        params = {"query.bibliographic": query, "filter": "has-abstract:true", "rows": limit}
        if settings.SCHOLARLY_CONTACT_EMAIL:
            params["mailto"] = settings.SCHOLARLY_CONTACT_EMAIL
        response = CROSSREF_GATE.request("https://api.crossref.org/works",
            params=params, headers={"User-Agent": f"ResearchIntelligenceAssistant/{settings.APP_VERSION}"},
            timeout=settings.SEARCH_TIMEOUT_SECONDS)
        try:
            data = response.json()["message"]["items"]
            if not isinstance(data, list):
                raise ValueError()
        except (ValueError, KeyError, TypeError):
            raise ProviderError("invalid_crossref_payload") from None
        papers = []
        for row in data:
            doi = row.get("DOI")
            title = clean((row.get("title") or [""])[0])
            abstract = clean(row.get("abstract"))
            if not doi or not title or not abstract:
                continue
            pid = f"doi:{doi.lower()}"
            year = ((row.get("published") or {}).get("date-parts") or [[]])[0]
            papers.append(NormalizedPaper(id=pid, paper_id=pid, source=self.name,
                source_id=doi, title=title, abstract=abstract, doi=doi,
                authors=[" ".join(filter(None, (a.get("given"), a.get("family"))))
                         for a in row.get("author") or []],
                year=year[0] if year else None, paper_url=f"https://doi.org/{doi}",
                provenance={"provider": self.name, "external_id": doi, "content_type": "abstract"}))
        return papers
