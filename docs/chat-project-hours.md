# Studio hours in Chat Projects

`POST /api/v1/community-chat/projects/report/` returns one authenticated person's private view of one mapped native project. The feature is off unless the existing private Studio owner scope has a reviewed `chat_projects` mapping. It neither sends a project message nor refreshes finance, mailbox or provider data. The separate 44010 request to a project lead still works without this integration.

## Private configuration

Keep the [Studio work source](studio-report-source.md) enabled. Add an optional object inside the selected owner entry in its existing private configuration file. Use the actual Slack workspace, original organisation UUID, pinned production relay signing key, and reviewed `tracker_import_refs` IDs. This example uses placeholders.

```json
{
  "chat_projects": {
    "workspace": "<same verified workspace as team>",
    "organization": "<same UUID as linear_organization>",
    "relay": "<pinned 64-character lowercase hex relay public key>",
    "projects": {
      "<original project UUID>": {
        "team": "<native private tracker UUID>",
        "project": "<native project UUID>",
        "readers": []
      }
    },
    "contributors": {"<original builder UUID>": "<approved display name>"}
  }
}
```

Use a private regular file owned by the web process with mode 0600, including for the referenced work manifest. Verify each original project in the owner scope maps unambiguously to the selected native team and project. A title, project group or alias is insufficient. Keep other owner records unchanged. Keep a private copy of the previous file and replace the configuration atomically. Every request reads the current configuration. Remove the mapping or restore the reviewed previous file to disable the feature. There are no database migrations, additional service credentials or workers.

With empty `readers`, **only a full MLAI admin or superuser who also owns or administers that private tracker** can read. For a client or lead, require explicit review of historical descriptions, contributor names and hours for that audience. Add only confirmed account profile UUIDs to that project's `readers`. Each reader must still be a current client or lead. A client can also lead or build. The relay-signed roster links active installations to their original project assignments through team-local person IDs. Conflicting identities and duplicate working roles fail closed. A builder, committee appointment, issue assignment, guest status alone or old lead field cannot grant access. Member removal and revocation of a device or reader invalidate future access. The optional contributor directory maps source IDs to approved labels. Missing names use project-local numbered labels.

## Request and controls

The project overview uses a signed `type: "availability"` request without dates. It verifies the same access and returns only the matching identifiers, version and `available: true` without reading work. Each report checks access again with a new proof.

The report body has exactly `team`, `project`, `version`, `type` (`hours` or `breakdown`), `proof`, and optionally both `start` and `end` as inclusive Melbourne calendar dates. Omit the pair for the available manifest period. The backend requires a verified active account installation and a fresh kind 27235 signature by that device over a single fixed POST to `https://chat.mlai.au/query`. Use a fresh UUID nonce, empty content, and the SHA-256 of these compact UTF-8 bytes, retaining property order.

```json
[{"kinds":[39000,39002],"#d":["<team>"],"authors":["<relay>"],"limit":3},{"kinds":[39101],"#h":["<team>"],"#d":["<project>"],"authors":["<relay>"],"limit":2}]
```

The backend verifies proof and relay signatures, exact scope, live roster, private active tracker, current project version and access roles. Unknown or denied requests return 403 without source details. Invalid parameters return 400 and ledger verification failures return 503. Responses are private and non-cacheable. Each read uses a new signature. Keep report bodies, proofs, configuration, imports and credentials out of logs and issues.

## Quantities and coverage

The reviewed Roo work manifest is the only source. Quantities are integer millionths of an hour. Date splits follow Roo's inclusive calendar allocation with remainder units going to earlier days. A split across dates or a non-work-date basis sets the estimate flag. Project and period selection happen after conservation checks across **all** work associated with each contractor invoice. Allocated work plus explicit exclusions and unresolved quantities must equal the invoice's original hours.

`totals.reviewed` counts reviewed allocations, `matched` is their contractor-invoice-backed subset, and `submitted` is separate, pending review. No ticket sizes, payment amounts, charge rates or customer balances enter the calculation. The check says nothing about customer invoicing or payment. A breakdown contains work descriptions, covered dates and quantities. Source evidence, invoice numbers, raw builder IDs and unrelated project information stay private.

The response includes the original review timestamp, complete-through boundary, contributor and dated series and any gaps. It uses daily buckets for up to 32 days and monthly buckets otherwise. Only buckets with work appear. Complete empty periods show zero. Partial submissions, allocation gaps and incomplete coverage are disclosed. A date-only range extending into a partially reviewed day is incomplete. An uncovered period without attributable work returns `unavailable` with no totals.

Run `python scripts/test_without_database.py community_chat.tests.test_project_reports` with the backend dependencies to verify this flow without accessing a database, provider, or real ledger.
