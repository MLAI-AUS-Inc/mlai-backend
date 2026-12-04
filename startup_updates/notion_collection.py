"""Resumable Notion collection. One provider page is read in each worker turn."""

from hashlib import sha256

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from integrations import http_client as requests
from startup_updates.activity_scope import activity_window, message_in_activity_window, run_activity_period
from startup_updates.evidence_contract import content_hash
from startup_updates.models import GmailRelevanceLabel
from startup_updates.notion_index import CURSOR, PARENT, SEEN, VERSION_CHUNK, NotionRunIndex
from startup_updates.services import HIGH_SIGNAL_TERMS

CHARS = 16000
BLOCKS = 64


class NotionPageRetry(Exception):
    def __init__(self, seconds, reason):
        self.seconds = seconds
        self.reason = reason


def _provider_payload(response):
    if response.status_code == 429 or response.status_code >= 500:
        try:
            seconds = int(response.headers.get("Retry-After", 5))
        except (ValueError, TypeError):
            seconds = 5
        raise NotionPageRetry(max(1, seconds), "rate_limited" if response.status_code == 429 else "temporarily_unavailable")
    if response.status_code >= 400:
        raise ValidationError(f"Notion returned HTTP {response.status_code}. Check the source connection before retrying.")
    response.raise_for_status()
    return response.json()


