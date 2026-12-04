import json
import logging
import time
import urllib.parse

from django.conf import settings
from django.urls import reverse
from django.db.models import Q

from integrations import http_client as http_requests
from integrations.models import UserIntegration
from content_factory.contract import (
    CONTENT_FACTORY_REQUEST_SOURCE,
    require_roo_request_source,
)
from integrations.utils import normalize_domain
from integrations.services.github_connections import build_github_oauth_url
from content_factory.models import GeneratedComponent

logger = logging.getLogger(__name__)


class ScanError(Exception):
    """Exception raised when a scan fails."""
    pass


class GitHubAuthScanError(ScanError):
    """Exception raised when a scan fails due to invalid GitHub credentials."""
    pass


class TokenRefreshError(Exception):
    """Exception raised when token refresh fails."""
    pass


AUTH_RECONNECT_TEXT = (
    "❌ Scan failed: GitHub token expired. Please reconnect your GitHub account to continue."
)


def build_github_auth_url(slack_user_id: str, domain: str = None, request=None, return_url: str = None) -> str:
    """
    Build the same GitHub auth URL returned by GET /api/v1/integrations/github/auth-url.

    ``return_url`` (when supplied) is carried through the OAuth ``state`` so the
    install callback can send the browser back to the exact page it started from.
    """
    normalized_domain = normalize_domain(domain) if domain else ''

    if normalized_domain:
        return build_github_oauth_url(
            normalized_domain, slack_user_id, request=request, return_url=return_url
        )

    connect_path = reverse('github_connect')
    if request is not None:
        base_connect_url = request.build_absolute_uri(connect_path)
    else:
        redirect_uri = getattr(settings, 'GITHUB_OAUTH_REDIRECT_URI', '')
        parsed = urllib.parse.urlparse(redirect_uri)
        if parsed.scheme and parsed.netloc:
            base_connect_url = urllib.parse.urlunparse(
                (parsed.scheme, parsed.netloc, connect_path, '', '', '')
            )
        else:
            base_connect_url = connect_path

    connect_params = {'slack_user_id': slack_user_id}
    if return_url:
        connect_params['return_url'] = return_url
    return f"{base_connect_url}?{urllib.parse.urlencode(connect_params)}"


def is_github_auth_scan_error_message(message: str) -> bool:
    if not message:
        return False

    normalized = message.lower()
    auth_markers = (
        "github token expired",
        "token expired",
        "access revoked",
        "bad credentials",
        "please reconnect your github account",
        "please re-authenticate",
        "reauthenticate",
        "re-authenticate",
        "token refresh failed",
        "no github token found",
        "no github credentials found",
    )
    return any(marker in normalized for marker in auth_markers)


def coerce_scan_error(message: str) -> ScanError:
    if is_github_auth_scan_error_message(message):
        return GitHubAuthScanError(message)
    return ScanError(message)


def _stringify_content_factory_detail(detail) -> str:
    if isinstance(detail, list):
        parts = []
        for item in detail:
            if isinstance(item, dict):
                message = str(item.get("msg") or item.get("message") or "").strip()
                if not message:
                    continue
                location = item.get("loc") or []
                if isinstance(location, (list, tuple)) and location:
                    location_text = ".".join(str(part) for part in location)
                    parts.append(f"{location_text}: {message}")
                else:
                    parts.append(message)
            elif item:
                parts.append(str(item).strip())
        return "; ".join(part for part in parts if part)

    if isinstance(detail, dict):
        for key in ("message", "error", "detail"):
            value = detail.get(key)
            if value:
                text = _stringify_content_factory_detail(value)
                if text:
                    return text
        return json.dumps(detail)

    return str(detail or "").strip()


def _extract_content_factory_error_detail(response) -> str:
    if response is None:
        return ""

    try:
        data = response.json()
    except Exception:
        data = None

    if isinstance(data, dict):
        for key in ("detail", "error", "message"):
            value = data.get(key)
            if value:
                text = _stringify_content_factory_detail(value)
                if text:
                    return text

    return str(getattr(response, "text", "") or "").strip()


def _build_scan_request_error_message(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    detail = _extract_content_factory_error_detail(response)
    if detail:
        return f"Failed to trigger scan: {detail}"
    return f"Failed to trigger scan: {str(exc)}"


def build_github_reconnect_blocks(slack_user_id: str, domain: str = None) -> tuple[str, list]:
    auth_url = build_github_auth_url(slack_user_id, domain=domain)
    normalized_domain = normalize_domain(domain) if domain else ''
    blocks = [
        {
            "type": "section",
            "text": {
                "type": "mrkdwn",
                "text": AUTH_RECONNECT_TEXT,
            },
        },
        {
            "type": "actions",
            "elements": [
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "Re-connect GitHub",
                        "emoji": True,
                    },
                    "url": auth_url,
                    "action_id": "connect_github",
                    "style": "danger",
                },
                {
                    "type": "button",
                    "text": {
                        "type": "plain_text",
                        "text": "I've Connected - Resume",
                        "emoji": True,
                    },
                    "action_id": "resume_scan",
                    "value": json.dumps({"domain": normalized_domain}),
                    "style": "primary",
                },
            ],
        },
    ]
    return AUTH_RECONNECT_TEXT, blocks


