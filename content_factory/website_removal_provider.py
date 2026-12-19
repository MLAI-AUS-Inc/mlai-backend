"""Restricted provider I/O for reviewed article removal, always outside SQL transactions."""
import re
from hashlib import sha256
from contextlib import contextmanager
from urllib.parse import quote

from integrations import http_client
from .website_connections import require_unlocked_remote_call, verify_repository_access
from .website_contract import SHA_PATTERN, WebsiteAuthorityError
from .website_removal_manifest import digest, invalid, selection
from .website_tokens import read_ci_provider_json


def verify_actor(site, user):
    require_unlocked_remote_call()
    metadata = verify_repository_access(user=user, repo=site.github_repo,
                                        organization=site.organization, repository_id=site.repository_id)
    if (metadata["github_repo"].lower() != site.github_repo.lower()
            or metadata["repository_id"] != site.repository_id
            or str(metadata["installation_id"]) != site.installation_id or not site.branch):
        raise invalid("Check the current website and its access before removing articles.")


def worker_scope(payload):
    inventory = payload["inventory"]
    return {"removal_scope": payload["scope"], "branch": payload["binding"]["branch"],
            "app_root": payload["binding"]["app_root"], "directory_path": inventory["directory_path"],
            "setup_run_id": inventory["setup_run_id"], "article_selection_digest": digest(selection(inventory))}


def worker_request(operation, *, apply=False, reconcile_only=False):
    from .website_operations import deletion_epoch
    from .vibe_marketing_views import _content_factory_headers, _content_factory_remote_config

    require_unlocked_remote_call()
    site = operation.connection
    remote = _content_factory_remote_config()
    if not remote["enabled"]:
        raise invalid("The private preview service isn’t available. Try again later.")
    body = {"website_connection_id": str(site.pk), "connection_generation": operation.generation,
            "repository_id": site.repository_id,
            "domain": site.organization.domain, "github_repo": site.github_repo,
            "operation_id": str(operation.pk), "operation_attempt": 1, "deletion_epoch": deletion_epoch(site),
            **worker_scope(operation.payload), **selection(operation.payload["inventory"])}
    if apply:
        approved = operation.payload["approved_restoration"]
        body.update(approved=True, expected_base_sha=approved["expected_base_sha"],
                    plan_digest=approved["plan_digest"], idempotency_key=operation.idempotency_key,
                    reconcile_only=reconcile_only)
    action = "restoration-apply" if apply else "restoration-plan"
    response = http_client.post(f"{remote['base_url']}/api/connections/{site.pk}/{action}",
                                headers=_content_factory_headers(), json=body, timeout=(3, 125),
                                allow_redirects=False)
    response.raise_for_status()
    if response.status_code != 200:
        raise invalid()
    result = response.json()
    if not apply:
        expected = {key: value for key, value in body.items()
                    if key not in {"articles", "keep_articles", "operation_attempt"}}
        binding = result.get("binding")
        if (not isinstance(binding, dict) or binding.get("connection_target_id")
                or any(binding.get(k) != v for k, v in expected.items())):
            raise invalid("The preview was made for another website or selection. Review removal again.")
    return result


def github_pr(site, url):
    match = re.fullmatch(r"https://github\.com/" + re.escape(site.github_repo) + r"/pull/([1-9][0-9]*)", url or "")
    if not match:
        raise invalid("We couldn’t verify the proposed website change.")
    return f"https://api.github.com/repos/{site.github_repo}/pulls/{match[1]}"


def check_workflow_grant(site, plan):
    """Check workflow policy before review and again before possible submission."""
    if not plan.get("workflow_paths"):
        return
    from .website_live_verification import new_journey_selected
    from integrations.services.github_app import GitHubAppTokenError, require_installation_workflow_permissions
    if (new_journey_selected(site.organization)
            or plan["workflow_paths"] != [".github/workflows/mlai-articles-verification.yml"]):
        raise invalid("An older website check needs a separate review before removal.")
    require_unlocked_remote_call()
    try:
        require_installation_workflow_permissions(site.installation_id)
    except GitHubAppTokenError as exc:
        raise invalid("Check website permissions with your developer before removing the older verification file.") from exc


def proposal_branch(op):
    return "content-factory/cleanup-" + sha256(op.idempotency_key.encode()).hexdigest()[:24]


