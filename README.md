# PVT Backend

Unified FastAPI backend for TebNote / PVT:

- **Auth / admin / owner / billing** under `/api/v1/*`
- **Clinical (nested local `vtt/`)** under `/clinical/v1/*`, authorized with the same login JWT

**Stack:** FastAPI · Uvicorn/Gunicorn · PostgreSQL · Redis · Kafka (optional) · PyJWT · Argon2 · phonenumbers · orjson · **sms.ir SMS** · clinical PDF stack (optional)

No email delivery — OTP, password reset, and invite notify are **SMS-only**.

## Features

| Endpoint | Purpose |
|---|---|
| `POST /api/v1/auth/login` | Login → access + refresh + session user |
| `POST /api/v1/auth/logout` | Revoke refresh |
| `POST /api/v1/auth/refresh` | Rotate refresh |
| `GET /api/v1/auth/me` | Current session |
| `POST /api/v1/auth/password/forgot` | SMS OTP for reset (`{ phone }`) |
| `POST /api/v1/auth/password/reset` | Reset with `{ phone, code, password }` |
| `POST /api/v1/auth/invite/accept` | Accept invite + set password |
| `POST /api/v1/auth/invite/sms` | Send invite link by SMS (auth required) |
| `POST /api/v1/auth/membership/switch` | Switch workplace membership |
| `POST /api/v1/auth/email/change` | Change email |
| `POST /api/v1/auth/password/change` | Change password |
| `GET /api/v1/auth/memberships` | Membership options |
| `GET /api/v1/auth/workplaces` | My workplaces |
| `GET /api/v1/auth/departments` | Departments for active workplace |
| `POST /api/v1/auth/otp/send` | Phone OTP via sms.ir |
| `POST /api/v1/auth/otp/verify` | Verify OTP |
| `GET /api/v1/auth/signup/plans` | Public plan catalog |
| `POST /api/v1/auth/signup/register` | Full signup after OTP (creates admin + workplace) |
| `POST /api/v1/auth/signup/payment/confirm` | Verify ZarinPal (or demo) → activate + session tokens |
| `GET /api/v1/auth/signup/payment/zarinpal/callback` | Browser return from ZarinPal signup checkout |
| `GET /api/v1/auth/owner/signups` | Owner lists signup requests |
| `GET /api/v1/health` | Health |

JSON uses **camelCase** for frontend compatibility (front not wired yet).

## sms.ir setup

```env
SMS_IR_API_KEY=
SMS_IR_OTP_TEMPLATE_ID=
SMS_IR_OTP_PARAMETER_NAME=Code
SMS_IR_LINE_NUMBER=
```

- **No key / no template+line:** OTP works locally with `demoCode` and `smsSent: false`.
- **Key + `SMS_IR_OTP_TEMPLATE_ID`:** OTP via `POST https://api.sms.ir/v1/send/verify` (recommended).
- **Key + `SMS_IR_LINE_NUMBER`:** plain bulk SMS for credentials/invites (and OTP fallback text).
- Create an OTP template in the sms.ir panel (e.g. `کد تأیید شما #Code# است`) and put its numeric id in `SMS_IR_OTP_TEMPLATE_ID`.

## Quick start

```bash
brew services start postgresql@14
brew services start redis
# Clinical audio convert + PDF/A:
brew install ffmpeg ghostscript openjdk@21
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Clinical mount (patients/encounters/recordings/documents + GapGPT client):
pip install -r requirements-clinical.txt
python scripts/bootstrap_pdfa_tools.py

# Nested clinical tree should live at ./vtt (local checkout; not published via this git repo).
uvicorn app.main:app --reload --port 8000

# Production-style:
# gunicorn -c gunicorn.conf.py app.main:app
```

Docs: http://localhost:8000/docs  
Clinical health: http://localhost:8000/clinical/health  

Login once via `/api/v1/auth/login`, then call clinical routes with `Authorization: Bearer <accessToken>` and `Idempotency-Key`.

### Unified clinical surface (`/clinical`)

