# Haven Hostel

Haven is a same-origin FastAPI app for hostel check-in/check-out, room and bed occupancy, and payment tracking. The owner can configure multiple hostels, numbered floors, and any number of rooms per floor; each room can have 1–20 beds. The backend uses SQLite, Argon2 password hashes, expiring HTTP-only staff sessions, CSRF checks on changes, field-level encryption for names/mobile/Aadhaar, encrypted image files, an audit log, and encrypted backup archives.

## Local setup

Requires Python 3.11 or newer. The current workspace was checked with Python 3.14.7.

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m app.setup
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
```

`app.setup` creates a private `.env` with a new encryption key. `.env` and `data/` are git-ignored. Open <http://127.0.0.1:8000> and choose **Owner sign in**; first-time local installations can create the first admin at `/owner/setup`. This one-time signup is available only from a loopback address and closes after the first account is created. No default credentials are created. Alternatively, bootstrap the first admin in a trusted terminal with `python -m app.manage create-admin`. Create additional staff from the admin-only `POST /api/staff` endpoint or with `python -m app.manage create-warden` on the trusted host.

Each admin owns a separate hostel workspace. Staff accounts created by an admin share only that admin's workspace; separate admin accounts cannot see each other's residents, rooms, documents, or audit history. On upgrade, existing data stays together under the current primary admin. To create additional independent owners, use `python -m app.manage create-admin`. To create a warden from the trusted host when there is more than one owner, specify `--owner ADMIN_USERNAME`.

The main page is assembled from Jinja templates in `templates/partials/`; its stylesheet and behavior are in `static/app.css` and `static/app.js`. Both the local root route and the Vercel `/` rewrite render the same template. The public privacy policy is available at `/privacy-policy`.

## Employer and owner portals

The public landing page links to separate Employer and Hostel Owner portals. Their direct sign-in routes are `/platform/sign-in` and `/owner/sign-in`. Employer recovery and password changes have separate routes at `/platform/forgot-password`, `/platform/reset-password`, and `/platform/change-password`. Owner self-service password recovery is not available; contact the platform administrator to reset an owner password. Initial owner setup is at `/owner/setup` and is limited to loopback requests. Bootstrap a developer account from a trusted terminal with `python -m app.manage create-platform-admin`; developer accounts use separate sessions from hostel staff. Developers register owners/hostels and configure floors and 1–4-bed rooms. Existing hostel owner accounts remain tenant-scoped and can view the layout, register residents, update resident payment status, and check residents out, but cannot change rooms or floors.

The employer dashboard tracks platform subscription invoices by owner and billing month, including pending and received amounts. Resident payment counts and balances remain owner-scoped in the Hostel Owner dashboard. Subscription invoices are recorded manually by an employer; recording one does not initiate a payment transaction.

## Install Haven Hostel on a phone

Haven can be installed as a Progressive Web App (PWA) from <https://havenhostels.arvzen.com> without publishing to an app store or creating a developer account. On Android, open the landing page and choose **Install Haven Hostel app** or use the browser menu's install option. On iPhone or iPad, open the site in Safari, tap **Share**, then **Add to Home Screen**. Users still need an internet connection and their normal Haven sign-in. The app does not cache API responses, resident records, or documents for offline use.

The direct **Residents → Add resident** form requires all resident details and both photos; WhatsApp opt-in remains voluntary. The full Aadhaar number is available in the authorized resident details view opened by clicking a resident’s name, and is not included in the resident list response.

The Residents list loads 50 records per page; its search filters the currently loaded page. Active resident pages and occupancy summaries use tenant-scoped indexes.

Admins can use **Residents → Import existing residents** once per hostel to add current residents from a paper roster. OCR is performed in the browser using Tesseract.js and its English language model; the image and raw OCR text are not sent to Haven or an OCR service. The browser downloads the pinned OCR library and language data from public static hosts. Review and edit every extracted row, enter the joining date and payment status (and balance when unpaid), check the room/bed preview, and explicitly confirm before saving. Only the reviewed name, room number, mobile number, Aadhaar last four digits, and required joining/payment values are sent to the app. Full Aadhaar is neither requested nor stored by this import. Room matches are restricted to the selected owner’s hostel; ambiguous room numbers, duplicate residents, reservations, and insufficient bed capacity block the entire import. The completion is recorded in the audit log and cannot be repeated for that hostel. Photos are optional during import; authorized staff can add missing resident or Aadhaar photos later from resident details.

Admins can create a single-use guest registration link from **Residents → New joiner registration**, enter the applicant’s WhatsApp number, and open a prefilled message addressed to them. The number is used only in the browser to prepare the WhatsApp link and is not stored. Registration links expire after seven days and can be revoked before use. Applicants do not need an app account; they submit their name, mobile number, a person photo, and consent, and must separately accept the hostel rules shown in an accessible, initially expanded disclosure. Emergency contact number and relationship, purpose of stay (Work, Studies, or Other), workplace/college address, Aadhaar details, and an Aadhaar photo are optional. The acceptance timestamp and rules version are recorded and shown in the owner’s application and resident views. The owner reviews pending applications, chooses an available room and bed, sets joining/payment details, and approves to create the resident check-in. Applicant names and contact details, purpose of stay, workplace/college address, Aadhaar details, and uploaded images are encrypted at rest.

When the Vercel daily retention job is configured, checked-out residents and their linked applications, bookings, audit references, and stored photos are deleted after three calendar months. Unapproved applications and their photos are deleted three calendar months after submission. The job processes up to ten checked-out residents and ten pending applications per run; remaining records are processed on later runs. Vercel Blob deletion failures are reported and retried on the next run. This cleanup does not rewrite or delete encrypted database backups, which may retain older encrypted copies.

New joiners can separately opt in to hostel announcements over WhatsApp; registration consent does not count as WhatsApp consent. Existing residents are opted out by default. From **Residents → WhatsApp**, staff can record a resident’s opt-in only after getting their permission, or opt them out. Admins can send an announcement to active residents in one hostel who have opted in; the app sends each message individually and excludes opted-out and checked-out residents. Configure `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_BROADCAST_TEMPLATE`, and `WHATSAPP_BROADCAST_LANGUAGE` locally before sending. `WHATSAPP_BROADCAST_TEMPLATE` must be the approved template's API name, not its body text; `WHATSAPP_BROADCAST_LANGUAGE` must exactly match the approved template's language/locale; the announcement template must contain one body text parameter (`{{1}}`). Sending stays disabled until credentials, the approved template name, and its exact language/locale are configured. This app does not create or submit templates for approval.

Admins can also use **Residents → Send reminders** to send a payment reminder to active, unpaid residents who opted in to WhatsApp. Vercel checks automatically every day at 09:00 India time, but skips the day after a reminder was sent; an unpaid resident can therefore receive reminders every other day. Reminders stop after payment is recorded, the resident checks out, or WhatsApp opt-in is withdrawn. Configure `WHATSAPP_PAYMENT_REMINDER_TEMPLATE` with the approved template API name and `WHATSAPP_PAYMENT_REMINDER_LANGUAGE` with its exact language/locale code. The payment reminder template must have four body parameters in this order: resident name, hostel name, amount, and due date. Scheduled reminders require the existing `CRON_SECRET` Vercel environment variable.

Across guest, owner, invitation, and booking phone inputs, a 10-digit number (or an 11-digit number starting with `0`) is treated as Indian and normalized with `+91`. Enter an explicit country code for numbers from other countries.

Public room bookings are limited to 10 attempts per source IP and 3 per normalized phone number in each 15-minute window. A source IP can hold at most five rooms at once, and the public endpoint rejects a phone number that already has an active hold; holds last 24 hours unless staff confirms or cancels them. The app stores keyed hashes rather than raw IPs or phone numbers in these controls, prunes rate counters older than 24 hours on booking requests and the daily cleanup, and clears the booking IP hash when its hold ends. On Vercel, booking limits use Vercel's `x-vercel-forwarded-for` client-IP header; other deployments use the direct request peer address. These application limits complement, but do not replace, Vercel Firewall or equivalent edge protection.

The public live-vacancy endpoint is limited to 60 requests per IP per minute. Guest registration-link views are limited to 60 requests per IP per minute, and submissions to 10 per IP per 15 minutes. Rate-limit counters use keyed IP hashes in the shared database, so they apply across serverless instances. WhatsApp webhook payloads are streamed with a 1 MiB maximum before signature verification. The linked Vercel production project has an active Firewall rule limiting requests under `/api/` to 300 requests per source IP per minute; excess requests receive a rate-limit response. Vercel Bot Protection is enabled in challenge mode, with an exception for the authenticated cron and signed webhook paths so server-to-server integrations are not sent browser challenges. Vercel tracks Firewall counters per region, so distributed traffic can exceed a single-region threshold. Firewall rules are project configuration and are not represented in this repository's `vercel.json`; when setting up another Vercel project, configure equivalent rules in **Firewall → Configure**. Test custom rules with **Log** first and avoid challenging server-to-server integrations. See [Vercel WAF rate limiting](https://vercel.com/docs/vercel-firewall/vercel-waf/rate-limiting) and [Vercel Bot Protection](https://vercel.com/docs/vercel-firewall/vercel-waf/managed-rulesets#configure-bot-protection-managed-ruleset).

Employer accounts can change their password at `/platform/change-password` while signed in or use `/platform/forgot-password` to receive a time-limited code at their recovery email and complete the reset at `/platform/reset-password`. Configure `HOSTEL_SMTP_HOST`, `HOSTEL_SMTP_PORT` (587 for STARTTLS or 465 with `HOSTEL_SMTP_USE_SSL=true`), `HOSTEL_SMTP_USERNAME`, `HOSTEL_SMTP_PASSWORD`, and `HOSTEL_SMTP_FROM` in the Vercel Production environment. New Employer accounts created with `python -m app.manage create-platform-admin` require a recovery email. Add or update an existing account's recovery email from a trusted terminal with `python -m app.manage set-platform-recovery-email --username USERNAME`.

New admin and staff passwords must be at least 8 characters and include an uppercase letter, a lowercase letter, a number, and a special character. This applies to dashboard signup, staff creation, and CLI password creation or reset; existing passwords remain valid for sign-in.

## WhatsApp bookings and vacancy QR

Set `WHATSAPP_VERIFY_TOKEN`, `WHATSAPP_ACCESS_TOKEN`, `WHATSAPP_PHONE_NUMBER_ID`, `WHATSAPP_APP_SECRET`, and `WHATSAPP_BUSINESS_NUMBER` in the local `.env` and the Vercel project environment. Vercel environment variables take precedence over dotenv files; if using dotenv files on Vercel, `.env.production.local` takes precedence over `.env.local`, then `.env`. Configure the Meta WhatsApp webhook callback as `https://YOUR_DOMAIN/api/webhook/whatsapp` and subscribe it to message events; the legacy `/api/webhook` path uses the same verification and signature checks. Keep all tokens and secrets server-side. The webhook validates Meta's `X-Hub-Signature-256` before processing messages.