def validate_applied(operation, result):
    """Every acknowledged PR, including a reported closure, still needs direct readback."""
    plan = operation.payload["plan"]
    if (result.get("schema_version") != 3
            or result.get("status") not in {"pr_opened", "awaiting_deployment", "attention_required"}
            or result.get("branch") != proposal_branch(operation)
            or result.get("plan_digest") != plan["plan_digest"] or result.get("base_sha") != plan["source_sha"]
            or not SHA_PATTERN.fullmatch(str(result.get("head_sha") or ""))
            or result.get("expected_tree_sha") != plan["expected_tree_sha"]):
        raise invalid("We need to check whether the proposed change was created.")
    github_pr(operation.connection, result.get("pr_url"))
    return {"pr_url": result["pr_url"], "head_sha": result["head_sha"], "branch": result["branch"],
            "tree_sha": result["expected_tree_sha"]}


@contextmanager
def credential(site, *, write=False, deployment=False):
    """Revoke the temporary GitHub credential even if an observation fails."""
    require_unlocked_remote_call()
    keys = {"repository": site.github_repo, "repository_id": site.repository_id,
            "installation_id": site.installation_id}
    from integrations.services.github_app import (
        create_installation_access_token, GitHubInstallationAccessRequired,
    )
    if deployment:
        keys["permission_profile"] = "deployment_evidence"
    try:
        token = create_installation_access_token(**keys, permission_mode="write" if write else "read", use_cache=False)
    except GitHubInstallationAccessRequired as exc:
        raise invalid("We need access to your website’s deployment history before we can verify removal.") from exc
    headers = {"Authorization": f"Bearer {token.token}", "Accept": "application/vnd.github+json"}
    try:
        yield headers
    finally:
        try:
            http_client.delete("https://api.github.com/installation/token", headers=headers, timeout=(3, 8))
        except Exception:
            pass


def _pull(site, headers, url):
    data = read_ci_provider_json(github_pr(site, url), headers=headers)
    base, head = data["base"], data["head"]
    if (base["repo"]["id"] != site.repository_id or head["repo"]["id"] != site.repository_id
            or base["ref"] != site.branch or not head["ref"] or head["ref"] == site.branch
            or not SHA_PATTERN.fullmatch(head["sha"]) or data["html_url"] != url):
        raise invalid()
    return data


def _check_proposal_files(site, headers, pull, url, paths):
    """Reject unrelated additions, renames and incomplete or paginated proposals."""
    if not paths or len(paths) > 100 or pull.get("changed_files") != len(paths):
        raise invalid("The proposed change includes other work.")
    rows = _provider_rows(github_pr(site, url) + "/files?per_page=100", headers, files=True)
    if (len(rows) != len(paths) or {row.get("filename") for row in rows} != set(paths)
            or any(row.get("status") not in {"added", "modified", "removed"} for row in rows)):
        raise invalid("The proposed files no longer match this article.")


def withdrawal_plan(op):
    """Match an applied combined receipt or the publisher's exact split push and PR receipts."""
    site = op.connection
    entry = op.payload["inventory"]["selected"][0]
    matches = list(site.repository_mutations.filter(pr_url=entry["url"], status="applied")[:2])
    if len(matches) != 1:
        raise invalid("We couldn’t match this proposal to one article.")
    receipt = matches[0]
    with credential(site) as headers:
        pull = _pull(site, headers, entry["url"])
        head = pull["head"]["sha"]
        if (pull["state"] != "open" or pull["merged"] is not False or receipt.branch != pull["head"]["ref"]
                or not receipt.run_id or receipt.generation > site.generation):
            raise invalid()
        mutation = receipt
        if not receipt.files and not receipt.head_sha and receipt.base_sha == head:
            pushed = list(site.repository_mutations.filter(generation=receipt.generation, branch=receipt.branch,
                run_id=receipt.run_id, status="applied", head_sha=head, pr_url="").exclude(files=[])[:2])
            if len(pushed) != 1:
                raise invalid("We couldn’t match the proposed change to the original article files.")
            mutation = pushed[0]
        paths = sorted(f["path"] for f in mutation.files)
        if (mutation.head_sha != head or not paths
                or any(f.get("kind") != "published_article" for f in mutation.files)
                or (entry["content_path"] and entry["content_path"] not in paths)
                or (not entry["content_path"] and entry["sourceRunId"] != receipt.run_id)):
            raise invalid("This proposed change has changed or includes other work.")
        _check_proposal_files(site, headers, pull, entry["url"], paths)
    return {"head_sha": head, "branch": receipt.branch, "pr_url": entry["url"], "files": paths}


