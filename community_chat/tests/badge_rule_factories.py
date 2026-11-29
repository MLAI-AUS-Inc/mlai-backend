"""Synthetic source rows for the wave-2 badge rule tests (B10).

Each factory creates one qualifying row for a member at a moment and returns
the row (``.pk`` is what a rule's evidence and cursor carry). ``auto_now``
timestamps are set with a queryset ``update`` after the insert. Every name,
address and domain is synthetic.
"""

from datetime import date, timedelta
from itertools import count
from uuid import uuid4

from django.utils import timezone

from community_chat.tests.badge_rule_support import company_for, make_user, organisation
from community_chat.volunteer.access import community_id

_numbers = count(1)
HUMAN = [{"decision": "approve", "automatic": False, "actor_id": 1}]


def stamp(row, **fields):
    """Set timestamps (or any fields) without ``save()``, so ``auto_now`` never overwrites them."""
    type(row).objects.filter(pk=row.pk).update(**fields)
    for name, value in fields.items():
        setattr(row, name, value)
    return row


def reverse(rule, now=None):
    """Run the rule's reversal pass once (as the daily job does for live, reversible rules)."""
    from community_chat.volunteer.badges import daily

    tally = daily._Tally()
    daily.run_reversals(rule, now=now or timezone.now(), tally=tally)
    return tally


def held_row(badge_id, user, tier=None):
    """The member's grant (or tier) row of ``badge_id``."""
    from community_chat.tests.badge_rule_support import badge_rows

    rows = badge_rows(badge_id).filter(actor_id=user.pk)
    return rows.get(kind="badge_tier", metadata__threshold=tier) if tier is not None else rows.get(kind="badge_grant")


# --- community -------------------------------------------------------------

def recognition(user, at, action, *, status="approved", outcome=None, history=None, updated_at=None):
    from community_chat.volunteer.models import VolunteerRecognition

    row = VolunteerRecognition.objects.create(
        community=community_id(), user=user, outcome_key=outcome or f"{action}:{user.pk}:{next(_numbers)}",
        action_key=action, occurred_at=at, status=status, review_history=HUMAN if history is None else history,
    )
    return stamp(row, updated_at=updated_at or at)


def receipt(user, at, *, origin, kind, status="recorded", metadata=None, updated_at=None, recognition=None):
    from community_chat.volunteer.models import VolunteerSourceReceipt

    row = VolunteerSourceReceipt.objects.create(
        community=community_id(), actor=user, source_key=f"{origin}:{kind}:{next(_numbers)}", origin=origin,
        kind=kind, status=status, metadata=metadata or {}, occurred_at=at, recognition=recognition,
    )
    return stamp(row, updated_at=updated_at or at)


def device(user, at, *, platform="ios", status="verified", revoked_at=None):
    from community_chat.models import CommunityChatDevice

    return CommunityChatDevice.objects.create(user=user, public_key=uuid4().hex * 2, platform=platform,
                                              status=status, verified_at=at, revoked_at=revoked_at)


def member_profile(user, *, status="approved", reviewed_at=None, submitted_at=None):
    from community_chat.models import CommunityMemberProfile

    return CommunityMemberProfile.objects.create(user=user, status=status, reviewed_at=reviewed_at,
                                                 submitted_at=submitted_at)


def identity_link(user, at, *, slack_user_id=None, revoked_at=None):
    from integrations.models import CommunityBridgeIdentityLink

    number = next(_numbers)
    return CommunityBridgeIdentityLink.objects.create(
        user=user, slack_workspace_id="TSYNTH", slack_user_id=slack_user_id or f"USYNTH{number}",
        buzz_pubkey=uuid4().hex * 2, display_name=f"Synthetic {number}", verification_method="operator_attested",
        verification_reference=f"ref-{number}", verified_at=at, revoked_at=revoked_at,
    )


