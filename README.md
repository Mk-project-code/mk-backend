# mk-backend

FastAPI backend for the MontKailash storefront.

## Stack
- FastAPI + SQLAlchemy
- PostgreSQL (`montkailash_db`)

## Data model note

`products` holds the public catalogue imported from OCS by `../scraper-service`.
OCS wholesale unit price is **internal use only** — it is written to the
separate `product_internal_pricing` table, which is never joined into any
public route or `ProductPublic` schema. Customer-facing price lives in
`products.retail_price_cad`, set by MK staff (null until priced).

`stores` + `store_inventory` hold real per-store shelf stock (in/low/out/
unknown per store × product). Don't confuse `store_inventory.stock_status`
with `products.catalogue_stock_status` — the latter is OCS's own
catalogue-level "is this carried at all" flag, not live shelf state.
`stores` is seeded automatically on startup (see `app/seed_defaults.py`);
`store_inventory` is not yet populated by anything (no stock-taking flow
exists yet) — `GET /products?store=<slug>` will report `unknown` for every
product until it is.

`users` + `user_sessions` back **customer** auth (`/auth/*`, see
`app/routers/auth.py`). Auth is a stateless bearer JWT (see
`app/security.py`'s module docstring) — `user_sessions` is vestigial and no
longer written to, and `POST /auth/signout` is a no-op: a token stays valid
until it expires (`jwt_ttl_minutes`, currently 2h), not until sign-out. This
is deliberately separate from staff accounts (`staff_users`/
`staff_sessions`, same stateless-JWT shape via `/staff/*`): a customer login
must never double as a staff login. Passwords are hashed with
`passlib[bcrypt]` — never store or log a plaintext password. Both
`/auth/signin` and `/staff/signin` lock out after 5 failed attempts for the
same email within 15 minutes (`too_many_recent_failures` in
`app/security.py`), reading back the `LoginEvent` log both already wrote.
`mk-frontend` can't reach this API from the browser (see
`../host-app-ngrok.sh`'s note on the SSR-only fetch pattern), so its
`pages/api/auth/*.js` routes proxy signup/signin/signout/me server-side and
relay the `Set-Cookie` back to the browser (`lib/serverApiProxy.js`).

`carts` + `cart_items` are store-bound (see the `stores` note above — a
cart belongs to one store). Owned by a signed-in `user_id` OR, for guests,
by an opaque `guest_token` cookie (`mk_cart_token`, set by `GET /cart`) —
never both. When a guest with items in their cart signs in, `GET /cart`
(and any mutation) folds the guest cart for that store into their account
cart and clears the guest cookie, so adding to cart before signing in
doesn't lose anything. `mk-frontend`'s `pages/api/cart/*.js` proxy these
the same way auth does.

`orders` + `order_items` snapshot a cart at checkout (`unit_price` on each
item is copied from the product at that moment, so a later price change
doesn't rewrite history). Like the .dc.html prototype, an order's progress
is a single current `status` string, not a timestamped event log —
`order_timeline()` in `app/routers/orders.py` derives the 4-step tracking
timeline shown on the order page from `status` + `fulfilment`, porting
`timelineFor()` from `MontKailash.dc.html` exactly (including its colors).
Placing an order requires a signed-in account (`POST /orders` depends on
`require_user`) — a deliberate change from the original "guest checkout is
always available" behavior; browsing and building a cart stay guest-friendly
throughout. `Order.user_id` is still nullable at the DB level for
historical guest orders placed before this change, but no new ones are
created that way. Order history/detail (`GET /orders`, `GET /orders/{id}`)
require sign-in too, same as the prototype gates "Orders & Receipts" behind
`signedIn`. `points_applied`/
`points_discount` on an order are recorded but not yet wired to a redemption
at checkout (see `rewards` below - the account exists, applying a
redemption's discount to a specific order isn't wired up yet).

`rewards_accounts`/`rewards_ledger`/`rewards_redemptions` back `/rewards/*`.
`TIERS`/`TIER_BENEFITS`/`REDEMPTION_CATALOG` in `app/routers/rewards.py` are
ported verbatim from the prototype's identically-named consts (fixed
reference data, so - like `stores` - not database rows). Every signed-in
checkout calls `award_points()` (1 point per $1 of subtotal, matching
"Earn 1 point per $1 spent") from `routers/orders.py`; guests earn nothing,
since there's no account to credit.

`wishlist_items` and `price_watches` are simple per-user product lists
(`/wishlist/*`, `/watches/*`) - a watch's `threshold` is nullable, matching
"notify on any restock" vs. a specific price target in the prototype's
NewWatch dialog. Neither actually sends a notification yet (no email
provider wired up, same caveat as `/auth/request-password-reset`).

`staff_users`/`staff_sessions` back **staff** auth (`/staff/*`, separate
session cookie `mk_staff_session`) - deliberately never shares a table,
session, or cookie with customer `users`/`user_sessions`, mirroring the
prototype's `staffSignedIn` being wholly independent of `signedIn`. Seeded
on startup with the same three people/roles/stores as the prototype's
`STAFF_DIRECTORY` (see `app/seed_defaults.py`) - **dev-only credentials**,
documented below, never seed a production database this way.

`app/routers/admin.py` is the staff-only `/admin/*` dashboard.
`ADMIN_TAB_ROLES`/`ADMIN_DEFAULT_TAB` (`app/routers/staff_auth.py`) are
ported verbatim from the source and gate every route via
`require_staff_role(*roles)` (403, not 404, if signed in as the wrong
role). Implements all 11 of the prototype's admin tabs with real data -
executive, inventory, product360, delivery, dataquality, reports,
staffroles, auditlog, plus "Market & pricing desk" (+ its map, real
`CompetitorPrice`/`CompetitorStore` joins - see `admin_market.py`) and
"Analytics & usability" (real order/rewards aggregates - see
`admin_analytics.py`). Neither fabricates data; earlier notes here calling
them unimplemented were stale.
`audit_log` is written by every staff-mutating action (`app/audit.py`);
`/admin/reports/export` streams a real CSV of whatever `/admin/reports`
returned, unlike the prototype's export button (which is decorative -
"simulated in this prototype"). Delivery orders now do persist an address
(`CreateOrderRequest.delivery_address`/`delivery_postal`, required by the
frontend when `fulfilment == "delivery"` - see checkout.js's
`step1Disabled`) - `/admin/delivery` reads it alongside contact info.

