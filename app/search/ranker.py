"""
Query-Dependent Relevance Ranker for Research Intelligence Assistant V2.
Computes explainable, query-specific relevance scores without hardcoded topic keywords.
"""

from datetime import datetime, timezone
import re
from typing import Any, Dict, List, Optional, Set
from app.core.logging import logger
from app.models.domain import NormalizedPaper, SearchPlan
from app.search.query_planner import topical_terms, scope_terms, has_scope_phrase, comparison_anchors

# Standard domain-agnostic English stop words
STOP_WORDS: Set[str] = {
    "a", "an", "the", "in", "on", "at", "to", "for", "of", "and", "or", "is",
    "are", "was", "were", "with", "as", "by", "from", "how", "what", "which",
    "that", "this", "these", "those", "effect", "impact", "study", "analysis",
    "research", "paper", "papers", "about", "can", "could", "would", "should",
    "does", "do", "i", "we", "you", "they", "me", "my", "our", "their", "via",
    "using", "based", "through", "its", "into"
}


class QueryRanker:
    """
    Ranks papers strictly against the active research query and search plan.
    Employs token overlap, title weight, concept matches, and recency.
    """

    def __init__(self):
        self.current_year = datetime.now(timezone.utc).year

    def _tokenize(self, text: str) -> List[str]:
        """Extracts non-stopword alphanumeric tokens."""
        if not text:
            return []
        cleaned = re.sub(r"[^\w\s\-]", " ", text.lower())
        tokens = [
            t.strip() for t in cleaned.split()
            if len(t.strip()) > 2 and t.strip() not in STOP_WORDS
        ]
        return tokens

    def calculate_score(
        self,
        paper: NormalizedPaper,
        plan: SearchPlan
    ) -> float:
        """
        Calculates explainable query-dependent relevance score between 0.0 and 1.0,
        and sets paper.ranking_explanation.
        """
        query_text = plan.original_query or plan.primary_query
        query_tokens = topical_terms(query_text)

        # Fallback to normalized query tokens if query_text has few tokens
        if len(query_tokens) < 2 and plan.normalized_query:
            query_tokens = self._tokenize(plan.normalized_query)

        if not query_tokens:
            paper.relevance_score = 0.5
            paper.ranking_explanation = "neutral_relevance: no informative query tokens"
            return 0.5

        title_tokens = set(topical_terms(paper.title))
        abstract_tokens = set(topical_terms(paper.abstract))
        matched = set(query_tokens) & (title_tokens | abstract_tokens)
        scope_list = scope_terms(query_text)
        scope = set(scope_list)
        anchors = set(comparison_anchors(query_text))
        title_scoped = has_scope_phrase(paper.title, scope_list)
        # Abstract-only scope must occur in a sentence reporting the study's own
        # objective/method/result, rather than an introductory historical reference.
        substantive_scope = any(
            has_scope_phrase(sentence, scope_list)
            and re.search(r"\b(?:we|our|this (?:study|work|paper)|evaluat\w*|experiment\w*|result\w*|compar\w*|benchmark\w*|test\w*)\b", sentence, re.I)
            for sentence in re.split(r"(?<=[.!?])\s+", paper.abstract)
        )
        if scope and not title_scoped and not substantive_scope:
            paper.relevance_score = 0.0
            paper.ranking_explanation = "rejected: application scope is incidental or absent"
            return 0.0
        if anchors and not anchors.issubset(matched):
            paper.relevance_score = 0.0
            paper.ranking_explanation = "rejected: one side of the requested comparison is missing"
            return 0.0
        if len(query_tokens) >= 7 and not scope and not anchors:
            meaningful = [t for t in query_tokens if t not in {"larger", "smaller", "large", "small", "task", "parameter", "count"}]
            subject = set(meaningful[:2])
            focus = set(meaningful[2:])
            if not subject.issubset(matched) or not (matched & focus):
                paper.ranking_explanation = "rejected: query subject or empirical facet missing"
                paper.relevance_score = 0.0
                return 0.0
        methods = set(query_tokens) - scope
        if (not scope.issubset(matched) or
                (methods and not (matched & methods)) or
                len(matched) < min(len(query_tokens), 2) or
                len(matched) / len(query_tokens) < 0.35):
            paper.relevance_score = 0.0
            paper.ranking_explanation = 'rejected: insufficient original-query or application-scope overlap'
            return 0.0
        title_lower = paper.title.lower()

        # 1. Exact phrase match in title (high precision signal)
        exact_phrase_bonus = 0.0
        query_phrase = " ".join(query_tokens[:3])
        if len(query_tokens) >= 2 and query_phrase in title_lower:
            exact_phrase_bonus = 0.20

        # 2. Title token coverage (weight: 0.45)
        title_matches = sum(1 for t in query_tokens if t in title_tokens)
        title_coverage = title_matches / len(query_tokens)
        title_score = 0.45 * title_coverage

        # 3. Abstract token coverage (weight: 0.30)
        abstract_matches = sum(1 for t in query_tokens if t in abstract_tokens)
        abstract_coverage = abstract_matches / len(query_tokens)
        abstract_score = 0.30 * abstract_coverage

        # If zero token match in both title and abstract and no phrase match, score is strictly 0.0
        if title_matches == 0 and abstract_matches == 0 and exact_phrase_bonus == 0.0:
            paper.relevance_score = 0.0
            paper.ranking_explanation = "zero_overlap: no query terms matched in title or abstract"
            return 0.0

        # 4. Key Concept Matches (weight: 0.15)
        concept_matches = 0
        concepts = plan.key_concepts or []
        for concept in concepts:
            c_lower = concept.lower()
            if c_lower in title_lower or c_lower in paper.abstract.lower():
                concept_matches += 1
        concept_score = 0.15 * (min(concept_matches, 3) / max(1, min(len(concepts), 3))) if concepts else 0.0

        # 5. Publication Recency (weight: 0.05)
        recency_bonus = 0.0
        if paper.year:
            age = max(0, self.current_year - paper.year)
            if age <= 2:
                recency_bonus = 0.05
            elif age <= 5:
                recency_bonus = 0.03
            elif age <= 10:
                recency_bonus = 0.01

        # 6. Metadata Completeness Bonus (weight: 0.05)
        meta_bonus = 0.0
        if paper.doi:
            meta_bonus += 0.02
        if len(paper.authors) > 0:
            meta_bonus += 0.01
        if len(paper.abstract) > 200:
            meta_bonus += 0.02

        raw_score = (
            title_score +
            (0.12 if scope and title_scoped else 0.0) +
            abstract_score +
            concept_score +
            exact_phrase_bonus +
            recency_bonus +
            meta_bonus
        )

        final_score = min(1.0, max(0.0, round(raw_score, 3)))
        paper.relevance_score = final_score
        paper.ranking_explanation = (
            f"title_cov={title_coverage:.2f}(score={title_score:.2f}) | "
            f"abs_cov={abstract_coverage:.2f}(score={abstract_score:.2f}) | "
            f"concepts={concept_matches}/{len(concepts)} | "
            f"phrase_match={bool(exact_phrase_bonus)} | "
            f"recency_bonus={recency_bonus:.2f} | "
            f"meta_bonus={meta_bonus:.2f}"
        )

        return final_score

    def rank(
        self,
        papers: List[NormalizedPaper],
        plan: SearchPlan
    ) -> List[NormalizedPaper]:
        """
        Scores and sorts candidate papers descending by calculated relevance score.
        """
        for paper in papers:
            self.calculate_score(paper, plan)

        ranked = sorted(papers, key=lambda p: p.relevance_score, reverse=True)
        return ranked