def slack_message(slack_user_id, at, *, payload=None, channel=None, captured_at=None):
    from integrations.models import CommunityBridgeChannel, CommunityBridgeMessageLink, CommunityBridgeReceipt

    channel = channel or CommunityBridgeChannel.objects.get_or_create(
        slack_workspace_id="TSYNTH", slack_channel_id="CSYNTH", defaults={"audience": "community"})[0]
    number = next(_numbers)
    stamp_id = f"{int(at.timestamp())}.{number:06d}"
    event = {"type": "message", "user": slack_user_id, "ts": stamp_id, "channel_type": "channel",
             "channel": channel.slack_channel_id, **((payload or {}).get("event") or {})}
    CommunityBridgeReceipt.objects.create(platform="slack", channel=channel, source_channel_id=channel.slack_channel_id,
                                         payload={"is_ext_shared_channel": False, **(payload or {}), "event": event},
                                         receipt_key=f"human-proof-{number}", source_message_id=stamp_id)
    row = CommunityBridgeMessageLink.objects.create(
        channel=channel, source_platform="slack", source_channel_id=channel.slack_channel_id,
        source_message_id=stamp_id, destination_platform="buzz", destination_channel_id="synthetic",
        destination_message_id=uuid4().hex, source_author_id=slack_user_id, source_payload={"delivery_type": "create"},
    )
    return stamp(row, created_at=captured_at or at)


def coworking(user, day, *, status="booked"):
    from roo.models import CoworkingBooking

    return CoworkingBooking.objects.create(user=user, date=day, points_cost=0, status=status)


def meeting_room(user, ends_at, *, status="booked"):
    from roo.models import MeetingRoom, MeetingRoomBooking

    room, _ = MeetingRoom.objects.get_or_create(slug="synthetic-room", defaults=dict(name="Synthetic room"))
    return MeetingRoomBooking.objects.create(room=room, user=user, starts_at=ends_at - timedelta(hours=1),
                                             ends_at=ends_at, points_cost=0, client_request_id=uuid4(),
                                             requested_by_slack_id="", status=status)


def ledger(user, at, **fields):
    from roo.models import Ledger

    values = dict(user=user, kind="SPEND", delta=-10, idempotency_key=f"synthetic:{next(_numbers)}")
    values.update(fields)
    return stamp(Ledger.objects.create(**values), created_at=at)


def apple_purchase(user, at, *, environment="Production", revoked_at=None, granted=True):
    from roo.apple_models import AppleIapTransaction

    number = next(_numbers)
    grant = ledger(user, at, kind="EARN", delta=100) if granted else None
    return AppleIapTransaction.objects.create(
        user=user, environment=environment, transaction_id=f"tx-{number}", original_transaction_id=f"tx-{number}",
        account_token=uuid4(), product_id="synthetic.roo", quantity=1, purchased_at=at, latest_signed_at=at,
        payload_digest="0" * 64, revoked_at=revoked_at, grant_ledger=grant,
    )


def points_purchase(user, at, *, status="paid"):
    from roo.models import PointsPurchase

    return PointsPurchase.objects.create(user=user, slack_user_id="", pack_id="synthetic", points_amount=100,
                                         amount_cents=500, status=status, paid_at=at)


def _reward(code=None):
    from roo.models import RewardsCatalog

    code = code or f"synthetic-{next(_numbers)}"
    return RewardsCatalog.objects.create(code=code, name="Synthetic reward", cost_points=10)


def reward_redemption(user, at, *, status="fulfilled"):
    from roo.models import RewardRedemption

    return RewardRedemption.objects.create(user=user, reward=_reward(), status=status, fulfilled_at=at)


