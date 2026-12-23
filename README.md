# Pizzeria Mari Production Dashboard

A local production board for Pizzeria Mari. Square remains the system of record
for Square orders; the dashboard can also hold intentionally local verbal/manual
orders that never touch Square. It groups orders by service time, calculates pizza
load, tracks prep inventory, and coordinates production state across displays.

## Sprint 3.8

Sprint 3.8 extends completed, unscheduled counter orders to the production board, automatically assigns times written at the beginning or end of a Square Ticket Name, and lets the kitchen override the pickup slot without modifying the original Square order.

- Pulls scheduled pickup orders and completed unscheduled counter sales for the date selected in the dashboard.
- Keeps historical dates in SQLite for later review.
- Uses each fulfillment's `pickup_at` timestamp—not the order creation date—to
  decide which service date an order belongs to.
- Searches a configurable lookback window so preorders placed before the service
  date are included.
- Follows Square pagination automatically.
- Reads item categories from the Square Catalog when available.
- Preserves pizza modifiers using Square kitchen names.
- Counts salads, sides, and cookies whether they arrive as main line items or legacy modifiers, so the prepared-inventory cards stay accurate with the custom online ordering portal.
- Keeps salad, side, dessert, cookie, and merch main items on the production board even when an order contains no pizza.
- Shows drinks as compact quantity tags on the order card while individual slice line items stay hidden. Mixed pie-and-slice walk-ins remain visible with only production-relevant items shown.
- Retains Square order version and fulfillment identifiers needed to complete eligible pickup orders from the Release candidate badge.
- Opens every order in a compact modal with pickup controls and the cached kitchen view. Raw Square debug data is not exposed in the dashboard.
- Displays customer names as first name plus last initial, and removes Ticket Name pickup times from visible customer labels.
- Adds an independent eight-minute timer to every physical pizza, including one set of controls for each unit on multi-quantity line items. Timers can be started, paused, resumed, and reset.
- Stores timer state in SQLite and synchronizes it across prep and expo displays every two seconds.
- Detects completed orders with no actual pickup timestamp as walk-ins when their local `created_at` or `closed_at` date matches the selected service date, including Square `IN_STORE` / For Here fulfillments as well as ordinary To Go counter orders.
- Shows new walk-ins in an **Unscheduled** lane using Square ticket names when available.
- Parses configured pickup times from Ticket Names such as `Sam 7:30` or `5:45 Peter` and automatically places the walk-in into the matching service slot.
- Supports dragging walk-ins into configured service slots or back to the Unscheduled lane.
- Lets staff reschedule scheduled orders to any future date and minute; Square-backed pickup orders are updated in Square before the local production board moves them.
- Adds a pickup-slot selector to the order-details modal for quick reassignment when the destination slot is far down the page.
- Lets scheduled pickup orders be moved to another configured dashboard slot while retaining a one-click return to the original Square time.
- Shows each destination slot's current pizza load before a scheduled order is moved and marks adjusted order cards with their original pickup time.
- Stores scheduled-order adjustments, manual walk-in assignments, explicit Unscheduled overrides, and order-specific staff notes in SQLite so a Square refresh preserves them. Persistent customer notes can also be saved to the linked Square Customer profile and then appear on every future linked order.
- Marks boxed-and-ready orders across every display with a gray card and a shared timestamp, and drives a fixed circular pizzas-remaining countdown from those shared ready states.
- Summarizes pizza add-on modifiers for ingredient prep and hides elapsed pickup slots from today's operational selectors. Prep View hides empty slots only; populated past orders remain in place so active timer positions do not jump during service.
- Publishes order-cache and staff-note revisions to all open displays every two seconds; when one display finds a new Square order, the others reload automatically and show a new-order toast with pickup time and item summary.
- Stores reliable VIP customers in a configurable Square customer group and reads that membership back during batched customer-profile sync. Orders without a payment-linked Square customer retain the dashboard-only VIP fallback.
- Adds dashboard-only manual orders for verbal/phone orders: customer name, pickup date/time, quantity, free-form item name, and item type. Manual orders live in a separate SQLite table so Square refreshes cannot delete them, and they participate in normal timers, prep counts, boxed-ready state, and cross-device sync. Each manual order also receives a memorable two-word payment name such as `Toasty Pigeon`; entering it in Square's Ticket Name field when collecting payment lets the next refresh link the completed counter sale without creating a duplicate production order or double-counting dough.
- Does not write timer, boxed-ready, order-specific staff-note, pickup-time override, or manual-order state back to Square. Only the explicitly labeled persistent customer note and VIP customer-group controls modify Square Customer Directory data.

