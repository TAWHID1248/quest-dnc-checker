# Quest DNC Checker — Project Context

## What this project is

A SaaS web application for phone-number DNC (Do Not Call) compliance scrubbing. Users upload CSV/TXT/XLSX files containing phone numbers (optionally with other contact columns); background workers check each number against Federal DNC and State DNC registries and return Clean and DNC result files that keep every original column (CSV in → CSV out, XLSX in → XLSX out). Access is credit-based; credits are purchased by card via hosted Checkout Page pages (checkoutpage.com, added Nov 2026; Stripe hosted Checkout remains as the fallback) or via a manual WhatsApp flow (message support, admin grants credits). PayPal was removed in Aug 2026.

---

## Tech stack


| Layer | Technology |
|---|---|
| Web framework | Django 4.2 |
| Async tasks | Celery 5 + Redis broker |
| Database | PostgreSQL 16 |
| Cache | Redis 7 |
| Static files | WhiteNoise (dev/Railway) / Nginx (Docker) |
| Payments | Checkout Page hosted pages (card; Stripe hosted Checkout as fallback) + manual WhatsApp flow / admin credit grants (PayPal removed Aug 2026) |
| Auth | Django sessions, custom `accounts.CustomUser` (email-based); optional Google OAuth 2.0 sign-in/sign-up (`accounts/views.py` `google_login`/`google_callback`, hand-rolled with `requests`) |
| Deployment | Railway (primary), Docker + Nginx (self-hosted) |

---

## Directory layout

```
quest-dnc-checker/          ← Django project root (manage.py lives here)
├── accounts/               ← Auth: CustomUser model (roles: client/agent/admin), login/register/profile views
├── agents/                 ← Agent promo code system: AgentPromoCode model, code generation, expiry task
│   ├── models.py           ← AgentPromoCode (code, sequence, status, expires_at, used_by)
│   ├── utils.py            ← generate_next_promo_code() — {LAST4}DNC26{NNNN} format
│   └── tasks.py            ← expire_promo_codes Celery beat task (hourly)
├── admin_panel/            ← Internal admin dashboard (client/ticket/payment mgmt)
├── api/                    ← Vercel WSGI wrapper (api/index.py)
├── billing/                ← Credits: pricing tiers, payment/credit-ledger models, billing page
│   ├── checkoutpage_utils.py ← Checkout Page: signed checkout URL, webhook signature, payments API
│   ├── stripe_utils.py     ← All Stripe SDK calls (customer, Checkout Session, webhook verify)
│   ├── services.py         ← fulfil_checkoutpage_payment() / fulfil_checkout_session(): idempotent credit grant + Invoice email
│   ├── pdf.py              ← render_invoice_pdf(): reportlab invoice PDF (rendered on demand, not stored)
│   └── views.py            ← billing_home, invoice_list/invoice_pdf, create_checkout, checkout_success/cancel, checkoutpage_webhook, stripe_webhook
├── scrubber/               ← Core feature: file upload, DNC engine, Celery task
│   ├── dnc.py              ← DNC check logic; Redis result cache (bulk MGET/MSET, 7-day TTL)
│   ├── phone.py            ← Phone normalisation + CSV/TXT/XLSX parsing (keeps full rows, dedups by number)
│   ├── tasks.py            ← process_scrub_job Celery task
│   ├── views.py            ← scrubber_home + job_status (AJAX) + upload handler
│   └── urls.py             ← /scrubber/ and /scrubber/status/<job_id>/
├── verifier/               ← WhatsApp / Airbnb checks via CheckNumber.ai (checknumber.py client, tasks.py, VerifyJob)
├── support/                ← Support ticket model + views
├── quest_dnc/              ← Django config package
│   ├── settings.py
│   ├── urls.py
│   ├── celery.py
│   ├── wsgi.py
│   └── asgi.py
├── templates/              ← All HTML templates
│   ├── base.html           ← Shared layout: sidebar, topbar, mobile hamburger
│   ├── base_auth.html      ← Auth pages layout (login/register)
│   ├── dashboard.html
│   ├── scrubber/home.html  ← AJAX upload + drag-drop + real-time polling
│   ├── billing/home.html
│   ├── support/home.html
│   └── admin_panel/        ← Admin dashboard templates
├── static/                 ← Project-level static files (currently CDN-only)
├── media/                  ← User uploads + result CSVs (gitignored)
├── staticfiles/            ← collectstatic output (gitignored)
├── Dockerfile
├── docker-compose.yml      ← Full stack: web + worker + beat + db + redis + nginx
├── nginx/nginx.conf        ← Nginx reverse-proxy config for Docker
├── Procfile                ← Railway: web + worker + beat
├── railway.toml
├── requirements.txt
└── .env.example
```

