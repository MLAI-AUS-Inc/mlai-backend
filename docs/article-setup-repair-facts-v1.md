# Website setup diagnostics v1

This optional extension applies to new `article_system_setup` jobs in the durable setup delivery protocol (B5). Scans, editorial feedback, independent review children, existing drafts and article publication do not enroll. A diagnosis grants no approval, site mutation, retry, credit, or authority to contact an agent.

## Deployment and rollback

1. Ship the compatible backend readers first. Callback, snapshot and reconciliation must accept the shared `contracts/repair-facts-v1.example.json` and reject the malformed controls. Keep the existing failure registry and pinned setup schema unchanged. The backend adds only the two allowed top-level result fields to a fresh copy of the schema, then checks their exact combinations in code.
2. Ship the compatible Content Factory API, worker and dedicated verifier together. Use the normal B5 prerequisites on the existing allowlist. The producer requires `CONTENT_FACTORY_SETUP_DELIVERY_V1_ENABLED`, `CONTENT_FACTORY_SETUP_DELIVERY_V1_SEND_ENABLED` and `CONTENT_FACTORY_ARTICLES_FAILURE_TAXONOMY_EMIT_ENABLED`. A complete original compile diagnosis additionally requires `CONTENT_FACTORY_ARTICLES_REPRODUCIBLE_BUILDS_ENABLED`, a matching E1 repository fingerprint, a selected application and an isolated immutable verifier image.
3. Only after confirming both sides, enable the backend's default-off `CONTENT_FACTORY_REPAIR_FACTS_V1_ENABLED` for newly reserved setup attempts already covered by `CONTENT_FACTORY_SETUP_DELIVERY_V1_APPLY_ENABLED` and `CONTENT_FACTORY_SETUP_DELIVERY_ENROLLED_ORGANIZATIONS`. This affects all newly admitted setups in that B5 allowlist. Keep the assisted recovery and message controls independent. Verify the actual list before rollout.
4. To pause new enrollment turn off the repair facts flag. Keep both compatible readers running until outstanding deliveries have drained. The presence or absence of the extension is pinned per original reservation. Never rewrite pending journal bytes or backfill old diagnoses from logs. A failed original on an enrolled attempt stays within the ordinary repair ladder, then stops without presenting a code-only review as a successful rendered preview.

## What travels

Django reserves `repair_facts_v1 = {"version": 1}` alongside the B5 marker in the original setup request. Workers cannot enroll by echoing a marker. Terminal blocked or failed projections may include a single observation under `body.state_projection.result.repair_facts_v1`. The schema lists the complete allowed wire shape. Both copies of `repair_facts_contract.py` also enforce the measurement combinations, subject, expected condition and prerequisites. A public prerequisite requires a measured original, complete inputs and a repair disposition of `out_of_scope` or `exhausted`. No raw code, filenames, logs, arbitrary action or suggested message travels here.

* A current classic `public_build` finding requires `verify_directory_build` and `DIRECTORY_BUILD_BASELINE_FAILED`. The candidate and untouched pinned repository must reproduce the same failure on the same image. The broker checks Git input facts, image, platform, exact versions, locked install, lockfile digests, unchanged declarations and no repair overlays. It refuses generic exits, unavailable inputs, missing dependencies, timeouts and memory failures. A compiler diagnostic only narrows this check. It never grants authority. A failed build cannot generate a reusable success receipt.
* `public_start`, `public_route`, `hosting_rules` and `public_data` describe reserved combinations. The current private adapter does not prove complete inputs for those checks. The private diagnostics stay with MLAI. Neither a worker's `adapter_outcome` nor the existing nested repair receipt creates the independent backend private-review grant. No new grant is enabled here.
* On the ordinary B5 path, use `repair_facts.current_facts(run)` after checking the live company, site, parent, current operation and attempt. It checks the state receipt, source and failure occurrence. A queued HTTP acknowledgement cannot overwrite an accepted current observation. A newer incomplete state, a changed source, or missing authority cannot resurrect it.
* Event-authoritative runs retain at most one historical diagnostic in the backend-only `run_owner_repair_observation_v1` namespace. Only a validated wrapper for the current execution ticket can update it. This does not project worker state, reset clocks, settle billing, or enable a founder action. The event owner would need its own occurrence and lifecycle join before assisted recovery could use this historical data.

## Repeatable local tests

In the backend checkout, use the project virtual environment and the database-free runner.

```sh
python3 -B scripts/test_without_database.py content_factory.tests_setup_delivery_unit content_factory.tests_run_artifact_observations_unit
```

In Content Factory, from `backend/` in the test environment, run the following groups separately. The callback suite supplies its own task stubs.

```sh
python3 -B -m pytest -q tests/test_repair_facts.py tests/test_setup_delivery_v1.py tests/test_purpose_adapter_outcome.py tests/test_workflow_order.py tests/test_build_environment.py tests/test_build_environment_reuse.py
python3 -B -m pytest -q tests/test_task_callbacks.py::test_scaffold_articles_directory_preview_dispatch_or_baseline_code_review tests/test_task_callbacks.py::test_directory_local_build_gate_parks_reproduced_unrelated_baseline_for_code_review
```

