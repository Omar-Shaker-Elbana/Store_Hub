# StoreHub (Online Store)

StoreHub is a multi-vendor marketplace built with Django. Shoppers can buy from many stores in a single checkout and pay cash on delivery (optionally topped up with wallet balance). Behind the scenes, an order moves through store staff fulfillment, a central warehouse for packing, and couriers who deliver it — with every fee, commission, refund and salary tracked in an append-only financial ledger.

It is a full-stack server-rendered Django project using **Django 6**, **Django Channels + Daphne** (ASGI and WebSockets), **django-allauth** (email + Google sign-in), **WhiteNoise** (static files), **PostgreSQL** (or **SQLite** locally) and **Ruff** for linting in CI.

---

## Table of Contents

- [Tech Stack](#tech-stack)
- [Project Apps](#project-apps)
- [Roles and Permissions](#roles-and-permissions)
- [Order, Fulfillment and Delivery Flow](#order-fulfillment-and-delivery-flow)
- [Money, Fees, Wallets and Payroll](#money-fees-wallets-and-payroll)
- [Returns and Appeals](#returns-and-appeals)
- [Coworker Chat and Private Attachments](#coworker-chat-and-private-attachments)
- [Local Setup](#local-setup)
- [Environment Variables](#environment-variables)
- [Demo Data Seeding](#demo-data-seeding)
- [Management Commands](#management-commands)
- [Testing, Linting and CI](#testing-linting-and-ci)
- [Production Deployment Checklist](#production-deployment-checklist)
- [Repository Layout](#repository-layout)

---

## Tech Stack

| Layer | Technology |
| --- | --- |
| Language / framework | Python 3.12+, Django `>=6.0.2` |
| ASGI / WebSockets | Django Channels, `channels-redis` (optional Redis channel layer), Daphne |
| Auth | `django-allauth[socialaccount]` (email login with mandatory verification + Google OAuth) |
| Database | PostgreSQL (`psycopg[binary]`) in production/CI, SQLite by default locally |
| Static files | WhiteNoise (`CompressedStaticFilesStorage`) |
| Images | Pillow |
| Config | `python-dotenv` (auto-loads `.env`) |
| Linter | Ruff (`pyproject.toml`) |
| CI | GitHub Actions (`.github/workflows/django.yml`, Python 3.12 & 3.13 on PostgreSQL 16) |

---

## Project Apps

The project has **13 local Django apps** (all listed in `INSTALLED_APPS` in `Online_Store/settings.py`), plus Django's built-in contrib apps, `daphne`, `channels`, and `django-allauth` (account + socialaccount + Google provider).

| App | URL prefix | Responsibility |
| --- | --- | --- |
| `landing_page` | `/` | Public landing page for anonymous visitors (redirects logged-in users to `/shopper/`). |
| `users` | `/users/` | Profiles (`Profile`), user settings (`UserSettings`), profile/password management, and the `seed_demo_data` management command. |
| `products` | `/products/` | Niches, categories, products, product images, reviews, offers/discounts, stock, and catalog management for merchants. |
| `notifications` | `/notifications/` | In-app notifications (`Notification`) and the `unread_notification_count` template context processor. |
| `orders` | `/orders/` | Multi-store checkout (`Order`, `StoreOrder`, `OrderItem`), stock reservation, cancellations/restocking, and delivery-fee rules. |
| `shopper_interface` | `/shopper/` | Shopper home feed, catalog search (search history/trends), cart (`Cart`, `CartItem`), wishlist (`Wishlist`, `WishlistItem`), and recommendations. |
| `merchant_interface` | `/merchant/` | Becoming a merchant, creating/editing stores (`Store`), staff memberships and invitations (`Membership`, `MembershipInvitation`), owner-approved change requests (`MembershipChangeRequest`), pay limits, promotions, niche suggestions. |
| `chat` | `/chat/` + `/ws/chat/` | Internal coworker 1:1 direct messages and store announcements, WebSocket consumer (`DirectChatConsumer`), and permission-checked attachment downloads. |
| `fulfillment` | `/fulfillment/` | In-store order work pool: store staff claim `StoreOrder`s (`OrderClaim`, 24h window), finish or release them. |
| `delivery` | `/delivery/` | Courier work pool and missions (`DeliveryMission`, `DeliveryClaim`), store→warehouse pickups, warehouse→shopper dropoffs, return trips, confirmation codes, delivery failures/disputes, COD cash handling, and store pickup locations. |
| `warehouse` | `/warehouse/` | Central warehouse configuration (`Warehouse`) and packing work pool (`WarehouseTask`, `WarehouseClaim`). |
| `payments` | `/payments/` | Double-entry ledger (`Account`, `LedgerEntry`), wallets, store treasuries, order settlement, commission payouts, return refunds, payroll (`PayrollRun`, `MembershipTerm`), and courier cash remittance (`CourierRemittance`, `CourierCashEntry`). |
| `returns` | `/returns/` | Customer return requests (`ReturnRequest`), store inspection claims (`ReturnClaim`), appeals, refunds and return redelivery. |

Other URL mounts:

- `/admin/` — Django admin (superusers).
- `/accounts/` — django-allauth auth URLs (email login, signup, email confirmation, password reset, Google OAuth).
- `/media/<path>` — served by `Online_Store.media_views.serve_media` in **both** development and production (public uploads only; private chat prefixes return 403).
- `/static/` — served by WhiteNoise middleware.

---

## Roles and Permissions

Access is determined by a combination of `Profile` flags, store `Membership` rows, and `is_superuser` / `is_staff` on the Django `User`:

- **Shopper** — any authenticated user. Browses, searches, carts, wishlists, places orders, cancels eligible items, applies wallet balance at checkout, files/appeals/cancels returns, views wallet ledger, and withdraws available wallet balance.
- **Store members** (`Membership` on a `Store` with `is_active=True`):
  - `owner` — highest store role. Must have `wage_type="percentage"` (profit share). Approves `MembershipChangeRequest` items submitted by managers, manages store settings, products, staff and invitations, views store treasury/analytics, and posts chat announcements. Owners earn through profit share in payroll, never helper commission.
  - `manager` — manages store operations and products. Wage can be `salary` or `percentage`. Role/wage changes they propose go through `MembershipChangeRequest` and require owner approval, subject to store pay limits (`requester_available_wage`, owner share protection). Can post chat announcements and work store orders/returns.
  - `helper` — fulfils orders (claims and finishes `StoreOrder`s in `fulfillment`), inspects returns (subject to not inspecting their own return), participates in store chat. Paid `salary` or `percentage` commission per their membership terms.
- **Courier** — `Profile.is_delivery_person = True`. Claims pickup, dropoff and return missions, confirms delivery with a confirmation code, records failed deliveries with proof, and remits collected COD cash.
- **Warehouse staff** — `Profile.is_warehouse_staff = True`. Claims and finishes packing tasks (`WarehouseTask`) at an active warehouse.
- **Platform staff / superuser** (`is_superuser`) — accesses `/admin/`, store/platform oversight views, courier cash views, return appeal rulings, and the POST-only manual payroll trigger (`run_payroll_now` view).

> Note: Chat access (`has_chat_access`) requires an active store `Membership` **or** an active (pending/accepted, unexpired) `MembershipInvitation` for a store. Sending new DMs requires `can_chat_with` — an active shared store membership or active invitation between the two users.

---

## Order, Fulfillment and Delivery Flow

### Statuses

`Order` (the shopper's whole checkout) and `StoreOrder` (each store's slice) share these statuses:

`Pending` → `Processing` → `Shipped` → `At Warehouse` → `Out for Delivery` → `Delivered`

Plus terminal/exception states: `Cancelled`, `Delivery Failed`, `Returned to Store`.

`Order.status` is kept in step with its `StoreOrder`s automatically via `delivery/signals.py`, while each store's slice and assigned `delivery_person` live on `StoreOrder` so Store A shipping does not ship Store B's items.

### 1. Checkout (`orders/views.py: place_order`)

- Shoppers can check out items from multiple stores in one `Order`. It is split into one `StoreOrder` per store, each with a snapshotted `subtotal` and `commission_rate`, and `OrderItem.price_at_purchase` records the unit price paid.
- Payment is **cash on delivery** (`payment_type="cash"`), optionally offset by **wallet balance** if the shopper ticks `use_wallet`:
  - Up to `wallet_applied` is taken from the shopper's wallet (`apply_wallet_to_order`).
  - The courier collects only `total_price - wallet_applied` in cash at delivery.
- Checkout validates shipping address and phone number, checks and decrements stock atomically (`select_for_update()`), and snapshots `customer_phone` so only the assigned courier can see it.
- **Delivery fee:** one flat fee per `Order` (`DELIVERY_FEE` = 30.00), **free at or above `FREE_DELIVERY_MINIMUM`** (500.00 product subtotal). Because it is charged per order (not per store), multi-store carts share one delivery fee.
- **Cancellations:**
  - Cancelling only some items/`StoreOrder`s keeps the flat delivery fee unchanged and restocks cancelled items.
  - Cancelling **every** `StoreOrder` waives the delivery fee and refunds any `wallet_applied` balance back to the customer's wallet (`recalculate_order_totals`).

### 2. Store fulfillment (`fulfillment`)

- Store `owner`, `manager` and `helper` members see claimable `Pending`/`Processing` `StoreOrder`s in the store work pool.
- Claiming creates an `OrderClaim` with an exclusive **24-hour** window. A `StoreOrder` has at most one active claim (enforced by a partial unique DB constraint).
- Views release expired claims opportunistically on page load (or run `release_expired_claims` on a schedule). Claiming a `Pending` `StoreOrder` moves it to `Processing` and notifies the shopper.
- **Finishing a claim** (POST to `fulfillment:finish_claim`):
  - Marks the claim `finished` and moves `StoreOrder` to `Shipped`.
  - Shows the message: *"Nice work — order marked finished. Staff commission is paid after delivery."*
  - Does **not** credit anyone's wallet — staff commission is paid only on delivery settlement.

### 3. Store → warehouse pickup and packing (`delivery`, `warehouse`)

- Moving a `StoreOrder` to `Shipped` (via signal) opens a `pickup` `DeliveryMission` (store → warehouse) and notifies warehouse staff; gaps can be repaired with `backfill_delivery_missions`. Moving to `Cancelled` cancels the open pickup mission.
- A courier claims the pickup mission and delivers the store's parcels to the warehouse.
- Once the order's store parts reach the warehouse, a `WarehouseTask` is opened. Warehouse staff claim packing tasks (`WarehouseClaim`, 24h window, max **5** active packing claims per worker).
- Finishing packing (`warehouse/services.py: finish_claim`) verifies all parts are at the warehouse, marks the task `completed`, pays the packer `WAREHOUSE_PACK_FEE` (**10.00**) per package, and opens the warehouse→shopper `dropoff` mission.

### 4. Courier delivery (`delivery`)

- Couriers claim `pickup`, `dropoff` and return missions (`DeliveryClaim`, 24h claim window, max **5** active claims per courier).
- Unpicked-up claims that pass their 24h deadline return to the pool. **Picked-up missions never auto-reopen** — they are flagged overdue (`flag_overdue_claims`) for staff reassignment (`reassign_picked_up_claim`).
- **Privacy before/after claim:** `area_hint` is shown in the pool so couriers do not see exact street addresses before claiming. The checkout phone number (`customer_phone`) is only exposed to the courier who currently holds the active claim.
- **Confirming delivery:** the shopper's confirmation code must be entered (`MAX_CODE_ATTEMPTS` = **5** wrong attempts locks the claim).
- **COD settlement (`payments/services.py: settle_order`):** once cash is collected on a dropoff mission:
  - Courier is paid their trip fee (`pay_courier`, idempotent by `ref`).
  - `settle_order` runs once per order (`OrderSettlement` uniqueness): platform fee (`commission_rate` snapshotted on each `StoreOrder`, 10% default) goes to the platform account, the remaining sales revenue goes to the store treasury, and percentage-wage staff commission is paid out of the store share (owners excluded — they take profit share in payroll). The delivery fee goes to the platform.
- **Failed deliveries:** couriers record a failure with reason (`refused` / `unreachable`) and required evidence (`DeliveryFailure`), and get their flat trip fee without any cash collection. Failed pickup/return legs have their own proof rules (e.g., minimum elapsed minutes / contact attempts, `MAX_RETURN_PICKUP_RESCHEDULES` = **2** for return pickups, `COD_REFUSAL_LIMIT` = **2** refusals in 90 days, failure-rate dispute flags).

---

## Money, Fees, Wallets and Payroll

All rates live in **`payments/rates.py`**. Money is rounded to cents with `ROUND_HALF_UP` (`money()`).

| Constant | Value | Meaning |
| --- | --- | --- |
| `PLATFORM_FEE_RATE` | `0.10` (10%) | Platform commission on delivered store sales (snapshotted per `StoreOrder` at checkout). |
| `DELIVERY_FEE` | `30.00` | Flat delivery price charged per order. |
| `FREE_DELIVERY_MINIMUM` | `500.00` | Product subtotal at/above which delivery is free (`delivery_fee(subtotal)` returns `0` for subtotal `<= 0` too). |
| `COURIER_TRIP_FEE` | `20.00` | Courier pay **per trip leg** — store→warehouse and warehouse→shopper are two separate trips. |
| `WAREHOUSE_PACK_FEE` | `10.00` | Warehouse packer pay per package (one package per order). |
| `RETURN_CHECK_FEE_PER_ITEM` | `0.50` | Paid to the inspecting store staff member per returned item/unit, whether accepted or rejected. |
| `RETURN_PICKUP_CHARGE` | `20.00` | Return pickup trip charge (`= COURIER_TRIP_FEE`). |
| `RETURN_REDELIVERY_FEE` | `20.00` | Charge to redeliver a rejected item back to the customer (`= COURIER_TRIP_FEE`). |
| `COURIER_CASH_LIMIT` | `5000.00` | A courier holding cash at or above this limit cannot claim more cash-collecting missions until they remit. |

### Wallets and the ledger (`payments`)

- Double-entry accounting: `Account` (kinds: `platform`, `user`, `store`) and `LedgerEntry` rows.
- **The ledger is append-only**: ledger entries cannot be deleted (`ProtectedError` / model protection). Financial history is never rewritten.
- Store treasuries hold revenue in `held_earnings` while an order is within its return window; payroll only pays out of **cleared** funds.
- Users can apply wallet balance at checkout, receive return refunds and staff commission/trip pay into their wallet, and **withdraw** available balance (rounded down to cents).

### Payroll (`payments/services.py`)

- Salaried `manager`/`helper` staff are paid pro-rated salaries from historical `MembershipTerm` pay terms (so wage/role changes mid-month and former staff are handled correctly).
- Remaining cleared profit is shared among `owner` memberships by their profit-share (`wage`) percentages. Unallocated remainder stays in the store treasury.
- **Shortfalls:** if cleared funds cannot cover all salaries in full, each salaried worker receives the same fraction and the shortfall is recorded on `PayrollRun`; while funds are still held and salaries unmet, the month is left unpaid and retried later. A shortfall is never carried as debt.
- **Finished months only:** `run_payroll` never pays the current (unfinished) month. A unique `(store, period)` constraint plus treasury row locks guarantee running it twice — even concurrently — never pays a store-month twice.
- **Payroll is never run on page GET requests.** It runs from:
  1. The scheduled command: `python manage.py run_payroll`
     - Deploy examples included in the repo:
       - `deploy/systemd/storehub-payroll.service` + `storehub-payroll.timer` (daily 02:15 UTC)
       - `deploy/cron/storehub-payroll` (`15 2 * * *`)
       - GitHub Actions workflow `.github/workflows/payroll-scheduled.yml` (runs `python manage.py run_payroll` daily against PostgreSQL configured via repo secrets/vars)
  2. Manual superuser POST to the `run_payroll_now` view (also only closes finished months).
- **Courier COD cash:** couriers holding shopper cash remit it (`record_remittance` → `CourierRemittance` + `CourierCashEntry`) to clear their `COURIER_CASH_LIMIT` balance.

---

## Returns and Appeals (`returns`)

- **Window:** customers can file a return within `RETURN_WINDOW_DAYS` = **14 days** after `delivered_at`. Each return covers units of one `OrderItem` (`quantity`, snapshotted `unit_price` and `product_name`).
- **Reasons (`reason_code`):** `damaged`, `wrong_item`, `not_as_described`, `changed_mind`.
  - Seller-fault reasons: `damaged`, `wrong_item`, `not_as_described`.
  - `changed_mind` is customer change-of-mind.
- **Statuses:** `requested` (waiting for pickup) → `received` (at store, waiting for inspection) → `refunded` | `rejected` → (`appealed` → `refunded` or back to `rejected`) → `returned` | `returned_to_store` (failed redelivery) ; `cancelled` (customer cancelled before courier pickup).

### Who pays for the pickup trip (`RETURN_PICKUP_CHARGE` = 20.00)

- **Change of mind:** the customer pays **in cash at pickup**.
- **Seller fault:** the customer pays nothing up front; the trip is charged to the store if seller fault is confirmed. If a claimed fault turns out to be wrong (`no_fault` verdict), the customer pays the trip charge out of their refund.

### Inspection, refunds, appeals

1. Filing a return opens a `return_pickup` delivery mission. The courier collects the item (and cash for the pickup charge when the customer owes it).
2. When the return reaches the store (`received`), active store staff can claim an inspection (`ReturnClaim`, 24h window). Staff cannot inspect their own return.
3. Recording the verdict (`finish_inspection`) pays the inspector `RETURN_CHECK_FEE_PER_ITEM` (**0.50**) per item **whether accepted or rejected**.
4. **Accepted (`refunded`):**
   - Item refund is credited to the customer's **wallet** (`refund_return`).
   - **Commission reversal:** staff commission is reversed on seller-fault returns (`_reverse_staff_commission`).
   - **Delivery fee refund:** if the seller-fault return refunds **every** ordered unit of the order, the delivery fee is refunded to the customer's wallet too (`refund_delivery_fee`).
   - **Restocking:** accepted returns restock the ordered units **except** for `wrong_item` returns and seller-at-fault `damaged` returns. A `wrong_item` return never auto-restocks the originally ordered product — the inspector records what actually came back (`received_product` / `received_quantity`) and stock is adjusted only for that recorded product (or not adjusted at all if none is selected).
5. **Rejected (`rejected`):** requires a staff note. The item is held at the store for `APPEAL_WINDOW` = **3 days**.
   - The customer can file an appeal (`file_appeal`, status `appealed`); a platform decision (`decide_appeal`) rules `upheld` (store stands) or `overturned` (customer wins → refunded).
   - Without an appeal (or after a `upheld` ruling), the item is sent back on a `return_dropoff` redelivery mission. The customer is charged `RETURN_REDELIVERY_FEE` (**20.00**) plus any unpaid pickup charge in cash on that trip (base redelivery fee matches courier trip pay; failed redelivery sends the item to `returned_to_store` per the failed-redelivery rules).

---

## Coworker Chat and Private Attachments (`chat`)

- StoreHub chat is **for internal store/coworker communication**, not shopper-to-store customer support.
- **Access:** active store members (and users with active store invitations) can open chat. New DMs and message sends require `can_chat_with` (active shared store membership or active invitation between the pair).
- **WebSockets:** `ws/chat/<conversation_id>/` handled by `DirectChatConsumer` (routed through `Online_Store/asgi.py` with `AllowedHostsOriginValidator` + `AuthMiddlewareStack`).
  - If a user is denied permission to connect or to send (e.g., relationship ended), the WebSocket closes with code **`4003`**.
- **History after relationships end:** existing participants can still read past conversation history (`DirectConversation.has_participant`), even though sending new messages is blocked once they no longer share an active store relationship.
- **Store announcements:** `owner` and `manager` (`ANNOUNCER_ROLES`) can post store announcements visible to active store members.
- **Private attachments:**
  - Direct message and announcement attachments are downloaded **only** via permission-checked views:
    - `/chat/attachments/message/<id>/` (`download_direct_attachment`)
    - `/chat/attachments/announcement/<id>/` (`download_announcement_attachment`)
  - Unauthorized requests receive **403**; downloads are served with `Cache-Control: private, no-store`.
  - Direct `/media/chat/direct/...` and `/media/chat/announcements/...` URLs **always return 403** (`Online_Store/media_views.py` blocks `chat/direct/` and `chat/announcements/`).
- **Channel layer:** uses Redis (`channels_redis`) when `REDIS_URL` is set; otherwise falls back to `InMemoryChannelLayer` (single-process only — fine for `runserver`, not for multi-worker production).

---

## Local Setup

### Prerequisites

- Python 3.12+ (tested in CI on 3.12 and 3.13)
- Git
- Optional: PostgreSQL 16+ (SQLite works out of the box with zero setup) and Redis (only needed for multi-process WebSockets)

### 1. Clone and create a virtual environment

```bash
git clone <your-repo-url>
cd Online_Project

python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

python -m pip install --upgrade pip
pip install -r requirements.txt
```

### 2. Create `.env`

In the project root, create a `.env` file (auto-loaded by `Online_Store/settings.py`, and already git-ignored):

```dotenv
SECRET_KEY=django-insecure-replace-this-with-a-long-random-local-string
DEBUG=True
ALLOWED_HOSTS=localhost,127.0.0.1
```

SQLite is used automatically when `POSTGRES_DB` is unset (stored at `db.sqlite3` in the project root).

To use local PostgreSQL instead, also set:

```dotenv
POSTGRES_DB=online_store_db
POSTGRES_USER=online_store_user
POSTGRES_PASSWORD=your-db-password
POSTGRES_HOST=localhost
POSTGRES_PORT=5432
```

> **Note on `DEBUG=True` and HTTPS redirects:** `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE` and `CSRF_COOKIE_SECURE` default to `True` outside test runs. Over plain HTTP locally (`http://127.0.0.1:8000`), either set them to `"False"` in your `.env`:
>
> ```dotenv
> SECURE_SSL_REDIRECT=False
> SESSION_COOKIE_SECURE=False
> CSRF_COOKIE_SECURE=False
> SECURE_HSTS_SECONDS=0
> ```
>
> or let Django redirect to HTTPS if you terminate TLS locally.

### 3. Migrate and create an admin user

```bash
python manage.py migrate
python manage.py createsuperuser
```

### 4. (Optional) Seed demo data

```bash
python manage.py seed_demo_data
```

See [Demo Data Seeding](#demo-data-seeding) for credentials and options.

### 5. Run the development server

```bash
python manage.py runserver
```

Because `daphne` is first in `INSTALLED_APPS`, `runserver` runs the **ASGI application** (`Online_Store.asgi:application`), so HTTP and WebSockets (`ws/chat/...`) both work out of the box at `http://127.0.0.1:8000/` (or `https://...` if SSL redirect is on).

- Visit `/` for the landing page (or `/shopper/` when logged in).
- Visit `/admin/` for the Django admin.
- **Email verification:** signup requires email verification (`ACCOUNT_EMAIL_VERIFICATION = "mandatory"`). By default `EMAIL_BACKEND` prints emails to the **console**, so click/copy the confirmation link from your terminal (or use Google sign-in once `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` are set). Seeded demo accounts are pre-verified and skip this step.

---

## Environment Variables

All environment variables read by `Online_Store/settings.py`:

| Variable | Default | Description |
| --- | --- | --- |
| `SECRET_KEY` | *(none — required)* | Django secret key. Must be a strong, unique value in production (`check --deploy` verifies). |
| `DEBUG` | `False` | Set exactly `"True"` to enable debug mode. |
| `ALLOWED_HOSTS` | `""` (empty list) | Comma-separated allowed hostnames, e.g. `"example.com,www.example.com"`. |
| `POSTGRES_DB` | `""` (unset → SQLite) | If non-empty, switches `DATABASES` to PostgreSQL with this database name. |
| `POSTGRES_USER` | `""` | PostgreSQL user (when `POSTGRES_DB` is set). |
| `POSTGRES_PASSWORD` | `""` | PostgreSQL password. |
| `POSTGRES_HOST` | `localhost` | PostgreSQL host. |
| `POSTGRES_PORT` | `5432` | PostgreSQL port. |
| `DB_CONN_MAX_AGE` | `0` | Persistent DB connection lifetime in seconds (PostgreSQL). |
| `SQLITE_DB_PATH` | `<BASE_DIR>/db.sqlite3` | Path to SQLite database file (used only when `POSTGRES_DB` is unset). |
| `STATIC_ROOT` | `<BASE_DIR>/staticfiles` | Directory where `collectstatic` writes collected static files (git-ignored). |
| `MEDIA_ROOT` | `<BASE_DIR>/media` | Directory where uploaded media files are stored (git-ignored). |
| `SECURE_SSL_REDIRECT` | `True` (`False` in tests) | Set `"False"` to disable HTTP→HTTPS redirect. |
| `SESSION_COOKIE_SECURE` | `True` (`False` in tests) | Set `"False"` to allow session cookies over HTTP. |
| `CSRF_COOKIE_SECURE` | `True` (`False` in tests) | Set `"False"` to allow CSRF cookies over HTTP. |
| `SECURE_HSTS_SECONDS` | `31536000` (`0` in tests) | HSTS max-age in seconds (`0` disables HSTS). |
| `SECURE_HSTS_INCLUDE_SUBDOMAINS` | `True` | Set `"False"` to exclude subdomains from HSTS. |
| `SECURE_HSTS_PRELOAD` | `True` | Set `"False"` to disable the HSTS preload flag. |
| `SECURE_REFERRER_POLICY` | `same-origin` | HTTP `Referrer-Policy` header value. |
| `GOOGLE_CLIENT_ID` | `None` | Google OAuth 2.0 client ID for allauth Google login. |
| `GOOGLE_CLIENT_SECRET` | `None` | Google OAuth 2.0 client secret for allauth Google login. |
| `REDIS_URL` | `None` | Redis URL (e.g. `redis://localhost:6379/0`) for the Channels Redis channel layer. Unset → `InMemoryChannelLayer`. |
| `ALLOW_100_PERCENT_OFFER` | `True` | `"True"` honours 100%-off product offers; set `"False"` to reject 100% offers in product forms with a validation error. |
| `EMAIL_BACKEND` | `django.core.mail.backends.console.EmailBackend` | Django email backend. For SMTP, use `django.core.mail.backends.smtp.EmailBackend` and configure `EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`, `EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS` in deployment settings. |

Also used by CI / scheduled workflows (not directly read in `settings.py` other than the variables above): `.github/workflows/payroll-scheduled.yml` expects GitHub secrets `SECRET_KEY`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD` and vars `ALLOWED_HOSTS`, `POSTGRES_HOST`, `POSTGRES_PORT`.

---

## Demo Data Seeding

StoreHub has **one** seed script: `users/management/commands/seed_demo_data.py`.

```bash
# Fresh seed (refuses with CommandError if demo users already exist):
python manage.py seed_demo_data

# Wipe previous demo data and seed again, with custom pool sizes:
python manage.py seed_demo_data --reset --shoppers 15 --couriers 6
```

### Options

| Flag | Default | Effect |
| --- | --- | --- |
| `--reset` | off | Deletes previous demo users and demo catalog/cart/wishlist/mission/order rows before reseeding. Users that already have financial ledger history are **deactivated and anonymised** instead of deleted so their financial history stays intact. |
| `--shoppers` | `10` | Number of demo shopper accounts to create. |
| `--couriers` | `4` | Number of demo courier accounts to create. |

### What it creates

- One superuser `admin`, store owners, store staff (`manager`/`helper`), couriers (`Profile.is_delivery_person`), warehouse staff (`Profile.is_warehouse_staff`) and shoppers.
- A default active warehouse, niches/categories, stores with pickup locations, products, carts/wishlists, sample orders and reviews.

### Logging in as a demo user

- Login is **by email address**, not username (django-allauth uses `ACCOUNT_LOGIN_METHODS = {"email"}`):
  - Format: `<username>@storehub.test`, e.g. `admin@storehub.test`, `shopper1@storehub.test`.
- Demo emails are created as **pre-verified** `EmailAddress` rows, so mandatory email verification never blocks demo logins.
- All accounts in a role share one demo password (local demo accounts only):
  - Admin / superuser: `Admin123!`
  - Merchants (owners): `Merchant123!`
  - Store staff: `Staff123!`
  - Couriers: `Courier123!`
  - Warehouse staff: `Warehouse123!`
  - Shoppers: `Shopper123!`
- The credentials summary is printed to the terminal **and saved to `demo_credentials.txt` in `BASE_DIR`**.
- `demo_credentials.txt` is listed in `.gitignore` and must **never** be committed.

---

## Management Commands

| Command | Purpose | Scheduled needed? |
| --- | --- | --- |
| `python manage.py seed_demo_data [--reset] [--shoppers N] [--couriers M]` | Populate demo stores, users, catalog and orders. | No (manual/dev only). |
| `python manage.py run_payroll` | Pay salaries and owner profit shares for all finished, unpaid months (`close_due_payrolls`). Never pays an unfinished month. Idempotent and safe to run concurrently. | **Yes** — via systemd timer, cron, or GitHub Actions (`payroll-scheduled.yml`). |
| `python manage.py run_payroll --current` | Same finished-month-only close via `run_payroll_now()`. (Despite the flag name, it still never pays an unfinished month.) | Optional. |
| `python manage.py release_expired_claims` (fulfillment) | Expire stale 24h `OrderClaim`s back to the store work pool. | Optional — views also expire opportunistically. |
| `python manage.py release_expired_delivery_claims` | Release expired delivery `DeliveryClaim`s **and** warehouse packing `WarehouseClaim`s. Picked-up deliveries are never auto-released. | Optional — views also expire opportunistically. |
| `python manage.py release_expired_return_claims` | Release expired return-inspection `ReturnClaim`s back to the store pool. | Optional — views also expire opportunistically. |
| `python manage.py backfill_delivery_missions` | Create missing pickup missions for `Shipped` store orders and packing tasks for orders whose parts are all `At Warehouse`. Safe to re-run. | Optional (repair/maintenance). |

---

## Testing, Linting and CI

### Lint with Ruff

Ruff is configured in `pyproject.toml` (`target-version = "py312"`, migrations excluded, rules `E4`, `E7`, `E9`, `F`, with narrow per-file ignores for `Online_Store/asgi.py` E402 and `apps.py` signal imports F401).

```bash
python -m ruff check .
```

### Run the test suite

```bash
python manage.py test
```

- Runs against **SQLite** locally by default (zero configuration). To run against local PostgreSQL, export/set the `POSTGRES_*` environment variables first.
- Tests cover issues 16–35: append-only ledger and `PROTECT` FK protections, read-only GET payroll pages and scheduled `run_payroll`, return/refund/commission/delivery-fee rules, failed-delivery proof rules, coworker chat permissions and WebSocket `4003` closes, permission-checked attachment downloads, private media blocking, WhiteNoise/media serving, `check --deploy` settings, repository hygiene (`users/tests_issue_33.py`), and the finish-claim message/wallet rule (`fulfillment/tests_issue_35.py`).
- `delivery/tests_concurrency.py` exercises stock, double-claim and double-payout races using real threads on PostgreSQL (`select_for_update()` row locks) and runs the same guarantees sequentially on SQLite.
- Useful targeted commands during development:

```bash
python manage.py test fulfillment delivery payments returns chat
python manage.py makemigrations --check --dry-run
python manage.py check
```

### Continuous Integration

Two GitHub Actions workflows live in `.github/workflows/`:

1. **`django.yml` (Django CI)** — on pushes/PRs to `main`, across Python **3.12** and **3.13** with a **PostgreSQL 16** service:
   - Installs `requirements.txt`
   - Runs **`python -m ruff check .`**
   - Runs **`python manage.py check --deploy`** and **`python manage.py collectstatic --noinput`** with `DEBUG=False` and a strong `SECRET_KEY`
   - Runs **`python manage.py test`** against PostgreSQL
2. **`payroll-scheduled.yml` (Scheduled payroll)** — daily cron at `02:15 UTC` (plus manual `workflow_dispatch`) that runs `python manage.py run_payroll` against production PostgreSQL when `SECRET_KEY`/`POSTGRES_DB` secrets are configured.

---

## Production Deployment Checklist

1. **Environment / secrets**
   - Set `DEBUG=False` and a long random `SECRET_KEY` (from a secret manager or environment, never committed).
   - Set `ALLOWED_HOSTS` to your exact domain(s).
   - Set `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_HOST`, `POSTGRES_PORT` for PostgreSQL.
   - Set `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` if Google login is enabled, and add your production OAuth redirect URI in Google Cloud Console.
   - Configure real email delivery (`EMAIL_BACKEND` + SMTP/provider settings) so signup verification and password-reset emails are actually delivered.
2. **Run deployment checks**
   ```bash
   python manage.py check --deploy
   ```
   This must report 0 issues.
3. **Static and media files**
   - Run `python manage.py collectstatic --noinput` (`STATIC_ROOT` defaults to `staticfiles/`).
   - WhiteNoise (`WhiteNoiseMiddleware` + `CompressedStaticFilesStorage`) serves static files directly from the app; no separate static-file web server route is required.
   - Uploaded media under `MEDIA_ROOT` is served in production by `serve_media` at `/media/`. Public product/store/avatar images work; private chat attachments under `chat/direct/` and `chat/announcements/` are blocked on `/media/` and downloadable only through the permission-checked `/chat/attachments/...` views.
4. **HTTPS and cookies**
   - Outside tests, `SECURE_SSL_REDIRECT`, `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE` default to `True` and HSTS defaults to 1 year with subdomains + preload. Keep them on behind HTTPS.
   - `SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")` is configured — make sure your reverse proxy (nginx, load balancer) sets `X-Forwarded-Proto`.
   - Set `SECURE_HSTS_PRELOAD=False` / lower `SECURE_HSTS_SECONDS` before first rollout only if you are not ready for HSTS preloading.
5. **Run ASGI (not WSGI) for WebSockets**
   - Serve `Online_Store.asgi:application` with Daphne (or Uvicorn), e.g.:
     `daphne -b 127.0.0.1 -p 8000 Online_Store.asgi:application`
   - Run multiple worker processes behind nginx (proxy `Upgrade`/`Connection` headers to `/ws/`).
   - **Set `REDIS_URL`** so Channels uses `channels_redis` — the default `InMemoryChannelLayer` cannot deliver WebSocket messages between different processes.
6. **Database migrations and superuser**
   - Run `python manage.py migrate` on release.
   - Configure at least one active warehouse (`warehouse` admin/models) and store pickup locations so fulfillment shipping opens pickup missions cleanly.
7. **Scheduled payroll**
   - Install **one** payroll scheduler for your environment:
     - **systemd timer:** copy `deploy/systemd/storehub-payroll.service` and `deploy/systemd/storehub-payroll.timer` to `/etc/systemd/system/`, adjust paths/`EnvironmentFile`, then `systemctl enable --now storehub-payroll.timer`.
     - **cron:** copy `deploy/cron/storehub-payroll` to `/etc/cron.d/storehub-payroll` and adjust user/project path.
     - **GitHub Actions:** configure `SECRET_KEY`, `POSTGRES_*` secrets and `ALLOWED_HOSTS` / `POSTGRES_HOST` / `POSTGRES_PORT` variables used by `.github/workflows/payroll-scheduled.yml`.
   - Optional: schedule `backfill_delivery_missions` and the `release_expired_*` commands for housekeeping (views already handle expiry lazily).

---

## Repository Layout

```text
Online_Project/
├── .github/
│   └── workflows/
│       ├── django.yml                 # CI: Ruff, check --deploy, collectstatic, tests (PostgreSQL 16)
│       └── payroll-scheduled.yml      # Scheduled run_payroll job
├── Online_Store/                      # Project settings, root urls, asgi/wsgi, media_views
├── chat/                              # Coworker DMs, announcements, websockets, private attachments
├── delivery/                          # Courier missions, claims, failures, COD, tests_concurrency.py
├── deploy/
│   ├── cron/storehub-payroll          # Example cron entry for payroll
│   └── systemd/                       # Example systemd service + timer for payroll
├── fulfillment/                       # Store order claiming and finishing
├── landing_page/                      # Public landing page
├── merchant_interface/                # Stores, memberships, invitations, change requests
├── notifications/                     # In-app notifications
├── orders/                            # Checkout, Order / StoreOrder / OrderItem, cancellation
├── payments/                          # Ledger, wallets, settlement, payroll, remittance, rates
├── products/                          # Catalog, reviews, offers, stock
├── returns/                           # Returns, inspections, appeals, refunds
├── shopper_interface/                 # Shopper feed, search, cart, wishlist, recommendations
├── users/                             # Profiles, settings, seed_demo_data command
├── warehouse/                         # Warehouse config and packing pool
├── static/                            # Source static assets
├── templates/                         # Project HTML templates (account, chat, orders, etc.)
├── .gitignore                         # Ignores .env, demo_credentials.txt, db, media, staticfiles, caches
├── manage.py
├── pyproject.toml                     # Ruff configuration
├── requirements.txt                   # Python dependencies (including ruff)
└── README.md
```
