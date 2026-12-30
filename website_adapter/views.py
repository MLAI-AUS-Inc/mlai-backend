"""The addresses Content Factory's worker calls. ``content-factory/backend/site_jobs/client.py`` is the other side."""
from __future__ import annotations

from typing import Any, Mapping

from rest_framework.parsers import BaseParser
from rest_framework.response import Response
from rest_framework.utils import json
from rest_framework.views import APIView

from content_factory.website_models import WebsiteConnection
from core.permissions import HasRooApiKey

from . import access, authority, changes, destination, files, inventory, legacy_host, older, queue
from .models import WebsiteChange, WebsiteJob

_MOST_BYTES = 48 * 1024 * 1024


class _Large(BaseParser):
    """JSON that may be larger than what the rest of this backend takes: the unfinished work on a website, or its files.
    The key is checked before any of it is read."""

    media_type = "application/json"

    def parse(self, stream, media_type=None, parser_context=None):
        body = stream.read(_MOST_BYTES + 1)
        if len(body) > _MOST_BYTES:
            raise changes.NotAllowed("This answer is too large")
        try:
            return json.loads(body, parse_constant=json.strict_constant)
        except ValueError:
            raise changes.NotAllowed("This is not JSON") from None


class _Worker(APIView):
    """Only our own service may call these, with its key."""

    authentication_classes = ()
    permission_classes = (HasRooApiKey,)
    throttle_classes = ()
    parser_classes = (_Large,)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not isinstance(request.data, Mapping) or not isinstance(request.data.get("worker"), str) or not 0 < len(request.data["worker"]) <= 100:
            raise changes.NotAllowed("Say who you are")
        self.said, self.worker = _plain(dict(request.data)), request.data["worker"]

    def handle_exception(self, exc):
        if isinstance(exc, queue.Lost):
            return Response({"detail": "This job is not yours."}, status=409)
        if isinstance(exc, access.Unavailable):
            return Response({"detail": str(exc)}, status=503)
        if isinstance(exc, changes.NotAllowed):
            return Response({"detail": str(exc)}, status=400)
        return super().handle_exception(exc)


def _plain(value: Any) -> Any:
    """The same, without the few characters a database can't hold. A program's output may have them."""
    if isinstance(value, str):
        return value if value.isascii() and "\0" not in value else value.encode("utf-8", "replace").decode().replace("\0", "")
    if isinstance(value, dict):
        return {_plain(name): _plain(each) for name, each in value.items()}
    return [_plain(each) for each in value] if isinstance(value, list) else value


def _rows(value: Any) -> list:
    if not isinstance(value or [], list) or not all(isinstance(each, dict) for each in value or []):
        raise changes.NotAllowed("Send changes as a list of rows")
    return value or []


class ClaimView(_Worker):
    """The next piece of work, or 204 when there is none."""

    def post(self, request):
        kinds = self.said.get("kinds")
        if not isinstance(kinds, list) or not kinds or not set(map(str, kinds)) <= set(WebsiteJob.KINDS):
            raise changes.NotAllowed("Say which kinds of work you do")
        capabilities = self.said.get("capabilities", [])
        if not isinstance(capabilities, list) or len(capabilities) > 32 or not all(
                isinstance(name, str) and 0 < len(name) <= 64 for name in capabilities):
            raise changes.NotAllowed("Send worker capabilities as a list of names")
        job = queue.claim(self.worker, kinds, capabilities=capabilities)
        return Response({"job": job}) if job else Response(status=204)


class BeatView(_Worker):
    """The worker is still there. Its answer says whether to go on."""

    def post(self, request, job_id):
        saved, setup = self.said.get("saved"), self.said.get("setup")
        if not isinstance(saved or {}, dict) or not isinstance(setup or {}, dict):
            raise changes.NotAllowed("Send what to keep, and what was learnt, as an object")
        return Response({"go_on": queue.beat(job_id, self.worker, step=str(self.said.get("step") or ""), saved=saved, setup=setup,
                                             changes=_rows(self.said.get("changes")))})