def refresh_github_token(slack_user_id: str) -> dict:
    """
    Refresh the GitHub access token using the stored refresh token.

    Args:
        slack_user_id: The Slack user ID to refresh token for.

    Returns:
        dict with keys: access_token, refresh_token, expires_at

    Raises:
        TokenRefreshError: If refresh fails or no refresh token available.
    """
    from datetime import timedelta
    from django.utils import timezone

    try:
        integration = UserIntegration.objects.get(slack_user_id=slack_user_id)
    except UserIntegration.DoesNotExist:
        raise TokenRefreshError("No integration found for this user.")

    if not integration.github_refresh_token:
        raise TokenRefreshError("No refresh token available. Please re-authenticate with GitHub.")

    # Call GitHub's token refresh endpoint
    started_at = time.monotonic()
    try:
        token_resp = http_requests.post(
            "https://github.com/login/oauth/access_token",
            headers={"Accept": "application/json"},
            data={
                "client_id": settings.GITHUB_OAUTH_CLIENT_ID,
                "client_secret": settings.GITHUB_OAUTH_CLIENT_SECRET,
                "grant_type": "refresh_token",
                "refresh_token": integration.github_refresh_token,
            },
            timeout=(3, 20),
        )
    except Exception as exc:
        duration_ms = (time.monotonic() - started_at) * 1000
        logger.warning(
            "github_http_call_failed action=refresh_user_token slack_user_id=%s duration_ms=%.2f exc_type=%s exc=%r",
            slack_user_id,
            duration_ms,
            exc.__class__.__name__,
            exc,
        )
        raise

    duration_ms = (time.monotonic() - started_at) * 1000
    logger.info(
        "github_http_call action=refresh_user_token slack_user_id=%s status=%s duration_ms=%.2f",
        slack_user_id,
        token_resp.status_code,
        duration_ms,
    )

    if token_resp.status_code != 200:
        logger.error(f"GitHub token refresh failed with status {token_resp.status_code}: {token_resp.text}")
        raise TokenRefreshError(f"GitHub token refresh failed: {token_resp.status_code}")

    token_data = token_resp.json()

    if "error" in token_data:
        error_desc = token_data.get('error_description', token_data.get('error'))
        logger.error(f"GitHub token refresh error: {error_desc}")
        raise TokenRefreshError(f"GitHub token refresh failed: {error_desc}")

    new_access_token = token_data.get("access_token")
    new_refresh_token = token_data.get("refresh_token")
    expires_in = token_data.get("expires_in")

    if not new_access_token:
        raise TokenRefreshError("No access token in refresh response.")

    # Calculate new expiry time
    token_expires_at = None
    if expires_in:
        token_expires_at = timezone.now() + timedelta(seconds=expires_in)

    # Update the integration with new tokens
    integration.github_access_token = new_access_token
    if new_refresh_token:
        integration.github_refresh_token = new_refresh_token
    integration.github_token_expires_at = token_expires_at
    integration.save()

    logger.info(f"Successfully refreshed GitHub token for {slack_user_id}")

    return {
        "access_token": new_access_token,
        "refresh_token": new_refresh_token,
        "expires_at": token_expires_at,
    }


def is_token_expired(integration: UserIntegration) -> bool:
    """
    Check if the GitHub token is expired or about to expire (within 5 minutes).
    """
    from django.utils import timezone

    if not integration.github_token_expires_at:
        # If we don't have expiry info, assume it might be expired
        return True

    # Consider token expired if it expires within 5 minutes
    buffer_time = timezone.timedelta(minutes=5)
    return timezone.now() >= (integration.github_token_expires_at - buffer_time)


def ensure_valid_token(slack_user_id: str) -> str:
    """
    Ensure we have a valid GitHub token, refreshing if necessary.

    Returns the valid access token.

    Raises:
        TokenRefreshError: If token refresh fails.
        ScanError: If no integration exists.
    """
    try:
        integration = UserIntegration.objects.get(slack_user_id=slack_user_id)
    except UserIntegration.DoesNotExist:
        raise ScanError("No integration found for this user.")

    if not integration.github_access_token:
        raise ScanError("No GitHub token found. Please authenticate with GitHub first.")

    # Check if token needs refresh
    if is_token_expired(integration):
        if integration.github_refresh_token:
            logger.info(f"Token expired for {slack_user_id}, attempting refresh...")
            result = refresh_github_token(slack_user_id)
            return result["access_token"]
        else:
            raise TokenRefreshError("Token expired and no refresh token available. Please re-authenticate.")

    return integration.github_access_token