### Dev-only staff seed credentials
| Email | Password | Role | Store |
|---|---|---|---|
| admin@montkailash.ca | admin123 | admin (unrestricted access to every `/admin/*` tab) | Burlington |
| priya.nair@montkailash.ca | manager123 | manager | Burlington |
| sam.okafor@montkailash.ca | analyst123 | analyst | Burlington |
| devon.marsh@montkailash.ca | dispatch123 | dispatcher | Oakville |

## Setup

```bash
cd mk-backend
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # then fill in real DB credentials
uvicorn app.main:app --reload --port 8000
```

Tables are created automatically on startup. To load product data, run the
importer in `../scraper-service` first (or after — re-running startup will
pick up new tables, but you still need to run the import to populate rows).

## Endpoints
This list covers every router. Grouped roughly the way the admin nav is.

### Storefront
- `GET /health`
- `GET /products` — `q`, `category`, `brand`, `store` (slug — adds per-store stock), `include_delisted`, `limit`, `offset`
- `GET /products/facets` — filter-sidebar facet counts (category/sub_category/brand/plant_type/THC/CBD bounds), casing-canonicalized (see `app/value_alias_seed.py`)
- `GET /products/{id}` — `store` (slug — adds per-store stock)
- `GET /products/{id}/market` — the PDP's competitor price-market table (`lat`, `lng`, `radiusKm`)
- `GET /stores`
- `GET /stores/{slug}`
- `GET /geocode?postal_code=` — resolves a Canadian postal code to lat/lng/city/province (used by the location picker and market radius search)

### Customer auth, cart, orders, rewards, wishlist/watches, addresses, journal, notifications
- `POST /auth/signup` — `{name, email, password}`, sets the session cookie
- `POST /auth/signin` — `{email, password}`, sets the session cookie
- `POST /auth/signout`
- `GET /auth/me` — 401 if not signed in
- `POST /auth/instore-token` — mints the customer's short-lived in-store QR code (see `/admin/instore/*` below)
- `POST /auth/request-password-reset` — `{email}`; always returns 200 (doesn't reveal whether the email has an account) and doesn't send anything yet — no email provider is wired up
- `PATCH /account/profile` — `{name?, email?}`
- `POST /account/change-password` — `{current_password, new_password}`
- `GET /cart?store=<slug>` — gets (creating if needed) the current cart for that store
- `POST /cart/items` — `{store, product_id, qty}`, adds/increments
- `PATCH /cart/items/{product_id}` — `{store, qty}`; `qty <= 0` removes the item
- `DELETE /cart/items/{product_id}?store=<slug>`
- `POST /orders` — `{store, fulfilment, fulfilment_slot?, contact_name, contact_email, contact_phone?, delivery_address?, delivery_postal?}`; requires sign-in (`require_user` — a deliberate change from the original "guest checkout" behavior; browsing/cart stay guest-friendly); checks out the current cart and empties it
- `GET /orders` — the signed-in user's order history, newest first (401 if not signed in)
- `GET /orders/{id}` — 404 unless it belongs to the signed-in user
- `POST /orders/{id}/reorder` — `{store}`; adds that order's still-purchasable items (re-validated, capped at the per-line quantity limit) to the current cart for `store`
- `GET /rewards` — points balance/value, tier, benefits, redemption catalog (with `affordable`), recent history
- `POST /rewards/redeem` — `{catalog_id}`; 400 if not enough points
- `GET /wishlist`, `POST /wishlist` — `{product_id}`, `DELETE /wishlist/{product_id}`
- `GET /watches`, `POST /watches` — `{product_id, threshold?}`, `DELETE /watches/{watch_id}`
- `GET /addresses`, `POST /addresses` — `{label, address, postal_code, is_default?}` — the saved-address book that prefills checkout's delivery fields (doesn't replace them)
- `PATCH /addresses/{id}`, `DELETE /addresses/{id}`
- `GET /journal`, `POST /journal` — `{note}` — free-text personal notes on the account dashboard; `DELETE /journal/{id}`
- `GET /notifications`, `POST /notifications/{id}/read`, `POST /notifications/read-all`