class ContentsView(_Worker):
    """The files of older changes, which a claim leaves out."""

    def post(self, request, job_id):
        job, ids = queue.held(job_id, self.worker), self.said.get("ids")
        if legacy_host.MARK in job.request and ids != [job.request["setup"]]:
            raise queue.Lost
        if not isinstance(ids, list) or not ids:
            raise changes.NotAllowed("Say which changes")
        rows = WebsiteChange.objects.filter(connection_id=job.connection_id, pk__in=[changes.name_of(each) for each in ids])
        return Response({"contents": {str(row.pk): changes.sent(row, contents=True)["contents"] for row in rows}})


class TokenView(_Worker):
    """A key to this one repository. When the founder took it away, the answer says so and the job tells them."""

    def post(self, request, job_id):
        write = self.said.get("write") is True
        job = queue.held(job_id, self.worker, write=write)
        if job.stop:
            raise queue.Lost
        revisions = {"target_revision": self.said.get("target_revision"), "directory_revision": self.said.get("directory_revision")}
        withdrawing = job.kind in (WebsiteJob.REMOVE, WebsiteJob.DISCONNECT) and "withdrawal_v1" in job.request
        if withdrawing:
            revisions = {"withdrawal_revision": self.said.get("withdrawal_revision")}
        protected = authority.protected(job.connection) and job.kind in (WebsiteJob.CONNECT, WebsiteJob.CHECK, WebsiteJob.PUBLISH)
        if (not job.connection.installation_id or
                job.connection.state in (WebsiteConnection.State.REVOKED, WebsiteConnection.State.DISCONNECTED)):
            return Response({"problem": "reconnect_github", "words": "Reconnect GitHub to restore access.", "link": ""})
        if write and not queue.may_write(job, **revisions):
            if withdrawing:
                return Response({"problem": "scope_changed", "words": "Review the affected pages again."})
            return Response({"problem": "needs_a_person", "words": "The website, layout or publishing access changed."})
        try:
            if protected and write and not inventory.revalidate(job.connection):
                return Response({"problem": "reconnect_github", "words": "Check GitHub access before publishing."})
            if legacy_host.MARK in job.request:
                if write or not legacy_host.current(job):
                    raise queue.Lost
            elif protected and not write and queue.THERE_AGAIN not in job.about:
                from .models import WebsiteSetup
                setup = WebsiteSetup.objects.filter(pk=job.connection_id).defer("look").first()
                if job.stop or not destination.eligible(job, job.connection, setup):
                    raise queue.Lost
            key = access.key_for(job.connection, write=write, workflows=older.may_have_checks(job))
            if write and not queue.may_write(queue.held(job_id, self.worker, write=True), **revisions):
                raise queue.Lost
        except access.NoAccess as why:
            return Response({"problem": "reconnect_github", "words": str(why), "link": ""})
        return Response({"token": key.token, "seconds": key.seconds, "workflows": key.workflows,
                         **(revisions if write and (protected or withdrawing) else {})})


class FilesView(_Worker):
    """One picture for a founder to look at, or with ``page`` one page of their website to open."""

    def post(self, request, job_id):
        job, name, jpeg, page = queue.held(job_id, self.worker), *(str(self.said.get(each) or "") for each in ("name", "jpeg", "page"))
        if legacy_host.MARK in job.request:
            raise queue.Lost
        return Response(files.keep(job, name, jpeg=jpeg, page=page))


class FinishView(_Worker):
    """How a turn at a job ended."""

    def post(self, request, job_id):
        for name in ("result", "saved", "setup"):
            if not isinstance(self.said.get(name) or {}, dict):
                raise changes.NotAllowed(f"Send {name} as an object")
        _rows(self.said.get("changes"))
        queue.finish(job_id, self.worker, self.said)
        return Response({})