def scan_github_project(
    slack_user_id: str,
    integration: UserIntegration = None,
    progress_callback=None,
    slack_channel_id: str = None,
    slack_thread_ts: str = None,
    domain: str = None,
    scaffold_if_missing: bool = True,
    generate_components: bool = True,
    request_source: str = CONTENT_FACTORY_REQUEST_SOURCE,
) -> dict:
    """
    Trigger a repository scan via Content Factory.

    Args:
        slack_user_id: The Slack user ID to scan for.
        integration: Optional pre-fetched UserIntegration instance.
        progress_callback: Optional function(msg: str) to report progress.
        slack_channel_id: Optional Slack channel ID to maintain thread context.
        slack_thread_ts: Optional Slack thread timestamp to maintain thread context.
        domain: The company's website domain (required for company context scraping).

    Returns:
        dict: Response data from Content Factory.

    Raises:
        ScanError: If validation fails or the external call fails.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    from content_factory.run_backend_facts import create_job_facts
    try:
        request_source = require_roo_request_source(request_source)
    except ValueError as exc:
        raise ScanError(str(exc))

    # Resolve credentials via domain-aware resolution (org-level preferred, domain-verified user-level)
    from organizations.models import Organization
    from content_factory.models import ContentFactoryJob, OrganizationContentConfig
    from integrations.services.article_generation import get_github_credentials_for_domain, ArticleGenerationError

    resolved_domain = normalize_domain(domain)

    try:
        creds = get_github_credentials_for_domain(resolved_domain, slack_user_id)
        github_token = creds['token']
        github_repo = creds['repo']
        cred_source = creds['source']
        logger.info(f"Scan using {cred_source}-level credentials for {resolved_domain}: repo={github_repo}")
    except ArticleGenerationError as e:
        raise coerce_scan_error(str(e))

    # Look up UserIntegration separately for post-scan tracking (not for credentials)
    if integration is None:
        try:
            integration = UserIntegration.objects.get(slack_user_id=slack_user_id)
        except UserIntegration.DoesNotExist:
            integration = None  # OK — org-level creds are sufficient for the scan

    # Call Content Factory
    content_factory_url = getattr(settings, 'CONTENT_FACTORY_URL', 'http://localhost:8001')
    scan_endpoint = f"{content_factory_url.rstrip('/')}/api/runs/scan"

    api_key = getattr(settings, 'CONTENT_FACTORY_API_KEY', None)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key
        logger.info("Using Content Factory API-key authentication")
    else:
        logger.warning("No CONTENT_FACTORY_API_KEY found in settings! Scan request may fail.")

    # Early validation: Verify GitHub access before calling Content Factory
    current_sha = None
    try:
        current_sha = get_latest_repo_sha(github_token, github_repo)
    except http_requests.exceptions.HTTPError as e:
        if e.response.status_code == 401:
            raise GitHubAuthScanError("GitHub token expired. Please reconnect your GitHub account.")
        elif e.response.status_code in [403, 404]:
            raise GitHubAuthScanError("GitHub access revoked or repository not found. Please reconnect your GitHub account.")
        else:
            logger.warning(f"Failed to fetch latest SHA for {github_repo}: {e}")
    except Exception as e:
        logger.warning(f"Failed to fetch latest SHA for {github_repo}: {e}")

    # Prepare existing artifacts if available and resolve domain
    config = None
    existing_artifacts = {}
    try:
        # Try to find config by domain first, then by repo
        if resolved_domain:
            try:
                org = Organization.objects.get(domain=resolved_domain)
                config = getattr(org, 'content_config', None)
            except Organization.DoesNotExist:
                pass
        if config is None:
            config_qs = (
                OrganizationContentConfig.objects
                .select_related('organization')
                .filter(github_repo=github_repo)
            )
            if slack_user_id:
                config_qs = config_qs.filter(
                    Q(connected_slack_user_id=slack_user_id)
                    | Q(connected_slack_user_id__isnull=True)
                )
            config = config_qs.first()
        if config:
            if config.article_template:
                existing_artifacts['article_template'] = config.article_template
            if config.design_guide:
                existing_artifacts['design_guide'] = config.design_guide
            if config.resource_prompt:
                existing_artifacts['resource_prompt'] = config.resource_prompt
            if config.tech_stack:
                existing_artifacts['tech_stack'] = config.tech_stack
            if config.company_context:
                existing_artifacts['company_context'] = config.company_context
            if config.organization and config.organization.domain:
                resolved_domain = resolved_domain or normalize_domain(config.organization.domain)
            # Include existing generated components so CF doesn't regenerate them
            existing_comps = list(
                GeneratedComponent.objects.filter(organization=config.organization)
                .values('name', 'content', 'source')
            )
            if existing_comps:
                existing_artifacts['generated_components'] = existing_comps
    except Exception as e:
        logger.warning(f"Failed to fetch existing artifacts for payload: {e}")

    resolved_domain = normalize_domain(resolved_domain)
    if not resolved_domain:
        raise ScanError("Domain is required for repository scan. Please provide the company's website domain when queueing the scan.")

    cf_data = None
    scan_run_id = None
    try:
        payload = {
            "slack_user_id": slack_user_id,
            "github_repo": github_repo,
            "domain": resolved_domain,
            "request_source": request_source,
            "existing_artifacts": existing_artifacts,
            "scaffold_if_missing": scaffold_if_missing,
            "generate_components": generate_components,
        }

        from content_factory.website_connections import dispatch_contract
        payload.update(dispatch_contract(resolved_domain, payload, action="scan"))
        from content_factory.dispatch_admission import post_dispatch, reserve_user_dispatch
        admitted = reserve_user_dispatch(payload=payload, workflow="repo_scan", domain=resolved_domain, actor_id=slack_user_id)
        cf_response = post_dispatch(admitted, http_requests.post,
            scan_endpoint,
            json=payload,
            headers=headers,
            timeout=(3, 30),
        )
        
        # Handle both 202 Accepted (standard async) and 200 OK with job_id (potential new behavior)
        # If we get a job_id, we treat it as an async task that needs polling.
        start_polling = False
        cf_data = None
        
        if cf_response.status_code in [200, 202]:
            data = cf_response.json()
            # If it has a job_id and status is queued/processing, or just has job_id and we are in 202
            if 'job_id' in data:
                # Check if it's already done (unlikely for 202, possible for 200)
                if data.get('status') in ['completed', 'failed']:
                     # It's already done, just use the result
                     if data.get('status') == 'completed':
                         cf_data = data.get('result')
                     else:
                         raise coerce_scan_error(f"Scan failed immediately: {data.get('error')}")
                else:
                    # It's queued or processing, start polling
                    start_polling = True
            elif cf_response.status_code == 200:
                # Legacy synchronous response (no job_id, just data)
                cf_data = data

        else:
             cf_response.raise_for_status()

        if start_polling:
            data = cf_response.json()
            job_id = data.get('job_id')
            if not job_id:
                raise ScanError("Async response received but no job_id provided.")
            scan_run_id = job_id

            # Create a ContentFactoryJob so callback handlers can look up thread context
            try:
                create_job_facts(
                    job_id=job_id,
                    domain=resolved_domain,
                    slack_user_id=slack_user_id,
                    status='queued',
                    slack_channel_id=slack_channel_id or '',
                    slack_thread_ts=slack_thread_ts or '',
                    request_meta={
                        **{key: payload[key] for key in ('website_connection_id', 'connection_generation', 'repository_id') if key in payload},
                        'type': 'scan',
                        'github_repo': github_repo,
                        'scaffold_if_missing': scaffold_if_missing,
                        'generate_components': generate_components,
                        'request_source': request_source,
                    },
                )
                logger.info(f"Scan job created: {job_id} for {resolved_domain} (channel={slack_channel_id}, thread={slack_thread_ts})")
            except Exception as e:
                logger.warning(f"Could not create ContentFactoryJob for scan {job_id}: {e}")

            status_url = f"{content_factory_url.rstrip('/')}/api/runs/{job_id}"
            
            # Start Polling Loop
            last_progress = ""
            max_retries = 720 # 720 * 5s = 60 minutes max
            
            for _ in range(max_retries):
                time.sleep(5) 
                try:
                    status_resp = http_requests.get(status_url, headers=headers, timeout=(3, 10))
                    if status_resp.status_code == 200:
                        status_data = status_resp.json()
                        state = status_data.get('status')
                        progress_msg = status_data.get('progress')
                        
                        # Report progress if changed
                        if progress_msg and progress_msg != last_progress:
                            last_progress = progress_msg
                            if progress_callback:
                                progress_callback(f"⏳ {progress_msg}")
                        
                        if state in {'completed', 'awaiting_confirmation'}:
                            result_payload = status_data.get('result')
                            if isinstance(result_payload, dict):
                                cf_data = dict(result_payload)
                            else:
                                cf_data = {}
                            for field in (
                                'status',
                                'requested_action',
                                'approve_url',
                                'deny_url',
                                'next_action',
                                'requires_user_action',
                                'resume_hint',
                                'message',
                                'scaffold_status',
                                'scaffold_required',
                                'scaffold_plan',
                                'scaffold_queued',
                                'scaffold_job_id',
                            ):
                                if status_data.get(field) is not None:
                                    cf_data[field] = status_data.get(field)
                            if scan_run_id:
                                cf_data.setdefault('scan_run_id', scan_run_id)
                            break # Done!
                        elif state == 'failed':
                            error_detail = status_data.get('error', 'Unknown error')
                            raise coerce_scan_error(f"Remote scan job failed: {error_detail}")
                        # else: processing/queued, continue loop
                    else:
                        logger.warning(f"Status check returned {status_resp.status_code}")
                except http_requests.exceptions.RequestException as req_err:
                     logger.warning(f"Transient error checking status: {req_err}")
                     
            if not cf_data:
                raise ScanError("Scan timed out or did not complete successfully.")

    except http_requests.exceptions.RequestException as e:
        logger.error(f"Content Factory scan request failed: {e}")
        if hasattr(e, 'response') and e.response is not None:
             logger.error(f"Response status: {e.response.status_code}")
             logger.error(f"Response body: {e.response.text}")
        raise coerce_scan_error(_build_scan_request_error_message(e))
    except ScanError:
        raise
    except Exception as e:
        raise ScanError(f"Unexpected error during scan: {e}")

    # The worker's fenced config PUT/callback is the sole artifact writer.
    # A legacy poll response must not overwrite templates after disconnect or
    # label old scan evidence with a newer repository HEAD.
    scanned_sha = _record_bound_scan_completion(payload, cf_data, integration)
    org_domain = resolved_domain

    logger.info(f"Scan triggered successfully for {slack_user_id}, repo: {github_repo}, domain: {org_domain}, SHA: {current_sha}")

    return {
        "status": "scan_completed",
        "slack_user_id": slack_user_id,
        "github_repo": github_repo,
        "domain": org_domain,
        "scanned_sha": scanned_sha,
        "scan_run_id": scan_run_id,
        "content_factory_response": cf_data,
    }


def _record_bound_scan_completion(binding, result, integration=None):
    """Record legacy scan bookkeeping only under its original website consent."""
    from django.utils import timezone
    from content_factory.website_connections import authority_guard
    from content_factory.website_contract import SHA_PATTERN
    result = result if isinstance(result, dict) else {}
    inventory = result.get("repository_inventory") if isinstance(result.get("repository_inventory"), dict) else {}
    config = result.get("config") if isinstance(result.get("config"), dict) else {}
    sha = str(result.get("source_sha") or result.get("repo_head_sha")
              or inventory.get("source_sha") or inventory.get("repo_head_sha")
              or config.get("last_scanned_sha") or "")
    sha = sha if SHA_PATTERN.fullmatch(sha) else ""
    with authority_guard({**binding, "expected_source_sha": sha}, action="scan") as website:
        if integration:
            integration.refresh_from_db()
            if (integration.github_repo or "").casefold() == website.github_repo.casefold():
                integration.project_scanned = True
                integration.last_scanned_sha = sha or None
                integration.last_scanned_at = timezone.now()
                integration.save(update_fields=["project_scanned", "last_scanned_sha", "last_scanned_at"])
    return sha


def get_latest_repo_sha(token: str, repo_name: str) -> str:
    """
    Fetch the latest commit SHA for the default branch (usually main/master).
    """
    if not token or not repo_name:
        raise ValueError("Token and repo_name required")
    
    # Check simple HEAD first or branch? 
    # Let's try fetching branches first to be safe, or just commits/HEAD
    # Actually, /repos/:owner/:repo/commits/HEAD works for default branch
    url = f"https://api.github.com/repos/{repo_name}/commits/HEAD"

    started_at = time.monotonic()
    try:
        resp = http_requests.get(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github.v3+json",
            },
            timeout=(3, 10)
        )
    except Exception as exc:
        duration_ms = (time.monotonic() - started_at) * 1000
        logger.warning(
            "github_http_call_failed action=get_latest_repo_sha repo=%s duration_ms=%.2f exc_type=%s exc=%r",
            repo_name,
            duration_ms,
            exc.__class__.__name__,
            exc,
        )
        raise

    duration_ms = (time.monotonic() - started_at) * 1000
    logger.info(
        "github_http_call action=get_latest_repo_sha repo=%s status=%s duration_ms=%.2f",
        repo_name,
        resp.status_code,
        duration_ms,
    )
    if resp.status_code == 404:
        # Fallback to master if HEAD fails (unlikely)
        pass
        
    resp.raise_for_status()
    data = resp.json()
    return data['sha']


def standalone_reviewed_setup_required():
    """Return the closed handoff for an old command without current setup consent."""
    return {"status": "needs_user", "error_code": "reviewed_setup_required",
        "next_action": "review_website_setup", "next_path": "/my-startup/website",
        "message": "Open My startup, then Website, and review the current articles setup before starting."}


def scaffold_articles_directory(
    domain: str,
    slack_user_id: str,
    github_token: str,
    github_repo: str,
    slack_channel_id: str = None,
    slack_thread_ts: str = None,
) -> dict:
    """
    Trigger articles directory scaffolding via Content Factory.

    CF handles all the heavy lifting (pillar strategy, tech stack, path patterns)
    using the domain to look up its own stored config. We just need to pass
    credentials and context.

    Returns:
        dict with job_id and status.

    Raises:
        ScanError: If the API call fails.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    from content_factory.website_connections import require_unlocked_remote_call
    require_unlocked_remote_call()
    from content_factory.run_ownership import admission_enabled
    if admission_enabled():
        # This legacy command carries no reviewed surface or Roo receipt.
        # The current setup route owns the complete typed recipe and admission.
        return standalone_reviewed_setup_required()
    from content_factory.run_backend_facts import create_job_facts

    content_factory_url = getattr(settings, 'CONTENT_FACTORY_URL', 'http://localhost:8001')
    scaffold_endpoint = f"{content_factory_url.rstrip('/')}/api/runs/scaffold"

    api_key = getattr(settings, 'CONTENT_FACTORY_API_KEY', None)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key

    payload = {
        "domain": domain,
        "slack_user_id": slack_user_id,
        "github_repo": github_repo,
    }

    logger.info(f"Triggering article scaffolding for {domain}")

    try:
        from content_factory.website_connections import dispatch_contract
        payload.update(dispatch_contract(domain, payload, action="setup"))
        from content_factory.dispatch_admission import post_dispatch, reserve_user_dispatch
        admitted = reserve_user_dispatch(payload=payload, workflow="scaffold_articles", domain=domain, actor_id=slack_user_id)
        response = post_dispatch(admitted, http_requests.post,
            scaffold_endpoint,
            json=payload,
            headers=headers,
            timeout=(3, 30),
        )

        if response.status_code in [200, 202]:
            data = response.json()
            from content_factory.vibe_marketing_views import _remote_response_write_guard
            with _remote_response_write_guard(data, workflow="scaffold_articles", binding=payload):
                job_id = data.get('job_id')

                if job_id:
                    create_job_facts(
                        job_id=job_id,
                        domain=domain,
                        slack_user_id=slack_user_id,
                        status='queued',
                        slack_channel_id=slack_channel_id or '',
                        slack_thread_ts=slack_thread_ts or '',
                        request_meta={**payload, 'type': 'scaffold_articles'},
                    )
                    logger.info(f"Scaffold job created: {job_id} for {domain}")

                return {
                    "job_id": job_id,
                    "status": data.get('status', 'queued'),
                }
        elif response.status_code == 412:
            # Content Factory prerequisite check failed
            try:
                data = response.json()
                missing_step = data.get('missing_step', 'unknown')
                cf_message = data.get('message', 'Prerequisite step missing')
            except Exception:
                missing_step = 'unknown'
                cf_message = response.text
            raise ScanError(
                f"PREREQUISITE_MISSING: {cf_message} (missing: {missing_step})"
            )
        else:
            logger.error(f"Content Factory scaffold failed: {response.status_code} - {response.text}")
            raise ScanError(f"Scaffold request failed: {response.status_code}")

    except http_requests.exceptions.RequestException as e:
        logger.error(f"Failed to connect to Content Factory for scaffolding: {e}")
        raise ScanError(f"Failed to trigger scaffolding: {str(e)}")


