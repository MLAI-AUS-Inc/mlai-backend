"""Small, read-only permission checks for Pulse history and retry decisions."""


def check_access(runs):
    """Check binding, workspace membership and every immutable pin in batches."""
    from founder_tools.models import StartupMembership, VibeRaisingCompany
    from integrations.models import ExternalServiceConnection, GoogleConnection
    from startup_updates.models import UserStartupBinding

    if not runs:
        return
    ids = {r.run_request.get("binding_id") for r in runs if r.run_request.get("binding_id")}
    bindings = {(pk, org): user for pk, user, org in UserStartupBinding.objects.filter(
        pk__in=ids, user__is_active=True).values_list("pk", "user_id", "organization_id")}
    orgs = {r.organization_id for r in runs}
    shared = dict(VibeRaisingCompany.objects.filter(organization_id__in=orgs,
        membership_policy=VibeRaisingCompany.SHARED_ACCESS).values_list("organization_id", "pk"))
    eligible = set(StartupMembership.objects.filter(company_id__in=shared.values(), user_id__in=bindings.values(),
        company__closed_at__isnull=True, removed_at__isnull=True).values_list("company_id", "user_id"))
    pins = [pair for r in runs for pair in (r.run_request.get("source_connection_pins") or {}).items() if pair[1]]
    google = set(GoogleConnection.objects.filter(pk__in=[pk for provider, pk in pins if provider == "gmail"])
                 .values_list("pk", "user_id"))
    external = set(ExternalServiceConnection.objects.filter(pk__in=[pk for provider, pk in pins if provider != "gmail"])
                   .exclude(status="disconnected").values_list("pk", "user_id", "organization_id", "provider"))
    for run in runs:
        org = run.organization_id
        binding = run.run_request.get("binding_id")
        user = bindings.get((binding, org))
        run.recovery_owner_id = user
        run.recovery_authorized = (user is not None and
            (org not in shared or (shared[org], user) in eligible) and
            all(not pin or ((pin, user) in google if provider == "gmail" else
                (pin, user, org, provider) in external)
                for provider, pin in (run.run_request.get("source_connection_pins") or {}).items()))
