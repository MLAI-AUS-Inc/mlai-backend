# Google Play Billing for Roo Points

## Setup

The production package is `au.mlai.chat`. Create the three one-time products
`au.mlai.chat.roo.digital.10`, `au.mlai.chat.roo.digital.20` and
`au.mlai.chat.roo.digital.50` in Play Console. Use the ordinary single-unit
buy option for each product. Restrict distribution and prices to Australia.
Use A$12.99 for 10 points, A$22.99 for 20 and A$39.99 for 50.
Keep the buy options in draft during configuration.

## Database scope

`roo.0053_google_play_purchase` follows `roo.0052_boost_moderation_work`.
It creates one table for receipt fingerprints, buyer bindings, grants,
consumption and reversals, with no raw token field. The first run
was on disposable local PostgreSQL. Forward migration, reversal on an empty
table, reapplication and both mobile purchase suites passed there.
Verify explicit approval for the target and exact migration plan before deployment.
Reversing it after use would discard purchase and refund history.
Keep test and commercial sales disabled until the destination schema is
approved and verified, refund polling works and Play licences are in place.

## Service and licence testers

Enable the Google Play Android Developer API for the backend service account.
Scope access to MLAI Chat and the order, purchase consumption and voided-purchase
operations. Use an X.509 workload identity pool restricted to the billing host.
Point `MLAI_PLAY_CREDENTIALS_FILE` at `/run/mlai/google-play/identity.json`, an
external account configuration with service account impersonation and Google
mTLS endpoints. The sibling `certificate.json` references `host.pem` and
`host.key` in the same directory. Keep the certificate issuer off the host,
monitor expiry and rotate the client certificate before it expires. A long-lived
Google service account key is neither required nor accepted.
Keep it separate from the Android upload key and the Play publishing identity.
Exclude purchase request bodies, Publisher URLs and auth headers from all logs,
metrics and error reports. Isolated staging rejects live traffic.

Configure `MLAI_PLAY_TEST_ACCOUNT_TOKENS` with comma-separated Chat profile UUIDs
for dedicated synthetic licence testers. Match each to a Play licence tester on
the device. These accounts only accept test purchases and have a lifetime limit
of 100 digital Roo Points each, including refunded grants. Other accounts reject
test purchases. Enable only `MLAI_PLAY_TEST_SALES_ENABLED` for the internal licence test.
Keep `MLAI_PLAY_SALES_ENABLED` off until commercial activation is approved.
Keep testers away from real business data. No staff role is
needed. A licence tester and a store review account serve different purposes.

## API and recovery

Both calls use the signed-in Community Chat account session over HTTPS.

- `GET /api/v1/community-chat/play-iap/` returns eligibility, a 64-character
  account binding for Play's obfuscated account ID, eligible product IDs and
  micro-Roo quantities, digital balance and outstanding digital refund debt.
  Prices come from Google. The default `MLAI_PLAY_SALES_ENABLED=false` hides
  new offers while preserving delivery of purchases already made.
- `POST /api/v1/community-chat/play-iap/transactions/` accepts exactly
  `product_id` and `purchase_token`. The server checks the Play product,
  completed payment, account binding, quantity and environment. Under the
  session and account locks it grants the digital balance once per token digest.
  The transaction commits before Play consumption. No raw token is stored.
  An acknowledgement includes the digest as `transaction_id`, product,
  status, current eligibility, digital balance and any debt.
- Retry transport errors and 503 responses with the original token. If Play
  already consumed a token, only a matching existing grant can be recovered.
  Retry unconsumed items from Play on resume or sync. A mismatched account must
  sign in as the original buyer. Check unconsumed grants promptly and monitor
  for delivery failures. Keep credentials available when pausing sales.

## Refund operations

Schedule `python manage.py reconcile_play_purchases` hourly before enabling
sales. Alert on failure and missing runs. The command follows all pages of
Google's rolling 30-day voided purchase feed and can be rerun safely. Reversals
use the same user lock as grants and never debit earned points. A refund after
use reduces the [shared available balance](roo-chat-only-points.md#mobile-roo-points-wallet)
by the outstanding debt. Future store credits settle that debt before they
increase the recorded store funds. Investigate gaps
approaching 30 days with the merchant order report before resuming sales.
Keep the command active while orders can be refunded.

## Acceptance

Run `roo.tests_play_iap` and `roo.tests_apple_iap` on an approved disposable
database. Verify the internal Play build with a licence tester, including
cancellation, pending approval, repeat purchase, account switching, interrupted
delivery, duplicate sync, full refund and partial use before a refund. Check
the real ledger and Play order status for one grant and one consumption.
To pause offers, turn the sales flag off and deactivate the buy options in
Play Console. Retain historical receipts and the verification path.

See [purchase verification](https://developer.android.com/google/play/billing/security),
[product fields](https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.products)
and [voided purchases](https://developers.google.com/android-publisher/api-ref/rest/v3/purchases.voidedpurchases/list).

## Production host

Only the web and deployment candidate containers read the optional host file
`/etc/mlai/google-play/runtime.env` and mount
`/etc/mlai/google-play/credentials` read-only under `/run/mlai/google-play`.
Use a dedicated production identity. Keep both sales switches false while
checking the connection. The web container must be able to read the verifier
file specified by `MLAI_PLAY_CREDENTIALS_FILE`. Never deploy a developer login,
a Google Play upload key or an expiring licence-test token as that credential.

The service and timer in `ops/play-billing/` run the refund command in the
existing web container. After deployment and credential setup, install them on
the host, run the service once and verify its exit status. Enable the timer
and check its next run before opening sales. Check the journal and alert on a
failed run or a gap longer than two hours. The timer has no separate credentials.
If receipt verification or refund checks fail, close offers and preserve the
delivery and refund paths for existing purchases.