| Area | Routes |
|---|---|
| Chart | `/v1/patients`, `/v1/encounters` |
| Capture | `/v1/recordings`, `/v1/recordings/{id}/process` (GapGPT when `paidProviderAuthorized`) |
| Review | `/v1/reviews`, `/v1/reviews/{id}`, `/v1/reviews/{id}/actions` |
| Templates / PDF | `/v1/templates`, `/v1/documents`, `/v1/inbox`, `/v1/archive` |

Set `CLINICAL_DATABASE_URL` to Postgres (`pvt_clinical`). Review store uses SQLite at `CLINICAL_REVIEW_DB`. Startup creates clinical tables and applies tenant RLS. Auth schema is migrated with Alembic (`alembic upgrade head`).

Recording `POST /clinical/v1/recordings/{id}/process` defaults to **async** (Redis queue). Run the worker:

```bash
python scripts/run_recording_worker.py
```

Pass `"asyncMode": false` for inline processing. Object store: `CLINICAL_OBJECT_STORE=local|s3`. Malware: `CLINICAL_MALWARE_SCANNER=synthetic|clamav|required`. Governance: `/clinical/v1/governance/*`. PDF/A: `VTT_GHOSTSCRIPT`, `VTT_VERAPDF`, `VTT_APPROVED_FONT_DIR`, `VTT_PDFA_ICC_PROFILE`. Transcription needs `ffmpeg` + `GAPGPT_API_KEY` / `openai`.

## Demo users

| Email | Password | Phone (SMS reset) |
|---|---|---|
| `doctor` | `12345678` | `989121000001` |
| `staff` | `12345678` | `989121000002` |
| `admin` | `12345678` | `989121000003` |
| `owner` | `12345678` | `989121000004` |

### Sign up flow

```bash
# 1) OTP
curl -s http://localhost:8000/api/v1/auth/otp/send -H 'Content-Type: application/json' \
  -d '{"phone":"+989121234567"}'
curl -s http://localhost:8000/api/v1/auth/otp/verify -H 'Content-Type: application/json' \
  -d '{"phone":"+989121234567","code":"123456"}'

# 2) Register (requires verified phone)
curl -s http://localhost:8000/api/v1/auth/signup/register -H 'Content-Type: application/json' \
  -d '{"fullName":"New Admin","email":"admin@newclinic.example","phone":"+989121234567","password":"secret12","organization":"New Clinic","orgType":"clinic","planId":"professional"}'

# 3) Confirm payment (empty ZARINPAL_MERCHANT_ID → demo authority auto-verifies)
curl -s http://localhost:8000/api/v1/auth/signup/payment/confirm -H 'Content-Type: application/json' \
  -d '{"signupId":"SIGNUP_ID","checkoutId":"CHECKOUT_ID"}'
# Live merchant: open checkout.paymentUrl, then confirm (or use zarinpal callback).
```

### SMS OTP example

```bash
curl -s http://localhost:8000/api/v1/auth/otp/send \
  -H 'Content-Type: application/json' \
  -d '{"phone":"+989121234567"}'
```

### Password reset via SMS

```bash
curl -s http://localhost:8000/api/v1/auth/password/forgot \
  -H 'Content-Type: application/json' \
  -d '{"phone":"989121000001"}'

curl -s http://localhost:8000/api/v1/auth/password/reset \
  -H 'Content-Type: application/json' \
  -d '{"phone":"989121000001","code":"123456","password":"newpass123"}'
```

## Security & speed (backend)

- Access JWT default **15 minutes**; HttpOnly refresh cookie (`pvt_refresh`)
- Production refuses weak `JWT_SECRET`, open CORS `*`, and OTP demo codes
- Security headers + TrustedHost; docs disabled when `APP_ENV=production`
- Login/OTP rate limits tightened; `/me` short Redis cache
- Password change/reset **revokes all sessions**
- MFA TOTP for admin/owner: `/auth/mfa/setup` → `/confirm` → login with `mfaCode`
- Logout all devices: `POST /auth/logout-all`
- DB pool tuned; responses use **orjson**; prod run via **gunicorn**

Front defaults to `NEXT_PUBLIC_SERVICE_MODE=api` and talks to this backend via adapters (`/api/v1` + `/clinical`).

## Tests

```bash
pytest
```
