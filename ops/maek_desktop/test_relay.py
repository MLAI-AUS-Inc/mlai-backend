import sqlite3
import subprocess
import unittest
from unittest.mock import Mock, patch

from ops.maek_desktop.companion import Relay
from ops.maek_desktop.room import Room


class RelayTests(unittest.TestCase):
    def setUp(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row
        self.browser = Mock()
        self.browser.idle.return_value = True
        self.browser.read.return_value = {"text": "Matched reply"}
        self.worker = Relay(db, self.browser)
        self.calls = []
        def rpc(req):
            self.calls.append(req["op"])
            return {"poll": {"events": [{"id":"$owner","text":"Hello"}], "cursor":"c"},
                    "check": {"fresh":True}, "reply":{"event_id":"$reply"}, "notice":{"event_id":"$notice"}}[req["op"]]
        self.rpc = patch("ops.maek_desktop.companion.room", side_effect=rpc).start()
        self.addCleanup(patch.stopall)
        self.worker.fetch()

    def test_replayed_poll_and_restart_after_send_deliver_once(self):
        self.worker.fetch()
        self.worker.next()
        restored = Relay(self.worker.db,self.browser)
        restored.next()
        restored.next()
        restored.fetch()
        self.assertFalse(restored.next())
        self.browser.send.assert_called_once()
        self.assertEqual(self.calls.count("reply"),1)

    def test_uncertain_send_is_not_repeated(self):
        self.browser.send.side_effect = OSError()
        with self.assertRaises(OSError):
            self.worker.next()
        self.worker.next()
        self.worker.next()
        self.browser.send.assert_called_once()

    def test_closed_tab_cannot_block_the_queue_after_the_deadline(self):
        self.worker.next()
        self.browser.read.side_effect = OSError("tab closed")
        with patch("ops.maek_desktop.companion.time.time", return_value=10**12):
            self.worker.next()
        self.worker.next()
        self.browser.read.assert_not_called()
        self.assertEqual(self.calls.count("reply"), 1)
        self.assertFalse(self.worker.next())

    def test_no_provider_calls_on_denial_or_expired_message(self):
        self.rpc.side_effect = PermissionError()
        with self.assertRaises(PermissionError):
            self.worker.next()
        self.rpc.side_effect = lambda req: {"fresh":False}
        self.worker.next()
        self.browser.idle.assert_not_called()
        self.browser.send.assert_not_called()

    def test_approval_remains_user_controlled_and_notice_is_sent_once(self):
        self.worker.next()
        self.browser.read.side_effect = [{"approval":True},{"approval":True},{"text":"Completed"}]
        for _ in range(4):
            self.worker.next()
        self.assertEqual(self.calls.count("notice"),1)
        self.assertEqual(self.calls.count("reply"),1)

    def test_lost_reply_receipt_retries_same_request_without_resending_to_dot(self):
        self.worker.next()
        self.worker.next()
        self.rpc.side_effect = subprocess.TimeoutExpired("ssh",1)
        with self.assertRaises(subprocess.TimeoutExpired):
            self.worker.next()
        first = self.rpc.call_args
        self.rpc.side_effect = None
        self.rpc.return_value = {"event_id":"$reply"}
        self.worker.next()
        self.assertEqual(self.rpc.call_args,first)
        self.browser.send.assert_called_once()


class RoomTests(unittest.TestCase):
    def setUp(self):
        self.room = Room(dict(owner="@owner:x",sender="@maek:x",room="!room:x",since_ms=100))
        self.owner = dict(sender="@owner:x",room_id="!room:x",type="m.room.message",
                          content={"msgtype":"m.text","body":"Hello"},origin_server_ts=101,event_id="$root")

    def test_only_fresh_text_from_the_enrolled_owner_enters_dispatch(self):
        for change in ({"sender":"@guest:x"},{"room_id":"!other:x"},{"origin_server_ts":99},
                       {"type":"m.room.encrypted"},{"content":{"msgtype":"m.notice","body":"Hello"}}):
            self.assertIsNone(self.room.owner_text({**self.owner,**change}))
        self.assertEqual(self.room.owner_text(self.owner),"Hello")

    def test_reply_is_parent_bound_and_approval_notice_is_private(self):
        self.room.verify = Mock()
        self.room.permit = Mock()
        self.room.call = Mock(side_effect=[self.owner,{"event_id":"$one"},self.owner,{"event_id":"$two"}])
        self.room.dispatch({"op":"reply","id":"$root","text":"answer"})
        self.room.dispatch({"op":"notice","id":"$root"})
        posted = self.room.call.call_args_list
        self.assertEqual(posted[1].args[1]["m.relates_to"]["m.in_reply_to"]["event_id"],"$root")
        self.assertNotIn("m.relates_to",posted[3].args[1])
        self.assertNotEqual(posted[1].args[0],posted[3].args[0])
        self.assertEqual(self.room.permit.call_count,2)