def decide_scan_scaffold(
    *,
    scan_run_id: str,
    decision: str,
    domain: str,
    slack_user_id: str,
    slack_channel_id: str = None,
    slack_thread_ts: str = None,
) -> dict:
    """Approve or deny a scaffold proposal for a repo scan run."""
    from content_factory.service_capabilities import require_writable
    require_writable()
    from content_factory.run_backend_facts import save_job_facts, update_or_create_job_facts
    from content_factory.website_connections import require_unlocked_remote_call
    require_unlocked_remote_call()
    from content_factory.models import ContentFactoryJob

    normalized_decision = str(decision or "").strip().lower()
    if normalized_decision not in {"approve", "deny"}:
        raise ValueError("decision must be 'approve' or 'deny'")

    content_factory_url = getattr(settings, 'CONTENT_FACTORY_URL', 'http://localhost:8001')
    action_endpoint = (
        f"{content_factory_url.rstrip('/')}/api/runs/{scan_run_id}/approve"
        if normalized_decision == "approve"
        else f"{content_factory_url.rstrip('/')}/api/runs/{scan_run_id}/deny"
    )

    api_key = getattr(settings, 'CONTENT_FACTORY_API_KEY', None)
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["X-API-KEY"] = api_key

    logger.info(
        "Submitting scaffold %s for run %s (%s)",
        normalized_decision,
        scan_run_id,
        domain,
    )

    admitted_child = None
    from content_factory.run_ownership import RunOwnershipConflict
    try:
        from content_factory.website_connections import dispatch_contract
        binding = dispatch_contract(domain, {}, action="setup", source_run_id=scan_run_id) if normalized_decision == "approve" else {}
        if normalized_decision == "approve":
            from workflow_runs.models import ContentFactoryRun
            from content_factory.run_child_admission import prepare_scan_child_dispatch
            from integrations.services.github_installations import resolve_user_for_actor_id
            parent = ContentFactoryRun.objects.filter(run_id=scan_run_id).first()
            from content_factory.run_ownership import admission_enabled
            if parent is None and admission_enabled():
                raise ScanError("Run a fresh website scan before approving this setup.")
            if parent is not None:
                if parent.domain != domain:
                    raise ScanError("The approved scan belongs to a different startup.")
                admitted_child = prepare_scan_child_dispatch(run=parent,
                    user=resolve_user_for_actor_id(slack_user_id), actor_id=slack_user_id, payload=binding)
        response = http_requests.post(
            action_endpoint,
            json=binding,
            headers=headers,
            timeout=(3, 30),
        )
        try:
            data = response.json() if response.content else {}
        except ValueError:
            if admitted_child is None:
                raise
            from content_factory.dispatch_admission import resolve_dispatch_outcome
            holding = resolve_dispatch_outcome(admitted_child)
            return {"status_code": holding.status_code, "data": holding.json()}
        if admitted_child is not None:
            from content_factory.run_child_admission import accept_scan_child_response
            accept_scan_child_response(admitted_child, data, status_code=response.status_code)

        if response.status_code in [200, 202]:
            from content_factory.vibe_marketing_views import _remote_response_write_guard
            with _remote_response_write_guard(data, workflow="scaffold_articles", binding=binding):
                parent_job = ContentFactoryJob.objects.filter(job_id=scan_run_id).first()
                if parent_job:
                    parent_job.status = 'confirmed' if normalized_decision == 'approve' else 'cancelled'
                    parent_meta = dict(parent_job.request_meta or {})
                    parent_meta.update(
                        {
                            'type': parent_meta.get('type') or 'scan',
                            'scaffold_decision': normalized_decision,
                            'scaffold_status': data.get('status') or parent_meta.get('scaffold_status'),
                        }
                    )
                    parent_job.request_meta = parent_meta
                    save_job_facts(parent_job, update_fields=['status', 'request_meta', 'updated_at'])

                scaffold_job_id = data.get('scaffold_job_id')
                if normalized_decision == 'approve' and scaffold_job_id:
                    update_or_create_job_facts(
                        job_id=scaffold_job_id,
                        defaults={
                            'domain': domain,
                            'slack_user_id': slack_user_id,
                            'status': 'queued',
                            'slack_channel_id': slack_channel_id or '',
                            'slack_thread_ts': slack_thread_ts or '',
                            'request_meta': {
                                'type': 'scaffold_articles',
                                'parent_scan_run_id': scan_run_id,
                                **binding,
                            },
                        },
                    )

                return {
                    "status_code": response.status_code,
                    "data": data,
                }

        logger.error(
            "Content Factory scaffold %s failed for %s: %s - %s",
            normalized_decision,
            scan_run_id,
            response.status_code,
            response.text,
        )
        return {
            "status_code": response.status_code,
            "data": data or {"error": response.text or "Unknown Content Factory error"},
        }
    except RunOwnershipConflict as exc:
        raise ScanError("The scan approval or current website permission changed.") from exc
    except http_requests.exceptions.RequestException as e:
        if admitted_child is not None:
            from content_factory.dispatch_admission import resolve_dispatch_outcome
            holding = resolve_dispatch_outcome(admitted_child)
            return {"status_code": holding.status_code, "data": holding.json()}
        logger.error("Failed to connect to Content Factory for scaffold %s: %s", normalized_decision, e)
        raise ScanError(f"Failed to submit scaffold {normalized_decision}: {str(e)}")


