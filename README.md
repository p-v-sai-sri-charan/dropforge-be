# DropForge API

FastAPI + MongoDB + Redis backend for the DropForge app (frontend repo: Dropforge-fe).

## Run with Docker

```bash
cp .env.example .env     # fill in secrets
docker compose up -d --build
curl http://127.0.0.1:5001/api/health
```

The API listens on `127.0.0.1:5001`; put your reverse proxy (Nginx) in front of it for HTTPS. The proxy must pass
`X-Forwarded-For` (`proxy_set_header X-Forwarded-For $remote_addr;`) because rate limiting and country detection use the client IP.
Mongo and Redis are only reachable inside the compose network. A `backup` service writes a daily `mongodump` to `./backups`
(one file per weekday, so the last 7 days are kept), and the `offsite` service copies each dump to R2 (`backups/` in
`R2_BUCKET`, kept `BACKUP_KEEP_DAYS`, default 30) once the R2 variables are set.

Restore: download a dump from R2, then `docker compose exec -T mongo mongorestore --archive --gzip --drop < dropforge-YYYY-MM-DD.archive.gz`.

## Environment

| Variable | Purpose |
| --- | --- |
| `JWT_SECRET` | Auth secret (required) |
| `DB_NAME`, `MONGO_URL`, `REDIS_URL` | Set by docker-compose; override for local runs |
| `CORS_ORIGINS` | Comma-separated allowed web origins (localhost is always allowed) |
| `ADMIN_PHONES` | Comma-separated phones that get admin access after OTP login |
| `SUPPORT_CONTACT` | Support email / phone shown to customers (custom design orders can only be changed through support) |
| `ANTHROPIC_API_KEY` | Claude: AI ideas, vector graphics, safety checks |
| `OPENAI_API_KEY` | AI PNG images (gpt-image) |
| `OPENAI_IMAGE_MODEL`, `OPENAI_IMAGE_QUALITY`, `AI_FREE_IMAGES_PER_MONTH` | Optional image settings (defaults `gpt-image-1`, `medium`, `3`) |
| `KEY_ENCRYPTION_SECRET` | Encrypts creators' saved OpenAI keys (defaults to `JWT_SECRET`) |
| `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET` | Cloudflare R2 image storage + off-site backups (see below) |
| `R2_PUBLIC_BUCKET`, `R2_PUBLIC_URL` | Optional: public bucket + its custom domain, so shop photos load straight from Cloudflare |
| `CLOUDINARY_CLOUD_NAME`, `CLOUDINARY_API_KEY`, `CLOUDINARY_API_SECRET` | Older image storage. Needed until existing files are moved to R2 |
| `RAZORPAY_KEY_ID`, `RAZORPAY_KEY_SECRET` | Payments (enable international payments and AED in Razorpay) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_VERIFY_SERVICE` | Phone OTP (service SID starts with `VA`) |
| `RAZORPAY_WEBHOOK_SECRET` | Razorpay webhook: confirms payments even if the customer closes the app mid-payment; refund status |
| `NIMBUSPOST_*`, `PRINT_DAYS`, `TRACKING_URL` | NimbusPost courier booking, labels, tracking and checkout delivery dates (see below) |
| `GSTIN`, `BUSINESS_*`, `INVOICE_PREFIX`, `GST_HSN_*`, `GST_RATE_*` | GST tax invoices |
| `SENTRY_DSN` | Error monitoring |
| `RATE_LIMIT_*` | Optional per-IP, per-minute limits |

## Image storage (Cloudflare R2)

1. In Cloudflare: R2 → create two buckets, `dropforge-private` (leave public access off) and `dropforge-public`.
   On `dropforge-public`, Settings → Custom domains → connect `cdn.dropforge.in`.
2. R2 → Manage API tokens → create a token with Object Read & Write on both buckets. Put the account ID, key ID and
   secret plus the bucket names and `R2_PUBLIC_URL` in `.env`, then `docker compose up -d --build`.
   New uploads now go to R2. Private artwork is only ever served through the API (owner / admin checks).
3. Move existing Cloudinary files (links stay the same):
   `docker compose exec api python scripts/migrate_to_r2.py --dry-run`, then without `--dry-run`.
   After checking the site, `--delete-source` removes the Cloudinary copies; then the Cloudinary variables can go.

**Large print files (admin and approved creators, up to `LARGE_UPLOAD_MAX_MB`, default 60).** The app uploads them
straight to the private bucket with a one-time link, then the API checks the PNG and makes a light preview for the
studio; the untouched original is kept as the layer's print file (production sheet: "Download print file").
Browsers need a CORS rule on the private bucket for this: Cloudflare → R2 → `dropforge-private` → Settings → CORS policy:

```json
[{ "AllowedOrigins": ["https://dropforge.in", "https://admin.dropforge.in"], "AllowedMethods": ["PUT"], "AllowedHeaders": ["content-type"], "MaxAgeSeconds": 3600 }]
```

(The phone app doesn't need it.) Abandoned uploads are cleaned up automatically.

Thumbnails: `/api/files/<path>?w=480` returns a WEBP no wider than 240 / 480 / 960 px, made once and kept in R2.

## Payments, shipping and invoices

- **Razorpay webhook.** Dashboard → Accounts & Settings → Webhooks → add `https://<api>/api/webhooks/razorpay` with
  events `order.paid`, `payment.captured`, `refund.processed`, `refund.failed`, and a secret (also in `RAZORPAY_WEBHOOK_SECRET`).
  A checker also asks Razorpay every 5 minutes about orders still "awaiting payment", so a paid order is never lost.