def event_discount(user, at, *, status="fulfilled"):
    from roo.event_discount_models import EventDiscountOffer, EventDiscountQuote, EventDiscountRedemption

    number = next(_numbers)
    offer = EventDiscountOffer.objects.create(reward=_reward(), event_id=f"evt-{number}", event_ticket_type_id="t",
                                              discount_type="percent", percent_off=10, valid_end_at=at + timedelta(days=9))
    quote = EventDiscountQuote.objects.create(user=user, offer=offer, offer_fingerprint="0" * 64, snapshot={},
                                              slack_team_id="TSYNTH", slack_channel_id="CSYNTH",
                                              expires_at=at + timedelta(minutes=10))
    return EventDiscountRedemption.objects.create(user=user, quote=quote, offer=offer, event_id=offer.event_id,
                                                  request_id=uuid4().hex, coupon_code=f"SYN{number}", status=status,
                                                  fulfilled_at=at, ledger_entry=ledger(user, at, kind="SPEND"))


def esafety_submission(user, at):
    from esafety.models import Submission

    return stamp(Submission.objects.create(user=user), submitted_at=at)


def generic_submission(user, at, *, hackathon=None):
    from core.models import Hackathon
    from generic_hackathons.models import GenericHackathonSubmission, GenericHackathonTeam

    number = next(_numbers)
    hackathon = hackathon or Hackathon.objects.create(name=f"Synthetic hack {number}", slug=f"synthetic-{number}",
                                                      description="Synthetic", start_date="2026-01-01",
                                                      end_date="2026-12-31")
    team = GenericHackathonTeam.objects.create(hackathon=hackathon, team_name=f"Team {number}")
    row = GenericHackathonSubmission.objects.create(hackathon=hackathon, team=team, user=user, title="Synthetic",
                                                    summary="Synthetic")
    return stamp(row, created_at=at)


def hospital_submission(user, at):
    from hospital.models import HospitalCompetitionRound, Submission

    number = next(_numbers)
    round_ = HospitalCompetitionRound.objects.create(slug=f"synthetic-{number}", name=f"Round {number}",
                                                     status=HospitalCompetitionRound.STATUS_ARCHIVED)
    row = Submission.objects.create(round=round_, user=user, participant_name="Synthetic", score=1.0)
    return stamp(row, submitted_at=at)


# --- mentoring -------------------------------------------------------------

def mentor(user=None, *, approved_at=None, rejected_at=None):
    from mentoring.models import MentorProfile

    user = user or make_user("mentor")
    profile = MentorProfile.objects.create(user=user)
    return stamp(profile, approved_at=approved_at, rejected_at=rejected_at)


def session(profile, founder, at, *, status="completed", responded_at=None, cancelled_at=None):
    from mentoring.models import MentorSession

    return MentorSession.objects.create(
        mentor=profile, founder=founder, starts_at=at - timedelta(hours=1), ends_at=at - timedelta(minutes=30),
        price_roo=0, location_type="video", brief_stage="idea", brief_struggle="Synthetic", brief_outcome="Synthetic",
        client_request_id=uuid4(), requested_at=at - timedelta(days=2), expires_at=at, status=status,
        responded_at=responded_at, cancelled_at=cancelled_at,
    )


def feedback(the_session, at, *, rating="happy", respondent=None, scanner=False):
    from mentoring.models import MentorSessionFeedback

    return MentorSessionFeedback.objects.create(
        session=the_session, respondent=respondent or the_session.founder, token_expires_at=at + timedelta(days=7),
        rating=rating, rated_at=at if rating else None, suspect_scanner=scanner,
    )


def held(profile, founder, at, *, rating="happy"):
    """A completed session with founder feedback; returns the feedback."""
    return feedback(session(profile, founder, at), at, rating=rating)


def interval(row):
    from integrations.models import BadgeConnectionInterval

    source = {"mentorcalendarconnection": "calendar", "externalserviceconnection": "external",
              "googleconnection": "google"}[row._meta.model_name]
    return BadgeConnectionInterval.objects.get(source=source, source_id=row.pk, ended_at__isnull=True)


def calendar(user, at, *, status="connected", updated_at=None):
    from mentoring.calendar_models import MentorCalendarConnection

    from unittest.mock import patch

    with patch("django.utils.timezone.now", return_value=at):
        row = MentorCalendarConnection.objects.create(user=user, provider_subject=uuid4().hex,
                                                      email=f"cal{next(_numbers)}@example.test", status=status)
    return stamp(row, created_at=at, updated_at=updated_at or at)


