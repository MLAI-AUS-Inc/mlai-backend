"""Database-free tests for the daily badge report's Slack rendering."""

from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from community_chat.volunteer.badges.digest import MAX_BLOCKS, MAX_TEXT, render_blocks


def people(count, offset=0):
    return {str(uid): dict(name=f"Member{uid}@example.test", profile_id=f"00000000-0000-0000-0000-{uid:012d}")
            for uid in range(1 + offset, count + 1 + offset)}


def group(badge_id, total, members):
    return dict(badge_id=badge_id, total=total, members=[dict(user_id=uid, tier=None) for uid in members])


def run(**sections):
    base = dict(new_badges=dict(total=0, groups=[]), tier_ups=dict(total=0, groups=[]),
                waiting=dict(total=0, rows=[]), revoked=dict(total=0, rows=[]),
                would_have_awarded=dict(total=0, groups=[]), catch_up=[], state_counts={})
    mode = sections.pop("mode", "shadow")
    attention = sections.pop("needs_attention", {})
    base.update(sections)
    return SimpleNamespace(local_date="2026-11-29", payload=dict(
        local_date="2026-11-29", mode=mode, sections=base, people=people(400), needs_attention=attention,
        built_late=sections.get("built_late", []),
    ))


def texts(blocks):
    for block in blocks:
        if "text" in block:
            yield block["text"]["text"]
        for element in block.get("elements", ()):
            yield element.get("text") if isinstance(element.get("text"), str) else element["text"]["text"]


@override_settings(COMMUNITY_CHAT_FRONTEND_URL="https://chat.example.test")
class DigestRenderTests(SimpleTestCase):
    def test_an_empty_day_says_so_in_one_line(self):
        text, blocks = render_blocks(run(mode="live"))
        self.assertIn("No new badges or milestones this time.", list(texts(blocks)))
        self.assertIn("No new badges or milestones this time.", text)
        self.assertEqual(blocks[0]["text"]["text"], "Badge report · Sun 29 Nov")

    def test_shadow_mode_is_labelled_and_lists_would_have_awarded(self):
        text, blocks = render_blocks(run(would_have_awarded=dict(total=2, groups=[group("startup.add", 2, [1, 2])])))
        lines = list(texts(blocks))
        self.assertIn("Hi! This was a practice run to preview badge awards.", lines)
        self.assertIn("*Would have awarded*", lines)
        self.assertTrue(any("Has a Startup Now :lock:* · 2 awards" in line for line in lines))

    def test_caps_names_groups_and_blocks(self):
        groups = [group(badge_id, 30, list(range(1, 31))) for badge_id in
                  ("startup.add", "articles.page", "security.scan", "pulse.first", "hello.intro", "hello.attend",
                   "hello.induct", "event.crew", "build.report", "build.qa", "content.recap", "content.article")]
        waiting = dict(total=60, rows=[dict(proposal_id=f"p{index}", user_id=index, badge_id="build.bug",
                                            nominated_by="Committee") for index in range(1, 61)])
        revoked = dict(total=40, rows=[dict(user_id=index, badge_id="security.scan", reason="refunded")
                                       for index in range(1, 41)])
        text, blocks = render_blocks(run(
            mode="live", new_badges=dict(total=360, groups=groups), tier_ups=dict(total=360, groups=groups),
            waiting=waiting, revoked=revoked, would_have_awarded=dict(total=360, groups=groups),
            catch_up=[dict(plan="abcdef123456", badges=300, members=120)],
            needs_attention=dict(silent_rules=["founder.pulse_shared"], ineligible={"staff": 2, "placeholder": 1}),
        ), {"source": "portfolio"})
        self.assertLessEqual(len(blocks), MAX_BLOCKS)
        lines = list(texts(blocks))
        for line in lines:
            self.assertLessEqual(len(line), MAX_TEXT)
        first = next(line for line in lines if "· 30 awards" in line)
        self.assertEqual(first.count("|Member"), 8)
        self.assertIn("See 22 more>", first)
        self.assertIn("admin/badges/recent?date=2026-11-29&badge=", first)
        self.assertIn("You get this as part of the community portfolio. Change it in Admin → Users and teams.", lines)
        self.assertTrue(any(line.startswith("1 badge rule with no new awards in 14 days") for line in lines))

    def test_rendered_blocks_never_carry_an_at_sign(self):
        text, blocks = render_blocks(run(
            mode="live", new_badges=dict(total=3, groups=[group("hello.intro", 3, [1, 2, 3])]),
            waiting=dict(total=1, rows=[dict(proposal_id="p1", user_id=1, badge_id="build.bug", nominated_by="Committee")]),
        ), {"source": "owner"})
        self.assertNotIn("@", text)
        self.assertNotIn("@", repr(blocks))

    def test_links_use_the_admin_app_and_account_tokens(self):
        _, blocks = render_blocks(run(mode="live", new_badges=dict(total=1, groups=[group("hello.attend", 1, [7])])))
        line = next(line for line in texts(blocks) if "· 1 award" in line)
        self.assertIn("https://chat.example.test/#/admin/member-progress?member=00000000-0000-0000-0000-000000000007", line)

    def test_reports_explain_awards_and_flag_incomplete_source_coverage(self):
        item = group("hello.attend", 1, [7])
        item["members"][0]["reason"] = "Checked in at an MLAI event."
        report = run(mode="live", new_badges={"total": 1, "groups": [item]})
        report.payload["source_coverage"] = {
            "slack": {"rooms": 18, "scanned": 4, "directory_ready": True},
            "native": {"rooms": 8, "scanned": 8, "directory_ready": True},
        }
        text, blocks = render_blocks(report, {"source": "owner"})
        self.assertIn("This report is still catching up.", text)
        self.assertIn("4 of 18 Slack channels checked through midnight", text)
        self.assertIn("8 of 8 MLAI Chat rooms checked through midnight", text)
        self.assertIn("Checked in at an MLAI event.", " ".join(texts(blocks)))

    def test_report_only_has_criteria_without_member_data_or_actions(self):
        item = group("hello.attend", 1, [7])
        item["members"][0]["reason"] = "Private context about Member7"
        report = run(mode="live", new_badges={"total": 1, "groups": [item]},
                     waiting={"total": 1, "rows": [dict(proposal_id="p1", user_id=7,
                                                          badge_id="build.bug", nominated_by="Committee")]})
        text, blocks = render_blocks(report, {"source": "report_only"}, sign=lambda *_: self.fail("signed"))
        rendered = " ".join(texts(blocks))
        self.assertIn("1 waiting for approval", text)
        self.assertIn("· 1 award", rendered)
        self.assertNotIn("Member7", rendered)
        self.assertNotIn("Private context", rendered)
        self.assertNotIn("/admin/", repr(blocks))
        self.assertFalse(any(block["type"] == "actions" for block in blocks))