class NotionCollection:
    def __init__(self, run, external):
        self.run = run
        self.index = NotionRunIndex(run, external)
        self.external = external
        self.new_chunks = 0
        self.new_partial = 0
        from startup_updates.api_views import _notion_headers
        self.headers = _notion_headers(external)
        self.period = run_activity_period(run.run_request)
        self.context = dict(((run.run_request or {}).get("external_context") or {}).get("notion") or {})
        if "pages_indexed" not in self.context:
            self.context["chunk_queue_version"] = 1
            self.index.phase_indexed = True

    def _more(self, payload, owner):
        if not isinstance(payload.get("has_more"), bool):
            raise ValidationError("Notion omitted the pagination status; source coverage is incomplete.")
        if not payload["has_more"]:
            return None
        token = payload.get("next_cursor")
        if not isinstance(token, str) or not token:
            raise ValidationError("Notion omitted the next page cursor; source coverage is incomplete.")
        token_key = sha256(f"{owner}/{token}".encode()).hexdigest()
        _, created = self.index._create(CURSOR, token_key, "seen", None)
        if not created:
            raise ValidationError("Notion returned a repeated page cursor; source coverage is incomplete.")
        return token

    def _search(self):
        body = {"filter": {"value": "page", "property": "object"},
                "sort": {"direction": "descending", "timestamp": "last_edited_time"}, "page_size": 1}
        if self.context.get("next_cursor"):
            body["start_cursor"] = self.context["next_cursor"]
        payload = _provider_payload(requests.post("https://api.notion.com/v1/search",
            headers=self.headers, json=body, timeout=(3, 20)))
        from startup_updates.api_views import _notion_page_title, notion_results_reached_before_period
        pages = payload.get("results")
        if not isinstance(pages, list):
            raise ValidationError("Notion returned an incomplete page listing.")
        for page in pages:
            if not isinstance(page, dict) or not page.get("id"):
                raise ValidationError("Notion returned a page without an ID.")
            identifier = str(page["id"])
            if self.index.already_indexed(identifier):
                continue
            version = content_hash({"page": page, "extractor": "notion-block-tree-v2"})
            historical = not message_in_activity_window(page, self.period)
            cached = self.index.historical_version(page, self.period) if historical else self.index.version(identifier, version)
            if historical and not cached:
                continue
            if historical:
                version = cached.get("version") if cached.get("notion_chunk_manifest") == 1 else content_hash({"retained_period_bundle": cached})
            if cached and cached.get("notion_chunk_manifest") != 1:
                # Older cache rows contain one immutable bundle. Store its data
                # once in the indexed format; subsequent runs read small pieces.
                self._import_legacy(identifier, version, cached)
                continue
            state = {"page": page, "version": version, "sequence": 0, "partial": False}
            if cached:
                state["cache"] = cached
            row, _ = self.index._create(SEEN, identifier, "collect", state)
            if not cached:
                self.index._create(PARENT, f"{row.pk}/{identifier}", "pending", {"parent_id": identifier, "cursor": None})
                title = _notion_page_title(page)
                state.update(buffer="", block_ids=[])
                for offset in range(0, len(title), CHARS):
                    state["buffer"] = title[offset:offset + CHARS]
                    if len(state["buffer"]) == CHARS:
                        self._emit(state)
                row.output = state
                row.save(update_fields=["output"])
        next_cursor = None if notion_results_reached_before_period(pages, self.period) else self._more(payload, "search")
        self.context.update(next_cursor=next_cursor, search_complete=not bool(next_cursor))

    def _import_legacy(self, page_id, version, source):
        text = str(source.get("cleaned_text") or "")
        count = max(1, (len(text) + 15599) // 15600)
        for ordinal in range(count):
            self.new_chunks += self.index.add_chunk({**source, "source_version": version, "cleaned_text": text[ordinal*15600:ordinal*15600+CHARS],
                "notion_chunk_id": f"{page_id}:{ordinal}", "chunk_index": ordinal, "chunk_count": count})
        self.index._create(SEEN, page_id, "indexed", {"count": count})

    def _emit(self, state):
        from startup_updates.api_views import _notion_page_title
        page = state["page"]
        page_id, ordinal = str(page["id"]), state["sequence"]
        text = state.get("buffer", "")
        ids = state.get("block_ids", [])
        if not text and not ids:
            return
        title = _notion_page_title(page)
        haystack = f"{title}\n{text}".lower()
        reasons = []
        score = 20
        if any(term in haystack for term in HIGH_SIGNAL_TERMS):
            score += 40
            reasons.append("matched_high_signal_term")
        if any(term in haystack for term in ("ask", "risk", "blocked", "launched", "shipped", "customer", "investor")):
            score += 25
            reasons.append("matched_update_signal")
        chunk = {"notion_page_id": page_id, "notion_chunk_id": f"{page_id}:{ordinal}", "chunk_index": ordinal,
            "url": page.get("url") or "", "title": title, "ancestor_path": [state["parent"]] if state.get("parent") else [],
            "parent_data_source": page.get("parent") or {}, "properties": page.get("properties") or {},
            "created_time": page.get("created_time"), "last_edited_time": page.get("last_edited_time"),
            "section_heading_path": [state["heading"]] if state.get("heading") else [], "source_block_ids": ids,
            "cleaned_text": text, "heuristic_score": score, "heuristic_reasons": reasons,
            "relevance_label": GmailRelevanceLabel.PENDING, "source_version": state["version"],
            "relevance_score": 0, "relevance_reason": "", "extraction_hints": {}, "omitted_block_count": 0,
            "compression_notes": ["Source block text is stored in ordered pieces by parent."]}
        edited = parse_datetime(str(page.get("last_edited_time") or ""))
        if edited and edited.tzinfo and edited > activity_window(self.period)[1]:
            chunk["temporal_warning"] = "Document edited after this reporting period. Historical contents are unavailable; explicitly dated retrospective claims require review."
        self.new_chunks += self.index.add_chunk(chunk)
        self.index._create(VERSION_CHUNK, chunk["notion_chunk_id"], "stored", chunk)
        state.update(sequence=ordinal + 1, buffer="", block_ids=[])

    def _block(self, state, block):
        from startup_updates.api_views import _notion_block_text
        text, heading = _notion_block_text(block)
        identifier = str(block.get("id") or "")
        if not identifier:
            state["partial"] = True
        if heading:
            # The source heading itself is retained completely in the text.
            state["heading"] = heading[:CHARS]
        if len(state.get("block_ids") or []) >= BLOCKS:
            self._emit(state)
        reference = f"notion:block:{identifier}" if identifier else None
        if reference:
            state["block_ids"].append(reference)
        rest = ("\n" if state["buffer"] and text else "") + text
        while rest:
            available = CHARS - len(state["buffer"])
            state["buffer"] += rest[:available]
            rest = rest[available:]
            if len(state["buffer"]) >= CHARS:
                self._emit(state)
                if rest and reference:
                    state["block_ids"].append(reference)

    def _children(self, row, state):
        parents = self.index._queue(PARENT).filter(source_id__startswith=self.index._key(f"{row.pk}/"), extraction_version="pending")
        if state.get("last_parent_pk"):
            parents = parents.filter(pk__gt=state["last_parent_pk"])
        frame = parents.order_by("pk").first()
        if not frame:
            return True
        parent = frame.output["parent_id"]
        params = {"page_size": 25}
        if frame.output.get("cursor"):
            params["start_cursor"] = frame.output["cursor"]
        response = requests.get(f"https://api.notion.com/v1/blocks/{parent}/children",
            headers=self.headers, params=params, timeout=(3, 20))
        if response.status_code in {403, 404}:
            state["partial"] = True
            payload = {"results": [], "has_more": False}
        else:
            payload = _provider_payload(response)
        if not isinstance(payload.get("results"), list):
            raise ValidationError("Notion returned an incomplete block listing.")
        if state.get("parent") != parent:
            self._emit(state)
            state.update(parent=parent, heading="")
        for block in payload["results"]:
            if not isinstance(block, dict):
                state["partial"] = True
                continue
            self._block(state, block)
            if block.get("has_children") and block.get("id"):
                _, created = self.index._create(PARENT, f"{row.pk}/{block['id']}", "pending",
                    {"parent_id": block["id"], "cursor": None})
                if not created:
                    state["partial"] = True
        token = self._more(payload, f"{row.pk}/{parent}")
        frame.output = {"parent_id": parent, "cursor": token}
        frame.extraction_version = "pending" if token else "done"
        frame.save(update_fields=["output", "extraction_version"])
        if token:
            return False
        state["last_parent_pk"] = frame.pk
        return not parents.filter(pk__gt=frame.pk).exists()

    def _copy(self, state):
        manifest = state["cache"]
        first = state["sequence"]
        end = min(first + 4, manifest["count"])
        archive = self.index.rows.filter(run_id=manifest["run"], provider=VERSION_CHUNK)
        for ordinal in range(first, end):
            chunk = archive.filter(source_id=self.index._key(f"{manifest['notion_page_id']}:{ordinal}")).values_list("output", flat=True).first()
            if not chunk or chunk.get("source_version") != state["version"]:
                raise ValidationError("A retained Notion page is missing source text. Refresh its source connection.")
            self.new_chunks += self.index.add_chunk({**chunk, "chunk_count": manifest["count"]})
        state["sequence"] = end
        return end == manifest["count"]

    def _advance_page(self, row):
        state = row.output
        cached = state.get("cache")
        complete = self._copy(state) if cached else self._children(row, state)
        if complete:
            if not cached:
                self._emit(state)
                if not state["partial"]:
                    page = state["page"]
                    self.index.remember_version(page["id"], state["version"], {
                        "notion_chunk_manifest": 1, "count": state["sequence"], "run": self.run.pk,
                        "version": state["version"], "notion_page_id": page["id"], "last_edited_time": page.get("last_edited_time")})
            row.extraction_version = "partial" if state["partial"] else "indexed"
            row.output = {"count": state["sequence"]}
            self.new_partial += int(state["partial"])
            self.context["last_page_pk"] = row.pk
        else:
            row.output = state
        row.save(update_fields=["extraction_version", "output"])
        return complete

    def advance(self):
        pages = self.index._queue(SEEN).filter(extraction_version="collect")
        if self.context.get("last_page_pk"):
            pages = pages.filter(pk__gt=self.context["last_page_pk"])
        completed, retry, reason = 0, None, "ok"
        try:
            page = pages.order_by("pk").first()
            if page:
                completed = int(self._advance_page(page))
            elif not self.context.get("search_complete"):
                self._search()
        except NotionPageRetry as exc:
            retry, reason = exc.seconds, exc.reason
        except requests.RequestException:
            # The cursor and partial source remain pinned for this exact turn.
            retry, reason = 5, "temporarily_unavailable"
        more = bool(retry or not self.context.get("search_complete") or pages.exists())
        total = int(self.context.get("pages_indexed") or 0) + self.new_chunks
        partial = int(self.context.get("unreadable_pages") or 0) + self.new_partial
        warning = "Some Notion pages could not be read in full."
        warnings = list(self.context.get("warnings") or [])
        if partial and warning not in warnings:
            warnings.append(warning)
        self.context.update(connection_id=self.external.pk, workspace=self.external.account_label, scope="selected_month",
            source_period=self.period, index_complete=not more, index_partial=bool(more or partial),
            pages_indexed=total, unreadable_pages=partial, warnings=warnings)
        request = dict(self.run.run_request or {})
        request["external_context"] = {**(request.get("external_context") or {}), "notion": self.context}
        self.run.run_request = {**request, "notion_connection_id": self.external.pk}
        self.run.save(update_fields=["run_request", "updated_at"])
        if not more and (self.external.last_synced_at is None or completed):
            self.external.last_synced_at = timezone.now()
            self.external.last_error = ""
            self.external.save(update_fields=["last_synced_at", "last_error", "updated_at"])
        return {"provider": "notion", "status": reason,
            "pages_synced": completed, "pagesSynced": completed, "chunks_indexed": total, "chunksIndexed": total,
            "has_more": more, "index_partial": self.context["index_partial"], "indexPartial": self.context["index_partial"],
            "warnings": warnings, **({"retry_after_seconds": retry} if retry else {})}