# --- founder ---------------------------------------------------------------

def shared_company(owner, org=None):
    """A shared-access startup with ``owner`` admitted through ``creation``."""
    from founder_tools.models import VibeRaisingCompany

    company = company_for(owner, org, membership_policy=VibeRaisingCompany.SHARED_ACCESS)
    membership(company, owner, owner.date_joined - timedelta(days=400), source="creation")
    return company


def membership(company, user, joined_at, *, source="invite_link", removed_at=None):
    from founder_tools.models import StartupMembership

    return StartupMembership.objects.create(company=company, user=user, joined_at=joined_at, source=source,
                                            removed_at=removed_at)


def membership_event(company, actor, subject, at, *, kind="joined"):
    from founder_tools.models import StartupMembershipEvent

    return stamp(StartupMembershipEvent.objects.create(company=company, actor=actor, subject=subject, kind=kind),
                 created_at=at)


def invitation(company, inviter, joiner, at):
    from founder_tools.models import StartupTeamInvitation

    return StartupTeamInvitation.objects.create(company=company, email=f"inv{next(_numbers)}@example.test",
                                                inviter=inviter, accepted_by=joiner, policy=1, issued_at=at,
                                                expires_at=at + timedelta(days=7), accepted_at=at)


def website_connection(user, at, *, org=None, disconnected_at=None):
    from content_factory.website_models import WebsiteConnection

    row = WebsiteConnection.objects.create(organization=org or organisation(), authorized_by=user,
                                           github_repo=f"synthetic/site-{next(_numbers)}", disconnected_at=disconnected_at)
    return stamp(row, created_at=at)


def article(org, at):
    from content_factory.models import WrittenArticle

    number = next(_numbers)
    return WrittenArticle.objects.create(organization=org, title=f"Synthetic {number}", slug=f"synthetic-{number}",
                                         category="c", primary_keyword="k", live_verified_at=at)


def review_comment(user, at, org):
    from content_factory.models import VibeMarketingComponentComment
    from workflow_runs.models import ContentFactoryRun

    run = ContentFactoryRun.objects.create(run_id=f"run-{uuid4().hex[:12]}", workflow="article_generation",
                                           organization=org)
    row = VibeMarketingComponentComment.objects.create(run=run, actor=user, component_id="hero", body="Synthetic")
    return stamp(row, created_at=at)


def approval(user, at, *, audience=("community",), org=None, month=date(2026, 9, 1)):
    from startup_updates.models import (
        MonthlyEvidenceSnapshot, MonthlyUpdateApproval, MonthlyUpdateDraft, MonthlyUpdateRevision,
    )

    org = org or organisation()
    digest = uuid4().hex * 2
    draft, _ = MonthlyUpdateDraft.objects.get_or_create(organization=org, month=month)
    snapshot = MonthlyEvidenceSnapshot.objects.create(organization=org, month=month, content_hash=digest, payload={})
    revision = MonthlyUpdateRevision.objects.create(draft=draft, snapshot=snapshot, number=draft.revisions.count() + 1,
                                                    audience=audience[0] if audience else "private", content_hash=digest)
    row = MonthlyUpdateApproval.objects.create(revision=revision, actor=user, content_hash=digest,
                                               audience_visibility=list(audience))
    return stamp(row, approved_at=at)


def external(user, at, provider, *, status="connected", updated_at=None):
    from integrations.models import ExternalServiceConnection

    from unittest.mock import patch

    with patch("django.utils.timezone.now", return_value=at):
        row = ExternalServiceConnection.objects.create(user=user, provider=provider, status=status)
    return stamp(row, created_at=at, updated_at=updated_at or at)


def google(user, at):
    from integrations.models import GoogleConnection

    from unittest.mock import patch

    with patch("django.utils.timezone.now", return_value=at):
        row = GoogleConnection.objects.create(user=user, google_email=f"g{next(_numbers)}@example.test",
                                              refresh_token="synthetic", scope="openid")
    return stamp(row, created_at=at)


