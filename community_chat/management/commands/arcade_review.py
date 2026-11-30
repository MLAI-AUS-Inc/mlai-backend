"""Staff adjudication for sponsor eligibility and duplicate Arcade identities."""

import re

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac

from community_chat.admin_access import is_mlai_admin_user
from community_chat.arcade_models import ArcadeAccount, ArcadeBusiness, ArcadeParticipant, ArcadeVerification, ArcadeWorkspace
from community_chat.arcade_welcome import MAX_PLAYS, _root_business, address_digest, can_verify, link_accounts, startup_for
from community_chat.volunteer.access import community_id
from crm.models import CrmAuditEvent
from founder_tools.startup_team_domains import canonical_host
from startup_updates.reward_eligibility import startup_reward_eligibility

TOKEN = re.compile(r"[a-z0-9][a-z0-9:_-]{2,95}\Z")


class Command(BaseCommand):
    help = "List or adjudicate MLAI Arcade verification requests and reconcile business keys."

    def add_arguments(self, parser):
        parser.add_argument("action", choices=("list", "approve", "reject", "revoke", "merge-business", "link-person"))
        parser.add_argument("--actor-id", type=int, required=True)
        parser.add_argument("--id", type=int)
        parser.add_argument("--business")
        parser.add_argument("--previous-business")
        parser.add_argument("--other-user", type=int)
        parser.add_argument("--evidence")

    def handle(self, **options):
        users = get_user_model().objects
        actor = users.filter(pk=options["actor_id"], is_active=True).first()
        if not actor or not is_mlai_admin_user(actor):
            raise CommandError("An active MLAI administrator is required.")
        requests = ArcadeVerification.objects.filter(account__community=community_id())
        action = options["action"]
        if action == "list":
            for review in requests.filter(status="pending").order_by("requested_at", "pk")[:100]:
                self.stdout.write(f"{review.pk} account={review.account.user_id} startup={review.scope or 'community'}")
            return
        evidence = options["evidence"] or ""
        if not TOKEN.fullmatch(evidence):
            raise CommandError("Provide a private case reference using --evidence.")
        if action == "merge-business":
            self._merge_businesses(actor, options, evidence)
            return
        if action == "link-person":
            self._link_person(actor, options, evidence)
            return
        review = requests.select_related("account__user").filter(pk=options["id"]).first()
        if not review:
            raise CommandError("Review request not found.")
        if review.account.user_id == actor.pk:
            raise CommandError("A separate administrator must review this account.")
        company = None
        if action == "approve" and review.scope:
            company = startup_for(review.account.user, review.scope)
            if not company:
                raise CommandError("The applicant has no current affiliation to this startup.")
            key = options["business"] or ""
            if key.startswith("abn:"):
                proof = startup_reward_eligibility(company)
                if not proof.get("eligible") or key != f"abn:{proof.get('abn')}":
                    raise CommandError("The ABN and website evidence does not match this application.")
            elif not (TOKEN.fullmatch(key) and key.startswith("review:")):
                raise CommandError("Provide an independently checked abn: or review: business key.")
        self._decide(review, action, actor, evidence, options["business"], company)

    @transaction.atomic
    def _decide(self, initial, action, actor, evidence, business_key, company):
        user = get_user_model().objects.select_for_update().get(pk=initial.account.user_id)
        account = ArcadeAccount.objects.get(pk=initial.account_id)
        ArcadeParticipant.objects.select_for_update().get(pk=account.participant_id)
        review = ArcadeVerification.objects.select_for_update().get(pk=initial.pk)
        if action == "approve":
            if not can_verify(user) or address_digest(user) != address_digest(initial.account.user):
                raise CommandError("The account changed or needs a verified email.")
            if company:
                current = startup_for(user, review.scope)
                if not current or current.pk != company.pk or (current.domain, current.abn, current.acn) != (
                    company.domain, company.abn, company.acn,
                ):
                    raise CommandError("The startup changed during review.")
                business, _ = ArcadeBusiness.objects.get_or_create(community=account.community, key=business_key)
                workspace, _ = ArcadeWorkspace.objects.get_or_create(
                    organization_id=review.scope,
                    defaults={"business": business, "domain": canonical_host(company.domain or "") or ""},
                )
                workspace = ArcadeWorkspace.objects.select_for_update().get(pk=workspace.pk)
                if _root_business(workspace.business, lock=True) != _root_business(business, lock=True):
                    raise CommandError("This workspace is bound to a different verified business.")
                workspace.domain = canonical_host(company.domain or "") or ""
                workspace.save(update_fields=("domain",))
            domain = canonical_host(company.domain or "") or "" if company else ""
            review.address_digest = address_digest(user, domain)
            review.evidence_digest = salted_hmac("mlai-arcade-evidence", evidence, algorithm="sha256").hexdigest()
            if not review.scope and ArcadeVerification.objects.filter(
                scope=0, status="approved", evidence_digest=review.evidence_digest,
            ).exclude(pk=review.pk).exists():
                raise CommandError("This participation evidence is already bound to an approved account.")
        review.status = {"approve": "approved", "reject": "rejected", "revoke": "revoked"}[action]
        review.decided_at = timezone.now()
        review.save(update_fields=("status", "decided_at", "address_digest", "evidence_digest"))
        self._audit(actor, action, review.pk, evidence)

    @transaction.atomic
    def _merge_businesses(self, actor, options, evidence):
        candidates = {
            business.key: business for business in ArcadeBusiness.objects.filter(
                community=community_id(), key__in=[options["previous_business"], options["business"]],
            )
        }
        source = candidates.get(options["previous_business"])
        target = candidates.get(options["business"])
        if not source or not target or source.pk == target.pk:
            raise CommandError("Provide two distinct, previously approved business keys.")
        businesses = ArcadeBusiness.objects.select_for_update().filter(pk__in=(source.pk, target.pk)).order_by("pk")
        locked = {business.pk: business for business in businesses}
        source, target = locked[source.pk], locked[target.pk]
        if source.successor_id == target.pk:
            return
        if source.successor_id or target.successor_id:
            raise CommandError("Use the current canonical business keys.")
        target.welcome_used = min(MAX_PLAYS, source.welcome_used + target.welcome_used)
        target.save(update_fields=("welcome_used",))
        source.successor = target
        source.save(update_fields=("successor",))
        self._audit(actor, "merge_business", source.pk, evidence)

    @transaction.atomic
    def _link_person(self, actor, options, evidence):
        users = {options["id"], options["other_user"]}
        if None in users or len(users) != 2 or actor.pk in users:
            raise CommandError("Provide two distinct member IDs and an independent reviewer.")
        locked_users = list(get_user_model().objects.select_for_update().filter(pk__in=users).order_by("pk"))
        if len(locked_users) != 2:
            raise CommandError("Both accounts must exist.")
        target = link_accounts(locked_users)
        self._audit(actor, "link_person", target.pk, evidence)

    def _audit(self, actor, action, target, evidence):
        CrmAuditEvent.objects.create(
            actor=actor, action="edit", target_type="arcade_verification", target_id=str(target),
            detail={"action": action, "evidence": evidence},
        )
        self.stdout.write(f"{action} {target}")
