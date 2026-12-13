"""Pure unittest tests. No Django setup, migrations, database, network or real credentials."""

import dataclasses
import hashlib
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

from coincurve import PrivateKey

from integrations.services.chat_projects import relay
from integrations.services.chat_projects.binding import Binding, References, ReviewRequired, decoded, encoded
from integrations.services.chat_projects.consumers import bind_studio_rows, managed_rooms, project_preview
from integrations.services.chat_projects.pilot import Pilot, write_private
from integrations.services.chat_projects.snapshot import read_snapshot, replay


def uid():
    return str(uuid4())


def public(key):
    return key.public_key_xonly.format().hex()


class ProjectsTrialTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.env = patch.dict(os.environ, MLAI_CHAT_PROJECTS_PILOT="1", MLAI_CHAT_PROJECTS_TRIAL_WRITES="1")
        self.env.start()
        self.addCleanup(self.env.stop)
        self.team, self.community, self.project, self.item = uid(), uid(), uid(), uid()
        self.project_external, self.item_external, self.state = uid(), uid(), uid()
        self.device, self.relay = PrivateKey(), PrivateKey()
        self.root = hashlib.sha256(os.urandom(32)).hexdigest()
        self.rows = [
            dict(community_id=self.community, channel_id=self.team, source=source,
                 entity=kind, entity_id=native, external_id=external)
            for source, kind, native, external in (
                ("linear", "item", self.item, self.item_external),
                ("plane", "item", self.item, uid()),
                ("linear", "project", self.project, self.project_external),
                ("plane", "project", self.project, uid()),
            )
        ]
        self.binding = Binding(
            organization="sandbox", actor="tester", community_id=self.community, channel_id=self.team,
            device=public(self.device), relay=public(self.relay), expires_at=int(time.time()) + 300,
            refs_sha256=hashlib.sha256(encoded(self.rows)).hexdigest(),
            scopes=("read", "write", "pulse", "studio", "memory", "roo", "replay"),
        )
        self.refs = References(self.binding, encoded(self.rows))
        self.paths = dict(binding_path=self.directory / "binding.json", refs_path=self.directory / "refs.json",
                          key_path=self.directory / "key.hex")
        write_private(self.paths["binding_path"], dataclasses.asdict(self.binding))
        write_private(self.paths["refs_path"], self.rows)
        self.paths["key_path"].write_text(self.device.secret.hex())
        self.paths["key_path"].chmod(0o600)
        self.client = relay.Relay(self.binding, self.device)
        self.team_row = dict(id=self.team, version=1, sizes_enabled=True,
                             states=[dict(id=self.state, name="Started", type="started")])
        self.project_row = dict(id=self.project, version=1, name="Test", archived_at=None)
        self.item_row = dict(id=self.item, version=1, key="TASK-1", title="Synthetic",
                             state=self.state, priority=1, due_date=None, description="Work",
                             labels=[], size="S", project=self.project, archived_at=None,
                             deleted_at=None, updated_at=10, aliases=["OLD-1"])
        self.state_events = [self.address(39100, self.team_row), self.address(39101, self.project_row),
                             self.address(39102, self.item_row)]
        self.changes = [self.history()]
        self.updates = []

    def address(self, kind, body, *, key=None, tags=None):
        return relay.sign(key or self.relay, kind, [
            ["h", self.team], ["d", body["id"]], ["v", str(body["version"])],
            *([["root", self.root]] if kind == 39102 else []), *(tags or []),
        ], encoded(body).decode(), created_at=20)

    def history(self, *, version=1, command=None, item=None, at=10):
        return relay.sign(self.relay, 44009, [
            ["h", self.team], ["e", self.root], ["item", item or self.item], ["v", str(version)],
            ["by", public(self.device)], ["source", "chat"],
        ], encoded(dict(version=version, committed_at=at, command=command or self.root,
                        changes=[dict(field="title", old=None, new="Synthetic")])).decode(), created_at=at)

    def query(self, path, data):
        self.assertEqual(path, "/query")
        query = data[0]
        self.assertEqual(query["#h"], [self.team])
        if query["kinds"] != [44007]:
            self.assertEqual(query["authors"], [public(self.relay)])
        rows = {44007: self.updates, 44009: self.changes}.get(query["kinds"][0], self.state_events)
        return sorted(rows, key=lambda event: (-event["created_at"], event["id"]))

    def snapshot(self):
        with patch.object(self.client, "_post", side_effect=self.query):
            return read_snapshot(self.client, self.refs)

    def pilot(self, **kwargs):
        return Pilot(**{**self.paths, "organization": "sandbox", "actor": "tester", **kwargs})

    def test_no_implicit_enablement_or_cross_actor_access(self):
        with patch.dict(os.environ, {"MLAI_CHAT_PROJECTS_PILOT": ""}):
            self.assertRaises(ReviewRequired, self.pilot)
        self.assertRaises(ReviewRequired, self.pilot, actor="other")
        self.assertRaises(ReviewRequired, self.pilot, organization="other")
        self.paths["key_path"].write_text(PrivateKey().secret.hex())
        self.assertRaises(ReviewRequired, self.pilot)
        self.paths["key_path"].chmod(0o644)
        self.assertRaises(ReviewRequired, self.pilot)
        self.assertRaises(ReviewRequired, dataclasses.replace(self.binding, expires_at=1).check,
                          "sandbox", "tester")

    def test_no_writes_or_exports_by_default_and_recheck_on_revocation(self):
        pilot = self.pilot()
        with patch.dict(os.environ, {"MLAI_CHAT_PROJECTS_TRIAL_WRITES": ""}):
            self.assertRaises(ReviewRequired, pilot.write, {})
        self.paths["binding_path"].write_bytes(encoded({**dataclasses.asdict(self.binding), "scopes": ["read"]}))
        self.assertRaises(ReviewRequired, pilot.inventory)
        self.assertRaises(ReviewRequired, self.pilot().preview, "studio", "linear", self.project_external)
        self.assertRaises(ReviewRequired, self.pilot().replay)

    def test_pin_and_many_to_many_reference_safety(self):
        self.assertEqual(self.refs.resolve("linear", "item", self.item_external), self.item)
        self.assertEqual(len(self.refs.originals("item", self.item)), 2)
        self.assertRaises(ReviewRequired, self.refs.resolve, "plane", "item", self.item_external)
        self.assertRaises(ReviewRequired, self.refs.resolve, "linear", "project", self.item_external)
        self.assertRaises(ReviewRequired, References, self.binding, encoded(self.rows) + b" ")
        for extra in [dict(channel_id=uid()), dict(community_id=uid()), {}, dict(entity_id=uid())]:
            data = encoded(self.rows + [{**self.rows[0], **extra}])
            binding = dataclasses.replace(self.binding, refs_sha256=hashlib.sha256(data).hexdigest())
            with self.assertRaises(ReviewRequired):
                References(binding, data).check()
        self.assertRaises(ReviewRequired, decoded, b'{"channel_id":1,"channel_id":2}')

    def test_untrusted_relay_signatures_tags_and_roots_rejected(self):
        event = self.state_events[-1]
        for invalid in [
            {**event, "content": "private tampered data"},
            self.address(39102, self.item_row, key=PrivateKey()),
            self.address(39102, self.item_row, tags=[["h", uid()]]),
            self.address(39102, self.item_row, tags=[["v", "2"]]),
        ]:
            self.state_events[-1] = invalid
            with self.assertRaises(ReviewRequired) as error:
                self.snapshot()
            self.assertNotIn("private", str(error.exception))
        self.state_events[-1] = event
        self.root = "a" * 64
        self.changes = [self.history()]
        self.assertRaises(ReviewRequired, self.snapshot)

    def test_consistent_read_refuses_a_concurrent_change(self):
        first = self.query("/query", [{"kinds": [39100], "#h": [self.team], "authors": [public(self.relay)]}])
        self.state_events[-1] = self.address(39102, {**self.item_row, "title": "Different", "version": 2})
        last = sorted(self.state_events, key=lambda record: record["id"])
        with patch.object(self.client, "_post", side_effect=[first, self.changes, [], last]):
            self.assertRaises(ReviewRequired, read_snapshot, self.client, self.refs)

    def test_relay_only_attributes_original_update_and_history(self):
        source_id = uid()
        self.updates = [relay.sign(self.relay, 44007, [
            ["h", self.team], ["project", self.project], ["health", "on_track"],
            ["published", "5"], ["source", "plane"], ["by", public(self.device)],
            ["external_id", source_id],
        ], "Imported", created_at=11)]
        tags = [tag for tag in self.changes[0]["tags"] if tag[0] != "source"]
        self.changes = [relay.sign(self.relay, 44009, [
            *tags, ["source", "plane"], ["external_id", self.item_external],
        ], self.changes[0]["content"], created_at=12)]
        snapshot = self.snapshot()
        self.assertEqual(snapshot.updates[0]["published"], 5)
        self.assertEqual(snapshot.updates[0]["external_id"], source_id)
        self.assertEqual(snapshot.updates[0]["actor"], public(self.device))
        self.assertEqual(snapshot.changes[0]["external_id"], self.item_external)
        self.assertEqual(snapshot.changes[0]["committed_at"], 10)

    def test_history_gaps_and_duplicate_versions_refuse_replay(self):
        self.changes.clear()
        self.assertRaises(ReviewRequired, self.snapshot)
        self.changes = [self.history(), self.history(at=11)]
        self.assertRaises(ReviewRequired, self.snapshot)

    def test_replay_preserves_source_ids_is_scoped_and_accepts_backdated_events(self):
        snapshot = self.snapshot()
        first = replay(self.binding, snapshot)
        self.assertEqual(len(first["changes"][0]["references"]), 2)
        checkpoint = first["checkpoint"]
        self.assertEqual(replay(self.binding, snapshot, checkpoint)["changes"], [])
        self.state_events[-1] = self.address(39102, {**self.item_row, "version": 2})
        self.changes.append(self.history(at=1, version=2))
        second = replay(self.binding, self.snapshot(), checkpoint)
        self.assertEqual([row["version"] for row in second["changes"]], [2])
        self.assertRaises(ReviewRequired, replay, self.binding, snapshot, second["checkpoint"])
        self.assertRaises(ReviewRequired, replay, dataclasses.replace(self.binding, channel_id=uid()),
                          snapshot, checkpoint)

    def test_pulse_window_and_untrusted_attribution(self):
        self.updates = [relay.sign(self.device, 44007, [
            ["h", self.team], ["project", self.project], ["health", "on_track"],
            ["published", "5"], ["source", "plane"], ["by", public(self.relay)],
        ], "Update", created_at=11)]
        snapshot = self.snapshot()
        self.assertEqual(snapshot.updates[0]["source"], "chat")
        self.assertEqual(snapshot.updates[0]["actor"], public(self.device))
        result = project_preview(snapshot, self.project, "pulse", start=10, end=11)
        self.assertEqual(len(result["issues"]), 1)
        self.assertFalse(result["updates"])
        self.assertFalse(project_preview(snapshot, self.project, "memory")["indexable"])
        self.assertEqual(project_preview(snapshot, self.project, "roo")["issues"][0]["aliases"], ["OLD-1"])
        self.assertRaises(ReviewRequired, project_preview, snapshot, uid(), "pulse", start=10, end=11)

    def test_studio_binds_original_uuids_and_never_derives_hours_from_size(self):
        snapshot = self.snapshot()
        row = dict(id=uid(), submission_source="linear", project_id=self.project_external,
                   builder_id=uid(), work_start="2026-10-15", work_end="2026-10-15", hour_units=1230000,
                   evidence_ids=[uid()], date_basis="work_date", description="test", allocation_note="",
                   invoice_id=uid())
        mapping = {row["id"]: self.item_external}
        result = bind_studio_rows(snapshot, self.project, [row], mapping)
        self.assertEqual(result, {"trial_hours": [row], "linear_ids": mapping})
        self.assertRaises(ReviewRequired, bind_studio_rows, snapshot, self.project, [row], {})
        self.assertRaises(ReviewRequired, bind_studio_rows, snapshot, self.project,
                          [{**row, "hour_units": 0}], mapping)
        self.assertRaises(ReviewRequired, bind_studio_rows, snapshot, self.project, [row, row], mapping)

    def test_discussion_identity_requires_a_private_one_to_one_match(self):
        snapshot = self.snapshot()
        room = dict(community=self.community, provider="linear", scope=uid(), visibility="private",
                    external_id=self.project_external, entity_id=uid(), channel_id=uid())
        mirror = {**room, "provider": "plane", "scope": uid(), "external_id": self.rows[3]["external_id"]}
        self.assertEqual(len(managed_rooms(snapshot, self.community, [room, mirror])["rooms"]), 1)
        for overwrite in (dict(channel_id=uid()), dict(entity_id=uid()), dict(community=uid()),
                          dict(visibility="public"), dict(channel_id=self.team)):
            self.assertRaises(ReviewRequired, managed_rooms, snapshot, self.community,
                              [room, {**mirror, **overwrite}])

    def test_cursor_for_many_events_in_same_second(self):
        rows = sorted(self.state_events, key=lambda record: record["id"])
        with patch.object(relay, "PAGE", 2), patch.object(self.client, "_post",
                                                         side_effect=[rows[:2], rows[2:]]) as post:
            self.assertEqual(list(self.client.events((39100, 39101, 39102))), rows)
            query = post.call_args.args[1][0]
            self.assertEqual((query["until"], query["before_id"]), (20, rows[1]["id"]))

    def test_signed_post_matches_exact_body_and_cannot_follow_redirect(self):
        import base64
        response = MagicMock(status_code=200)
        response.__enter__.return_value = response
        response.iter_content.return_value = [b"[]"]
        session = MagicMock()
        session.__enter__.return_value = session
        session.post.return_value = response
        with patch.object(relay.requests, "Session", return_value=session):
            self.assertEqual(list(self.client.events((39100,))), [])
            args, kwargs = session.post.call_args
            self.assertFalse(session.trust_env)
            self.assertFalse(kwargs["allow_redirects"])
            self.assertEqual(args[0], "http://127.0.0.1:55930/query")
            auth = decoded(base64.b64decode(kwargs["headers"]["Authorization"].split(" ")[1]))
            self.assertEqual(auth["kind"], 27235)
            self.assertEqual(relay.tag(auth, "payload"), hashlib.sha256(kwargs["data"]).hexdigest())
            self.assertEqual(relay.tag(auth, "u"), args[0])
            self.assertEqual(relay.digest(auth).hex(), auth["id"])
            response.status_code = 307
            self.assertRaises(ReviewRequired, list, self.client.events((39100,)))

    def request(self):
        return dict(request_id=uid(), source="linear", project_id=self.project_external,
                    fields={"title": "Synthetic update"})

    def test_create_and_edit_are_once_only_and_confirmed_by_history(self):
        pilot = self.pilot()
        request = self.request()

        def submit(command):
            fields = json.loads(command["content"])
            if command["kind"] == 44002:
                self.item = fields["id"]
                version = 1
                self.changes = []
            else:
                self.assertEqual(relay.tag(command, "base"), "1")
                self.assertEqual(relay.tag(command, "item"), self.item)
                version = 2
            self.assertEqual(fields["project"], self.project)
            self.item_row.update(**fields, version=version)
            self.state_events[-1] = self.address(39102, self.item_row)
            self.changes.append(self.history(version=version, command=command["id"]))

        with patch.object(pilot.relay, "_post", side_effect=self.query), patch.object(
                pilot.relay, "publish", side_effect=submit) as publish:
            created = pilot.write(request)
            self.assertEqual(created, pilot.write(request))
            self.assertRaises(ReviewRequired, pilot.write, {**request, "fields": {"title": "changed"}})
            edit = {**self.request(), "base": 1, "item_id": self.item, "fields": {"priority": 4}}
            self.assertEqual(pilot.write(edit)["version"], 2)
            self.assertEqual(pilot.write(edit)["version"], 2)
            self.assertRaises(ReviewRequired, pilot.write, {**edit, "request_id": uid()})
            self.assertEqual(publish.call_count, 2)

    def test_uncertain_write_is_never_automatically_republished(self):
        pilot = self.pilot()
        request = self.request()
        with patch.object(pilot.relay, "_post", side_effect=self.query), patch.object(
                pilot.relay, "publish", side_effect=ReviewRequired("uncertain")) as publish:
            self.assertRaises(ReviewRequired, pilot.write, request)
            self.assertRaises(ReviewRequired, pilot.write, request)
            self.assertEqual(publish.call_count, 1)
            for fields in [{"project": uid()}, {"state": uid()}, {"title": " "}, {"priority": True},
                           {"title": "x" * 513}, {"deleted": True}]:
                self.assertRaises(ReviewRequired, pilot.write, {**self.request(), "fields": fields})
            self.assertEqual(publish.call_count, 1)