def manual_document(user, at, *, status="processed"):
    from startup_updates.models import StartupManualDocument

    company = company_for(user)
    row = StartupManualDocument.objects.create(organization=company.organization, company=company, created_by=user,
                                               original_filename="synthetic.pdf",
                                               storage_path=f"synthetic/{uuid4().hex}.pdf", extraction_status=status)
    return stamp(row, created_at=at)


def checkout(user, at, **fields):
    from roo.cybertest_models import CybertestCheckout

    values = dict(user=user, binding={}, binding_sha256="0" * 64, handoff_hash="0" * 64, points=10,
                  test_mode=False, status="charged", expires_at=at, audit_id=uuid4(), settled_at=at,
                  delivery_evidence={"report": {"persisted": True}})
    values.update(fields)
    return CybertestCheckout.objects.create(**values)


def research(user, created_at, *, status="active"):
    from content_factory.models import NotificationChannel, ResearchAutomation

    org = organisation()
    channel = NotificationChannel.objects.create(organization=org, channel_type="email",
                                                 route_id=f"r{next(_numbers)}@example.test")
    row = ResearchAutomation.objects.create(organization=org, user=user, notification_channel=channel, status=status)
    return stamp(row, created_at=created_at)


def oauth_binding(user, at):
    from agent_runtime.models import AgentCredential, AgentGrant, AgentInstallation
    from agent_runtime.oauth_models import AgentOAuthBinding

    installation = AgentInstallation.objects.create(owner=user, name="Synthetic connector")
    grant = AgentGrant.objects.create(installation=installation, expires_at=at + timedelta(days=30))
    credential = AgentCredential.objects.create(grant=grant, kind="access", token_hash=uuid4().hex * 2, generation=1,
                                                audience="https://synthetic.example.test", expires_at=at)
    return stamp(AgentOAuthBinding.objects.create(credential=credential, client_id="synthetic"), created_at=at)


# --- volunteer work --------------------------------------------------------

def slack_user(user, slack_id=None):
    type(user).objects.filter(pk=user.pk).update(slack_id=slack_id or f"USLACK{user.pk}")
    user.refresh_from_db()
    return user


