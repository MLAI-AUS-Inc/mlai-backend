from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any, Dict, Iterable, List, Optional

from django.db.models import Q
from django.utils.text import slugify

from content_factory.models import KeywordStatus, ResearchedKeyword, WrittenArticle
from content_factory.topic_feedback import normalize_topic_feedback_keyword


#: Why a topic is taken whose article is being written now.
AT_WORK = "at_work"

GENERIC_TOPIC_TOKENS = {
    "a",
    "about",
    "an",
    "and",
    "are",
    "around",
    "as",
    "at",
    "be",
    "been",
    "being",
    "by",
    "can",
    "did",
    "do",
    "does",
    "doing",
    "example",
    "examples",
    "explained",
    "for",
    "from",
    "guide",
    "has",
    "have",
    "how",
    "in",
    "into",
    "is",
    "it",
    "mean",
    "meaning",
    "means",
    "of",
    "on",
    "or",
    "should",
    "simple",
    "that",
    "the",
    "this",
    "to",
    "used",
    "use",
    "using",
    "was",
    "were",
    "what",
    "when",
    "where",
    "which",
    "who",
    "why",
    "with",
    "without",
    "word",
    "words",
    "work",
    "works",
    "you",
    "your",
}


@dataclass
class CoveredTopicRecord:
    text: str
    normalized: str
    slug: str
    tokens: frozenset[str]
    canonical: str
    source: str
    reason: str
    article: Optional[WrittenArticle] = None
    keyword: Optional[ResearchedKeyword] = None
    run_id: str = ""        # The run that wrote the article. A draft of our own has no row in ``article`` yet.


@dataclass
class CoveredTopicMatch:
    record: CoveredTopicRecord
    match_type: str
    similarity: float = 1.0

    @property
    def source(self) -> str:
        return self.record.source

    @property
    def reason(self) -> str:
        return self.record.reason

    @property
    def article(self) -> Optional[WrittenArticle]:
        return self.record.article

    @property
    def keyword(self) -> Optional[ResearchedKeyword]:
        return self.record.keyword


def normalize_topic_text(value: Any) -> str:
    text = str(value or "").replace("-", " ").replace("_", " ")
    text = re.sub(r"\bai\b", "artificial intelligence", text, flags=re.IGNORECASE)
    text = re.sub(r"[^a-zA-Z0-9]+", " ", text)
    return normalize_topic_feedback_keyword(text)


def topic_content_tokens(value: Any) -> frozenset[str]:
    normalized = normalize_topic_text(value)
    tokens = [
        token
        for token in normalized.split()
        if len(token) > 1 and token not in GENERIC_TOPIC_TOKENS
    ]
    return frozenset(tokens)


def _one_of(word: str) -> str:
    """The word for one of it: "studios" is "studio". Good enough to compare two topics, never to show."""
    if len(word) < 4 or word == "news" or word.endswith(("ss", "us", "is")):
        return word
    if word.endswith("ies") and len(word) > 4:
        return word[:-3] + "y"
    return word[:-1] if word.endswith("s") else word


def _what_it_is_about(value: Any) -> tuple[str, ...]:
    """Compare display choices without losing non-English names, single letters or travel direction."""
    text = unicodedata.normalize("NFC", str(value or "").casefold())
    words = re.findall(r"[^\W_]+", text)
    parts = []
    for word in words:
        if word == "to" and parts:
            parts.append(word)
        elif word == "ai":
            parts.extend(("artificial", "intelligence"))
        elif word not in GENERIC_TOPIC_TOKENS:
            parts.append(_one_of(word))
    # Word order normally doesn't matter. Sydney to Tokyo and Tokyo to Sydney are different journeys.
    return tuple(parts) if "to" in parts else tuple(sorted(set(parts)))


class SaidOnce:
    """Leaves out a topic that says what an earlier one of a list said already.

    "Kayak hire Sydney", "kayaks for hire in Sydney" and "how to hire a kayak in Sydney" are one article: whoever writes
    one of them loses the others, because it covers them. A place or a reader more is another topic. For what a founder
    is shown only. What they press is looked up among all topics, so that a list from before still works.
    """

    def __init__(self):
        self._said: set[tuple[str, ...]] = set()

    def is_new(self, candidate: Dict[str, Any]) -> bool:
        # A shared headline alone cannot erase a keyword's audience or location. Use a title
        # as the comparison key only when the candidate has no meaningful keyword.
        about = _what_it_is_about(candidate.get("keyword"))
        if not about:
            about = _what_it_is_about(candidate.get("title"))
        elif "rental" in about and "hire" in _what_it_is_about(candidate.get("title")):
            # Equate hire and rental only when the candidate's own headline uses hire.
            about = tuple(sorted((set(about) - {"rental"}) | {"hire"})) if "to" not in about else about
        if not about:
            return True
        if about in self._said:
            return False
        self._said.add(about)
        return True


