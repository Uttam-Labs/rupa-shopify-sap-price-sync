# RUPA SAP → Shopify Price Sync

FastAPI application with Shopify OAuth installation, database-backed administrator login, a SAP catalog cache, single and bulk Shopify price sync, and sync history.

## Run locally

1. Copy `.env.example` to `.env` only if you need to recreate the local configuration. Keep `.env` private and out of Git.
2. Fill in PostgreSQL credentials (`DB_HOST`/`DB_PORT`/`DB_NAME`/`DB_USER`/`DB_PASSWORD`, or `DATABASE_URL`/`POSTGRES_URL`) and a long random `APP_SECRET_KEY`. The same key encrypts stored Shopify access tokens; changing it later makes existing stored tokens unreadable.
3. Install dependencies: `venv\Scripts\python.exe -m pip install -r requirements.txt`.
4. Start the app from this directory: `venv\Scripts\python.exe -m uvicorn app.main:app --reload`.
5. Open `http://127.0.0.1:8000/`. Admin accounts are created separately with `venv\Scripts\python.exe create_admin.py`; there is no public signup.

The app creates missing tables at startup and leaves existing tables in place. For later schema changes, add Alembic migrations rather than expecting `create_all` to alter existing tables.

## Shopify setup

The app needs a publicly reachable HTTPS URL for Shopify OAuth. For local development, expose the local server through a trusted HTTPS development tunnel and set `APP_URL` to that tunnel URL. In the Shopify Dev Dashboard, configure App URL as `APP_URL`, and Allowed redirection URL as `APP_URL/shopify/callback`. This standalone FastAPI OAuth implementation uses the authorization-code installation flow; enable the legacy install flow in the app version if the dashboard requires that mode. Request `read_products,write_products`, release the version, then install the app on the store. Keep the Shopify client secret in `.env` only.

The app stores a hash of administrator session cookies in PostgreSQL. Shopify access and refresh tokens are encrypted at rest using a key derived from `APP_SECRET_KEY`; expiry timestamps are stored alongside them. The app refreshes expiring offline tokens before Shopify API calls and saves the rotated token pair. Existing Shopify installations need to be reinstalled/reconnected once to receive a refresh token. Set the production app URL to HTTPS so the browser receives secure, cross-site-compatible session cookies when the app is opened inside Shopify Admin. Vercel Marketplace Postgres integrations supply a connection URL; set it as `DATABASE_URL` if it is not already mapped to that name.

## SAP setup and safeguards

Set `SAP_BASE_URL`, `SAP_PRICE_ENDPOINT`, `SAP_AUTH_TYPE` (`basic` or `bearer`), and the corresponding username/password or bearer token values. Configure `SAP_SKU_FIELD`, `SAP_PRICE_FIELD`, and optionally `SAP_NAME_FIELD` to match the OData payload (defaults: `Matnr`, `Rate`, and `Maktx`). The connector accepts common OData JSON shapes (`value`, `d.results`, `results`, or `data`) and follows same-host OData pagination links. The Catalog page refreshes all SAP pages and replaces the saved catalog in PostgreSQL only after a complete successful fetch.

The confirmed SAP pricing rule is `Rate` in INR per piece, inclusive of applicable taxes. The Settings page detects each Shopify store's base currency. INR stores use a fixed 1:1 rate; USD stores require a manually configured USD-per-INR conversion rate, saved per store. USD sync is blocked until a rate is configured. The app also verifies Shopify's tax-inclusive product-price setting before an update; it does not change product taxability. No live FX rate is fetched. `SAP_PRICE_CONFIRMED` defaults to `true`; set it to `false` to pause price updates.

## Features

- Email/password admin login, Argon2 password hashes, no public signup, and expiring database sessions.
- Separate Dashboard, Catalog, Logs, and per-store currency Settings pages after administrator login.
- Shopify authorization-code installation with HMAC and state checks.
- Encrypted per-store Shopify access and refresh token storage with automatic token rotation.
- Saved SAP catalog with item name, SKU, SAP price, and refresh time.
- Paginated Shopify product-variant list with exact SKU matching and current price.
- Resumable, per-store cron sync at `GET /api/cron/price-sync?shop=your-store.myshopify.com&token=<CRON_SYNC_TOKEN>`. Set a long random `CRON_SYNC_TOKEN`. Each call processes up to 1,000 mismatches or 240 seconds, saves its cursor and per-SKU sync logs, and returns updated, failed, and remaining counts. Repeat calls until the response says `status: complete`; simultaneous calls for the same store are safely skipped. Query tokens can appear in server or proxy access logs, so use HTTPS and restrict access to those logs.
- Admin-configurable log retention defaults to two days. The Admin Settings page controls the retention period; daily `GET /api/cron/cleanup-logs?token=<CRON_SYNC_TOKEN>` removes older sync log records and returns the deleted count.
- Single-row and multi-select manual sync, `Not found` results for missing Shopify variants, skip when price already matches, rejection of ambiguous duplicate Shopify SKUs, and a persistent log for each attempt.
- `GET /health` and FastAPI API docs at `/docs`.

## Operational notes

- Configure the Shopify app URLs again whenever the public tunnel URL changes.
- For production, use managed PostgreSQL, HTTPS, backups, a stable `APP_SECRET_KEY`, and a host suitable for the desired sync frequency. This project currently exposes manual sync only; an always-on APScheduler job is intentionally not started inside FastAPI workers.
- The SAP service currently uses Basic or Bearer authentication. OAuth-based SAP authentication, vendor-specific CSRF/session handling, and SAP pagination through `@odata.nextLink` may need adaptation to the actual SAP service.