### Staff auth
- `POST /staff/signin` — `{email, password}`, sets the staff session cookie
- `POST /staff/signout`
- `GET /staff/me` — 401 if not signed in
- `GET /staff/admin-nav-config` — `{tab_roles, default_tab}`, the source of truth `AdminNav.js` fetches instead of hand-copying `ADMIN_TAB_ROLES`

### Admin dashboard (`require_staff_role`-gated per tab — see `ADMIN_TAB_ROLES` in `app/routers/staff_auth.py`)
- `GET /admin/executive` — `range` (`7d`\|`30d`\|`90d`); revenue, order count, avg order value, status breakdown, top 5 products
- `GET /admin/analytics` — real order/rewards aggregates for the "Analytics & usability" tab
- `GET /admin/inventory` — `store` (slug), `q`; per-store stock status + counts
- `GET /admin/items` — `q`, `category`, `missing_price`, `include_delisted`; sitewide catalog browser
- `GET /admin/items/categories` — distinct categories, for the Items filter dropdown
- `PATCH /admin/products/{id}` — `{retail_price_cad?, short_description?, long_description?, category?, sub_category?}` — the only mutation path for these fields; logs a `ProductPriceChange` row and fires any matching `PriceWatch` when `retail_price_cad` moves
- `POST /admin/products/{id}/delist`, `POST /admin/products/{id}/relist`
- `GET /admin/badges`, `POST /admin/badges` — `{key, label, bg_color?, text_color?, sort_order?}` — merchandising badge *types* ("New", "Featured", ...)
- `PATCH /admin/badges/{id}` — `{label?, bg_color?, text_color?, sort_order?, is_active?}`
- `DELETE /admin/badges/{id}` — deactivates if the badge has live assignments, otherwise deletes it
- `GET /admin/products/{id}/badges`, `POST /admin/products/{id}/badges` — `{badge_id}` (assign), `DELETE /admin/products/{id}/badges/{badge_id}` (unassign)
- `GET /admin/product360/{product_id}` — product + per-store stock + lifetime sales + recent audit entries mentioning it
- `GET /admin/instore/unlinked-phone-orders`, `POST /admin/instore/resolve`, `POST /admin/instore/create-order`, `POST /admin/instore/create-phone-order`, `POST /admin/instore/link-order` — QR/phone-order linking for in-store or phone-placed orders
- `GET /admin/delivery` — active delivery orders; `PATCH /admin/delivery/{order_id}/advance` — steps `preparing → out_for_delivery → delivered`
- `GET /admin/market` — the "Market & pricing desk" tab's competitor price data + map
- `GET /admin/dataquality` — counts + samples of products missing price/image/description
- `GET /admin/dataquality/aliases`, `POST /admin/dataquality/aliases` — brand/category/sub_category casing-canonicalization overrides (see `app/value_alias_seed.py`)
- `GET /admin/scraping/jobs`, `POST /admin/scraping/jobs` — trigger an OCS catalogue/competitor-pricing scrape job
- `GET /admin/scraping/schedule`, `PUT /admin/scraping/schedule/{job_type}` — auto-run interval config
- `POST /admin/scraping/upload` — manual catalogue file upload, runs as a job
- `GET /admin/reports` — `type` (`sales`\|`orders`\|`inventory`\|`delivery`), `range`; dispatchers are limited to `delivery` (403 otherwise)
- `GET /admin/reports/export` — same as above, streamed as CSV
- `GET /admin/reports/top-items`, `GET /admin/reports/top-items/export` — top-ordered items, optionally scoped near a store's city
- `GET /admin/users` — `q`; customer account management; `GET /admin/users/{id}` — detail + recent orders; `PATCH /admin/users/{id}/status` — `{status}` (active/disabled)
- `GET /admin/staff`, `POST /admin/staff` — `{name, email, role, store}` (manager only; returns a one-time `temp_password`, no email is sent)
- `PATCH /admin/staff/{id}/role` — `{role}`, `POST /admin/staff/{id}/toggle-suspend` (manager only)
- `GET /admin/audit-log` — `q` filters actor/action/target (manager/analyst only)
- `GET /admin/login-events` — `actor_type`, `q`; every sign-in attempt (customer or staff, success or failure) with IP/device (manager/analyst only)