Set monthly room rents in **Rooms** before using budget-based matching; legacy rooms migrate with an unset rent of zero. The owner dashboard's **Vacancy QR** page generates a hostel-specific WhatsApp link on demand. Guests first receive the available sharing sizes and their monthly prices; after choosing a sharing size, they see up to five matching rooms. Its PNG is streamed from `/api/qr/{hostel_id}` and downloaded from the dashboard rather than written into the deployed filesystem, which is ephemeral on Vercel. The QR route requires an authenticated admin session.

On upgrade from the original fixed-room version, the app migrates the existing rooms 101–108 to `Hostel 1`, `1st Floor`, with four beds each. Existing resident room and bed assignments are preserved. After upgrade, use **Rooms → Add hostel → Add floor → Add room** to configure additional properties and capacities. Admins can delete vacant rooms or hostels. Rooms with current residents cannot be deleted; hostels with checked-in residents cannot be deleted. Deletion removes them from active availability while retaining past stay/audit history.

Admins can read the audit log and manage staff. Admins and wardens can manage resident stays and payments. The API rejects writes without the session CSRF token; session cookies are HTTP-only and SameSite=Strict. Login failures are rate-limited and recorded without passwords.

## Data protection

Names, mobile numbers, emergency-contact numbers and relationships, purpose of stay, workplace/college addresses, and Aadhaar numbers are Fernet-encrypted before they are written to the database. Aadhaar is optional and the API returns only its last four digits. Uploaded JPEG, PNG, and WebP images are decoded and format-checked, limited to 12 megapixels and 5 MB, re-encoded to remove embedded metadata, encrypted before storage, and only downloadable to authenticated staff. Downloads are audited and sent as attachments with no-store headers. Audit records never include Aadhaar values, passwords, or document contents.