- **Refunds.** Cancelled orders with a refund due get a REFUND button in the admin orders page (full amount, via Razorpay).
- **NimbusPost (API v2).** Fill `NIMBUSPOST_API_KEY` / `NIMBUSPOST_API_SECRET` (NimbusPost → Settings → API),
  `NIMBUSPOST_WAREHOUSE_ID` (your pickup warehouse in NimbusPost) and `NIMBUSPOST_PICKUP_PINCODE` (that warehouse's pincode).
  Checkout then shows "Arrives by …" (fastest courier + `PRINT_DAYS` working days) and blocks pincodes no courier serves.
  In admin orders, BOOK COURIER lists couriers by price and books one (`POST /v2/shipments`: the order and the AWB in one
  call); SHIPPING LABEL fetches a fresh label link each time (NimbusPost's links expire). Webhook: create a v2 subscription
  for `tracking.updated` and `order.updated` with URL `https://<api>/api/webhooks/nimbuspost` and put its secret in
  `NIMBUSPOST_WEBHOOK_SECRET` (deliveries are checked against the `x-nimbus-signature` HMAC; retries are skipped by
  `x-nimbus-delivery`). The order moves to shipped / delivered by itself (customers get SMS / push / email); tracking is
  also re-checked every 2 hours in case a webhook is missed. States go to NimbusPost as 2-letter codes (`KA`, `TG`…);
  override one with e.g. `NIMBUSPOST_STATE_TG=TS` if NimbusPost rejects it.
- **Print partner (Qikink).** Each paid order is printed either in-house (production sheet + NimbusPost, as before) or
  by Qikink. Admin → Print partner: upload Qikink's SKU sheet (dashboard → SKU Descriptions, Excel), choose per garment
  "In-house" or "Qikink" and match our colours to Qikink's colour codes. Shop products can be set to Qikink with the
  Qikink garment, colour and design code. Anything Qikink can't make (colour/size not in the sheet, outside India,
  missing design code) goes in-house automatically, with the reason on the order. Set `QIKINK_CLIENT_ID`,
  `QIKINK_CLIENT_SECRET`, `PUBLIC_API_URL`; `QIKINK_AUTO_SEND=1` sends on payment, otherwise press SEND TO QIKINK.
  Status, courier and tracking link are checked every 30 minutes; cancel in Qikink's dashboard. Design files are
  shared through download links valid for `QIKINK_LINK_HOURS` (default 6). To stop using Qikink, clear the two keys.
  Studio and creator designs are flattened per side into one transparent 300 DPI PNG of the print area, as large as
  fits in `PRINT_MAX_WIDTH_IN` x `PRINT_MAX_HEIGHT_IN` (default 14 x 18 in), with the inch size matching the picture's
  proportions; full-size print files are used where uploaded. The file is kept with the order (admins can download it).
- **Pincodes.** Area, city and state come from India Post (cached), so the checkout fills them from the pincode.
- **Invoices.** Numbered per financial year (`DF/26-27/00001`), CGST+SGST inside your state, IGST outside. Prices are
  GST-inclusive; apparel is 5% up to ₹2,500 a piece and 18% above. Confirm HSN codes and rates with your CA.

## Monitoring and drills

- **Uptime.** In UptimeRobot (free) add an HTTP(s) monitor for `https://<api>/api/health` (checks Mongo; returns 503 if the
  database is down) with a keyword monitor for `"status":"ok"`, plus one for `https://dropforge.in`. Alerts by email / Telegram.
- **Errors.** Create a Sentry project (Python / FastAPI) and put its DSN in `SENTRY_DSN`; for the app, set
  `EXPO_PUBLIC_SENTRY_DSN` in the frontend.
- **Restore drill (monthly).** `bash scripts/restore_drill.sh` downloads the newest R2 dump, restores it into a throwaway
  database, compares counts with live and drops the copy. `python scripts/fetch_backup.py --list` shows the dumps.
- **Load test.** `k6 run -e API=https://<api> scripts/loadtest.js` (ramps to 100 simultaneous shoppers). See the notes at
  the top of the file about the per-IP rate limit.

## Local development

```bash
pip install -r requirements-dev.txt
uvicorn server:app --reload --port 8001
```

## Promotion tracking & push notifications

- `POST /api/track` - anonymous funnel events from the app/website (visit, product_view, design_started, checkout_started)
  with the visitor's campaign (UTM tags). Events expire after ~13 months. Orders store `attribution` (campaign that brought
  the customer); `GET /api/admin/marketing/campaigns?days=30` reports visitors, funnel steps, paid orders and revenue
  per source/campaign.
- `POST /api/push/register|unregister`, `GET/PUT /api/push/prefs` - app devices (Expo push tokens) and the customer's
  "offers" opt-out. Order status changes, confirmations and refunds notify the customer automatically (`push.py`).
- `POST /api/admin/push/broadcast` - promotion to every app user who hasn't opted out (`dry_run: true` counts devices).
- `EXPO_ACCESS_TOKEN` (optional) - only if "enhanced push security" is on in the Expo project.