---

## Key models

### `accounts.CustomUser`
Custom auth user. Fields: `email` (login), `name`, `phone`, `company`, `credits` (float),
`stripe_customer_id`, `role` (CLIENT | AGENT | ADMIN). Helper: `display_name`, `is_admin`.

### `agents.AgentPromoCode`
Promo codes for agent referrals. Format: `{LASTNAME4}DNC26{NNNN}` (0001–10000 per agent).
Fields: `agent` (FK→User), `code`, `sequence`, `status` (active/expired/used), `created_at`,
`expires_at` (created_at + 7 days), `used_by` (FK→User), `used_at`.
One ACTIVE code per agent at a time. Hourly beat task `expire_promo_codes` auto-rotates codes.
Applying a valid code at signup credits the new client with 100,000 credits (on top of the
10,000 free signup credits every new account receives; see `SIGNUP_FREE_CREDITS` in settings).

### `scrubber.ScrubJob`
One file-scrub request. Fields: `job_id` (SCR-XXXXXXXX), `user`, `filename`, `file`,
`scrub_types` (JSONField list), `status` (PENDING→QUEUED→PROCESSING→COMPLETED|FAILED),
`total`, `clean`, `dnc`, `state_dnc`, `result_file`, `error_message`.

### `billing.CreditTransaction`
Immutable credit ledger. Type: PURCHASE | USAGE | REFUND | ADJUSTMENT. `amount` is
negative for USAGE (consumed credits).

### `billing.CreditHold`
Credits reserved for a running job (`reference` = job id, unique). Already subtracted from
`user.credits`. ACTIVE → SETTLED (charged) or RELEASED (returned).
Invariant for ledger-funded balances: sum(ledger) == `user.credits` + active holds.

### `billing.Payment`
One purchase. `provider` CHECKOUT_PAGE | STRIPE | CRYPTO | PAYPAL (legacy) | MANUAL. Idempotency keys for
fulfilment (both unique): `checkoutpage_payment_id` and `stripe_session_id`. `stripe_pi_id` is the
PaymentIntent (Checkout Page charges through Stripe, so it is filled for both). `provider_ref`
returns whichever provider reference the row has.

### `billing.PaymentMethod`
Legacy stored cards from the original (Elements-based) Stripe integration. Model kept for
historical Payment/CreditTransaction FKs; hosted Checkout does not create new records.

---

## Scrub pipeline (Celery task)

`scrubber/tasks.py → process_scrub_job(job_id)`

1. Mark job PROCESSING
2. Parse uploaded file (`phone.parse_file`): header + phone-column detection, dedup by number, full row kept per number
3. Hold the most the job can cost (1 credit × unique numbers) via `billing/credits.py`
4. Batch processing through `dnc.run_checks()`; failed lookups are `unverified`, never charged
5. Write Clean and DNC result files (all original columns + `dnc_status` = "Clean" / "Do Not Call"; .xlsx if the upload was .xlsx, else .csv) to media storage
6. `scrubber/services.complete_job()`: in one transaction, charge **clean numbers only**, return the rest of the hold, mark COMPLETED
7. (Failed / cancelled: `close_job()` returns the whole hold. Paused: the hold stays.)
8. Send completion email to user

**No Celery retries** — jobs are not idempotent (double-charge risk). On failure, job is marked FAILED and user must resubmit.

---

## Real-time status updates

- `GET /scrubber/status/<job_id>/` → JSON with current job counts + status
- Frontend polls every 3 s for any job in PENDING/QUEUED/PROCESSING state
- Toast notification fires on COMPLETED or FAILED
- Table rows update in-place (no page reload)

---

## File upload flow

- Drag-and-drop or file picker on `/scrubber/`
- AJAX POST with `X-Requested-With: XMLHttpRequest` header
- XHR `upload.progress` event drives a progress bar (0–100%)
- Server returns `{"ok": true, "job_id": "SCR-..."}` on success
- Frontend immediately inserts a new table row and starts polling

---

