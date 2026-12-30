from __future__ import annotations

import importlib

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from organizations.models import Organization


class Command(BaseCommand):
    help = (
        "Completely remove a company (Organization) and everything attached to it. "
        "Dry-run by default; pass --apply to make changes.\n\n"
        "Why a dedicated command instead of Organization.delete():\n"
        "  * A bare Organization.delete() raises ProtectedError -- NotificationChannel "
        "(a cascade child of the org) is referenced by two PROTECT FKs "
        "(ResearchAutomation.notification_channel, NotificationDelivery.channel) and "
        "Django evaluates PROTECT during collection, before anything is deleted.\n"
        "  * SET_NULL rows (ContentFactoryHealingRecord, VibeRaisingCompany) would be "
        "orphaned, not removed.\n"
        "  * Domain-keyed tables carry no organization FK and a cascade never touches "
        "them (ContentFactoryJob, ScheduledDiscoveryDispatch, AISaturation, PAQuestion, "
        "and workflow_runs.ContentFactoryRun).\n"
        "  * External state (Firebase document blobs) lives outside the DB.\n"
        "This command handles all of the above in dependency order.\n\n"
        "Out of scope (by design):\n"
        "  * The founder's user account and their user-scoped GoogleConnection are NOT "
        "deleted -- removing a company must not delete a person. Use the per-user Gmail "
        "disconnect flow (disconnect_gmail_for_user) for that.\n"
        "  * What is on the company's website stays there. Take the articles out in MLAI Chat "
        "first when they should go too.\n\n"
        "Select the company with --domain or --org-id."
    )

    # Headline tables removed automatically by Organization.delete() (all have an
    # `organization` FK with on_delete=CASCADE). Shown in the dry-run preview only;
    # the real deletion happens via the cascade in phase C.
    CASCADE_PREVIEW = [
        ("startup_updates.models", "StartupProfile"),
        ("startup_updates.models", "UserStartupBinding"),
        ("startup_updates.models", "StartupManualDocument"),
        ("startup_updates.models", "GmailMessageArtifact"),
        ("startup_updates.models", "SlackMessageArtifact"),
        ("startup_updates.models", "LinearIssueArtifact"),
        ("startup_updates.models", "StartupMetricObservation"),
        ("startup_updates.models", "StartupEvent"),
        ("startup_updates.models", "MonthlyUpdateDraft"),
        ("content_factory.models", "OrganizationContentConfig"),
        ("content_factory.models", "WrittenArticle"),
        ("content_factory.models", "ResearchedKeyword"),
        ("content_factory.models", "GeneratedComponent"),
        ("integrations.models", "ExternalServiceConnection"),
        ("integrations.models", "FinancialAccount"),
        ("org_memory.models", "MemorySource"),
        ("org_memory.models", "MemorySourceVersion"),
        ("org_memory.models", "MemoryChunk"),
        ("org_memory.models", "MemoryExtractionRun"),
        ("org_memory.models", "MemoryEntity"),
        ("org_memory.models", "MemoryClaim"),
        ("org_memory.models", "MemoryEvidence"),
        ("org_memory.models", "MemoryConsolidationRun"),
        ("org_memory.models", "MemoryCurrentState"),
        ("org_memory.models", "MemorySummary"),
        ("org_memory.models", "MemoryDigest"),
        ("org_memory.models", "MemoryPublication"),
        ("org_memory.models", "PublicKnowledgeItem"),
        ("org_memory.models", "MemoryEntityResolutionEvent"),
        ("org_memory.models", "MemoryCorrectionProposal"),
        ("org_memory.models", "MemoryQueryLog"),
        ("org_memory.models", "MemoryFeedback"),
        ("org_memory.models", "MemoryPilotQueryAudit"),
        ("org_memory.models", "MemoryPilotDeployment"),
        ("org_memory.models", "MemoryWorkItem"),
        ("org_memory.models", "MemorySyncRun"),
        ("org_memory.models", "MemoryRuntimeLane"),
        ("org_memory.models", "MemoryDeletionRequest"),
        ("org_memory.models", "MemoryDailyReconciliationReport"),
        ("org_memory.models", "MemoryConnectionHealthSnapshot"),
        ("org_memory.models", "MemoryDailyCostLedger"),
        ("org_memory.models", "MemoryCostReservation"),
        ("org_memory.models", "NotionPageArtifact"),
        ("org_memory.models", "GmailScopedMessageArtifact"),
        ("org_memory.models", "StructuredAggregateArtifact"),
    ]

    def add_arguments(self, parser):
        parser.add_argument("--domain", default="", help="Company domain (Organization.domain).")
        parser.add_argument(
            "--org-id",
            type=int,
            default=None,
            help="Company Organization id (alternative to --domain).",
        )
        parser.add_argument(
            "--no-storage",
            action="store_true",
            help="Skip deleting StartupManualDocument blobs from Firebase Storage.",
        )
        parser.add_argument(
            "--reason",
            default="company_teardown",
            help="Audit reason recorded on the startup data-deletion request.",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Actually make changes. Without it the command only reports (dry-run).",
        )

    # ------------------------------------------------------------------ #
    # resolution / inventory
    # ------------------------------------------------------------------ #

    def _resolve_org(self, domain: str, org_id):
        if bool(domain) == bool(org_id):
            raise CommandError("Pass exactly one of --domain or --org-id.")
        if org_id:
            org = Organization.objects.filter(id=org_id).first()
            selector = f"id={org_id}"
        else:
            org = Organization.objects.filter(domain__iexact=domain).first()
            selector = f"domain={domain!r}"
        if org is None:
            raise CommandError(f"No Organization matched {selector}.")
        return org

    def _storage_paths(self, org):
        from startup_updates.models import StartupManualDocument

        return list(
            StartupManualDocument.objects.filter(organization=org)
            .exclude(storage_path="")
            .values_list("storage_path", flat=True)
        )

    def _structural_querysets(self, org):
        """Rows that must be deleted explicitly, in dependency order, BEFORE
        org.delete(). Phase A clears the PROTECT subgraph; phase B clears the
        SET_NULL rows while the organization link still exists."""
        from content_factory.models import (
            ContentFactoryHealingRecord,
            NotificationChannel,
            ResearchAutomation,
        )
        from founder_tools.models import VibeRaisingCompany
        from org_memory.models import (
            AgentActionProposal,
            MemoryConnectionConfiguration,
            MemoryDeadLetter,
            ServicePrincipal,
        )

        return [
            # Organisational-memory dependency roots use PROTECT so operators cannot
            # erase credentials/work history accidentally. Full company teardown is
            # the explicit exception and removes them in dependency order.
            ("A.memory", "MemoryDeadLetter", MemoryDeadLetter.objects.filter(organization=org)),
            ("A.memory", "AgentActionProposal (+events)", AgentActionProposal.objects.filter(organization=org)),
            ("A.memory", "MemoryConnectionConfiguration", MemoryConnectionConfiguration.objects.filter(organization=org)),
            ("A.memory", "ServicePrincipal (+credentials)", ServicePrincipal.objects.filter(organization=org)),
            # A. PROTECT subgraph -- deleting the automations cascades AutomationRun
            #    and NotificationDelivery, which clears BOTH protectors of
            #    NotificationChannel; the channel can then be deleted.
            ("A.protect", "ResearchAutomation (+AutomationRun, NotificationDelivery)", ResearchAutomation.objects.filter(organization=org)),
            ("A.protect", "NotificationChannel", NotificationChannel.objects.filter(organization=org)),
            # B. SET_NULL rows -- org.delete() would null the FK and orphan these,
            #    so remove them while organization= still matches.
            ("B.orphans", "ContentFactoryHealingRecord", ContentFactoryHealingRecord.objects.filter(organization=org)),
            ("B.orphans", "VibeRaisingCompany", VibeRaisingCompany.objects.filter(organization=org)),
        ]

    def _residue_querysets(self, domain: str):
        """Domain-keyed tables with no organization FK -- a cascade never reaches
        them. Safe to delete by domain because Organization.domain is unique.

        Returns [] for a blank domain: an empty filter would match unrelated rows
        from other companies that also have no domain set."""
        if not domain:
            return []
        from content_factory.models import (
            AISaturation,
            ContentFactoryJob,
            PAQuestion,
            ScheduledDiscoveryDispatch,
        )
        from workflow_runs.models import ContentFactoryRun

        return [
            ("D.residue", "ContentFactoryJob", ContentFactoryJob.objects.filter(domain__iexact=domain)),
            ("D.residue", "ScheduledDiscoveryDispatch", ScheduledDiscoveryDispatch.objects.filter(domain__iexact=domain)),
            ("D.residue", "AISaturation", AISaturation.objects.filter(domain__iexact=domain)),
            ("D.residue", "PAQuestion", PAQuestion.objects.filter(domain__iexact=domain)),
            ("D.residue", "ContentFactoryRun (+steps)", ContentFactoryRun.objects.filter(domain__iexact=domain)),
        ]

    def _cascade_preview(self, org):
        rows = []
        for module_path, cls_name in self.CASCADE_PREVIEW:
            try:
                model = getattr(importlib.import_module(module_path), cls_name)
                rows.append((cls_name, model.objects.filter(organization=org).count()))
            except Exception:
                continue
        return rows

    # ------------------------------------------------------------------ #
    # external + reused cleanup
    # ------------------------------------------------------------------ #

    def _delete_blobs(self, storage_paths, skip_storage):
        if skip_storage or not storage_paths:
            return
        try:
            from core.firebase_utils import delete_storage_object
        except Exception as exc:  # pragma: no cover - firebase optional locally
            self.stdout.write(self.style.WARNING(f"  Firebase unavailable, skipping {len(storage_paths)} blob(s): {exc}"))
            return
        ok = 0
        for path in storage_paths:
            try:
                if delete_storage_object(path):
                    ok += 1
            except Exception as exc:
                self.stdout.write(self.style.WARNING(f"  blob delete failed {path!r} (ignored): {exc}"))
        self.stdout.write(f"  Firebase blobs deleted: {ok}/{len(storage_paths)}")

    def _scrub_startup_data(self, org, reason: str):
        """Reuse the tested data-deletion entry point: scrubs Gmail/Slack/Linear/GA
        artifacts and derived outputs, cancels open startup-update runs, and records
        an audit request, which goes with the org a little later."""
        from startup_updates.data_deletion import delete_startup_data_for_organization

        result = delete_startup_data_for_organization(
            org,
            reason=reason,
            request_id=f"teardown-{org.id}",
        )
        deleted = result.get("deleted") or {}
        total = sum(v for v in deleted.values() if isinstance(v, int))
        self.stdout.write(f"  startup data scrub: {total} row(s); runs cancelled: {len(result.get('cancelledRuns') or [])}")

    @staticmethod
    def _merge(totals, details):
        for key, value in (details or {}).items():
            totals[key] = totals.get(key, 0) + value

    # ------------------------------------------------------------------ #
    # handle
    # ------------------------------------------------------------------ #

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        skip_storage = bool(options["no_storage"])
        reason = str(options["reason"] or "company_teardown")

        org = self._resolve_org(str(options["domain"] or "").strip(), options["org_id"])
        domain = str(org.domain or "").strip()
        storage_paths = self._storage_paths(org)

        self.stdout.write(f"Company: org_id={org.id} name={org.name!r} domain={domain!r}")
        self.stdout.write("")

        # ---------------- preview (always) ----------------
        self.stdout.write("Plan:")
        self.stdout.write("  External (best-effort, non-transactional):")
        if skip_storage:
            self.stdout.write("    - delete Firebase document blobs: skipped (--no-storage)")
        else:
            self.stdout.write(f"    - delete Firebase document blobs: {len(storage_paths)}")
        self.stdout.write("  Startup data scrub (delete_startup_data_for_organization): artifacts + cancel runs")

        self.stdout.write("  Direct deletes (dependency-ordered):")
        for phase, label, qs in self._structural_querysets(org) + self._residue_querysets(domain):
            self.stdout.write(f"    - [{phase}] {label}: {qs.count()} row(s)")
        if not domain:
            self.stdout.write(self.style.WARNING(
                "    - domain is blank: domain-keyed residue (ContentFactoryJob/Run, "
                "etc.) will NOT be swept -- clean it up manually if any exists."
            ))
        self.stdout.write("  Cascaded by Organization.delete() (headline tables):")
        for label, count in self._cascade_preview(org):
            self.stdout.write(f"    - {label}: {count} row(s)")

        if not apply:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING("DRY RUN -- nothing changed. Re-run with --apply to execute."))
            return

        # ---------------- apply ----------------
        self.stdout.write("")
        self.stdout.write("Applying:")

        # 1. external best-effort cleanup (before DB rows disappear)
        self._delete_blobs(storage_paths, skip_storage)

        # 2. startup-data scrub + run cancellation (own transaction; idempotent on re-run)
        self._scrub_startup_data(org, reason)

        # 3. structural deletes in dependency order, all-or-nothing
        totals: dict[str, int] = {}
        with transaction.atomic():
            for phase, label, qs in self._structural_querysets(org):
                deleted, details = qs.delete()
                self._merge(totals, details)
                self.stdout.write(f"  [{phase}] {label}: {deleted} row(s)")

            deleted, details = org.delete()  # phase C -- cascades remaining children
            self._merge(totals, details)
            self.stdout.write(f"  [C.org] Organization.delete(): {deleted} row(s)")

            for phase, label, qs in self._residue_querysets(domain):
                deleted, details = qs.delete()
                self._merge(totals, details)
                self.stdout.write(f"  [{phase}] {label}: {deleted} row(s)")

        self.stdout.write("")
        self.stdout.write(
            self.style.SUCCESS(
                f"Teardown complete: removed {sum(totals.values())} row(s) across {len(totals)} table(s)."
            )
        )
