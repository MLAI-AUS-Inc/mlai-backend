"""In-memory stand-ins for the private bucket and media-intel, and sample media, for Wrapped tests."""

import io
import json
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from google.api_core.exceptions import NotFound, PreconditionFailed
from PIL import Image

MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64
JPEG_HEAD = b"\xff\xd8\xff\xe0"


def photo(kind="JPEG", size=(640, 480), **options):
    out = io.BytesIO()
    Image.new("RGB", size, (200, 120, 40)).save(out, kind, **options)
    return out.getvalue()


def poster():
    return photo(size=(1200, 630))


class FakeBlob:
    def __init__(self, bucket, name, generation=None):
        self.bucket, self.name, self.generation = bucket, name, generation
        self.cache_control = None
        self.size = self.content_type = None

    def upload_from_file(self, data, content_type=None, if_generation_match=None, timeout=None):
        if if_generation_match == 0 and self.name in self.bucket.objects:
            raise PreconditionFailed("exists")
        self.bucket.counter += 1
        self.generation = self.bucket.counter
        self.bucket.objects[self.name] = SimpleNamespace(
            name=self.name, generation=self.generation, data=data.read(), content_type=content_type,
            cache_control=self.cache_control,
        )

    def _stored(self):
        found = self.bucket.objects.get(self.name)
        if found is None or (self.generation is not None and int(self.generation) != found.generation):
            raise NotFound(self.name)
        return found

    def generate_signed_url(self, **params):
        self.bucket.signed.append({"name": self.name, **params})
        query = {key: params[key] for key in ("method", "generation", "response_disposition") if params.get(key)}
        return f"https://storage.example.test/{self.name}?{urlencode(query)}"

    def reload(self, timeout=None):
        found = self._stored()
        self.generation, self.size, self.content_type = found.generation, len(found.data), found.content_type

    def download_as_bytes(self, start=0, end=None, timeout=None):
        data = self._stored().data
        return data[start:] if end is None else data[start:end + 1]

    def delete(self, timeout=None):
        self._stored()
        if self.bucket.fail_deletes:
            raise OSError("storage down")
        del self.bucket.objects[self.name]


class FakeBucket:
    """Create-once objects with generations, like the real bucket's contract."""

    name, location = "wrapped.test", "AUSTRALIA-SOUTHEAST1"
    versioning_enabled, retention_period = False, None
    default_event_based_hold = False
    iam_configuration = SimpleNamespace(public_access_prevention="enforced", uniform_bucket_level_access_enabled=True)
    soft_delete_policy = SimpleNamespace(retention_duration_seconds=0)

    def reload(self, timeout):
        pass

    def __init__(self):
        self.objects, self.signed, self.counter, self.fail_deletes = {}, [], 0, False

    def blob(self, name, generation=None):
        return FakeBlob(self, name, generation)

    def list_blobs(self, prefix="", versions=False, timeout=None, max_results=None):
        found = [item for name, item in sorted(self.objects.items()) if name.startswith(prefix)]
        return iter(found[:max_results] if max_results else found)

    def put(self, name, data, content_type):
        """What an operator's signed PUT would have stored."""
        self.blob(name).upload_from_file(io.BytesIO(data), content_type=content_type, if_generation_match=0)

    def names(self, prefix="wrapped/"):
        return sorted(name for name in self.objects if name.startswith(prefix))


# ------------------------------------------------------------ a fake media-intel

MI_BASE = "https://media-intel.example.test"
MI_FILES = "https://files.media-intel.example.test"
MI_WORKSPACE = "00000000-0000-4000-8000-00000000ws01"
PERSON_A = "aaaaaaaa-0000-4000-8000-000000000001"
PERSON_B = "aaaaaaaa-0000-4000-8000-000000000002"
ASSETS = [f"bbbbbbbb-0000-4000-8000-00000000000{n}" for n in range(1, 5)]
MI_SETTINGS = dict(
    MEDIA_INTEL_BASE_URL=MI_BASE, MEDIA_INTEL_WORKSPACE_ID=MI_WORKSPACE, MEDIA_INTEL_ACCESS_TOKEN="mi_pat_test",
    MEDIA_INTEL_TIMEOUT_SECONDS=5,
    DEFAULT_BACKEND_URL="https://api.example.test",
    COMMUNITY_CHAT_WRAPPED_AU_ORIGINS=f"https://api.example.test,{MI_BASE},{MI_FILES}",
    COMMUNITY_CHAT_WRAPPED_AU_WORKSPACE=MI_WORKSPACE,
    COMMUNITY_CHAT_WRAPPED_AU_BUCKET="wrapped.test",
)