Account passwords and password-reset codes are Argon2-hashed; session cookies are stored as SHA-256 hashes, and CSRF tokens are Fernet-encrypted in the database. Existing plaintext CSRF values are encrypted when their session is next used. API, database, SMTP, WhatsApp, Blob, cron, and encryption-key environment variables are not encrypted by the app: the runtime needs their plaintext values to use them, so hosting providers may access them. Even if a provider secret store encrypts values at rest, it cannot hide values from the provider while the app uses them.

SQLite also contains operational metadata such as room/bed assignment, dates, and payment balances; it is not a SQLCipher-encrypted database. Protect the host volume with OS/disk encryption, restrict access to the service account, use HTTPS, and keep the encryption key separate from backups in production. Losing the encryption key makes resident identifiers, documents, and encrypted backups unrecoverable.

## Backups

Run a backup manually with:

```powershell
python -m app.backup
```

The command uses SQLite's online backup API, includes encrypted documents, encrypts the complete archive with the app key, verifies the saved archive, and retains the newest 14 local snapshots under `data/backups/`. With Postgres, it snapshots every application table and includes encrypted resident and registration-application documents in an encrypted private Blob backup, then reads the saved backup back and verifies it. Vercel schedules this Postgres backup daily at 02:00 UTC and sets a 30-day Blob TTL. Older backups created before the TTL was added are not retroactively expired and should be reviewed separately. Schedule local backups daily with Windows Task Scheduler (program: `.venv\Scripts\python.exe`, arguments: `-m app.backup`, start-in: the project directory). Retention cleanup removes active database rows and files but does not purge their encrypted copies from existing backups; those copies remain until their backup expires. Store a separate protected copy of the encryption key and periodically test recovery on an isolated host.