def each_topic_once(candidates: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The topics in their order, without those that repeat an earlier one."""
    said = SaidOnce()
    return [candidate for candidate in candidates if said.is_new(candidate)]


def canonical_topic_content(value: Any) -> str:
    return " ".join(sorted(topic_content_tokens(value)))


def _topic_text_candidates(*values: Any) -> List[str]:
    seen: set[str] = set()
    texts: List[str] = []
    for value in values:
        text = str(value or "").strip()
        if not text:
            continue
        normalized = normalize_topic_text(text)
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        texts.append(text)
    return texts


def _record_for_text(
    *,
    text: str,
    source: str,
    reason: str,
    article: Optional[WrittenArticle] = None,
    keyword: Optional[ResearchedKeyword] = None,
    run_id: str = "",
) -> Optional[CoveredTopicRecord]:
    normalized = normalize_topic_text(text)
    if not normalized:
        return None
    return CoveredTopicRecord(
        text=text,
        normalized=normalized,
        slug=slugify(normalized),
        tokens=topic_content_tokens(text),
        canonical=canonical_topic_content(text),
        source=source,
        reason=reason,
        article=article,
        keyword=keyword,
        run_id=run_id,
    )


def _add_record(
    memory: Dict[str, Any],
    *,
    text: str,
    source: str,
    reason: str,
    article: Optional[WrittenArticle] = None,
    keyword: Optional[ResearchedKeyword] = None,
    run_id: str = "",
) -> None:
    record = _record_for_text(
        text=text,
        source=source,
        reason=reason,
        article=article,
        keyword=keyword,
        run_id=run_id,
    )
    if record is None:
        return
    key = (record.normalized, record.source, getattr(article, "id", None), getattr(keyword, "id", None))
    if key in memory["seen"]:
        return
    memory["seen"].add(key)
    memory["records"].append(record)
    memory["exact"].setdefault(record.normalized, record)
    if record.slug:
        memory["slugs"].setdefault(record.slug, record)


def _asked_for(organization, articles):
    """What this startup's articles were asked for by: the writer often gives one another title and other search words.

    Also those without a row in ``articles``. A run that stopped can leave a draft that is good enough, and gets no row
    before its article is published.
    """
    from workflow_runs.models import ContentFactoryRun
    from .run_cancellation import DRAFT_DELETED_AT_KEY

    rows = {article.source_run_id: article for article in articles if article.source_run_id}
    runs = ContentFactoryRun.objects.filter(organization=organization).filter(
        Q(run_id__in=rows) | Q(founder_article__isnull=False, **{f"result__{DRAFT_DELETED_AT_KEY}__isnull": True}))
    for run_id, *words in runs.values_list(
            "run_id", "run_request__topic", "run_request__target_keyword", "founder_article__document__title"):
        yield run_id, rows.get(run_id), words


def _add_at_work(memory: Dict[str, Any], runs: Iterable) -> None:
    for run in runs:
        for text in _topic_text_candidates(run.run_request.get("topic"), run.run_request.get("target_keyword")):
            _add_record(memory, text=text, source="article_run", reason=AT_WORK, run_id=run.run_id)


def build_topic_coverage_memory(
    organization, *, article_limit: Optional[int] = None, at_work: Iterable = (), skips: bool = True
) -> Dict[str, Any]:
    """The topics that this startup has an article about, or doesn't want, and those of the runs ``at_work``.

    Without ``skips`` only real articles count. A skip says "not this one" about a suggestion that we made. It says
    nothing about a topic that the founder asks for themselves later, and it has no article to show them.
    """
    memory: Dict[str, Any] = {"records": [], "exact": {}, "slugs": {}, "seen": set()}

    article_qs = WrittenArticle.objects.filter(organization=organization).order_by("-created_at")
    if article_limit is not None:
        article_qs = article_qs[:article_limit]
    articles = list(article_qs)
    named = [(article.source_run_id or "", article, (article.primary_keyword, article.title, article.slug))
             for article in articles]
    for run_id, article, words in [*named, *_asked_for(organization, articles)]:
        for text in _topic_text_candidates(*words):
            _add_record(
                memory,
                text=text,
                source="written_article",
                reason="written_article",
                article=article,
                run_id=run_id,
            )

    used = [KeywordStatus.WRITTEN, KeywordStatus.SKIPPED] if skips else [KeywordStatus.WRITTEN]
    keyword_qs = (
        ResearchedKeyword.objects.filter(organization=organization)
        .filter(Q(status__in=used) | Q(written_article_id__isnull=False))
        .select_related("written_article")
    )
    for keyword in keyword_qs:
        article = keyword.written_article
        reason = "written_keyword" if keyword.status == KeywordStatus.WRITTEN or article else "skipped_keyword"
        for text in _topic_text_candidates(
            keyword.keyword,
            getattr(article, "primary_keyword", ""),
            getattr(article, "title", ""),
        ):
            _add_record(
                memory,
                text=text,
                source="researched_keyword",
                reason=reason,
                article=article,
                keyword=keyword,
                run_id=getattr(article, "source_run_id", "") or "",
            )

    _add_at_work(memory, at_work)

    memory.pop("seen", None)
    # This memory is a snapshot for one bootstrap/request. Candidate lists and
    # island pillars ask about many of the same topics, including misses.
    memory["_match_cache"] = {}
    return memory


def _close_topic_match(
    candidate_text: str,
    candidate_tokens: frozenset[str],
    record: CoveredTopicRecord,
    *,
    candidate_canonical: Optional[str] = None,
) -> Optional[float]:
    if len(candidate_tokens) < 2 or len(record.tokens) < 2:
        return None

    if candidate_tokens == record.tokens:
        return 1.0

    overlap = len(candidate_tokens & record.tokens)
    if overlap < 2:
        return None

    # A shorter, generic query is covered by a longer article keyword/title.
    # The opposite direction remains eligible, so "AI for startups" is not hidden
    # just because a generic "what is artificial intelligence" article exists.
    if candidate_tokens.issubset(record.tokens):
        return overlap / max(len(record.tokens), 1)

    union = len(candidate_tokens | record.tokens)
    jaccard = overlap / max(union, 1)
    if jaccard >= 0.8:
        return jaccard

    if candidate_text and record.canonical:
        canonical = candidate_canonical if candidate_canonical is not None else canonical_topic_content(candidate_text)
        total_length = len(canonical) + len(record.canonical)
        # These are upper bounds on SequenceMatcher.ratio(). Most shared-token
        # pairs cannot reach 0.9; skip the expensive matching-block search.
        if total_length and 2 * min(len(canonical), len(record.canonical)) / total_length < 0.9:
            return None
        matcher = SequenceMatcher(None, canonical, record.canonical)
        if matcher.quick_ratio() < 0.9:
            return None
        ratio = matcher.ratio()
        if ratio >= 0.9:
            return ratio

    return None


def _others_at_work(organization, order: str) -> list:
    """The articles that are being written now, all but the one of this order."""
    from founder_articles.runs import being_written

    return [run for run in being_written(organization) if run.run_request.get("client_request_id") != order]


def match_at_work(organization, *, keyword: str, title: str = "", order: str = "") -> Optional[CoveredTopicMatch]:
    """The article about exactly this topic that is being written now, for another order than this one.

    Whoever wants a second article about a topic may have it. Nobody gets the same article twice from two presses.
    """
    memory: Dict[str, Any] = {"records": [], "exact": {}, "slugs": {}, "seen": set()}
    _add_at_work(memory, _others_at_work(organization, order))
    for text in _topic_text_candidates(keyword, title):
        if record := memory["exact"].get(normalize_topic_text(text)):
            return CoveredTopicMatch(record=record, match_type="exact")
    return None


def match_covered_topic(
    *,
    keyword: str,
    title: str = "",
    memory: Optional[Dict[str, Any]] = None,
    organization=None,
    order: Optional[str] = None,
    skips: bool = True,
) -> Optional[CoveredTopicMatch]:
    """What this startup has about a topic already, or why it doesn't want it.

    ``order`` is the request id of an order to write about the topic, or "" when it has none. The same topic isn't written
    about twice at a time, so articles that are at work count for it too. An order that is sent again after a lost answer
    goes on with its own article. ``skips`` is for a ``memory`` that is made here (``build_topic_coverage_memory``).
    """
    if memory is None:
        if organization is None:
            return None
        memory = build_topic_coverage_memory(
            organization, at_work=() if order is None else _others_at_work(organization, order), skips=skips)

    candidate_texts = _topic_text_candidates(keyword, title)
    cache = memory.get("_match_cache")
    if not isinstance(cache, dict):
        cache = None
    cache_key = tuple(normalize_topic_text(text) for text in candidate_texts)
    if cache is not None and cache_key in cache:
        cached = cache[cache_key]
        # CoveredTopicMatch is mutable; preserve the previous fresh-result
        # behavior while reusing the expensive record search.
        return CoveredTopicMatch(*cached) if cached is not None else None

    for text in candidate_texts:
        normalized = normalize_topic_text(text)
        record = memory.get("exact", {}).get(normalized)
        if record:
            if cache is not None:
                cache[cache_key] = (record, "exact", 1.0)
            return CoveredTopicMatch(record=record, match_type="exact", similarity=1.0)
        slug = slugify(normalized)
        record = memory.get("slugs", {}).get(slug)
        if record:
            if cache is not None:
                cache[cache_key] = (record, "slug", 1.0)
            return CoveredTopicMatch(record=record, match_type="slug", similarity=1.0)

    for text in candidate_texts:
        candidate_tokens = topic_content_tokens(text)
        candidate_canonical = " ".join(sorted(candidate_tokens))
        for record in memory.get("records", []):
            if order is not None and record.reason == AT_WORK:
                continue  # Whether that article covers this topic too can be told once it is written.
            similarity = _close_topic_match(
                text, candidate_tokens, record, candidate_canonical=candidate_canonical
            )
            if similarity is not None:
                if cache is not None:
                    cache[cache_key] = (record, "lexical_variant", similarity)
                return CoveredTopicMatch(record=record, match_type="lexical_variant", similarity=similarity)

    if cache is not None:
        cache[cache_key] = None
    return None
