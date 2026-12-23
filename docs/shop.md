# MLAI Chat apparel shop

The private Chat editor lives at `/admin/shop/products` under Admin → Sales → Shop.
The editor uses the same verified MLAI Admin access as Users and teams. Active
accounts with a linked, active admin or committee role and active superusers
can manage the catalogue from their own verified Chat device. Set
`SHOP_ADMIN_ENABLED=false` to hide the editor and block its API for everyone.
The normal account authentication, device checks, admin throttle and no-store
headers apply to every endpoint, including photos.

Member pages live at `/shop`, `/shop/products/<slug>`, `/shop/cart` and
`/shop/orders`. They require a signed-in active MLAI Chat account and
`SHOP_ENABLED=true`. Products appear on publication. Sales start paused.
Member photo reads require the requested revision to still be published.

The initial catalogue migration `shop.0001_initial` and the checkout migration
`shop.0002_orders` have been approved for disposable GitHub Actions test
databases on PR #1638 with the migration chain at `9e83d746`. Obtain separate
specific approval before applying either migration in any other environment.
No configuration in this guide grants migration or deployment approval.

## Editor API

All paths use the prefix `/api/v1/community-chat/admin/shop/`.
Successful writes return a fresh catalogue. A 400 indicates invalid input. A 409
indicates a stale version or a conflicting creation. Reload the latest record and
review the edits before retrying. The server derives the actor from the session.

| Method and path | Contract |
| --- | --- |
| GET `products/` | Products with latest working copy, publication flags, version, ordered photo IDs and alt text, opening inventory options, current stock, best top-up pack and shared pickup settings. |
| PUT `products/<uuid>/` | Multipart with a `product` JSON field and new files named by zero-based position, e.g. `photo_1`. Use a client-generated UUID and version 0 for a new product. |
| PATCH `products/<uuid>/` | JSON with `version` and `action` of `unpublish`, `archive` or `adjust`. Adjustments also require `sku`, signed integer `delta` and `reason`. |
| GET `photos/<uuid>/<size>/` | Authenticated WebP bytes for `thumbnail` or `detail`. |
| PUT `settings/` | JSON with `version`, Melbourne collection `hours`, `arrival` instructions and support email `contact`. Initially version 0. |

Example product JSON for a one-size cap with a new cover supplied in `photo_0`

```json
{
  "name": "Community cap", "version": 0, "description": "Adjustable cap",
  "fit": "", "price_cents": 2500, "override_points": null, "override_reason": "",
  "options": [{"sku": "CAP-BLK", "size": "", "colour": "Black", "opening": 10}],
  "photos": [{"alt": "Black cap seen from the front"}],
  "publish": false, "confirm_discount": false
}
```

Keep existing photos by including their current `id` and `alt` in the desired order.
The first image is the cover. Omit a photo to remove it from the new revision.
Up to ten JPEG, PNG or WebP stills are accepted per product, each at most 10 MiB,
40 million pixels and 16,384 pixels along an edge. Pillow checks the decoded
image, applies orientation and strips metadata. Django stores only Base64 WebP
derivatives up to 400 and 1600 pixels on the long edge. Catalogue reads omit the
encoded fields. Each published revision retains its gallery. Monitor database size
if products are republished frequently.

## Pricing, stock and pickup

- The best rate uses the smallest exact AUD cents per point from
  `PointsPurchaseService.ROO_TOPUP_PACKS`. Round up once per unit.
  With 50 points for A$63.99, A$45 costs 36 points. The pack ID is opaque.
  Manual whole points require a reason and a discount requires confirmation.
  Clear the override to follow future pack changes.
- Drafts leave the published revision and stock untouched. Publication requires
  completed pickup settings, a name, description, price, described photos and
  at least one distinct option. The transaction locks the product, checks its
  version, reconciles inventory and records an audit event. Only new SKUs take
  their opening counts. Existing stock codes and their sizes and colours stay fixed.
- Available stock is on hand minus held and committed. Adjustments cannot take
  stock below reserved units. Unpublishing and archiving retain inventory and
  history. Publishing an archived item restores it.
- Pickup is fixed to the MLAI office at Stone & Chalk, 121 King Street, Melbourne
  VIC 3000. Staff set the hours, arrival instructions and contact once for all products.

## Member API and checkout

All paths use the prefix `/api/v1/community-chat/shop/`. Account endpoints use
Chat authentication and private, no-store responses. Order IDs are scoped to the
buyer before reading, resuming or cancelling a payment.

| Method and path | Behaviour |
| --- | --- |
| GET root | Published products, pickup, sales availability, current cart, quote, pending order ID and spendable whole Roo Points. |
| GET `photos/<uuid>/<size>/` | Private thumbnail or detail WebP. |
| PUT `cart/` | Send `version`, `sku` and the desired `quantity` from 0 to 99. Zero removes that option. A member can have 50 distinct options. |
| POST `checkout/` | Send the cart `version`, server `quote` and exactly one `method` of `points` or `stripe`. Review a new quote after a 409. The cart version also identifies a retry. |
| GET `orders/` | The buyer's order history with line items, payment and pickup status. |
| POST `orders/<uuid>/resume/`, `check/` or `cancel/` | Read the provider session or request expiration. A browser redirect alone cannot release stock or confirm payment. |
| POST `stripe/webhook/` | Stripe signature required. The handler verifies environment, order, session, amount, currency and payment state. |

Points use one existing MERCH ledger debit inside the same transaction as
the order and all inventory commitments. Full reversals restore the purchased
microroo allocation, with the remainder returned to earned points.