def withdraw(op, *, reconcile_only):
    """Withdraw an exact owned proposal. Never delete its branch or a published article."""
    from .website_removal import revalidate_claim
    site, plan = op.connection, op.payload["plan"]
    with credential(site, write=not reconcile_only) as headers:
        pull = _pull(site, headers, plan["pr_url"])
        if pull["head"]["sha"] != plan["head_sha"] or pull["head"]["ref"] != plan["branch"] or pull["merged"] is not False:
            raise invalid()
        if pull["state"] == "open" and not reconcile_only:
            _check_proposal_files(site, headers, pull, plan["pr_url"], plan["files"])
            revalidate_claim(op)
            response = http_client.patch(github_pr(site, plan["pr_url"]), headers=headers,
                                         json={"state": "closed"}, timeout=(3, 15), allow_redirects=False)
            response.raise_for_status()
            pull = _pull(site, headers, plan["pr_url"])
        if pull["state"] != "closed" or pull["merged"] is not False or pull["head"]["sha"] != plan["head_sha"]:
            raise invalid()


def _verified_merge(site, pr, headers):
    pull = _pull(site, headers, pr["pr_url"])
    if pull["head"]["sha"] != pr["head_sha"] or pull["head"]["ref"] != pr["branch"]:
        raise invalid("The proposed change was edited. Check the website before continuing.")
    if pull.get("merged") is False and pull["state"] in ("closed", "open"):
        return pull["state"], None
    source = pull.get("merge_commit_sha")
    if pull.get("merged") is not True or not SHA_PATTERN.fullmatch(str(source or "")):
        raise invalid()
    base = f"https://api.github.com/repos/{site.github_repo}/commits/"
    current = read_ci_provider_json(base + quote(site.branch, safe=""), headers=headers)
    if current["sha"] != source or current["commit"]["tree"]["sha"] != pr["tree_sha"]:
        raise invalid("The current website version differs from the reviewed removal.")
    return "merged", source


def _provider_rows(url, headers, *, files=False):
    """Read bounded deployment or proposal records on the authorized repository."""
    require_unlocked_remote_call()
    response = http_client.get(url, headers=headers, timeout=(3, 15), allow_redirects=False)
    response.raise_for_status()
    rows = response.json()
    if (response.status_code != 200 or not isinstance(rows, list) or len(rows) > 100
            or any(not isinstance(row, dict) or (not files and type(row.get("id")) is not int) for row in rows)):
        raise invalid()
    return rows


def _deployed(site, sha, headers):
    """Only the latest production deployment, for the exact public origin and head, qualifies."""
    from urllib.parse import urlsplit
    base = f"https://api.github.com/repos/{site.github_repo}/deployments"
    rows = _provider_rows(base + "?per_page=100", headers)
    production = [row for row in rows if row.get("production_environment") is True]
    if not production:
        return False
    row = max(production, key=lambda item: item["id"])
    if (row.get("sha") != sha or row.get("transient_environment") is not False
            or row.get("ref") not in {sha, site.branch, "refs/heads/" + site.branch}):
        return False
    statuses = _provider_rows(f"{base}/{row['id']}/statuses?per_page=1", headers)
    if len(statuses) != 1 or statuses[0].get("state") != "success":
        return False
    status = statuses[0]
    origin = urlsplit(status.get("environment_url") or "")
    apex = site.organization.domain.lower().removeprefix("www.")
    return (origin.scheme == "https" and origin.netloc.lower() in {apex, "www." + apex}
            and origin.path in ("", "/") and not origin.query and not origin.fragment
            and status.get("environment", row.get("environment")) == row.get("environment"))