class FakeResponse:
    def __init__(self, status_code=200, body=None, content=b"", content_type="application/json"):
        self.status_code = status_code
        self._body, self.content = body, content
        self.headers = {"Content-Type": content_type}
        if content:
            self.headers["Content-Length"] = str(len(content))
        self.text = json.dumps(body) if body is not None else ""

    def json(self):
        if self._body is None:
            raise ValueError("no JSON")
        return self._body

    def iter_content(self, size):
        for start in range(0, len(self.content), size):
            yield self.content[start:start + size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeMediaIntel:
    """media-intel's four show tools and the face-query upload, as specs/036 describes them. Labelled fake.

    ``outcome`` decides what the next photo gives: "confirm" (one strong and
    one possible candidate), "needs_photo" (no face), "no_match", "weak"
    (``needs_admin`` with ``weak_match``) or "refuse". Tests move a show on
    with ``advance``. Every tool call is kept in ``calls``.

    A tool named in ``lose_answer`` does its work and then times out, as when
    media-intel acts on a call but its answer never arrives. Links live
    ``LINK_SECONDS`` on the fake's own clock, ``now``; downloading a video
    moves the clock on by ``video_seconds``. Every file read is kept in
    ``reads`` as (key, "range" or "whole").
    """

    LINK_SECONDS = 60

    def __init__(self):
        self.calls, self.queries, self.shows, self.files = [], {}, {}, {}
        self.outcome, self.down, self.counter = "confirm", False, 0
        self.queue_position = 2
        self.lose_answer, self.now, self.video_seconds = set(), 0.0, 0.0
        self.reads = []
        # How the file server answers a ranged read: by default like an object store (206 with the total);
        # ``ignore_range`` sends the whole file instead, and ``served_sizes`` overrides the size it reports.
        self.ignore_range, self.served_sizes = False, {}
        # The people route's tools: nobody is tagged and no Wrapped cut exists until a test adds them.
        self.people, self.wrapped, self.renders = [], [], {}

    # --- what the client sees
    def post(self, url, json=None, headers=None, timeout=None, allow_redirects=True):
        assert url == f"{MI_BASE}/api/mcp" and headers["Authorization"] == "Bearer mi_pat_test"
        assert allow_redirects is False
        if self.down:
            raise ConnectionError_()
        params = json["params"]
        arguments = dict(params["arguments"])
        assert arguments.pop("workspace_id") == MI_WORKSPACE
        self.calls.append((params["name"], arguments))
        try:
            content = getattr(self, "tool_" + params["name"])(**arguments)
        except Refused as refusal:
            return FakeResponse(body={"jsonrpc": "2.0", "id": json["id"], "result": {
                "content": [{"type": "text", "text": str(refusal)}], "isError": True}})
        if params["name"] in self.lose_answer:
            self.lose_answer.discard(params["name"])
            raise Timeout_()
        return FakeResponse(body={"jsonrpc": "2.0", "id": json["id"], "result": {
            "content": [{"type": "text", "text": "{}"}], "structuredContent": content, "isError": False}})

    def put(self, url, data=None, headers=None, timeout=None, allow_redirects=True):
        assert allow_redirects is False
        query_id = url.split("/face-queries/")[1].split("?")[0]
        if query_id not in self.queries or self.queries[query_id] is not None:
            return FakeResponse(409, {"error": "gone"})
        assert data and headers["Content-Type"] == "image/jpeg"
        self.queries[query_id] = "matched"
        return FakeResponse(200, {"camera_data_discarded": True, "query_id": query_id})

    def get(self, url, stream=False, timeout=None, allow_redirects=True, headers=None):
        assert allow_redirects is False
        key, _, query = url.partition("?")
        key = key.removeprefix(MI_FILES + "/")
        issued = float(query.removeprefix("issued="))
        if key not in self.files or self.now - issued > self.LINK_SECONDS:
            return FakeResponse(403, {"error": "expired"})
        data, content_type = self.files[key]
        total = self.served_sizes.get(key, len(data))
        if headers and "Range" in headers and not self.ignore_range:
            last = int(headers["Range"].removeprefix("bytes=0-"))
            self.reads.append((key, "range"))
            part = FakeResponse(206, content=data[:last + 1], content_type=content_type)
            part.headers["Content-Range"] = f"bytes 0-{len(part.content) - 1}/{total}"
            return part
        if headers and "Range" in headers:
            self.reads.append((key, "range ignored"))
            whole = FakeResponse(200, content=data, content_type=content_type)
            whole.headers["Content-Length"] = str(total)
            return whole
        self.reads.append((key, "whole"))
        if content_type == "video/mp4":
            self.now += self.video_seconds
        return FakeResponse(200, content=data, content_type=content_type)

    # --- the tools
    def _id(self):
        self.counter += 1
        return f"cccccccc-0000-4000-8000-{self.counter:012d}"

    def _link(self, key, data, content_type="image/jpeg"):
        self.files[key] = (data, content_type)
        return f"{MI_FILES}/{key}?issued={self.now}"

    def tool_find_person_by_photo(self, query_id=None):
        assert query_id is None, "the backend never asks the lookup about a show's photo"
        query = self._id()
        self.queries[query] = None
        return {"privacy": "au-ephemeral-v1", "query_id": query, "upload_url": f"{MI_BASE}/api/mcp/face-queries/{query}?t=ticket",
                "accepts": ["image/jpeg", "image/png"], "max_bytes": 16 * 1024 * 1024, "expires_in_secs": 600}

    def tool_start_wrapped_show(self, query_id, show_id=None, **fields):
        if self.queries.get(query_id) is None:
            raise Refused("The photo hasn't arrived yet.")
        self.queries.pop(query_id)
        if self.outcome == "refuse":
            raise Refused("Shows can't start yet: no show pack.")
        photo_expires_at = fields.pop("photo_expires_at", None)
        if show_id is None:
            assert "photo_consent" in fields
            show_id = self._id()
            self.shows[show_id] = {"fields": fields, "photos_tried": 0, "removed": [], "people": [], "plan": None}
        else:
            assert not fields, "another photo changes nothing else about the show"
        show = self.shows.get(show_id)
        if show is None:
            raise Refused("No such show in this workspace.")
        show["photo_expires_at"] = photo_expires_at
        show["photos_tried"] += 1
        show["state"], show["reason"] = {
            "confirm": ("confirm", None), "needs_photo": ("needs_photo", "no_face"),
            "no_match": ("needs_photo", "no_match"), "weak": ("needs_admin", "weak_match"),
        }[self.outcome]
        return self.view(show_id)

    def tool_get_wrapped_show(self, show_id):
        if show_id not in self.shows:
            raise Refused("No such show in this workspace.")
        return self.view(show_id)

    def tool_confirm_wrapped_show(self, show_id, person_ids=None, remove_asset_ids=(), restore_asset_ids=(),
                                  start=False, stock_character=False, max_cost_usd=None):
        show = self.shows.get(show_id)
        if show is None:
            raise Refused("No such show in this workspace.")
        if show["state"] not in ("confirm", "review"):
            raise Refused("This show isn't waiting for the person.")
        if person_ids is not None:
            if not set(person_ids) <= {PERSON_A, PERSON_B}:
                raise Refused("Only the candidates can be chosen.")
            show["people"] = list(person_ids)
            show["plan"] = list(ASSETS)
        if show["plan"] is None:
            raise Refused("Choose people first.")
        show["removed"] = sorted((set(show["removed"]) | set(remove_asset_ids)) - set(restore_asset_ids))
        show["state"] = "review"
        if start:
            if show["fields"]["photo_consent"] and not stock_character and max_cost_usd is None:
                return {"started": False, "estimate_usd": 1.48, "left": 18.5, "message": "Not started.",
                        "show_id": show_id}
            if max_cost_usd is not None:
                assert max_cost_usd == 1.48, "never more than media-intel's own estimate"
            show["state"] = "queued"
            show["character"] = "pending" if show["fields"]["photo_consent"] and not stock_character else "stock"
        return self.view(show_id)

    def tool_withdraw_wrapped_show(self, show_id=None, external_ref=None):
        assert (show_id is None) != (external_ref is None), "one show, or every show for one reference"
        if external_ref is not None:
            # The contract media-intel adds before the rollout flag is turned on.
            gone = [key for key, show in self.shows.items() if show["fields"].get("external_ref") == external_ref]
            for key in gone:
                del self.shows[key]
            # media-intel's answer (crates/api/src/mcp/show.rs): whether any went, and how many.
            return {"withdrawn": bool(gone), "withdrawn_count": len(gone), "show_ids": gone,
                    "external_ref": external_ref}
        if show_id not in self.shows:
            raise Refused("No such show in this workspace.")
        del self.shows[show_id]
        return {"withdrawn": True, "show_id": show_id}

    def tool_list_people(self):
        return {"people": self.people}

    def tool_list_wrapped(self):
        return {"wrapped": self.wrapped}

    def tool_start_render(self, cut_id, preset):
        """A render already done for the cut's version is handed back, as media-intel does."""
        render = self.renders.setdefault(cut_id, {"id": self._id(), "state": "done"})
        return {"id": render["id"], "cut_id": cut_id, "preset": preset, "state": render["state"], "is_current": True}

    def tool_get_render(self, cut_id, render_id):
        render = self.renders.get(cut_id)
        if render is None or render["id"] != render_id:
            raise Refused("No such render.")
        answer = {"id": render_id, "cut_id": cut_id, "preset": "full", "state": render["state"], "is_current": True}
        if render["state"] == "done":
            answer.update(size_bytes=len(MP4), width=1080, height=1920,
                          download={"url": self._link(f"render-{render_id}.mp4", MP4, "video/mp4")})
        return answer

    def tool_delete_wrapped(self, wrapped_id=None, clear_name=None):
        """media-intel's ``delete_wrapped`` as the shared contract describes it: the Wrapped's cut and render go,
        a name is cleared only while it is unchanged, and an unknown Wrapped is ``already_gone``. With only
        ``clear_name`` nothing is deleted; with neither it is an error."""
        if wrapped_id is None and clear_name is None:
            raise Refused("Give wrapped_id, clear_name or both.")
        found = [entry for entry in self.wrapped if wrapped_id is not None and entry["wrapped_id"] == wrapped_id]
        self.wrapped[:] = [entry for entry in self.wrapped if entry["wrapped_id"] != wrapped_id]
        for entry in found:
            self.renders.pop(entry["cut_id"], None)
        cleared, kept = False, None
        if clear_name:
            person = next((p for p in self.people if p["person_id"] == clear_name["person_id"]), None)
            if person is None:
                kept = "not_found"
            elif person["name"] == clear_name["name"]:
                person.update(name="Unknown person 99", named=False)
                cleared = True
            else:
                kept = "renamed"
        return {"deleted": True, "wrapped_id": wrapped_id, "already_gone": not found, "cut_deleted": bool(found),
                "renders_queued_for_removal": len(found), "assets_removed": 2 * len(found),
                "name_cleared": cleared, "name_kept_reason": kept}

    def tag(self, person_id, name, cut_id=None):
        """Name a person in People, with a Wrapped cut made for them when ``cut_id`` is given."""
        self.people.append({"person_id": person_id, "name": name, "named": True})
        if cut_id:
            self.wrapped.append({"wrapped_id": self._id(), "cut_id": cut_id, "person_id": person_id,
                                 "person_name": name, "cut_name": f"{name} - MLAI Wrapped 2026",
                                 "created_at": "2026-12-21T10:46:06Z"})

    def tools(self):
        return [tool for tool, _ in self.calls]

    def shows_for(self, external_ref):
        return [key for key, show in self.shows.items() if show["fields"].get("external_ref") == external_ref]

    # --- moving a show on, as the media-intel worker would
    def advance(self, show_id, state, **extra):
        self.shows[show_id].update(state=state, **extra)

    def view(self, show_id):
        show = self.shows[show_id]
        state = show["state"]
        consent = show["fields"].get("photo_consent", False)
        view = {"show_id": show_id, "state": state, "photo_consent": consent, "fake": True,
                "character": {"source": show.get("character", "pending" if consent else "stock")}}
        if state == "needs_photo":
            view.update(reason=show["reason"], photos_left=max(0, 5 - show["photos_tried"]))
        elif state == "confirm":
            view["candidates"] = [
                {"person_id": PERSON_A, "name": "Unknown person 01", "band": "strong", "chosen": False,
                 "faces": [{"asset_id": ASSETS[0], "url": self._link(f"face-{PERSON_A}-0", photo(size=(96, 96)))},
                           {"asset_id": ASSETS[1], "url": self._link(f"face-{PERSON_A}-1", photo(size=(96, 96)))}]},
                {"person_id": PERSON_B, "name": "Sam", "band": "possible", "chosen": False,
                 "faces": [{"asset_id": ASSETS[2], "url": self._link(f"face-{PERSON_B}-0", photo(size=(96, 96)))}]},
            ]
        elif state == "needs_admin":
            view["reason"] = show["reason"]
        elif state == "review":
            kept = [asset for asset in show["plan"] if asset not in show["removed"]]
            view.update(people=show["people"], removed_asset_ids=show["removed"], photos=len(kept), events=[
                {"title": "Hack Night", "date": "2026-03",
                 "photos": [{"asset_id": a, "shot": "solo" if i == 0 else "group",
                             "url": self._link(f"photo-{a}", photo(size=(160, 120)))} for i, a in enumerate(kept)]},
            ])
        elif state in ("queued", "making"):
            if state == "making":
                view["stage"] = show.get("stage", "rendering")
            if state == "queued" or show.get("retrying"):
                view["queue"] = {"position": self.queue_position, "ahead": self.queue_position - 1,
                                 "estimated_start_secs": 600, "estimated_ready_secs": 1200,
                                 "based_on": "about ten minutes a show: none has been made here yet"}
        elif state == "ready":
            view.update(video_url=self._link(f"show-{show_id}.mp4", show.get("video", MP4), "video/mp4"),
                        poster_url=self._link(f"show-{show_id}.jpg", show.get("poster", poster())),
                        duration_ms=48000, video_bytes=len(show.get("video", MP4)))
        elif state == "failed":
            view["reason"] = show.get("reason", "render_failed")
        return view

    def patches(self, module):
        """The patches that route ``module.requests`` here."""
        return [patch.object(module.requests, name, side_effect=getattr(self, name)) for name in ("post", "put", "get")]


class Refused(Exception):
    """A tool error: media-intel read the call and said no."""


def ConnectionError_():
    import requests

    return requests.ConnectionError("down")


def Timeout_():
    import requests

    return requests.ReadTimeout("no answer in time")



def seed_operator(user, data):
    """Seed a legacy request for operator, share and withdrawal regression tests only."""
    from datetime import timedelta
    from django.utils import timezone
    from rest_framework.response import Response
    from community_chat import wrapped, wrapped_views

    try:
        row = wrapped.current(user)
        if not wrapped.available(user, row):
            raise wrapped._unavailable()
        if data["consent_version"] != wrapped.CONSENT_VERSION:
            raise wrapped.WrappedError("consent_version_changed", "Updated", 409, consent=wrapped.CONSENT)
        if data.get("consent_photo_match") != "true":
            raise wrapped.WrappedError("consent_required", "Missing")
        wrapped._check_startable(row)
        raw, mime = photo(), "image/jpeg"
        if row is None or row.state == "withdrawn":
            row = wrapped.WrappedRequest(user=user, year=wrapped.year())
        fresh = not row.attempts or row.state == "failed"
        folder = wrapped.store.selfie_prefix(row.pk, str(row.attempts))
        wrapped._schedule(folder, wrapped.ORPHAN_DELAY)
        ref = wrapped.store.put(folder + "photo", io.BytesIO(raw), mime)
        row.selfie = {**ref, "size_bytes": len(raw), "content_type": mime}
        row.selfie_expires_at = timezone.now() + timedelta(hours=24)
        row.attempts = 1 if fresh else row.attempts + int(row.failure_code != "photo_expired")
        if fresh:
            row.snapshot_at = None
        row.display_name = wrapped.display_name(user)
        row.state, row.alert_due = "queued", "new" if fresh else "photo"
        row.failure_message = row.failure_code = ""
        row.character = data.get("consent_pixel_character") == "true"
        row.consent_version = "wrapped-2026-pilot-1"
        row.save()
        wrapped.WrappedCleanup.objects.filter(prefix=folder).delete()
        for purpose, granted in [(wrapped.PHOTO_MATCH, True), (wrapped.PIXEL_CHARACTER, row.character)]:
            wrapped._record_consent(user, purpose, granted, "mlai-chat-desktop")
        wrapped._event(row, "started" if fresh else "photo_sent", actor=user, platform="macos", character=row.character)
        if row.snapshot_at is None:
            wrapped.refresh_snapshot(row.pk)
        wrapped.deliver_alert(row.pk)
        row.refresh_from_db()
        return Response(wrapped.status(user, row), status=201, headers={"Cache-Control": "no-store"})
    except wrapped.WrappedError as error:
        return wrapped_views._answer(error)
    except Exception as error:
        failure = wrapped_views._storage_failure(error)
        if failure is None:
            raise
        return failure


# ------------------------------------------------- the retired show-route start

# New requests are made from the member's tagged person (``wrapped_people``) since #1746. Shows started before
# then are still followed, delivered and withdrawn by ``wrapped_media_intel``, so ``WrappedMediaIntelTests`` starts
# its requests the way ``wrapped.start`` did until then (community_chat/wrapped.py at 83126499) and patches it in.

def show_route_start(user, *, capture, photo, consent_version, photo_match, client_id="", platform="", gate=None):
    """``wrapped.start`` before #1746: match once in memory, then start a media-intel show."""
    from community_chat import wrapped, wrapped_capture
    from community_chat.wrapped_models import UNCONFIRMED_START

    gate = gate or wrapped_capture
    if consent_version != getattr(gate, "CONSENT_VERSION", wrapped.CONSENT_VERSION) or photo_match is not True:
        raise wrapped._invalid()
    if not wrapped.maker.enabled() or not gate.eligible(user):
        raise wrapped._unavailable()
    previous = wrapped.current(user)
    wrapped._check_startable(previous)
    gate.authorise_commit(user, previous, capture)
    if previous and not wrapped.maker.same_destination(previous):
        raise wrapped._unavailable()
    if previous and previous.state != wrapped.State.WITHDRAWN and wrapped.maker._withdrawing(previous):
        raise wrapped.WrappedError("restart_required", "Your earlier request is still being deleted.", 409)
    try:
        query = wrapped.maker.match_once(photo)
    finally:
        photo.close()

    # The matcher has acknowledged disposal before we get here.
    # A cancellation or new grant during matching wins.
    with wrapped.transaction.atomic():
        wrapped._lock_user(user)
        row = wrapped.current(user, lock=True)
        wrapped._check_startable(row)
        gate.authorise_commit(user, row, capture)
        if row is None or row.state == wrapped.State.WITHDRAWN:
            row = wrapped.WrappedRequest(user_id=user.pk, year=wrapped.year())
        elif (row.consent_version not in wrapped.AUTOMATIC_VERSIONS or row.maker != wrapped.MEDIA_INTEL
              or row.selfie or wrapped.maker._withdrawing(row)):
            raise wrapped.WrappedError(
                "restart_required", "Delete the earlier request or wait for cleanup, then start again.", 409)
        now = wrapped.timezone.now()
        if not row.snapshot_at or row.state == wrapped.State.FAILED:
            row.stats, row.badges = wrapped.member_snapshot(user, wrapped.year(), now)
            row.snapshot_at = now
        row.attempts = 1 if row.state == wrapped.State.FAILED else row.attempts + 1
        row.display_name, row.consent_version = wrapped.display_name(user), consent_version
        row.state, row.maker, row.character = wrapped.State.MATCHING, wrapped.MEDIA_INTEL, False
        row.failure_code = row.failure_message = row.alert_due = ""
        # If the process stops after starting the show but before recording its
        # ID, the worker can still retire it using this request's reference.
        if not wrapped.maker.same_destination(row):
            raise wrapped._unavailable()
        row.show = {"destination": wrapped.maker.mi.destination()}
        if not row.show_id:
            row.show[UNCONFIRMED_START] = True
        row.sync_after = now + wrapped.maker.RETRY
        row.save()
        source = client_id or platform or "mlai_chat"
        wrapped._record_consent(user, wrapped.PHOTO_MATCH, True, source, consent_version)
        wrapped._record_consent(user, wrapped.PIXEL_CHARACTER, False, source, consent_version)
        wrapped._event(row, "started" if row.attempts == 1 else "photo_sent", actor=user, platform=platform,
                       attempt=row.attempts, consent_version=consent_version, **getattr(gate, "EVENT_DETAIL", {}))
        wrapped._event(row, "disposal_acknowledged", attempt=row.attempts)
    wrapped.maker.begin(row.pk, query)
    return row


