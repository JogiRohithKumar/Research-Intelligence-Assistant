"""
Query Planner for Research Intelligence Assistant V2.
Canonical source of truth for query decomposition, variant generation,
and concept extraction.
"""

import re
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.core.logging import logger
from app.models.domain import SearchPlan

# Common English stop words to ignore during concept extraction
STOP_WORDS = {
    "a", "an", "the", "in", "on", "at", "to", "for", "of", "and", "or", "is",
    "are", "was", "were", "with", "as", "by", "from", "how", "what", "which",
    "that", "this", "these", "those", "effect", "impact", "study", "analysis",
    "research", "paper", "papers", "about", "can", "could", "would", "should",
    "evidence", "supports", "support", "effectiveness", "effective", "comparison", "compare", "versus", "vs", "over", "performance", "using", "does", "do", "i", "we", "you", "they", "me", "my", "our", "their", "consistently", "guarantee", "increasing", "improved", "reduced", "empirical", "findings", "finding", "results", "result", "methodological", "limitations", "limitation", "contradictory", "benchmark", "outperform"
}


def topical_terms(text: str) -> List[str]:
    """Ordered topical tokens; preserve acronyms and normalize simple plurals."""
    words = re.findall(r"[a-z0-9]+", text.lower())
    return list(dict.fromkeys(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w
                              for w in words if len(w) >= 2 and w not in STOP_WORDS))


def has_scope_phrase(text: str, scope: List[str]) -> bool:
    """Require contiguous normalized scope terms rather than scattered mentions."""
    if not scope:
        return True
    tokens = [w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w
              for w in re.findall(r"[a-z0-9]+", text.lower()) if w not in STOP_WORDS]
    return any(tokens[i:i + len(scope)] == scope for i in range(len(tokens)))


def comparison_anchors(query: str) -> List[str]:
    """Extract the distinctive leading term on each side of an explicit comparison."""
    parts = re.split(r"\b(?:versus|vs\.?|over|compared (?:with|to)|against)\b", query, maxsplit=1, flags=re.I)
    if len(parts) != 2:
        return []
    left = topical_terms(parts[0])
    right = topical_terms(re.split(r"\b(?:in|for|within)\b", parts[1], maxsplit=1, flags=re.I)[0])
    return [left[0], right[0]] if left and right and left[0] != right[0] else []


def scope_terms(query: str) -> List[str]:
    """Identify an explicit short application scope (e.g. in machine translation)."""
    match = re.search(r"\b(?:in|for|within)\s+([^,.?!;]+)[?.!]*$", query, re.I)
    terms = topical_terms(match.group(1)) if match else []
    return terms if 1 <= len(terms) <= 4 else []


class LLMQueryPlanOutput(BaseModel):
    """Structured LLM schema for query planning."""
    primary_query: str = Field(..., description="Concise academic search query under 10 words")
    alternative_queries: List[str] = Field(default_factory=list, description="1-3 alternative academic query variants")
    key_concepts: List[str] = Field(default_factory=list, description="3-6 core technical terms or concepts")
    intent: str = Field(default="scholarly_literature_review", description="Academic research intent")


class QueryPlanner:
    """
    Produces a single canonical SearchPlan for incoming research topics.
    Uses deterministic topic extraction to avoid query drift and model latency.
    """

    def __init__(self):
        self.settings = get_settings()

    def normalize_query(self, query: str) -> str:
        """Strips excessive whitespace, punctuation, and converts to lowercase."""
        cleaned = re.sub(r"[^\w\s\-\.]", " ", query)
        cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
        return cleaned

    def extract_heuristic_concepts(self, query: str) -> List[str]:
        """Deterministic fallback extraction of key academic concepts."""
        return topical_terms(query)

    def create_fallback_plan(self, query: str) -> SearchPlan:
        normalized = self.normalize_query(query)
        concepts = self.extract_heuristic_concepts(query)
        scope = scope_terms(query)
        ordered = scope + [c for c in concepts if c not in scope]
        # Retain scope and comparison anchors; split compound questions into
        # short topic-specific variants rather than AND-ing every instruction.
        anchors = comparison_anchors(query)
        search_terms = [c for c in ordered if c not in {"larger", "smaller", "large", "small", "task", "parameter", "count"}]
        core = list(dict.fromkeys(scope + anchors + search_terms[:3]))
        primary = " ".join(core[:4]) or normalized or "scientific research"
        alternatives = []
        tails = [c for c in search_terms if c not in core]
        if tails:
            subject = list(dict.fromkeys(scope + anchors + search_terms[:2]))
            # Favor the second clause of a compound question, preserving subject.
            clauses = re.split(r"\band (?:does|do|is|are|can|will)\b|[?;]", query, flags=re.I)
            facet = topical_terms(clauses[1]) if len(clauses) > 1 else tails
            facet = [c for c in facet if c not in subject and c not in {"parameter", "count"}] or tails
            alt = " ".join(list(dict.fromkeys(subject + facet))[:max(5, len(subject) + 2)])
            if alt != primary:
                alternatives.append(alt)
        alternatives = alternatives[:self.settings.MAX_SEARCH_VARIANTS]

        return SearchPlan(
            original_query=query,
            normalized_query=normalized,
            primary_query=primary,
            alternative_queries=alternatives,
            key_concepts=concepts,
            intent="scholarly_literature_review",
            retrieval_strategy="hybrid_academic",
            filters={}
        )

    def plan(self, query: str) -> SearchPlan:
        """
        Generates a canonical deterministic search plan.
        """
        return self.create_fallback_plan(query.strip())