def _observe(domain, path, expected, removed_links, *, inventory=None, original=None):
    """Check the live page, meaningful retained work and navigation against the original site."""
    from .website_live_fetch import fetch_live_route
    try:
        body, _ = fetch_live_route("https://" + domain + path, domain, expected_status=expected)
    except WebsiteAuthorityError:
        return False
    if expected == 404:
        return True
    # For static public sites the changed index must no longer link to the
    # removed pages. Refuse app shells and generic outage/login responses.
    from bs4 import BeautifulSoup
    from urllib.parse import urljoin, urlsplit
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup.select("script, style, template, noscript, [hidden], [aria-hidden=true]"):
        tag.decompose()

    def text(node):
        return " ".join(node.get_text(" ", strip=True).casefold().split()) if node else ""

    root = soup.select_one("main") or soup.select_one("article") or soup.body or soup
    content = text(root)
    heading = text(root.find("h1") or root.find("h2"))
    title = text(soup.title)
    if (len(content) < 20 or not heading or not title
            or re.search(r"\b(?:404|page not found|log in|sign in|access denied|coming soon|under maintenance)\b",
                         title + " " + heading, re.I)):
        return False
    signature = digest([title, heading])
    if original and original.get("signatures", {}).get(path) != signature:
        return False
    links = set()
    apex = domain.lower().removeprefix("www.")
    for link in soup.find_all("a", href=True):
        target = urlsplit(urljoin(f"https://{domain}{path}", link["href"]))
        if target.hostname in {apex, "www." + apex}:
            links.add(target.path.rstrip("/"))
    if removed_links & links:
        return False
    if inventory:
        items = inventory["retained"] + ([] if original else inventory["selected"])
        if path == inventory["directory_path"]:
            if any(not any(link.rstrip("/") in links for link in item["paths"]) for item in items):
                return False
        for item in items:
            if path in item["paths"]:
                name = " ".join(item["title"].casefold().split())
                if not name or name not in content:
                    return False
    return signature


def preflight(op):
    """Verify original routes and deploy observability before requesting any approval."""
    site = op.connection
    with credential(site, deployment=True) as headers:
        url = f"https://api.github.com/repos/{site.github_repo}/commits/" + quote(site.branch, safe="")
        sha = read_ci_provider_json(url, headers=headers)["sha"]
        if not SHA_PATTERN.fullmatch(sha) or not _deployed(site, sha, headers):
            raise invalid("We can’t verify website updates here yet. Ask your developer to check the deployment.")
    inv = op.payload["inventory"]
    original = op.payload.get("original") or {"sha": sha, "verified": []}
    if original["sha"] != sha:
        raise invalid()
    owners = {"/": "home", inv["directory_path"]: "listing"}
    for row in inv["selected"] + inv["retained"]:
        owners.update({path: row["id"] for path in row["paths"]})
    paths = set(owners)
    verified = set(original["verified"])
    signatures = dict(original.get("signatures", {}))
    for path in sorted(paths - verified)[:12]:
        signature = _observe(site.organization.domain, path, 200, set(), inventory=inv)
        if not signature or any(value == signature and owners[key] != owners[path]
                                for key, value in signatures.items()):
            raise invalid("We couldn’t verify every original page. Nothing has been removed.")
        signatures[path] = signature
        verified.add(path)
    return {"sha": sha, "verified": sorted(verified), "signatures": signatures}, paths == verified


def observe(op):
    """Confirm the actual reviewed tree and every route, persisting progress across batches."""
    site = op.connection
    with credential(site, deployment=True) as headers:
        state, sha = _verified_merge(site, op.payload["provider"], headers)
        if state != "merged":
            return state, {}, None
        if not _deployed(site, sha, headers):
            return "deploying", {}, None
    routes = op.payload["plan"]["routes"]
    progress = op.payload.get("observed") or {}
    verified = set(progress.get("verified", [])) if progress.get("sha") == sha else set()
    removed = {path.rstrip("/") for path, status in routes.items() if status == 404}
    for path in sorted(set(routes) - verified)[:12]:
        if _observe(site.organization.domain, path, routes[path], removed,
                    inventory=op.payload["inventory"], original=op.payload["plan"]["original"]):
            verified.add(path)
    result = {"sha": sha, "verified": sorted(verified)}
    unresolved = sum(not set(item["paths"]).issubset(verified) for item in op.payload["inventory"]["selected"])
    if len(verified) < len(routes):
        return "deploying", result, unresolved
    with credential(site, deployment=True) as headers:
        if _verified_merge(site, op.payload["provider"], headers) != ("merged", sha) or not _deployed(site, sha, headers):
            raise invalid()
    return "completed", result, 0