For the optional real controls use an existing local Docker verifier image with Chromium and Node. Set `IMAGE_ID` to the local immutable `sha256:...` image ID, `SOCKET` to the absolute Docker Unix socket path and `PYTHON` to the absolute Python virtual environment executable. The fixture uses Node 20.20.2. Add `RECOVERY_FIXTURE_NODE_VERSION` to the clean environment if the image uses another version. No image pull, website, provider key, app credentials, or network access is required.

```sh
env -i PATH=/usr/bin:/bin:/usr/sbin:/sbin HOME="$PWD" LANG=en_US.UTF-8 APP_ENV=local \
  CONTENT_FACTORY_FORCE_ISOLATED_EXECUTION=1 CONTENT_FACTORY_SANDBOX_DOCKER_SOCKET="$SOCKET" \
  CONTENT_FACTORY_SANDBOX_IMAGE="$IMAGE_ID" CONTENT_FACTORY_SANDBOX_REGISTRY_EGRESS=0 \
  CONTENT_FACTORY_SANDBOX_TIMEOUT_SECONDS=180 CONTENT_FACTORY_SANDBOX_CPUS=4 \
  CONTENT_FACTORY_SANDBOX_MEMORY_MB=4096 CONTENT_FACTORY_SANDBOX_DISCONNECTED_NATIVE_CLIENTS=1 \
  CONTENT_FACTORY_SANDBOX_DISCONNECTED_CLIENTS=1 CONTENT_FACTORY_SANDBOX_DISCONNECTED_WORKER=1 \
  RUN_ARTICLE_RECOVERY_BROWSER_TESTS=1 "$PYTHON" -B -m pytest -p no:cacheprovider -q tests/test_article_recovery_browser.py
```

The six browser cases exercise a genuine listing with a linked article, missing detail and listing, a vacant route, an occupied route and a catch-all redirect. The seventh case builds both candidate and deliberately broken pristine copies of a temporary Git fixture. Only the remote source download is replaced with that fixture. Run these as integration controls, separate from customer-site coverage and paid generation results.

## Independent recheck

Enable `CONTENT_FACTORY_ARTICLE_RECOVERY_CHECK=1` only on the paired API and sandbox-capable worker. The setup ID must match the request body, and the read lease must cover its digest. Content Factory checks that lease before opening the repository, inside token authorization and at each sandbox boundary. The credential request carries the original target when present and no run IDs. The saved compiler receipt is local. Only the bounded evidence digest travels in B5.

The first independently repeatable target is a single locked `npm run build` on the same application and verifier image with matching package build hooks. Rechecks resolve the corrected deployment independently. They cannot execute instructions copied from an old report. A changed script, separate typecheck, missing target, unverified environment, authorization lapse or expired deadline leaves the check unavailable. Only two matching confirmed missing-linked-article observations can produce a definitive negative at the verifier boundary. The ordinary website setup still owns candidate preview and approval.

`tests/test_article_recovery_check.py` exercises the worker outcome and read fencing with synthetic inputs. `tests/recovery_http_fixture.py` and `tests/recovery_preview_fixture.py` are disposable paired test peers. Both use the same generated website and only the isolated Docker Unix socket. The preview peer separately builds a candidate, captures the directory and linked article on both screen sizes, then reopens the four PNGs from local storage. It makes no approval decision.

## Original verification worker

Set `CONTENT_FACTORY_ARTICLE_RECOVERY_CHECK=1` only on an approved API and default Celery worker pair. It defaults to off. The default worker requires a pinned sandbox image ID, offline inputs and the shared Redis result backend. The API needs no Docker access. The supported compiler target is one locked npm build in the selected root. Standalone typechecks, unbound scripts, changed build commands and opaque failures cannot establish the same proof.

The authenticated backend sends one `POST /api/runs/{setup_run_id}/verify-original`. The matching `/status` endpoint takes the same POST body, verifies its digest key and only reads. The result is pending (202), an exact verified receipt (200), a repeated measured failure (409), a completed but inconclusive check (412) or an indeterminate service failure (503). Queue publication and worker claims each use a separate single-use Redis reservation. Their 15-minute TTL outlasts the six-minute backend lease. There is no automatic retry. Only a new, explicitly eligible backend observation can begin another proof.

The worker verifies the setup run, host, route, selected repository, generation, current installation authority and challenge before consuming a read credential. It uses the existing broker and the independently resolved build target, never a command in a request or receipt. Browser evidence must agree across two fresh copies on both viewports. A positive result can clear this prerequisite only. Ordinary candidate review and approval remain separate.

Run `tests/test_article_recovery_check.py` and `tests/test_article_recovery_worker.py` alongside the contract tests above. To exercise the Celery consumer with a real disposable Redis process, use a clean test environment with `RUN_ARTICLE_RECOVERY_QUEUE_TESTS=1`, a local redis-server executable and a short temp directory. The broker is in memory and the result store has only a private Unix socket. The paired backend suite additionally calls the three recovery fixture scripts. Those scripts require synthetic input and a disconnected local Docker verifier.