## Email notifications

Email is sent by the Celery worker after job completion. Production uses Brevo SMTP
(credentials from https://app.brevo.com → Settings → SMTP & API). Configure via env vars:

```
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp-relay.brevo.com
EMAIL_PORT=587
EMAIL_USE_TLS=True
EMAIL_HOST_USER=8xxxxx001@smtp-brevo.com   # Brevo SMTP login
EMAIL_HOST_PASSWORD=xsmtpsib-...           # Brevo SMTP key (not the account password)
DEFAULT_FROM_EMAIL=noreply@checkdnc.net
```

During development the default console backend prints emails to the worker log.

---

## Environment variables

See `.env.example`. Critical vars:

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Django secret key |
| `DATABASE_URL` | Full Postgres DSN (overrides `DB_*` vars) |
| `REDIS_URL` | Redis DSN for broker + cache |
| `EMAIL_HOST_USER/PASSWORD` | SMTP credentials |
| `DEBUG` | Set `False` in production |
| `ALLOWED_HOSTS` | Comma-separated hostnames |
| `CSRF_TRUSTED_ORIGINS` | Comma-separated HTTPS origins |
| `GOOGLE_CLIENT_ID/SECRET` | Google OAuth web client; empty ID hides the "Continue with Google" buttons. Redirect URI: `/accounts/google/callback/` |

---

## Running with Docker

```bash
# 1. Copy and fill in env vars
cp .env.example .env

# 2. Build images
docker compose build

# 3. Start all services (db, redis, web, worker, beat, nginx)
docker compose up -d

# 4. App available at http://localhost
```

Nginx serves static files directly from the `static_data` volume.
Media files are served via the `internal` directive (Django controls download URLs).

---

## Running locally (without Docker)

```bash
# Requires: Python 3.12, PostgreSQL, Redis running locally

pip install -r requirements.txt
cp .env.example .env   # fill in DB_* and REDIS_URL

python manage.py migrate
python manage.py createsuperuser

# Terminal 1 — Django dev server
python manage.py runserver

# Terminal 2 — Celery worker
celery -A quest_dnc worker --loglevel=info

# Terminal 3 — Celery beat (optional, for scheduled tasks)
celery -A quest_dnc beat --loglevel=info \
  --scheduler django_celery_beat.schedulers:DatabaseScheduler
```

---

## Central credit system (`billing/credits.py`)

One balance for every service. Rates per number are in `CREDIT_RATES` (env `CREDIT_RATE_DNC=1`,
`CREDIT_RATE_WHATSAPP=2`, `CREDIT_RATE_AIRBNB=5`). DNC charges clean numbers only; WhatsApp and
Airbnb charge for both yes and no answers (`POSITIVE_ONLY`, `final_cost`). New services call
`hold_credits` → `settle_hold` / `release_hold`, keyed on the job id, which are safe to repeat.
Free and paid credits are not separated (AppSumo rules are to be decided later).
Tests: `billing/tests_credits.py` (the concurrency tests need PostgreSQL), `scrubber/tests.py`.

---

## Look and dashboard

- Light and dark theme in `static/css/theme.css`; `static/js/theme.js` follows the device until the user picks a mode
  (kept in `localStorage`). White text goes on `--accent-fill`, not `--accent`, which is pale in dark mode. Templates use its variables (`var(--text-muted)`, `var(--accent)`, ...),
  never fixed colours. Emails keep fixed colours, because mail clients ignore variables.
- `accounts/dashboard.py`: figures for the dashboard and `/jobs/` (Job History), across all services.
- Charts: `static/js/dashboard.js` (plain SVG). Each service has one fixed colour (`--svc-*`), checked for colour-blind readers.
- Tests: `accounts/tests.py`.

---

## WhatsApp + Airbnb checks (`verifier/`)

`/verify/whatsapp/` and `/verify/airbnb/`; hidden when `CHECKNUMBER_API_KEY` is empty.

- `start_job` parses the upload (`normalize_e164`: '+' international or US/Canada), holds credits and
  submits once. `submitted_at` is claimed first; a submission with an unknown outcome fails the job
  and refunds it instead of paying the provider twice.
- **Celery beat is required:** `poll_open_jobs` (every 20 s) drives polling; `check_balance` (hourly)
  emails admins below `CHECKNUMBER_LOW_BALANCE`. Full admins also see it live on the Admin Dashboard.
- Provider quirks seen live (Dec 2026): numbers come back without '+'; results are `<task>/all.csv` in a
  zip; tiny tasks cost far more than list price (3 Airbnb numbers: $0.20), hence `VERIFY_MIN_NUMBERS`.
- Tests: `verifier/tests.py` (provider mocked).

---

## Billing

- Packages (`PRICING_TIERS`, `billing/packages.py`): Basic $20→250K, Plus $35→480K (450K + 30K bonus),
  Pro $50→700K (650K + 50K), Business $100→1.325M (1.25M + 75K). Changing a price or credit amount
  needs a new package name and a new hosted page. The withdrawn $25/$65/$120 packages stay in
  `LEGACY_TIERS` so late payments on their pages still grant the old amounts.
- **Card (Checkout Page — primary):** used whenever `CHECKOUTPAGE_API_KEY`,
  `CHECKOUTPAGE_WEBHOOK_SECRET` are set; it then takes over the "Pay with Card" button from
  Stripe. One hosted page per package (`CHECKOUTPAGE_URL_<PACKAGE>`); one without a page shows only
  the WhatsApp option.
  - `create_checkout` redirects to the tier's page with `?ref=<signed user id>&customer_email=`
    (`checkoutpage_utils.build_checkout_url`). Checkout Page stores query parameters on the payment.
  - Webhook `POST /billing/webhook/checkoutpage/` (event `payment.paid`, HMAC-SHA256 of the raw
    body in `x-webhook-signature`). The body is only used for the payment id; the payment is
    re-fetched from `GET api.checkoutpage.com/v1/payments/<id>` and passed to
    `services.fulfil_checkoutpage_payment` (idempotent on `Payment.checkoutpage_payment_id`).
  - Buyer = signed `ref`, else the checkout email. Credits = the tier whose page URL slug matches
    the payment's `pageSlug` (never the amount or anything browser-editable). Amounts are cents.
  - Test-mode payments (`livemode: false`) are free on Checkout Page, so they are ignored unless
    `CHECKOUTPAGE_ALLOW_TEST_PAYMENTS=True`. Keep it False in production.
  - Each page must redirect after payment to `/billing/checkout/success/` (set in the Checkout
    Page dashboard); that view only reports whether the webhook has landed.
  - Tests: `billing/tests_checkoutpage.py` (API mocked).
- **Card (Stripe hosted Checkout — fallback when Checkout Page is not configured):** the modal's "Pay with Card" button POSTs the tier name to
  `/billing/checkout/`; `create_checkout_session` builds a one-off `mode=payment` session with
  `price_data` from `PRICING_TIERS` (prices are never trusted from the browser) and redirects to
  Stripe. Metadata carries `user_id`, `tier_name`, `credits`.
  - Fulfilment is `billing/services.py::fulfil_checkout_session`, called from the webhook
    (`POST /billing/webhook/`, event `checkout.session.completed`) **and** from the
    success page (`/billing/checkout/success/?session_id=`) as a fallback. It is idempotent on
    `Payment.stripe_session_id`, uses `SELECT FOR UPDATE` on the user, writes Payment +
    CreditTransaction(PURCHASE) + Invoice, and queues the invoice email via Celery.
  - The success page verifies `client_reference_id` matches the logged-in user before fulfilling.
  - Env: `STRIPE_PUBLISHABLE_KEY`, `STRIPE_SECRET_KEY`, `STRIPE_WEBHOOK_SECRET`. With the keys
    empty the modal shows the Card option as "Coming soon". Sandbox = `pk_test_/sk_test_` keys.
  - Local webhook testing: `stripe listen --forward-to localhost:8000/billing/webhook/`.
  - Tests: `billing/tests.py` (Stripe SDK mocked; run with a SQLite settings override).
- **Crypto (NOWPayments, `billing/nowpayments.py` client + `billing/crypto.py` rules):** shown when
  `NOWPAYMENTS_API_KEY` and `NOWPAYMENTS_IPN_SECRET` are set. `/billing/crypto/` creates a `CryptoOrder`
  and redirects to its hosted invoice; one invoice can collect several `CryptoPayment`s.
  - Webhook `/billing/webhook/nowpayments/`: HMAC-SHA512 of the key-sorted body; the payment is then
    re-fetched from their API. Credits are granted once per order (`Payment.crypto_order_id` unique).
  - Underpaid, repeated, wrong-coin, extra or refunded payments never grant credits: the order goes to
    REVIEW and admins are emailed. Resolve in Django admin → Crypto orders (Approve / Close).
  - Beat task `recheck_crypto_payments` (10 min) covers missed callbacks and payments made after expiry.
  - `NOWPAYMENTS_SANDBOX=True` only with sandbox keys; sandbox payments are free.
  - Tests: `billing/tests_crypto.py` (API mocked).
- **Manual:** the modal also offers a prefilled WhatsApp chat (tier, price, account email);
  an admin then grants credits via the admin panel.
- **Invoices:** every credit grant creates a `billing.Invoice` (card purchases link it to the
  `Payment` via `Invoice.payment`, migration 0006; admin grants leave it empty, amount 0).
  Users download PDFs any time from `/billing/invoices/` (list) and
  `/billing/invoices/<INV-number>/pdf/` (`?view=1` opens inline); the billing home and admin
  payments tables link the PDF per payment. Staff can download any invoice, users only their own.
  The invoice email attaches the same PDF and links to it. Company details on the PDF come from
  `INVOICE_COMPANY_*` env vars, absolute links from `SITE_URL`.
- `Payment.paypal_order_id` and `PaymentMethod.stripe_pm_id` are display-only legacy data.

---

## AppSumo licensing

App `appsumo/` implements the AppSumo Licensing API (docs.licensing.appsumo.com):

- `POST /appsumo/webhook/` — HMAC-SHA256-verified webhooks (`X-Appsumo-Signature` over
  `timestamp + body`, keyed with `APPSUMO_API_KEY`). Handles purchase/activate/upgrade/
  downgrade/deactivate; every event is logged to `AppSumoWebhookEvent`. Responds
  `{"success": true, "event": ...}`. Test events (`"test": true`) are acknowledged only.
- `GET /appsumo/redirect/` — OAuth redirect. Bare GET returns 200 (AppSumo URL validation).
  With `?code=`, exchanges it at `appsumo.com/openid/token/`, fetches the license key,
  then links it to the logged-in user or stashes it in the session and sends the buyer to
  register (login/register views call `link_pending_session_license`).
- Credits per tier come from `APPSUMO_TIER_CREDITS` (default `1:100000,2:250000,3:1000000`).
  Granting is an idempotent top-up (`sync_license_credits`): upgrades grant the tier
  difference, downgrades never claw back, deactivation (refund) removes up to what the
  license granted. Env vars: `APPSUMO_CLIENT_ID`, `APPSUMO_CLIENT_SECRET`, `APPSUMO_API_KEY`.

---

## Google sign-in

`GET /accounts/google/` stores a CSRF `state` (+ optional `?promo=` code and safe `?next=`)
in the session and redirects to Google. `GET /accounts/google/callback/` verifies the state,
exchanges the code server-side, fetches userinfo, and requires `email_verified`.
Existing users (matched by email, case-insensitive) are logged in; new users are created with
an unusable password and go through the same `accounts/services.py` signup path as the
register form (free credits, promo bonus, welcome email). A bad promo code produces a warning
rather than blocking the Google signup.

## Admin access

Users with `role=ADMIN` see an "Admin" section in the sidebar.
Admin panel routes: `/panel/` (dashboard), `/panel/clients/`, `/panel/tickets/`, `/panel/payments/`.
Django admin: `/admin/`

---

## Deployment (Railway)

- Builder: nixpacks
- Start command in `Procfile`: migrate + collectstatic + gunicorn
- Worker and beat are separate Railway services pointing at the same repo
- Redis and PostgreSQL are Railway plugins (env vars auto-injected as `REDIS_URL` / `DATABASE_URL`)
- Health check: `GET /accounts/login/`

---

## Code conventions

- No Celery retries on scrub jobs (double-charge prevention)
- Never write `user.credits` or create a `CreditTransaction` directly: use `billing/credits.py`
- Never call a full `user.save()` on an existing user; pass `update_fields` so a stale `credits` is not written back
- Lock order: job, then user, then credit hold
- AJAX endpoints detect `X-Requested-With: XMLHttpRequest` header to return JSON vs HTML
- All templates extend `base.html`; auth pages extend `base_auth.html`
- Bootstrap 5 dark theme (`data-bs-theme="dark"`) with custom GitHub-style CSS variables