## Tests

```powershell
python -m pytest
```

The tests use temporary data and keys. They cover authentication and role checks, CSRF rejection, guest registration invitations and approvals, check-in with encrypted documents, unique bed assignment, month-end payment dates, payment updates, check-out/bed release, audit events, and encrypted backups.

## Production boundary

The generated local `.env` sets `HOSTEL_COOKIE_SECURE=false` so localhost HTTP works. Before any network deployment, set `HOSTEL_COOKIE_SECURE=true`, serve only behind HTTPS, put keys in a secret manager, set restrictive host/database/document/backup permissions, schedule and test backups, and review local privacy/retention requirements for Aadhaar. This repo does not configure cloud hosting, monitoring, or WhatsApp Business API delivery.

On Vercel, the default SQLite database and files live under `/tmp` and are temporary. Vercel startup now fails closed unless a PostgreSQL `DATABASE_URL`, private Blob store (`BLOB_READ_WRITE_TOKEN`), valid `HOSTEL_ENCRYPTION_KEY`, a `CRON_SECRET` of at least 32 characters, and `HOSTEL_COOKIE_SECURE=true` are configured. Migrate existing SQLite data with `python -m app.migrate_to_postgres`. The `vercel.json` schedules encrypted Postgres backups at 02:00 UTC and retention cleanup at 03:00 UTC; both require `CRON_SECRET`. Monitor failed cron runs, verify backup duration fits the deployed Vercel plan, and verify an isolated restore before relying on backups. These repository settings do not provision the Vercel database/store or secrets, confirm the deployed Production environment, or prove a restore; those steps must be completed and tested in the Vercel project.