Stripe checkout freezes the original quote and reserves the whole cart.
A session lasts 40 minutes. Unpaid expiry or confirmed asynchronous failure
restores the cart at a new version. A completed but unpaid session stays pending.
A paid session commits stock once. The signed event handler and worker share
the same locked transitions. Repeated session and refund requests use stable
provider keys. If the provider outcome is uncertain, inspect the original order,
event history and Stripe references before taking any manual action. Stripe
requires 30 minutes of remaining lifetime on creation. After ten minutes the
worker looks up the original session across all pages of the creation window.
A missing session releases the cart only after the full 40 minutes and a
successful lookup. Failed lookups retain stock for the next attempt.
Keep the same Stripe account and mode throughout reconciliation.

## Staff and operations

The private editor and `/admin/shop/orders` API share the verified MLAI Admin
gate above (active admin, committee member or superuser on a verified Chat
device, with `SHOP_ADMIN_ENABLED=true`). Verified MLAI Admins have handover
access (`ready`, `collect`, `exchange` and `retry_email`); direct service calls
to `shop.operations` also accept Django permission `shop.change_order` for
handover. Full refunds remain separately gated on Django permission
`shop.change_paymentevent`, which superusers also hold. Use the **Orders** tab
at `/admin/shop/orders`. The admin API prefix is the same as the product editor.

- GET `orders/` shows search and filter data, payment references, staff actions
  and email delivery status. POST `orders/<uuid>/` accepts `ready`, `collect`,
  `refund`, `exchange` or `retry_email` in `action`. The client includes the last
  seen `updated` timestamp as `expected`. A failed receipt can be retried after
  a refund. Only paid, ready orders without a review flag can retry pickup mail.
  The staff response marks each eligible failed message with `retryable`.
  After 23 hours from the first attempt, inspect provider history before taking further action.
- Pack every line before confirming readiness. Verify the buyer's reference
  and hand over the whole order once. A collected order keeps its original receipt.
- Refunds require a reason and `sellable` counts for every current SKU. Record
  only units physically in hand and fit to sell. Uncollected damaged units leave
  physical stock. A pending refund blocks pickup. The worker submits a full
  Stripe refund to the original intent. External or conflicting refunds need review.
- An exchange after collection needs the original SKU, replacement SKU from the
  same product, quantity, reason and sellable condition. The original units can
  be exchanged once. Record any additional corrections with an audited stock adjustment.
- POST `sales/` with the pickup version and boolean `enabled` opens or pauses
  sales. Use **Settings → Pause sales** to stop new payments while retaining
  existing commitments, payment recovery, mail, refunds and order access.

## Before opening sales

1. After separate database approval, verify both migrations and run the PostgreSQL
   suites on an isolated test database. Keep sales closed during setup.
2. The editor defaults to `SHOP_ADMIN_ENABLED=true`. Set `SHOP_ENABLED=true` separately for signed-in members.
   Set `COMMUNITY_CHAT_FRONTEND_URL` to the correct Chat origin. Check the
   `SHOP_REWARD_CODES` list. With the shop enabled the default `TSHIRT` is hidden
   in old reward lists and blocked for new redemption requests. Set the list
   explicitly for any other shared batch. Reserve physical units for outstanding
   legacy requests before counting opening stock.
3. Use a dedicated Stripe sandbox first. Supply a restricted `SHOP_STRIPE_KEY`
   with Checkout session creation, listing, retrieval and expiration plus refund creation
   and retrieval. Register a snapshot webhook at
   `/api/v1/community-chat/shop/stripe/webhook/` and set the corresponding
   `SHOP_STRIPE_WEBHOOK_SECRET`. Subscribe to `checkout.session.completed`,
   `checkout.session.expired`, `checkout.session.async_payment_succeeded`,
   `checkout.session.async_payment_failed`, `refund.created`, `refund.updated`
   and `refund.failed`. Keep `SHOP_STRIPE_LIVE=false` in the sandbox. Never
   switch modes in a database with unsettled payments.
4. Configure the [system email sender](system-email.md) with
   `SYSTEM_EMAIL_RESEND_API_KEY` and `MLAI_SYSTEM_FROM_EMAIL`. The two registered
   messages use Resend directly. The worker sends `shop_receipt` on payment and
   `shop_pickup_ready` only after Ready. Retries reuse the original rendered
   content and key. Check failed sends, bounces and suppressions in Orders.
   Resolve ambiguous delivery before the 23-hour retry cutoff.
5. The deployment script includes the optional `shop-worker` service when
   `SHOP_ENABLED=true`. Set `SHOP_WORKER_ENABLED=true` to keep draining jobs
   after hiding the member shop. The worker runs `reconcile_shop` every 30 seconds. Confirm its health and check
   logs for outstanding orders. Keep it running throughout pauses and refunds.
6. Rehearse a paid order with each method, a declined or cancelled payment,
   duplicate webhook, final-unit race, pickup, exchange, two email deliveries
   and refund. Verify staff permissions, contact details, physical inventory and
   the confirmed collection window. Check the buyer receipt and mobile view.
   Use separate live secrets and the explicit live flag only for an approved launch.

Stripe integration references include [Checkout fulfilment](https://docs.stripe.com/checkout/fulfillment),
[session creation](https://docs.stripe.com/api/checkout/sessions/create),
[idempotent requests](https://docs.stripe.com/api/idempotent_requests) and
[refunds](https://docs.stripe.com/api/refunds/create).

## Verification

`python scripts/test_without_database.py shop.tests.test_catalogue_unit shop.tests.test_commerce_unit` runs
validation, image and request tests with database and network access disabled.
`python scripts/test_without_database.py --collect-only shop.tests.test_catalogue_database shop.tests.test_commerce_database`
checks discovery without executing the PostgreSQL tests. The Chat browser suite
uses simulated backend responses.