def time_request(user, at, minutes=60, *, approver="UAPPROVER", refunded=False):
    from roo.models import PointsRequest

    entry = ledger(user, at, kind="EARN", delta=minutes // 10)
    if refunded:
        ledger(user, at + timedelta(days=1), kind="REFUND", delta=-(minutes // 10), refund_of=entry)
    return PointsRequest.objects.create(
        requester_slack_id="UREQ", target_slack_id="UTARGET", points=minutes // 10, reason="Synthetic time",
        status="approved", approved_by_slack_id=approver, approved_at=at, ledger_entry=entry,
        manual_time={"volunteer_minutes": minutes}, manual_time_key=uuid4().hex, native_recipient=user,
    )


def task_assignment(user, at, *, approver="UAPPROVER", task=None, refunded=False, awarded=True):
    from roo.models import Task, TaskAssignment

    task = task or Task.objects.create(title=f"Synthetic task {next(_numbers)}", created_by_user_id="synthetic")
    row = TaskAssignment.objects.create(task=task, assigned_user=user, status="approved", approved_at=at,
                                        approved_by_slack_id=approver)
    if awarded:
        entry = ledger(user, at, kind="EARN", delta=5, reference_type="TASK_ASSIGNMENT", reference_id=str(row.pk))
        if refunded:
            ledger(user, at + timedelta(days=1), kind="REFUND", delta=-5, refund_of=entry)
    return row


# --- Auto+ (B10a) ----------------------------------------------------------

def rsvp(user, at, *, approval_status="approved", removed_at=None, verified=True, linked=True):
    """A CRM registration for a synthetic event, its contact linked to ``user`` (verified email by default)."""
    from crm.models import Contact, CrmEvent, EventRegistration

    number = next(_numbers)
    if verified and user.email_verified_at is None:
        type(user).objects.filter(pk=user.pk).update(email_verified_at=at - timedelta(days=1))
    elif not verified:
        type(user).objects.filter(pk=user.pk).update(email_verified_at=None)
    event = CrmEvent.objects.create(luma_event_id=f"evt-rsvp-{number}", name=f"Synthetic meetup {number}")
    contact = Contact.objects.filter(email=user.email).first() or Contact.objects.create(
        email=user.email if linked else f"contact{number}@example.test", source="luma", user=user if linked else None)
    registration = EventRegistration.objects.create(event=event, contact=contact, approval_status=approval_status,
                                                      registered_at=at, removed_at=removed_at)
    Contact.objects.filter(pk=contact.pk).update(updated_at=at)
    EventRegistration.objects.filter(pk=registration.pk).update(updated_at=at)
    return registration


def generic_team(leader=None, at=None, *, hackathon=None):
    from core.models import Hackathon
    from generic_hackathons.models import GenericHackathonTeam

    number = next(_numbers)
    hackathon = hackathon or Hackathon.objects.create(name=f"Synthetic hack {number}", slug=f"synthetic-team-{number}",
                                                      description="Synthetic", start_date="2026-01-01",
                                                      end_date="2026-12-31")
    team = GenericHackathonTeam.objects.create(hackathon=hackathon, team_name=f"Team {number}", leader=leader)
    return stamp(team, created_at=at) if at is not None else team


def generic_join(user, at, team=None):
    from generic_hackathons.models import GenericHackathonTeamJoin

    return GenericHackathonTeamJoin.objects.create(team=team or generic_team(), user=user, joined_at=at)


def hospital_team():
    from hospital.models import HospitalCompetitionRound, Team

    number = next(_numbers)
    round_ = HospitalCompetitionRound.objects.create(slug=f"synthetic-team-{number}", name=f"Round {number}",
                                                     status=HospitalCompetitionRound.STATUS_ARCHIVED)
    return Team.objects.create(round=round_, team_name=f"Ward {number}")


def hospital_join(user, at, team=None):
    from hospital.models import TeamJoin

    return TeamJoin.objects.create(team=team or hospital_team(), user=user, joined_at=at)


def sim_guess(user, at, *, correct=True, case_id=1, client_id=None):
    from hospital.models import SimDiagnosisGuess

    return SimDiagnosisGuess.objects.create(
        case_id=case_id, client_id=str(client_id or uuid4()), guess_text="Synthetic diagnosis", is_correct=correct,
        outcome="pending_claim" if correct else "incorrect", user=user, user_claimed_at=at if user else None,
    )


def details_confirmed(user, at, *, org=None, confirmed_by=True):
    """``founder_first_profile`` with ``confirmedAt`` (and ``confirmedBy``) for a startup ``user`` owns."""
    from content_factory.models import OrganizationContentConfig

    org = org or company_for(user).organization
    state = {"confirmedAt": at.isoformat()}
    if confirmed_by:
        state["confirmedBy"] = user.pk
    config, _ = OrganizationContentConfig.objects.get_or_create(organization=org)
    strategy = dict(config.pillar_strategy or {})
    strategy["founder_first_profile"] = state
    OrganizationContentConfig.objects.filter(pk=config.pk).update(pillar_strategy=strategy)
    return config


def complete_profile(user, at, *, about="I build careful machine learning tools for local clinics.", avatar=True):
    from community_chat.volunteer.models import MemberPhotoChoice

    fields = dict(about=about, avatar_url="https://example.test/photo.png" if avatar else None)
    type(user).objects.filter(pk=user.pk).update(**fields)
    if avatar:
        MemberPhotoChoice.objects.update_or_create(user=user, defaults={"chosen_at": at})
    else:
        MemberPhotoChoice.objects.filter(user=user).delete()
    return user
