<div align="center">

# 🏪 StoreHub

### A multi-merchant marketplace built with Django: storefront, fulfillment, warehouse, delivery, wallets and returns

[![Django CI](https://github.com/Omar-Shaker-Elbana/Store_Hub/actions/workflows/django.yml/badge.svg)](https://github.com/Omar-Shaker-Elbana/Store_Hub/actions/workflows/django.yml)
[![Python](https://img.shields.io/badge/Python-3.12+-3776AB?style=flat&logo=python&logoColor=white)](https://python.org)
[![Django](https://img.shields.io/badge/Django-6.0-092E20?style=flat&logo=django&logoColor=white)](https://djangoproject.com)
[![License](https://img.shields.io/badge/License-MIT-green?style=flat)](LICENSE)
[![Status](https://img.shields.io/badge/Status-In%20Development-orange?style=flat)](#-progress)

[Progress](#-progress) · [Features](#-feature-status) · [What's left](#-whats-left) · [What to expect](#-what-to-expect) · [Getting started](#-getting-started)

</div>

---

## 📌 Overview

Any user can open a store, build a team and sell products. Shoppers buy from several stores in one cash-on-delivery checkout. StoreHub then follows the order through each step:

```
Checkout → Store staff prepare → Courier takes it to the warehouse → Warehouse packs one parcel
        → Courier delivers (confirmation code) → Money is split → Returns window
```

---

## 📊 Progress

*Last reviewed: 23 December 2026*

| Area | Done | Partial | Not started | Completion |
|---|---|---|---|---|
| Accounts | 3 | 1 | 0 | 88% |
| Stores and teams | 3 | 1 | 0 | 88% |
| Catalog | 3 | 0 | 0 | 100% |
| Shopping | 5 | 1 | 1 | 79% |
| Operations | 4 | 0 | 0 | 100% |
| Money and returns | 4 | 0 | 2 | 67% |
| Communication and insights | 2 | 1 | 2 | 50% |
| **All product features** | 24 | 4 | 5 | **79%** |
| **Production readiness** | 2 | 4 | 5 | **36%** |
| **Whole project** | 26 | 8 | 10 | **68%** |

**How this is counted:** each row in [Feature status](#-feature-status) is one item. Done = 1, partial = 0.5, not started = 0. Items are not weighted by effort, so read the figures as a guide.

**In short:** the marketplace works end to end for cash orders. The main work left is fixing a few gaps and making it safe to deploy.

### Since the July 2026 report

The [19 July audit](Progress_19-07-2026.pdf) estimated about 35–40% of the original vision was built. It used a smaller scope and a different method, so compare the rows below rather than the percentages.

| | July 2026 | December 2026 |
|---|---|---|
| Cart, checkout and orders | Not started | Working (cash on delivery) |
| Fulfillment, warehouse and delivery | Not planned in detail | Working |
| Wallets, commission, payroll, returns | Not built | Working (internal ledger) |
| Automated tests | 0 | 909 passing, 91% coverage* |
| Secrets and debug settings | Hardcoded | Read from environment |

<sub>*Run locally on Python 3.13. The coverage figure leaves out migrations, test files and the root-level seed script.</sub>

---

## ✨ Feature status

✅ Done · 🟡 Partial · ⬜ Not started

### Accounts
| Status | Feature | Notes |
|---|---|---|
| ✅ | Email sign-up and login | django-allauth |
| ✅ | Google sign-in | Needs your own Google OAuth keys |
| ✅ | Profile, settings, password change | |
| 🟡 | Password reset | Emails only print to the console |

### Stores and teams
| Status | Feature | Notes |
|---|---|---|
| ✅ | Create, edit, close and reopen stores | |
| ✅ | Owner / Manager / Helper roles and invitations | |
| ✅ | Membership change requests and promotion history | |
| 🟡 | Manual order management page | View exists, but has no route or template |

### Catalog
| Status | Feature | Notes |
|---|---|---|
| ✅ | Products, images, specs and inventory | |
| ✅ | Reviews from verified buyers | Store members' self-reviews are excluded |
| ✅ | Category and niche suggestions | Approved by staff |

### Shopping
| Status | Feature | Notes |
|---|---|---|
| ✅ | Personalised home feed and related products | |
| ✅ | Product and store search | |
| ✅ | Cart and wishlist | |
| ✅ | Multi-store checkout (cash on delivery) | |
| ✅ | Order history and tracking | |
| 🟡 | Follow a store | Model and recommendation boost exist; no button |
| ⬜ | Shopper cancels an order | |

### Operations
| Status | Feature | Notes |
|---|---|---|
| ✅ | Store fulfillment work pool | 24-hour claims |
| ✅ | Warehouse packing | One parcel per order |
| ✅ | Courier delivery missions | Confirmation codes |
| ✅ | Failed and refused deliveries | Items go back to the store and are restocked |

### Money and returns
| Status | Feature | Notes |
|---|---|---|
| ✅ | Wallets and transaction ledger | |
| ✅ | Commission, delivery fee and worker pay | |
| ✅ | Monthly salaries and owner profit shares | Run by a button or a command |
| ✅ | Returns, inspection, refunds and appeals | |
| ⬜ | Online card payments | |
| ⬜ | Real payouts | "Withdraw" only updates the ledger |

### Communication and insights
| Status | Feature | Notes |
|---|---|---|
| ✅ | Real-time direct chat | WebSockets (Django Channels) |
| ✅ | Store announcements | |
| 🟡 | In-app notifications | Saved, but `/notifications/` crashes (missing template) |
| ⬜ | Store analytics dashboard | |
| ⬜ | REST API | |

### Production readiness
| Status | Feature | Notes |
|---|---|---|
| ✅ | Secrets and debug from environment | |
| ✅ | Automated tests and CI workflow | Python 3.12 and 3.13 |
| 🟡 | Demo data | Seed command is currently broken |
| 🟡 | PostgreSQL | Commented out in settings; SQLite is active |
| 🟡 | Redis for multi-process chat | Supported through `REDIS_URL` |
| 🟡 | Scheduled jobs | Commands exist; nothing runs them |
| ⬜ | Static and media hosting | |
| ⬜ | HTTPS and secure cookie settings | |
| ⬜ | Docker | |
| ⬜ | Hosting and automatic deployment | |
| ⬜ | Logging, monitoring and health check | |

---

## 🧩 What's left

### 1. Known issues (fix first)
- [ ] `/notifications/` raises `TemplateDoesNotExist` for every logged-in user. Add `templates/notifications/notifications.html` and a link to it.
- [ ] `seed_demo_data` imports `CourierWallet`, which no longer exists. Remove that import and the line that uses it.
- [ ] `manage_store_orders` in `orders/views.py` has no route or template. Finish it or delete it.
- [ ] Cancelling a store order in Django admin does not restock the items. The restock logic is only in the unrouted view above.
- [ ] Cleanup: `seed.sh` is a copy of the Python seed script, `seed_demo_data.py` is duplicated at the root, and `patches/`, `unused/` and `demo_credentials.txt` should not be in the repository.
- [ ] `SECURITY.md` is still GitHub's blank template.

### 2. Missing product features
- [ ] Shopper order cancellation, with restock
- [ ] Follow / unfollow store button
- [ ] Forms for store pickup address and for approving couriers and warehouse staff (admin only today)
- [ ] Real email delivery (password reset, order updates)
- [ ] Store analytics dashboard

### 3. Production
- [ ] PostgreSQL, configured from the environment
- [ ] `STATIC_ROOT`, static file serving and persistent media storage
- [ ] HTTPS redirect, HSTS, secure cookies, rate limiting on login
- [ ] A new `SECRET_KEY` for any real deployment (never reuse one that was in git history)
- [ ] Redis, Docker, hosting and deployment from CI
- [ ] Scheduled payroll and claim-expiry jobs
- [ ] Logging, error monitoring, backups

### 4. Payments and growth
- [ ] Card payments (for example Paymob or Stripe)
- [ ] Real payouts to bank accounts or mobile wallets
- [ ] REST API for a mobile app or integrations

---

## 🎯 What to expect

The time ranges are rough planning estimates for a small team, not committed dates.

| Milestone | Rough effort | You should be able to… |
|---|---|---|
| **M1: Stable demo** | A few days | Seed a fresh copy and click through every role without a crash |
| **M2: Feature complete (cash)** | 2–3 weeks | Cancel orders, follow stores, onboard workers without admin, see store analytics |
| **M3: Public beta** | 2–3 weeks | Visit a live HTTPS site with PostgreSQL, real email, backups and monitoring |
| **M4: Online payments** | 2+ weeks, plus provider approval | Pay by card and withdraw real money |

**M3 is the launch point.** Cash on delivery already works in the code, so card payments do not need to block a beta.

---

## 🏗 Architecture

| App | Responsibility |
|---|---|
| `landing_page` | Public home page |
| `users` | Profiles, settings, sign-up and social login |
| `merchant_interface` | Stores, memberships, invitations, inventory |
| `products` | Catalog, specs, images, reviews, categories |
| `shopper_interface` | Feed, search, cart, wishlist, recommendations |
| `orders` | Checkout, orders split per store, history |
| `fulfillment` | Store staff prepare orders |
| `warehouse` | Consolidating and packing |
| `delivery` | Courier missions, tracking, failed deliveries |
| `payments` | Wallets, ledger, rates, payroll |
| `returns` | Return requests, inspection, appeals |
| `chat` | Direct messages and announcements |
| `notifications` | In-app notifications |

**Design notes**
- Money movement goes through `payments/services.py`, and all rates live in `payments/rates.py`.
- Each `Order` splits into one `StoreOrder` per merchant, so stores progress independently.
- Checkout and payouts use database transactions and row locks (enforced on PostgreSQL; SQLite ignores row locks).

### Current business rules

| Rule | Value |
|---|---|
| Platform commission | 10% of product sales |
| Delivery fee | 30 per order, free from 500 |
| Courier pay | 20 per trip |
| Packing pay | 10 per parcel |
| Return inspection pay | 0.50 per item |
| Return window | 14 days |
| Appeal window | 3 days |
| Work claim expiry | 24 hours |
| Cash on delivery block | After 2 refused parcels in 90 days |

---

## 🚀 Getting started

**You need:** Python 3.12 or newer.

```bash
git clone https://github.com/Omar-Shaker-Elbana/Store_Hub.git
cd Store_Hub

python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

Create a `.env` file in the project root:

```env
SECRET_KEY=replace-with-a-long-random-value
DEBUG=True
ALLOWED_HOSTS=127.0.0.1,localhost

# Optional
GOOGLE_CLIENT_ID=
GOOGLE_CLIENT_SECRET=
REDIS_URL=
```

Then run:

```bash
python manage.py migrate
python manage.py createsuperuser
python manage.py runserver
```

Open `http://127.0.0.1:8000/`.

### First-time setup in `/admin/`

1. Add store **niches** and product **categories**.
2. Add a **Warehouse** and mark it active and default. Without one, no courier missions are created.
3. To make a courier or warehouse worker, open their **Profile** and tick the matching box.
4. Add a **Store pickup location** for each store.

### Management commands

| Command | Purpose |
|---|---|
| `run_payroll` | Pay salaries and profit shares for finished months |
| `release_expired_claims` | Return expired fulfillment claims to the pool |
| `release_expired_delivery_claims` | Same, for courier claims |
| `release_expired_return_claims` | Same, for return inspections |
| `backfill_delivery_missions` | Create missing courier missions |
| `seed_demo_data` | Load demo data (**broken at present**, see Known issues) |

> ⚠️ The demo accounts use public passwords. Never load them on a public server.

---

## 🗺 Main routes

| Path | What's there |
|---|---|
| `/accounts/` | Sign up, log in, password reset |
| `/users/` | Profile and password |
| `/shopper/` | Feed, search, cart, wishlist |
| `/orders/` | Checkout and order history |
| `/merchant/` | Stores, team, inventory |
| `/products/` | Product pages and editing |
| `/fulfillment/` | Store work pool |
| `/warehouse/` | Incoming parcels and packing |
| `/delivery/` | Courier pool and order tracking |
| `/returns/` | Returns and appeals |
| `/payments/` | Wallet and platform ledger |
| `/chat/` | Messages and announcements |
| `/admin/` | Django admin |

---

## 🧪 Running tests

```bash
python manage.py test
```

`SECRET_KEY` must be set. The suite has 909 tests. `orders`, `notifications` and `landing_page` have no test files of their own, and search is lightly covered.

---

## 🤝 Contributing

```bash
git checkout -b feature/your-feature-name
git commit -m "feat: add your feature"
git push origin feature/your-feature-name
# Open a Pull Request
```

Please follow [Conventional Commits](https://www.conventionalcommits.org/) and keep the tests passing.

---

## 👥 Team

- **Omar Shaker**: Python / Django / Backend · [Omar-Shaker-Elbana](https://github.com/Omar-Shaker-Elbana)
- **Mark Fahim**: PHP / HTML / CSS / JavaScript / Full-Stack · [mark1234720](https://github.com/mark1234720)

## 📄 License

MIT. See [LICENSE](LICENSE).

⭐ If you like this project, consider giving it a star!