The active database remains:

```text
data/pizza_dashboard.db
```

## Project principles

- Keep the dashboard focused on production during service.
- Prefer obvious code over abstraction.
- Poll Square rather than adding webhooks unless polling proves insufficient.
- Keep Square as the source of truth.
- Use SQLite as a local cache plus application metadata store.
- Cache source orders as documents so the model can evolve without frequent
  schema migrations.
- Use server-rendered HTML first; add HTMX only when it materially improves an action.
- Add complexity only when an observed workflow requires it.

## Requirements

- Python 3.13
- [uv](https://docs.astral.sh/uv/)
- A Square Developer application connected to the Pizzeria Mari Square account

## Configure Square

For this single-account internal integration, use the production personal access
token from the Square Developer Console. Never commit it to Git.

```bash
cp .env.example .env
chmod 600 .env
```

Edit `.env`:

```dotenv
ORDER_SOURCE=square
SQUARE_ACCESS_TOKEN=your_production_personal_access_token
SQUARE_LOCATION_ID=
```

If the account has only one active location, the application selects it
automatically. To verify the token and list location IDs:

```bash
uv sync
uv run pizzeria-square-check
```

When more than one active location exists, copy the correct ID into
`SQUARE_LOCATION_ID`.

The default API version is `2026-07-15`. The token needs access to Orders,
Catalog Items, and Merchant Profile data. A personal access token for your own
Square account has unrestricted account access, so protect it carefully.

## Item classification

The dashboard reads Square catalog categories to decide which line items are
pizzas, salads, sides, desserts, merch, cookies, or drinks. Match these values to
your Square item library categories:

```dotenv
SQUARE_PIZZA_CATEGORY_NAMES=Pizza,Pizzas
SQUARE_SALAD_CATEGORY_NAMES=Salad,Salads
SQUARE_SIDE_CATEGORY_NAMES=Side,Sides
SQUARE_DESSERT_CATEGORY_NAMES=Dessert,Desserts
SQUARE_MERCH_CATEGORY_NAMES=Merch,Merchandise
SQUARE_COOKIE_CATEGORY_NAMES=Cookie,Cookies
SQUARE_HIDDEN_CATEGORY_NAMES=Drink,Drinks,Beverage,Beverages
```

Name-based fallbacks are used if an order contains an ad hoc item or catalog
details cannot be loaded:

```dotenv
SQUARE_PIZZA_ITEM_KEYWORDS=pizza,pie
SQUARE_SLICE_CATEGORY_NAMES=Slice,Slices
SQUARE_SLICE_ITEM_KEYWORDS=slice,slices
SQUARE_HIDDEN_ITEM_KEYWORDS=drink,beverage,coke,soda,water
SQUARE_SALAD_ITEM_KEYWORDS=salad
SQUARE_SIDE_ITEM_KEYWORDS=side
SQUARE_DESSERT_ITEM_KEYWORDS=dessert
SQUARE_MERCH_ITEM_KEYWORDS=merch,shirt,hat,tote
SQUARE_COOKIE_ITEM_KEYWORDS=cookie
SQUARE_SALAD_MODIFIER_KEYWORDS=salad
SQUARE_SIDE_MODIFIER_KEYWORDS=side
SQUARE_COOKIE_MODIFIER_KEYWORDS=cookie
```

Items in a Slice category, or whose names contain the configured slice keywords, remain in the cached Square document but are omitted from the production board. Drinks are also omitted from the main item list but appear as quantity tags on the order card. Main-order salads and sides now count directly against prepared inventory, while legacy salad/side/cookie modifiers remain supported. Prepared dough, salad, and side counts are edited inside **Service setup** and summarized in read-only cards during service.

## How date sync works

Square's Search Orders endpoint can filter on order lifecycle timestamps such as
`created_at`, but not directly on the scheduled pickup time. The dashboard:

1. Searches `OPEN` and `COMPLETED` orders created during the configured lookback period.
2. Follows every result page.
3. Keeps scheduled pickup fulfillments whose local `pickup_at` date matches the selected service date.
4. Separately keeps completed orders with no actual pickup timestamp when either their local `closed_at` or `created_at` date matches the selected service date. Source labels, receipts, tenders, and payment metadata are not required.
5. Atomically replaces that date's SQLite snapshot after a successful pull while retaining valid local walk-in slot assignments.

Fast refreshes search Square by `updated_at`. As a correctness backstop, the
dashboard also performs a complete service-date reconciliation after an upgrade,
whenever **Incremental update** is pressed, and once per minute during automatic
refresh. This recovers any older preorder that was absent from the local cache
without reloading or shifting the board when nothing changed. The interval can
be adjusted if necessary:

```dotenv
SQUARE_FULL_RECONCILIATION_SECONDS=60
```

The default lookback is 60 days:

```dotenv
SQUARE_ORDER_LOOKBACK_DAYS=60
```

Your orders are normally placed only hours ahead, so this is intentionally
conservative. Increase it if you ever accept preorders more than 60 days early.

## Run it

```bash
uv sync
uv run pytest
uv run pizzeria-dashboard
```

For optional Firefox checks of the off-screen timer and the three-button action
row at iPad and phone sizes, run these on a development machine. They use sample orders in a temporary database.

```bash
uv run --with playwright python -m playwright install firefox
uv run --with playwright python -m pytest browser_tests/test_timer_rail.py
```

Alternative launch commands:

```bash
uv run python run.py
uv run python -m pizzeria_dashboard
```

Open `http://localhost:5000`, select a service date, and press **Pull from
Square**. Use **Add order** for a verbal/phone order that should exist only on the
dashboard; enter the customer name, pickup date/time, and one or more free-form
item rows. Click any order card to open the pickup-time and kitchen-details modal.
Each pizza row also includes an eight-minute bake timer. Timer state is shared through SQLite, so prep and expo displays stay synchronized. Completed orders without a pickup timestamp first appear in the Unscheduled walk-in lane unless a configured slot can be parsed from the beginning or end of the Ticket Name. Drag them onto a service slot or use the pickup selector in the order-details modal. Manual choices override Ticket Name parsing and survive normal Square refreshes.

Each editable order has one action row: **Mark Boxed**, **Mark Arrived**, **Mark Picked Up**, from left to right.

**Optional staged Square pickups** (off by default): leave `SQUARE_LOCATION_ID`
blank to auto-select the single active Square location, or set it explicitly
to avoid a location lookup per action. Multiple active locations require an
explicit ID. Configure Orders read/write and Payments read access, then set
`SQUARE_PICKUP_STAGES_ENABLED=true` and restart. For today's paid PMOC online
pickups only, this supersedes the default complete-on-box behavior below:

- Starting a pizza timer tries to advance PROPOSED to RESERVED in the background.
  The timer still runs offline. Already reserved orders need no transition.
- Mark Boxed sets PREPARED (ready) and leaves the order open. Mark Arrived is local.
- Mark Picked Up completes the pickup and closes the order. Treat this as final.
  Unboxing only changes the local label. Neither action retracts a Square update.
- Verify a failed or uncertain change in Square and refresh the board before retrying.
  The board picks up remote changes at the next sync. The dashboard never sends
  messages or requires messaging credentials. Changes made in Square work independently.

Pilot with a paid test pickup; verify both timestamps in Square and the slot
release at collection. Disable the flag and restart to restore complete-on-box.
Do not use complete-on-box while customer feedback after collection is enabled.

Within each pickup slot, takeout comes before dine-in. In each group, confirmed
first-time customers come first, then larger orders by whole-pie count. Equal
pie counts are sorted by prep complexity: White, Pep & Pepp, Ezzo Pepperoni,
and Seasonal Special Pies receive a boost, and extra prep modifiers add weight.
Plain, Industrie, and Don't Cut lower the score. Missing customer history does
not count as a first visit, and unpaid cards stay below the prep queue.

Use **Slice pies** to tell the kitchen and counter that another pie is being made
for slices. The dashboard automatically loads Square's **Round Slices**
category, dropping “Slice” from the names. Each listed pie has a shared
eight-minute timer that staff can start and reset directly. These
timers do not create Square orders or change the dashboard's dough or order counts.
On today's or a future board, select a slice pie and tap **+8** or **−1** to adjust the
in-stock count in Square. −1 is recorded as waste, not as a sale. An elapsed
timer adds eight slices for the same Square variation; pausing or resetting
before expiry does not add inventory. Stock updates require Square inventory
write access and one inventory-tracked variation at the service location.
The dashboard retries queued updates while a current or future board is open
and catches up when it reopens. Picking a future date does not sandbox or
schedule changes: they apply to the connected Square inventory immediately.

Use **Mark Boxed** when the complete order is packed. Eligible Square pickup orders are completed in Square before the dashboard saves the boxed state; if Square rejects the update, the order remains unboxed. Walk-ins that are already completed in Square and dashboard-only manual orders keep their local-only boxed behavior. **Undo boxed** clears only the dashboard status and never reopens a completed Square order. Every display will gray a boxed card, show **BOXED & READY**, and record the timestamp. Staff-note changes made on one device are included in the next incremental or automatic refresh on the other device.

Tap **Mark Arrived** when the customer gets to the counter and **Mark Picked Up** when they leave with the order. These are independent dashboard timestamps: they do not complete an order in Square or affect boxed status, timers, or dough. If you miss the arrival, record just the pickup. On an editable board, tap a recorded time and confirm to undo a mistake.

Each stamp compares the shop clock with the pickup slot in effect **when it was marked**. Within five minutes either way (by the displayed minute) counts as **on time**. Unscheduled walk-ins show the actual time without an early/late rating. Past service cards are read-only and the **Arrival timing** summary counts only recorded, scheduled arrivals. Older orders are never backfilled from payment or boxed times.

Repeat customers can show **Usually early**, **Usually on time**, or **Usually late**. The dashboard uses up to ten scheduled arrivals from earlier service dates, counts each Square receipt once, and requires at least three observations with two-thirds in the same category. Only verified Square customer IDs are matched, including manual orders subsequently matched to a Square payment; names are never used. These observations and tags stay in the dashboard, not in customer-facing Square notes.

For an already scheduled order, choose another configured time in Order Details.
The production board immediately moves the order and recalculates both slots'
pizza totals. The Square order itself keeps its original pickup time; select
**Original Square time** to remove the local override.

If Square is temporarily unavailable, previously cached dates remain visible.
A failed pull does not erase the existing cache.

## Sample mode

To work on the UI without using Square:

```dotenv
ORDER_SOURCE=sample
```

`ORDER_SOURCE=auto` uses Square when a token is configured and sample data
otherwise.

## Inspect the database

```bash
sqlite3 data/pizza_dashboard.db '.tables'
sqlite3 data/pizza_dashboard.db \
  'select service_date, source, order_count, synced_at from sync_runs order by service_date;'
```

To reset runtime data:

```bash
rm -f data/pizza_dashboard.db data/pizza_dashboard.db-shm data/pizza_dashboard.db-wal
```

The app recreates the schema on the next start.

## Current structure

```text
pizza-dashboard/
├── app.py
├── run.py
├── pyproject.toml
├── .env.example
├── pizzeria_dashboard/
│   ├── __init__.py
│   ├── dashboard.py
│   ├── database.py
│   ├── domain.py
│   ├── sample_data.py
│   ├── service_state.py
│   ├── square_api.py
│   ├── square_cli.py
│   ├── square_orders.py
│   ├── sync_service.py
│   ├── static/dashboard.js
│   ├── static/style.css
│   └── templates/
├── tests/
└── data/
```

## Sprint sequence

1. **Sprint 1 — complete:** production board with realistic sample orders.
2. **Sprint 2 — complete:** SQLite order cache and production metadata.
3. **Sprint 3 — complete:** pull pickup orders from Square for a selected date.
4. **Sprint 4:** review and override item/modifier classification from the dashboard.
5. **Sprint 5:** manually release capacity from the dashboard.
6. **Sprint 6:** guarded automatic release rules.

### Kitchen names and category matching

The Square sync prefers `CatalogItem.kitchen_name` for pizza names and
`CatalogModifier.kitchen_name` for modifier names. Customer-facing names are
used only when a kitchen name is absent.

Pizza category values are comma-separated and may contain spaces, for example:

```dotenv
SQUARE_PIZZA_CATEGORY_NAMES=Traditional Pies,Mari Pies,Seasonal Special Pies
```

Category names containing the configured pizza keywords (`pizza` or `pie` by
default) are also recognized, so descriptive names such as `Traditional Pies`
work without an exact-match entry.

Completed pickup records without a recipient name are omitted from the
production board. Active orders without a name remain visible as `Guest`, and
named completed fulfillments remain visible because they may represent slots
manually released through Square.


## Live service refresh

When the dashboard is open on today's service date, it checks Square every 10 seconds by default. After the initial full-day pull, each check searches only orders whose `updated_at` timestamp changed since the last successful refresh, with a short overlap to avoid missing orders during an in-flight request. New online orders and newly completed walk-ins are merged into SQLite without replacing untouched orders. The regular button remains a full-day rebuild.

Configure the cadence in `.env` when needed:

```dotenv
SQUARE_AUTO_REFRESH_SECONDS=10
SQUARE_INCREMENTAL_OVERLAP_SECONDS=120
```

## Completing Square orders from the dashboard

For scheduled Square pickup orders that include an API order version and a pickup
fulfillment UID, the production card displays a **Complete** button. The action:

1. retrieves the latest Square order version,
2. marks the pickup fulfillment `COMPLETED`,
3. marks the order `COMPLETED` when no other fulfillments remain open, and
4. updates the disposable SQLite cache so the completed order remains visible.

The Square access token must permit both `ORDERS_READ` and `ORDERS_WRITE`. Walk-in
orders do not show the button because they already arrive from Square in the
`COMPLETED` state.

SQLite is used as a rebuildable local cache for fast rendering, incremental sync
cursors, same-day prepared counts, and dashboard preferences. Square remains the
source of truth for orders, and a full Square refresh can rebuild the order cache.

## Customer history

The dashboard can build a rebuildable customer-history index from Square Payments and Orders.
Square remains the source of truth. The local SQLite cache stores opaque Square customer IDs,
order IDs, timestamps, source labels, summarized food items, the plain-text Customer note, and
customer group IDs. It does not store customer email addresses, phone numbers, card details, or
other Customer Directory contact fields.

1. Set the earliest history date in `.env` if needed:

   ```dotenv
   CUSTOMER_HISTORY_START_DATE=2025-01-01
   CUSTOMER_HISTORY_REFRESH_SECONDS=60
   CUSTOMER_HISTORY_OVERLAP_HOURS=48
   SQUARE_VIP_GROUP_NAME=Pizzeria Mari VIP
   ```

2. Ensure the Square token has `PAYMENTS_READ`, `ORDERS_READ`, catalog read access,
   `CUSTOMERS_READ`, and `CUSTOMERS_WRITE`.
3. Press **Build customer history** once from the dashboard.
4. Normal Square refreshes then merge payment updates into the index automatically.

Customer tags use linked Square payments:

- First linked order: **First Timer**
- Orders 2–4: **2nd Order**, **3rd Order**, or **4th Order**
- Orders 5+: **Regular · N orders**

Open an order and select **Customer history** to see the five most recent linked orders. Older
orders are available in an expandable section. Orders without a reliable `Payment.customer_id`
show **History unavailable** rather than being matched by name.

Order details keep two note types separate:

- **Staff note** is local to that one order and is never written to Square.
- **Customer note** updates the linked Square Customer profile and is shown on every current or
  future dashboard order linked to the same customer.

The first Square-backed **Mark as VIP** action reuses an exact-name customer group when one
already exists or creates the configured group once. Later VIP changes add or remove the linked
customer from that group. All customer profiles are retrieved in batches of up to 100 rather
than one request per order.

## Internet access and dashboard authentication

The dashboard can require a single shared username and password. Add both values
to `.env` and restart the service:

```dotenv
DASHBOARD_AUTH_USERNAME=mari
DASHBOARD_AUTH_PASSWORD=use-a-long-unique-password-here
DASHBOARD_AUTH_REMEMBER_DAYS=30
DASHBOARD_SESSION_COOKIE_SECURE=true
DASHBOARD_AUTH_ATTEMPT_WINDOW_MINUTES=15
DASHBOARD_AUTH_MAX_ATTEMPTS_PER_CLIENT=5
DASHBOARD_AUTH_MAX_ATTEMPTS_GLOBAL=50
DASHBOARD_AUTH_LOCKOUT_BASE_SECONDS=60
DASHBOARD_AUTH_LOCKOUT_MAX_MINUTES=15
```

Authentication remains disabled when both values are blank. If only one is set,
the application refuses to start rather than accidentally running with a partial
configuration. After a successful sign-in, the browser receives a signed,
HTTP-only session cookie that expires after 30 days. The password itself is never
stored in the cookie. Changing the configured username or password invalidates
existing sign-ins.

Failed sign-ins are throttled in SQLite, so restarting the service does not clear
the protection. By default, five failures from one client within 15 minutes
trigger an escalating temporary lockout starting at one minute and capped at 15
minutes. A higher account-wide threshold also limits attempts distributed across
many client addresses. Rate-limit identifiers are keyed hashes; raw IP addresses,
submitted usernames, and submitted passwords are not stored. The application log
records only a short keyed client identifier for successful and failed sign-ins.

Credential checks use a slow scrypt verifier and the page returns the same error
for an incorrect username, password, or CSRF token. Successful logins create a
random server-side session that can be revoked and expires after the configured
30-day lifetime. Login requests are size-limited, redirect targets are restricted
to local paths, and all state-changing login requests require a session-bound
CSRF token.

When `SECRET_KEY` is blank, the dashboard creates a stable private signing key at
`data/.dashboard-secret-key`. Keep the `data` directory persistent and private so
service restarts do not sign every device out. You may still set `SECRET_KEY`
explicitly if preferred.

For a public hostname, you may also restrict accepted `Host` headers:

```dotenv
DASHBOARD_TRUSTED_HOSTS=dashboard.example.com,localhost,127.0.0.1
```

The sign-in form and cookie do **not** encrypt traffic on their own. Put the
dashboard behind an HTTPS reverse proxy (for example nginx, Caddy, or another
TLS-terminating proxy) instead of forwarding the Flask port directly to the
Internet. Keep `DASHBOARD_SESSION_COOKIE_SECURE=true` for HTTPS deployments. Once
the public endpoint is HTTPS-only, HSTS can be enabled:

```dotenv
DASHBOARD_HSTS=true
```

The session cookie uses the `Secure`, `HttpOnly`, `SameSite=Strict`, and HTTPS
`__Host-` protections. The app also sends a restrictive Content Security Policy,
`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
`Referrer-Policy: no-referrer`, cross-origin isolation headers, a restrictive
Permissions Policy, and `Cache-Control: no-store` for dashboard responses. The
bundled launch commands run with Flask debug mode disabled.