def trigger_scan_async(
    slack_user_id: str,
    slack_channel_id: str = None,
    slack_thread_ts: str = None,
    domain: str = None,
    request_source: str = CONTENT_FACTORY_REQUEST_SOURCE,
):
    """
    Trigger a scan in a background thread.
    Logs errors instead of raising them (fire-and-forget).
    All progress updates are sent as threaded replies to the initial message.
    """
    from content_factory.service_capabilities import require_writable
    require_writable()
    import threading
    from integrations.services.slack import SlackService

    def _run_scan():
        # Notify start and capture thread_ts
        thread_ts = slack_thread_ts
        
        # If we have context, use it
        if slack_channel_id and thread_ts:
            SlackService.send_message(
                slack_channel_id,
                "🔍 I'm starting a deeper scan of your repository...",
                thread_ts=thread_ts
            )
        else:
            # Fallback to DM if no context provided (legacy behavior)
            success, thread_ts = SlackService.send_dm(
                slack_user_id, 
                "🔍 I'm starting a deeper scan of your repository to understand the project structure..."
            )
            if not success:
                logger.error(f"Failed to send initial scan DM for {slack_user_id}")
                return
        
        def _progress_listener(msg):
            # Helper to send concise progress updates as threaded replies
            if slack_channel_id:
                SlackService.send_message(slack_channel_id, msg, thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, msg, thread_ts=thread_ts)
        
        try:
            # Pass the listener to report progress
            result = scan_github_project(
                slack_user_id, 
                progress_callback=_progress_listener,
                domain=domain,
                slack_channel_id=slack_channel_id,
                slack_thread_ts=thread_ts,
                scaffold_if_missing=True,
                generate_components=True,
                request_source=request_source,
            )
            
            import json as _json

            scan_domain = result.get('domain', domain)
            scan_run_id = str(result.get('scan_run_id') or '').strip()
            logger.info(f"Background scan completed: {result}")

            # Build success message with component info + scaffold confirmation buttons
            cf_response = result.get('content_factory_response', {}) or {}
            generated_components = cf_response.get('generated_components', [])
            requested_action = str(cf_response.get('requested_action') or '').strip()
            scaffold_status = str(cf_response.get('scaffold_status') or '').strip()
            approval_required = (
                requested_action == 'scaffold_publish_route'
                and scaffold_status == 'approval_required'
                and bool(scan_run_id)
            )

            # Check if scaffolding is available
            has_pillars = False
            already_scaffolded = False
            try:
                from organizations.models import Organization
                from content_factory.models import OrganizationContentConfig
                scaffold_org = Organization.objects.get(domain=scan_domain)
                scaffold_config = scaffold_org.content_config
                already_scaffolded = scaffold_config.articles_scaffolded
                pillar_strategy = (
                    cf_response.get('pillar_strategy') or
                    scaffold_config.pillar_strategy or
                    {}
                )
                has_pillars = bool(pillar_strategy.get('pillars'))
            except (Organization.DoesNotExist, OrganizationContentConfig.DoesNotExist):
                pass

            if generated_components:
                comp_names = [c.get('name', '?') for c in generated_components[:8]]
                comp_list = "\n".join(f"  • {name}" for name in comp_names)
                if len(generated_components) > 8:
                    comp_list += f"\n  • ...and {len(generated_components) - 8} more"

                # Build pillar summary from strategy
                pillar_line = ""
                if has_pillars:
                    pillars = pillar_strategy.get('pillars', [])
                    p_names = [p.get('name', '') for p in pillars if p.get('name')]
                    if p_names:
                        pillar_display = ", ".join(p_names[:6])
                        if len(p_names) > 6:
                            pillar_display += f", +{len(p_names) - 6} more"
                        pillar_line = f"\n\n*{len(p_names)} content pillars:* {pillar_display}"

                if approval_required and not already_scaffolded:
                    text_body = (
                        f"✅ *Scan complete for {scan_domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{len(generated_components)} article components* "
                        f"matched to your website's design:\n"
                        f"{comp_list}{pillar_line}\n\n"
                        f"The next step is to create an articles directory in your repo. "
                        f"This will set up content pillar directories, article components, "
                        f"an index page, and a demo article — submitted as a PR for your review."
                    )
                    blocks = [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": text_body}
                        },
                        {
                            "type": "actions",
                            "block_id": f"scaffold_confirm_{scan_domain}",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Create Articles Directory"},
                                    "style": "primary",
                                    "action_id": "scaffold_confirm",
                                    "value": _json.dumps({
                                        "domain": scan_domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": slack_channel_id or "",
                                        "thread_ts": thread_ts or "",
                                        "scan_run_id": scan_run_id,
                                    })
                                },
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Skip for now"},
                                    "action_id": "scaffold_skip",
                                    "value": _json.dumps({
                                        "domain": scan_domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": slack_channel_id or "",
                                        "thread_ts": thread_ts or "",
                                        "scan_run_id": scan_run_id,
                                    })
                                }
                            ]
                        }
                    ]
                    fallback_text = f"✅ Scan complete for {scan_domain}! Generated {len(generated_components)} components."
                elif has_pillars and not already_scaffolded:
                    fallback_text = (
                        f"✅ *Scan complete for {scan_domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{len(generated_components)} article components* "
                        f"matched to your website's design:\n{comp_list}{pillar_line}\n\n"
                        f"This scan did not include scaffold approval metadata. Please run a fresh scan before creating the articles directory."
                    )
                    blocks = None
                else:
                    fallback_text = (
                        f"✅ *Scan complete for {scan_domain}!*\n\n"
                        f"I've analysed your codebase and generated "
                        f"*{len(generated_components)} article components* "
                        f"matched to your website's design:\n{comp_list}\n\n"
                        f"These components will be used to create articles that look native to your site.\n\n"
                        f"Would you like me to write your first article? Just say:\n"
                        f"  `@Roo write me an article about [topic]`"
                    )
                    blocks = None
            else:
                if approval_required and not already_scaffolded:
                    text_body = (
                        f"✅ *Scan complete for {scan_domain}!*\n\n"
                        f"I've analysed your repository and the next step is to create an articles directory in your repo.\n\n"
                        f"This will set up the safe publish route as a PR for your review."
                    )
                    blocks = [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": text_body}
                        },
                        {
                            "type": "actions",
                            "block_id": f"scaffold_confirm_{scan_domain}",
                            "elements": [
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Create Articles Directory"},
                                    "style": "primary",
                                    "action_id": "scaffold_confirm",
                                    "value": _json.dumps({
                                        "domain": scan_domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": slack_channel_id or "",
                                        "thread_ts": thread_ts or "",
                                        "scan_run_id": scan_run_id,
                                    })
                                },
                                {
                                    "type": "button",
                                    "text": {"type": "plain_text", "text": "Skip for now"},
                                    "action_id": "scaffold_skip",
                                    "value": _json.dumps({
                                        "domain": scan_domain,
                                        "slack_user_id": slack_user_id,
                                        "channel_id": slack_channel_id or "",
                                        "thread_ts": thread_ts or "",
                                        "scan_run_id": scan_run_id,
                                    })
                                }
                            ]
                        }
                    ]
                    fallback_text = f"✅ Scan complete for {scan_domain}!"
                else:
                    fallback_text = (
                        f"✅ *Scan complete for {scan_domain}!*\n\n"
                        f"I've analysed your codebase and I'm ready to help. "
                        f"You can now ask me to create blog pages or other content.\n\n"
                        f"To get started, say:\n"
                        f"  `@Roo write me an article about [topic]`"
                    )
                    blocks = None

            if slack_channel_id:
                SlackService.send_message(slack_channel_id, fallback_text, blocks=blocks, thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, fallback_text, blocks=blocks, thread_ts=thread_ts)

        except GitHubAuthScanError as e:
            logger.error(f"Background scan auth failed for {slack_user_id}: {e}")
            fallback_text, blocks = build_github_reconnect_blocks(slack_user_id, domain=domain)
            if slack_channel_id:
                SlackService.send_message(slack_channel_id, fallback_text, blocks=blocks, thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, fallback_text, blocks=blocks, thread_ts=thread_ts)
        except ScanError as e:
            logger.error(f"Background scan failed for {slack_user_id}: {e}")
            if slack_channel_id:
                SlackService.send_message(slack_channel_id, f"❌ Scan failed: {str(e)}", thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, f"❌ Scan failed: {str(e)}", thread_ts=thread_ts)
        except Exception as e:
            logger.exception(f"Unexpected error in background scan for {slack_user_id}: {e}")
            if slack_channel_id:
                SlackService.send_message(slack_channel_id, "❌ An unexpected error occurred while scanning your repository.", thread_ts=thread_ts)
            else:
                SlackService.send_dm(slack_user_id, "❌ An unexpected error occurred while scanning your repository.", thread_ts=thread_ts)

    thread = threading.Thread(target=_run_scan, daemon=True)
    thread.start()
    logger.info(f"Triggered background scan for {slack_user_id}")
