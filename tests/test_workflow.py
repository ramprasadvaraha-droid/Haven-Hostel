import json
import os
import re
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import zipfile
import asyncio
from contextlib import nullcontext
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import HTTPException, UploadFile
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from PIL import Image
from starlette.datastructures import Headers

import httpx

from app import backup as backup_module
from app import config, database, main as main_module, storage
from app import retention as retention_module
from app.backup import BACKUP_TABLES, create_backup, create_postgres_backup
from app.database import POSTGRES_SCHEMA, prepare_postgres_statement
from app.main import app, due_date_after_one_month
from app.security import decrypt_bytes, decrypt_text, encrypt_text, hash_address, hash_password, password_policy_error, verify_password
from app.storage import read_document, save_encrypted_document
from app.manage import reset_password


def make_test_png(color: tuple[int, int, int], size: tuple[int, int] = (2, 2)) -> bytes:
    image = Image.new("RGB", size, color)
    output = BytesIO()
    image.save(output, format="PNG", optimize=True)
    image.close()
    return output.getvalue()


def test_environment_file_priority_preserves_deployment_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / ".env.production.local").write_text(
        "WHATSAPP_ACCESS_TOKEN=production-file\nWHATSAPP_VERIFY_TOKEN=production-file\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.local").write_text(
        "WHATSAPP_ACCESS_TOKEN=local-file\nWHATSAPP_VERIFY_TOKEN=local-file\n",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "WHATSAPP_ACCESS_TOKEN=base-file\nWHATSAPP_VERIFY_TOKEN=base-file\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("WHATSAPP_ACCESS_TOKEN", raising=False)
    monkeypatch.setenv("WHATSAPP_VERIFY_TOKEN", "vercel-environment")

    config._load_environment_files(tmp_path, vercel_deployment=True)

    assert os.environ["WHATSAPP_ACCESS_TOKEN"] == "production-file"
    assert os.environ["WHATSAPP_VERIFY_TOKEN"] == "vercel-environment"


PERSON_PNG = make_test_png((72, 112, 82))
AADHAAR_PNG = make_test_png((112, 82, 72))
ADMIN_PASSWORD = "test-only-strong-password"


@pytest.fixture(autouse=True)
def isolate_tests_from_production(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "")
    monkeypatch.setattr(config, "CRON_SECRET", "")
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", False)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))


@pytest.fixture
def logged_in_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    with TestClient(app) as client:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                ("admin-id", "admin-id", "admin", hash_password(ADMIN_PASSWORD), "admin", "2026-01-01T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
                ("test-hostel", "admin-id", "Test Hostel", "admin-id", "2026-01-01T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO floors (id, hostel_id, floor_number, created_at) VALUES (?, ?, ?, ?)",
                ("test-floor-1", "test-hostel", 1, "2026-01-01T00:00:00+00:00"),
            )
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, created_at) VALUES (?, ?, ?, ?, ?)",
                ("room-101", "test-floor-1", "101", 4, "2026-01-01T00:00:00+00:00"),
            )
        response = client.post("/api/session", json={"username": "admin", "password": ADMIN_PASSWORD})
        assert response.status_code == 200
        yield client, response.json()["csrf_token"]


def resident_form(**overrides: str) -> dict[str, str]:
    form = {
        "name": "Asha Resident",
        "mobile": "+919876543210",
        "email": "",
        "family_member_name": "Asha's Parent",
        "emergency_contact": "9876543211",
        "emergency_contact_relationship": "Parent",
        "aadhaar": "123456789012",
        "purpose_of_stay": "Work",
        "office_address": "12 Example Road",
        "room": "room-101",
        "bed_number": "2",
        "joining_date": "2026-01-31",
        "payment_status": "unpaid",
        "amount_due": "1250.50",
    }
    form.update(overrides)
    return form


def resident_uploads() -> dict[str, tuple[str, bytes, str]]:
    return {
        "person_photo": ("person.png", PERSON_PNG, "image/png"),
        "aadhaar_photo": ("aadhaar.png", AADHAAR_PNG, "image/png"),
    }


def login_platform(client: TestClient) -> str:
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO platform_accounts (id, username, password_hash, created_at) VALUES (?, ?, ?, ?)",
            ("platform-admin", "developer", hash_password("Developer-password1!"), "2026-01-01T00:00:00+00:00"),
        )
    login = client.post(
        "/api/platform/session",
        json={"username": "developer", "password": "Developer-password1!"},
    )
    assert login.status_code == 200
    return login.json()["csrf_token"]


@pytest.mark.parametrize(
    ("path", "page_name", "form_id"),
    [
        ("/owner/sign-in", "owner-sign-in", "owner-sign-in-form"),
        ("/owner/sign-up", "owner-sign-up", "owner-signup-form"),
        ("/owner/setup", "owner-setup", "owner-setup-form"),
        ("/owner/verify-email", "owner-verify-email", "owner-email-request-form"),
        ("/owner/forgot-password", "owner-forgot-password", "owner-forgot-password-form"),
        ("/owner/reset-password", "owner-reset-password", "owner-reset-password-form"),
        ("/platform/sign-in", "platform-sign-in", "platform-sign-in-form"),
        ("/platform/forgot-password", "platform-forgot-password", "platform-forgot-password-form"),
        ("/platform/reset-password", "platform-reset-password", "platform-reset-password-form"),
        ("/platform/change-password", "platform-change-password", "platform-change-password-form"),
    ],
)
def test_auth_pages_are_separate_routes(logged_in_client, path: str, page_name: str, form_id: str):
    client, _ = logged_in_client

    response = client.get(path)
    vercel_response = client.get(f"/api/pages{path}")

    assert response.status_code == 200
    assert vercel_response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"
    assert f'data-auth-page="{page_name}"' in response.text
    assert f'data-auth-page="{page_name}"' in vercel_response.text
    assert f'id="{form_id}"' in response.text
    if page_name == "owner-sign-up":
        assert "Referral code (optional)" in response.text
        assert "existing hostel owner or a Haven Hostel influencer" in response.text
    if 'type="password"' in response.text:
        assert '/static/password-visibility.css' in response.text
        assert '/static/password-visibility.js' in response.text
    assert '/manifest.webmanifest' in response.text
    assert '/static/auth.css' in response.text
    assert '/static/auth.js' in response.text


def test_password_visibility_assets_load_on_dashboard_and_resident_pages(logged_in_client):
    client, _ = logged_in_client

    for path in ("/", "/resident/"):
        response = client.get(path)

        assert response.status_code == 200
        assert '/static/password-visibility.css' in response.text
        assert '/static/password-visibility.js' in response.text


def test_pwa_manifest_and_icons_are_served(logged_in_client):
    client, _ = logged_in_client

    manifest_response = client.get("/manifest.webmanifest")

    assert manifest_response.status_code == 200
    assert manifest_response.headers["content-type"].startswith("application/manifest+json")
    manifest = manifest_response.json()
    assert manifest["name"] == "Haven Hostel Owner"
    assert manifest["short_name"] == "Haven Owner"
    assert manifest["start_url"] == "/owner/app"
    assert manifest["scope"] == "/owner/"
    assert manifest["display"] == "standalone"
    owner_app = client.get("/owner/app")
    assert owner_app.status_code == 200
    assert owner_app.headers["cache-control"] == "no-store"
    assert 'id="hostel-app"' in owner_app.text
    for path, size in (
        ("/static/app-icon-192.png", (192, 192)),
        ("/static/app-icon-512.png", (512, 512)),
        ("/static/apple-touch-icon.png", (180, 180)),
    ):
        icon_response = client.get(path)
        assert icon_response.status_code == 200
        assert icon_response.headers["content-type"].startswith("image/png")
        assert Image.open(BytesIO(icon_response.content)).size == size


def test_privacy_policy_is_available_on_public_and_vercel_routes(logged_in_client):
    client, _ = logged_in_client

    for path in ("/privacy-policy", "/api/pages/privacy-policy"):
        response = client.get(path)

        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/html")
        assert "Privacy Policy" in response.text
        assert "hello@arvzen.com" in response.text
        assert "WhatsApp" in response.text


def test_guest_pwa_has_its_own_manifest_and_service_worker(logged_in_client):
    client, _ = logged_in_client

    page = client.get("/guest/")
    manifest_response = client.get("/guest/manifest.webmanifest")
    worker = client.get("/guest/service-worker.js")

    assert page.status_code == 200
    assert 'rel="manifest" href="/guest/manifest.webmanifest"' in page.text
    assert "Use my location" in page.text
    assert "Search hostels" in page.text
    assert manifest_response.status_code == 200
    assert manifest_response.headers["content-type"].startswith("application/manifest+json")
    manifest = manifest_response.json()
    assert manifest["name"] == "Haven Hostel Finder"
    assert manifest["start_url"] == "/guest/"
    assert manifest["scope"] == "/guest/"
    assert manifest["scope"] != client.get("/manifest.webmanifest").json()["scope"]
    assert worker.status_code == 200
    assert worker.headers["service-worker-allowed"] == "/guest/"
    assert "api/" in worker.text


def test_resident_pwa_is_separate_and_requires_a_verified_session(logged_in_client):
    client, _ = logged_in_client

    page = client.get("/resident/")
    manifest_response = client.get("/resident/manifest.webmanifest")
    worker = client.get("/resident/service-worker.js")

    assert page.status_code == 200
    assert 'rel="manifest" href="/resident/manifest.webmanifest"' in page.text
    assert "Sign in with the email address" in page.text
    assert "First time or forgot your password? Send an email code" in page.text
    assert 'id="resident-password"' in page.text
    assert "Payment history" in page.text
    assert manifest_response.status_code == 200
    manifest = manifest_response.json()
    assert manifest["name"] == "Haven Hostel Resident Portal"
    assert manifest["scope"] == "/resident/"
    assert manifest["scope"] != client.get("/guest/manifest.webmanifest").json()["scope"]
    assert worker.status_code == 200
    assert worker.headers["service-worker-allowed"] == "/resident/"
    assert "pathname.startsWith('/api/')" in worker.text
    assert client.get("/api/resident/dashboard").status_code == 401


def test_resident_email_schema_migrates_from_phone_rate_limits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "resident-email-migration"
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    database.initialize_database()

    with database.transaction() as connection:
        connection.execute("DELETE FROM schema_migrations WHERE version IN (34, 35, 36, 37, 40)")
        connection.execute("DROP INDEX active_resident_email_hash")
        connection.execute("ALTER TABLE residents DROP COLUMN resident_email_hash")
        connection.execute("ALTER TABLE residents DROP COLUMN resident_email_ciphertext")
        connection.execute("ALTER TABLE residents DROP COLUMN password_hash")
        connection.execute("ALTER TABLE resident_login_sessions DROP COLUMN authentication_method")
        connection.execute("ALTER TABLE residents DROP COLUMN advance_amount_paise")
        connection.execute("ALTER TABLE residents DROP COLUMN refundable_amount_paise")
        connection.execute("ALTER TABLE residents DROP COLUMN contact_email_ciphertext")
        connection.execute("ALTER TABLE residents DROP COLUMN family_member_name_ciphertext")
        connection.execute("ALTER TABLE registration_applications DROP COLUMN contact_email_ciphertext")
        connection.execute("ALTER TABLE registration_applications DROP COLUMN family_member_name_ciphertext")
        connection.execute("ALTER TABLE hostels DROP COLUMN terms_version")
        connection.execute("ALTER TABLE hostels DROP COLUMN terms_text")
        connection.execute("ALTER TABLE registration_applications DROP COLUMN terms_accepted_text")
        connection.execute("DROP TABLE resident_login_rate_limits")
        connection.execute(
            "CREATE TABLE resident_login_rate_limits ("
            "scope TEXT NOT NULL CHECK (scope IN ('ip', 'phone')), "
            "subject_hash TEXT NOT NULL, window_start TEXT NOT NULL, "
            "request_count INTEGER NOT NULL CHECK (request_count > 0), "
            "PRIMARY KEY (scope, subject_hash, window_start))"
        )
        connection.execute(
            "INSERT INTO resident_login_rate_limits "
            "(scope, subject_hash, window_start, request_count) VALUES ('phone', 'old-hash', 'old-window', 1)"
        )

    database.initialize_database()

    with database.read_connection() as connection:
        resident_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()
        }
        assert {"resident_email_ciphertext", "resident_email_hash"} <= resident_columns
        assert "password_hash" in resident_columns
        session_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(resident_login_sessions)").fetchall()
        }
        assert "authentication_method" in session_columns
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 34"
        ).fetchone()
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 35"
        ).fetchone()
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 36"
        ).fetchone()
        assert {"advance_amount_paise", "refundable_amount_paise"} <= resident_columns
        assert {"contact_email_ciphertext", "family_member_name_ciphertext"} <= resident_columns
        hostel_columns = {row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()}
        application_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(registration_applications)").fetchall()
        }
        assert {"terms_text", "terms_version"} <= hostel_columns
        assert "terms_accepted_text" in application_columns
        assert {"contact_email_ciphertext", "family_member_name_ciphertext"} <= application_columns
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 37"
        ).fetchone()
        assert connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 40"
        ).fetchone()
        assert connection.execute("SELECT COUNT(*) FROM resident_login_rate_limits").fetchone()[0] == 0
    with database.transaction() as connection, pytest.raises(sqlite3.IntegrityError):
        connection.execute(
            "INSERT INTO resident_login_rate_limits "
            "(scope, subject_hash, window_start, request_count) VALUES ('phone', 'stale-hash', 'old-window', 1)"
        )


def test_resident_email_login_services_and_owner_responses(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, owner_csrf = logged_in_client
    owner_page = client.get("/owner/app").text
    resident_page = client.get("/resident/").text
    assert "Guest email" not in owner_page
    assert 'id="resident-portal-email" name="email"' in owner_page
    assert 'id="password-form"' in resident_page
    assert 'id="use-email-code"' in resident_page
    assert 'id="resident-password-form"' in resident_page
    resident_id = "resident-portal-test"
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO residents "
            "(id, owner_id, name_ciphertext, mobile_ciphertext, room_id, bed_number, joining_date, "
            "payment_due_date, payment_status, amount_due_paise, monthly_rent_paise, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                resident_id,
                "admin-id",
                encrypt_text("Asha Resident"),
                encrypt_text("+919876543210"),
                "room-101",
                2,
                "2026-01-31",
                "2026-12-20",
                "unpaid",
                125050,
                500000,
                "admin-id",
                "2026-01-31T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO residents "
            "(id, owner_id, name_ciphertext, mobile_ciphertext, room_id, bed_number, joining_date, "
            "payment_due_date, payment_status, amount_due_paise, monthly_rent_paise, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "resident-portal-other",
                "admin-id",
                encrypt_text("Other Resident"),
                encrypt_text("+919876543211"),
                "room-101",
                3,
                "2026-02-01",
                "2026-12-20",
                "unpaid",
                100000,
                500000,
                "admin-id",
                "2026-02-01T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO resident_account_entries "
            "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
            "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
            "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
            "description, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'payment', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "receipt-portal-test",
                "receipt-portal-test",
                resident_id,
                resident_id,
                "test-hostel",
                50000,
                -50000,
                "2026-12-01",
                "2026-12",
                encrypt_text("Asha Resident"),
                encrypt_text("+919876543210"),
                1,
                "101",
                2,
                "2026-12-20",
                "Rent payment",
                "admin-id",
                "2026-12-01T00:00:00+00:00",
            ),
        )
        connection.execute(
            "INSERT INTO resident_account_entries "
            "(id, idempotency_key, resident_ref, resident_id, hostel_id, entry_type, amount_paise, "
            "balance_delta_paise, effective_date, billing_period, resident_name_ciphertext, "
            "resident_mobile_ciphertext, floor_number, room_number, bed_number, payment_due_date, "
            "description, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'payment', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "receipt-portal-other",
                "receipt-portal-other",
                "resident-portal-other",
                "resident-portal-other",
                "test-hostel",
                25000,
                -25000,
                "2026-12-02",
                "2026-12",
                encrypt_text("Other Resident"),
                encrypt_text("+919876543211"),
                1,
                "101",
                3,
                "2026-12-20",
                "Rent payment",
                "admin-id",
                "2026-12-02T00:00:00+00:00",
            ),
        )

    profile_payload = {
        "email": "asha.resident@example.com",
        "emergency_contact": "",
        "emergency_contact_relationship": "",
        "purpose_of_stay": "",
        "purpose_other": "",
        "office_address": "",
    }
    email_saved = client.patch(
        f"/api/residents/{resident_id}/profile",
        headers={"X-CSRF-Token": owner_csrf},
        json=profile_payload,
    )
    assert email_saved.status_code == 200
    resident_details = client.get(f"/api/residents/{resident_id}").json()
    assert resident_details["email"] == "asha.resident@example.com"
    legacy_profile = {key: value for key, value in profile_payload.items() if key != "email"}
    legacy_update = client.patch(
        f"/api/residents/{resident_id}/profile",
        headers={"X-CSRF-Token": owner_csrf},
        json=legacy_profile,
    )
    assert legacy_update.status_code == 200
    assert client.get(f"/api/residents/{resident_id}").json()["email"] == "asha.resident@example.com"
    with database.read_connection() as connection:
        stored_email = connection.execute(
            "SELECT resident_email_ciphertext, resident_email_hash FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()
    assert "asha.resident@example.com" not in stored_email["resident_email_ciphertext"]
    assert stored_email["resident_email_hash"] == main_module._resident_email_hash("asha.resident@example.com")
    duplicate_email = client.patch(
        "/api/residents/resident-portal-other/profile",
        headers={"X-CSRF-Token": owner_csrf},
        json=profile_payload,
    )
    assert duplicate_email.status_code == 409

    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "")
    unavailable = client.post(
        "/api/resident/login/request",
        json={"email": "asha.resident@example.com"},
    )
    assert unavailable.status_code == 503
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    sent_codes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        main_module,
        "send_resident_login_code",
        lambda email, code: sent_codes.append((email, code)),
    )
    unknown_email = client.post(
        "/api/resident/login/request",
        json={"email": "unknown.resident@example.com"},
    )
    assert unknown_email.status_code == 200
    assert unknown_email.json()["message"] == "If this email matches an active resident, a sign-in code has been sent."
    assert not sent_codes
    requested = client.post(
        "/api/resident/login/request",
        json={"email": "ASHA.RESIDENT@example.com"},
    )
    assert requested.status_code == 200
    assert "Asha" not in requested.text
    assert requested.json()["message"] == unknown_email.json()["message"]
    assert len(sent_codes) == 1
    assert sent_codes[0][0] == "asha.resident@example.com"
    otp_code = sent_codes[0][1]
    challenge_id = requested.json()["challenge_id"]

    updated_profile = {**profile_payload, "email": "asha.updated@example.com"}
    email_changed = client.patch(
        f"/api/residents/{resident_id}/profile",
        headers={"X-CSRF-Token": owner_csrf},
        json=updated_profile,
    )
    assert email_changed.status_code == 200
    assert client.post(
        "/api/resident/login/verify",
        json={"challenge_id": challenge_id, "code": otp_code},
    ).status_code == 401

    requested = client.post(
        "/api/resident/login/request",
        json={"email": "asha.updated@example.com"},
    )
    assert requested.status_code == 200
    assert len(sent_codes) == 2
    assert sent_codes[-1][0] == "asha.updated@example.com"
    otp_code = sent_codes[-1][1]
    challenge_id = requested.json()["challenge_id"]
    wrong_code = "000000" if otp_code != "000000" else "000001"
    assert client.post(
        "/api/resident/login/verify",
        json={"challenge_id": challenge_id, "code": wrong_code},
    ).status_code == 401
    verified = client.post(
        "/api/resident/login/verify",
        json={"challenge_id": challenge_id, "code": otp_code},
    )
    assert verified.status_code == 200
    assert verified.json()["has_password"] is False
    resident_csrf = verified.json()["csrf_token"]
    headers = {"X-CSRF-Token": resident_csrf}

    short_password = client.put(
        "/api/resident/password",
        headers=headers,
        json={"password": "short"},
    )
    assert short_password.status_code == 422
    created_password = client.put(
        "/api/resident/password",
        headers=headers,
        json={"password": "simple123"},
    )
    assert created_password.status_code == 200
    assert created_password.json()["has_password"] is True
    with database.read_connection() as connection:
        password_hash = connection.execute(
            "SELECT password_hash FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()["password_hash"]
    assert password_hash != "simple123"
    assert password_hash.startswith("$argon2")

    wrong_password = client.post(
        "/api/resident/login/password",
        json={"email": "asha.updated@example.com", "password": "wrongpass"},
    )
    assert wrong_password.status_code == 401
    password_login = client.post(
        "/api/resident/login/password",
        json={"email": "ASHA.UPDATED@example.com", "password": "simple123"},
    )
    assert password_login.status_code == 200
    assert password_login.json()["authentication_method"] == "password"
    resident_csrf = password_login.json()["csrf_token"]
    headers = {"X-CSRF-Token": resident_csrf}
    resident_session = client.get("/api/resident/session")
    assert resident_session.status_code == 200
    assert resident_session.json()["has_password"] is True
    assert resident_session.json()["authentication_method"] == "password"
    missing_current_password = client.put(
        "/api/resident/password",
        headers=headers,
        json={"password": "another123"},
    )
    assert missing_current_password.status_code == 400

    recovery_request = client.post(
        "/api/resident/login/request",
        json={"email": "asha.updated@example.com"},
    )
    assert recovery_request.status_code == 200
    recovery_code = sent_codes[-1][1]
    recovery_login = client.post(
        "/api/resident/login/verify",
        json={"challenge_id": recovery_request.json()["challenge_id"], "code": recovery_code},
    )
    assert recovery_login.status_code == 200
    assert recovery_login.json()["has_password"] is True
    resident_csrf = recovery_login.json()["csrf_token"]
    headers = {"X-CSRF-Token": resident_csrf}
    recovered_password = client.put(
        "/api/resident/password",
        headers=headers,
        json={"password": "newpass123"},
    )
    assert recovered_password.status_code == 200
    password_login = client.post(
        "/api/resident/login/password",
        json={"email": "asha.updated@example.com", "password": "newpass123"},
    )
    assert password_login.status_code == 200
    resident_csrf = password_login.json()["csrf_token"]
    headers = {"X-CSRF-Token": resident_csrf}

    dashboard = client.get("/api/resident/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["resident"] == "Asha Resident"
    assert dashboard.json()["room"] == "101"
    assert dashboard.json()["balance_paise"] == 125050
    assert dashboard.json()["payments"][0]["id"] == "receipt-portal-test"
    receipt = client.get("/api/resident/receipts/receipt-portal-test")
    assert receipt.status_code == 200
    assert "Rent payment received" in receipt.text
    assert "attachment" in receipt.headers["content-disposition"]
    assert client.get("/api/resident/receipts/not-this-resident").status_code == 404
    assert client.get("/api/resident/receipts/receipt-portal-other").status_code == 404

    menu_date = datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()
    menu = client.post(
        "/api/owner/resident-service-posts",
        headers={"X-CSRF-Token": owner_csrf},
        json={
            "hostel_id": "test-hostel",
            "kind": "menu",
            "title": "Today’s menu",
            "body": "Breakfast: idli",
            "service_date": menu_date,
        },
    )
    announcement = client.post(
        "/api/owner/resident-service-posts",
        headers={"X-CSRF-Token": owner_csrf},
        json={
            "hostel_id": "test-hostel",
            "kind": "announcement",
            "title": "Water maintenance",
            "body": "Water will be unavailable tomorrow.",
        },
    )
    assert menu.status_code == 201
    assert announcement.status_code == 201

    complaint = client.post(
        "/api/resident/complaints",
        headers=headers,
        data={"subject": "Fan not working", "description": "The fan stopped working today."},
        files={"photo": ("fan.png", make_test_png((20, 40, 60)), "image/png")},
    )
    assert complaint.status_code == 201
    complaint_id = complaint.json()["id"]
    vacate = client.post(
        "/api/resident/vacate-requests",
        headers=headers,
        json={"planned_checkout_date": "2099-12-31", "reason": "Moving for work."},
    )
    assert vacate.status_code == 201

    owner_services = client.get("/api/owner/resident-services")
    assert owner_services.status_code == 200
    assert owner_services.json()["complaints"][0]["id"] == complaint_id
    assert owner_services.json()["vacate_requests"][0]["id"] == vacate.json()["id"]
    resident_photo = client.get(f"/api/resident/complaints/{complaint_id}/photo")
    owner_photo = client.get(owner_services.json()["complaints"][0]["photo_url"])
    assert resident_photo.status_code == owner_photo.status_code == 200
    assert resident_photo.content.startswith(b"\x89PNG")
    assert owner_photo.content.startswith(b"\x89PNG")
    with database.read_connection() as connection:
        complaint_text = connection.execute(
            "SELECT subject_ciphertext, description_ciphertext FROM resident_complaints WHERE id = ?",
            (complaint_id,),
        ).fetchone()
    assert "Fan not working" not in complaint_text["subject_ciphertext"]
    assert decrypt_text(complaint_text["subject_ciphertext"]) == "Fan not working"
    assert client.patch(
        f"/api/owner/resident-complaints/{complaint_id}",
        headers={"X-CSRF-Token": owner_csrf},
        json={"status": "in_progress", "owner_note": "We will repair it today."},
    ).status_code == 200
    assert client.patch(
        f"/api/owner/resident-vacate-requests/{vacate.json()['id']}",
        headers={"X-CSRF-Token": owner_csrf},
        json={"status": "approved", "owner_response": "Confirmed."},
    ).status_code == 200

    updated = client.get("/api/resident/dashboard").json()
    assert updated["menu"][0]["body"] == "Breakfast: idli"
    assert updated["announcements"][0]["title"] == "Water maintenance"
    assert updated["complaints"][0]["status"] == "in_progress"
    assert updated["complaints"][0]["owner_note"] == "We will repair it today."
    assert updated["vacate_requests"][0]["status"] == "approved"
    with database.read_connection() as connection:
        planned_checkout = connection.execute(
            "SELECT planned_checkout_date FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()["planned_checkout_date"]
    assert planned_checkout == "2099-12-31"


def test_resident_email_code_expiry_is_enforced(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    resident = client.post(
        "/api/residents",
        data=resident_form(email="expired.code@example.com"),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )
    assert resident.status_code == 201
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    sent_codes: list[tuple[str, str]] = []
    monkeypatch.setattr(
        main_module,
        "send_resident_login_code",
        lambda email, code: sent_codes.append((email, code)),
    )
    requested = client.post(
        "/api/resident/login/request",
        json={"email": "expired.code@example.com"},
    )
    assert requested.status_code == 200
    assert len(sent_codes) == 1
    assert sent_codes[0][0] == "expired.code@example.com"
    with database.transaction() as connection:
        connection.execute(
            "UPDATE resident_login_challenges SET expires_at = ? WHERE id = ?",
            (
                (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
                requested.json()["challenge_id"],
            ),
        )
    expired = client.post(
        "/api/resident/login/verify",
        json={
            "challenge_id": requested.json()["challenge_id"],
            "code": sent_codes[0][1],
        },
    )
    assert expired.status_code == 401
    assert client.get("/api/resident/dashboard").status_code == 401


def test_guest_listing_is_owner_opt_in_and_returns_safe_vacancy_summary(logged_in_client):
    client, csrf = logged_in_client
    listing_url = "/api/hostels/test-hostel/public-listing"
    headers = {"X-CSRF-Token": csrf}

    not_listed = client.get("/api/guest/hostels")
    assert not_listed.status_code == 200
    assert not_listed.json() == {"hostels": []}

    invalid_listing = client.put(
        listing_url,
        headers=headers,
        json={
            "public_listing": True,
            "location": "Madhapur, Hyderabad",
            "contact_phone": "9876543210",
            "latitude": 17.4483,
        },
    )
    assert invalid_listing.status_code == 422

    published = client.put(
        listing_url,
        headers=headers,
        json={
            "public_listing": True,
            "location": "Madhapur, Hyderabad 500081",
            "contact_phone": "9876543210",
            "latitude": 17.4483,
            "longitude": 78.3915,
        },
    )
    assert published.status_code == 200
    matching = client.get(
        "/api/guest/hostels",
        params={"q": "500081", "latitude": 17.45, "longitude": 78.39},
    )

    assert matching.status_code == 200
    hostel = matching.json()["hostels"][0]
    assert hostel["name"] == "Test Hostel"
    assert hostel["area"] == "Madhapur, Hyderabad 500081"
    assert hostel["distance_km"] < 1
    assert hostel["available_beds"] == 4
    assert hostel["room_options"] == [{"sharing": 4, "rent": None, "available_beds": 4}]
    assert hostel["contact_phone"] == "+919876543210"
    assert "room_id" not in hostel
    assert "room_no" not in hostel
    assert "address" not in hostel
    assert client.get("/api/guest/hostels", params={"q": "nonexistent"}).json() == {"hostels": []}
    within_budget = client.get(
        "/api/guest/hostels",
        params={"q": "500081", "max_rent": 10000},
    )
    assert within_budget.status_code == 200
    assert within_budget.json() == {"hostels": []}


def test_hostel_photos_are_owner_managed_limited_and_visible_only_when_published(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    upload_url = "/api/hostels/test-hostel/photos"
    uploaded = client.post(
        upload_url,
        headers=headers,
        files={"photo": ("hostel.png", PERSON_PNG, "image/png")},
    )
    assert uploaded.status_code == 201
    photo_id = uploaded.json()["id"]
    assert uploaded.json()["size_bytes"] == len(PERSON_PNG)

    owner_gallery = client.get(upload_url)
    assert owner_gallery.status_code == 200, owner_gallery.text
    assert owner_gallery.json()["count"] == 1
    assert owner_gallery.json()["total_bytes"] == len(PERSON_PNG)
    assert owner_gallery.json()["photos"][0]["id"] == photo_id
    assert client.get(f"/api/guest/hostels/test-hostel/photos/{photo_id}").status_code == 404

    oversized = client.post(
        upload_url,
        headers=headers,
        files={"photo": ("too-large.png", b"x" * (config.MAX_DOCUMENT_BYTES + 1), "image/png")},
    )
    assert oversized.status_code == 413
    assert client.get(upload_url).json()["count"] == 1

    publish = client.put(
        "/api/hostels/test-hostel/public-listing",
        headers=headers,
        json={
            "public_listing": True,
            "location": "Madhapur, Hyderabad",
            "contact_phone": "9876543210",
            "latitude": 17.4483,
            "longitude": 78.3915,
        },
    )
    assert publish.status_code == 200
    listing = client.get("/api/guest/hostels").json()["hostels"][0]
    assert listing["photos"] == [f"/api/guest/hostels/test-hostel/photos/{photo_id}"]
    public_photo = client.get(listing["photos"][0])
    assert public_photo.status_code == 200
    assert public_photo.content.startswith(b"\x89PNG")

    for index in range(9):
        response = client.post(
            upload_url,
            headers=headers,
            files={"photo": (f"hostel-{index}.png", PERSON_PNG, "image/png")},
        )
        assert response.status_code == 201
    at_limit = client.get(upload_url)
    assert at_limit.json()["count"] == 10
    over_limit = client.post(
        upload_url,
        headers=headers,
        files={"photo": ("extra.png", PERSON_PNG, "image/png")},
    )
    assert over_limit.status_code == 409

    removed = client.delete(
        f"{upload_url}/{photo_id}",
        headers=headers,
    )
    assert removed.status_code == 200
    assert client.get(f"/api/guest/hostels/test-hostel/photos/{photo_id}").status_code == 404


def test_sqlite_guest_listing_migration_adds_missing_hostel_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "guest-listing-migration"
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    database.initialize_database()

    with sqlite3.connect(config.DATABASE_PATH) as connection:
        connection.execute("DROP INDEX public_hostel_listing")
        connection.execute("ALTER TABLE hostels DROP COLUMN public_listing")
        connection.execute("ALTER TABLE hostels DROP COLUMN latitude")
        connection.execute("ALTER TABLE hostels DROP COLUMN longitude")
        connection.execute("DELETE FROM schema_migrations WHERE version = 32")

    database.initialize_database()
    with database.read_connection() as connection:
        columns = {
            row[1] for row in connection.execute("PRAGMA table_info(hostels)").fetchall()
        }
        migration = connection.execute(
            "SELECT 1 FROM schema_migrations WHERE version = 32"
        ).fetchone()

    assert {"public_listing", "latitude", "longitude"}.issubset(columns)
    assert migration


def test_vercel_rewrites_auth_routes_to_fastapi_pages():
    vercel_config = json.loads((config.ROOT_DIR / "vercel.json").read_text(encoding="utf-8"))
    rewrites = {rewrite["source"]: rewrite["destination"] for rewrite in vercel_config["rewrites"]}

    included_files = vercel_config["functions"]["api/[...path].py"]["includeFiles"].split(",")
    assert "templates/**" in included_files
    assert "resident.webmanifest" in included_files
    assert rewrites == {
        "/robots.txt": "/api/robots.txt",
        "/sitemap.xml": "/api/sitemap.xml",
        "/": "/api/index",
        "/owner/app": "/api/pages/owner/app",
        "/manifest.webmanifest": "/api/pages/manifest.webmanifest",
        "/guest": "/api/pages/guest",
        "/guest/": "/api/pages/guest",
        "/guest/manifest.webmanifest": "/api/pages/guest/manifest.webmanifest",
        "/guest/service-worker.js": "/api/pages/guest/service-worker.js",
        "/resident": "/api/pages/resident",
        "/resident/": "/api/pages/resident",
        "/resident/manifest.webmanifest": "/api/pages/resident/manifest.webmanifest",
        "/resident/service-worker.js": "/api/pages/resident/service-worker.js",
        "/privacy-policy": "/api/pages/privacy-policy",
        "/owner/sign-in": "/api/pages/owner/sign-in",
        "/owner/sign-up": "/api/pages/owner/sign-up",
        "/owner/setup": "/api/pages/owner/setup",
        "/owner/verify-email": "/api/pages/owner/verify-email",
        "/owner/forgot-password": "/api/pages/owner/forgot-password",
        "/owner/reset-password": "/api/pages/owner/reset-password",
        "/platform/sign-in": "/api/pages/platform/sign-in",
        "/platform/forgot-password": "/api/pages/platform/forgot-password",
        "/platform/reset-password": "/api/pages/platform/reset-password",
        "/platform/change-password": "/api/pages/platform/change-password",
    }


def test_landing_page_links_to_separate_auth_pages(logged_in_client):
    client, _ = logged_in_client

    response = client.get("/")

    assert response.status_code == 200
    assert 'rel="canonical" href="https://havenhostels.arvzen.com/"' in response.text
    assert 'name="description"' in response.text
    assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=(self)"
    assert 'href="/static/app.css?v=20261214-hostel-photos"' in response.text
    assert 'src="/static/app.js?v=20261216-resident-email-auth"' in response.text
    assert 'href="/guest/">Find a hostel</a>' in response.text
    assert 'href="/resident/">Resident portal</a>' in response.text
    assert 'href="/owner/app">Owner app</a>' in response.text
    assert "Create &amp; send invitation" in response.text
    assert "one-time WhatsApp registration invitation" in response.text
    assert "expires after 10 minutes" in response.text
    assert 'id="landing-screen"' in response.text
    assert 'id="hostel-app"' in response.text
    assert 'id="platform-app"' in response.text
    assert 'data-view="payments"' in response.text
    assert 'id="payments-view"' in response.text
    assert 'data-view="photos"' in response.text
    assert 'id="photos-view"' in response.text
    assert 'id="join-modal"' in response.text
    for password_rule in ("length", "uppercase", "lowercase", "number", "special"):
        assert f'data-password-rule="{password_rule}"' in response.text
    assert 'id="client-name" name="client_name"' in response.text
    assert 'id="client-owner-email"' in response.text
    assert 'id="platform-client-filter"' in response.text
    assert 'id="marketing-referral-form"' in response.text
    assert 'id="marketing-referral-list"' in response.text
    assert 'type="application/json"' not in response.text
    stylesheet = client.get("/static/app.css")
    assert stylesheet.status_code == 200
    assert stylesheet.headers["content-type"].startswith("text/css")
    assert 'href="/manifest.webmanifest"' in response.text
    assert 'href="/privacy-policy"' in response.text
    assert 'href="/owner/sign-in"' in response.text
    assert 'href="/owner/sign-up"' in response.text
    assert 'href="/platform/sign-in"' in response.text
    assert 'href="/guest/"' in response.text
    assert 'href="/owner/app"' in response.text
    for embedded_form in (
        'id="login-form"',
        'id="signup-form"',
        'id="developer-login-form"',
        'id="platform-reset-request-form"',
        'id="platform-password-change-form"',
    ):
        assert embedded_form not in response.text


def test_owner_setup_page_shows_support_contacts(logged_in_client):
    client, _ = logged_in_client

    response = client.get("/owner/setup")

    assert response.status_code == 200
    assert 'href="tel:+917993862543">7993862543</a>' in response.text
    assert 'href="mailto:hello@arvzen.com">hello@arvzen.com</a>' in response.text


def test_owner_sign_in_stays_open_when_an_existing_session_is_present(logged_in_client):
    client, _ = logged_in_client

    response = client.get("/owner/sign-in")

    assert response.status_code == 200
    assert 'id="owner-sign-in-form"' in response.text
    assert 'src="/static/auth.js?v=20261216-password-visibility"' in response.text
    assert 'action="/api/session/form"' in response.text
    assert 'id="owner-sign-in-message" role="alert" hidden' in response.text
    assert 'id="toggle-owner-password" type="button" aria-label="Show password"' in response.text
    auth_script = client.get("/static/auth.js").text
    assert "request('/api/session'" in auth_script
    assert "Incorrect username or password." in auth_script


def test_owner_sign_in_form_sets_session_cookie_and_redirects(logged_in_client):
    client, _ = logged_in_client
    client.cookies.clear()

    response = client.post(
        "/api/session/form",
        data={"username": "admin", "password": ADMIN_PASSWORD},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/owner/app"
    assert config.COOKIE_NAME in client.cookies
    assert client.get("/api/session").json()["user"]["username"] == "admin"


def test_search_crawl_directives_and_sitemap(logged_in_client):
    client, _ = logged_in_client

    robots = client.get("/robots.txt")
    sitemap = client.get("/sitemap.xml")
    guest = client.get("/guest/")
    resident = client.get("/resident/")
    owner_sign_in = client.get("/owner/sign-in")
    registration = client.get("/register/" + "a" * 64)

    assert robots.status_code == 200
    assert "Disallow: /api/" in robots.text
    assert "Allow: /api/guest/hostels" in robots.text
    assert "Sitemap: https://havenhostels.arvzen.com/sitemap.xml" in robots.text
    assert sitemap.status_code == 200
    assert sitemap.headers["content-type"].startswith("application/xml")
    assert "<loc>https://havenhostels.arvzen.com/</loc>" in sitemap.text
    assert "<loc>https://havenhostels.arvzen.com/privacy-policy</loc>" in sitemap.text
    assert "/resident/" not in sitemap.text
    assert "/owner/" not in sitemap.text
    assert "/guest/" not in sitemap.text
    assert 'rel="canonical" href="https://havenhostels.arvzen.com/guest/"' in guest.text
    assert resident.headers["x-robots-tag"] == "noindex, nofollow"
    assert owner_sign_in.headers["x-robots-tag"] == "noindex, nofollow"
    assert registration.headers["x-robots-tag"] == "noindex, nofollow"


def test_floor_metadata_migration_preserves_existing_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "migration-data"
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    database.initialize_database()

    with sqlite3.connect(config.DATABASE_PATH) as connection:
        connection.execute("ALTER TABLE hostels DROP COLUMN ac_type")
        connection.execute("ALTER TABLE hostels DROP COLUMN address_ciphertext")
        connection.execute("ALTER TABLE hostels DROP COLUMN location_ciphertext")
        connection.execute("ALTER TABLE hostels DROP COLUMN owner_mobile_ciphertext")
        connection.execute("ALTER TABLE floors DROP COLUMN floor_type")
        connection.execute("DROP INDEX active_floor_number")
        connection.execute("ALTER TABLE floors DROP COLUMN active")
        connection.execute("ALTER TABLE rooms DROP COLUMN ac_type")
        connection.execute("DROP TABLE room_type_charges")
        connection.execute(
            "CREATE TABLE room_type_charges ("
            "hostel_id TEXT NOT NULL REFERENCES hostels(id) ON DELETE CASCADE, "
            "share_count INTEGER NOT NULL CHECK (share_count BETWEEN 1 AND 4), "
            "monthly_rent_paise INTEGER NOT NULL CHECK (monthly_rent_paise >= 0), updated_at TEXT NOT NULL, "
            "PRIMARY KEY (hostel_id, share_count))"
        )
        connection.execute("DROP INDEX IF EXISTS resident_retention_checkout")
        connection.execute("DROP INDEX IF EXISTS registration_pending_retention")
        connection.execute("DROP INDEX IF EXISTS active_resident_owner_joining_order")
        connection.execute("DROP INDEX IF EXISTS active_resident_owner_room")
        connection.execute("DROP TRIGGER IF EXISTS resident_owner_id_required_insert")
        connection.execute("DROP TRIGGER IF EXISTS resident_owner_id_required_update")
        for table in ("residents", "registration_applications"):
            for column in (
                "emergency_contact_ciphertext",
                "emergency_contact_relationship_ciphertext",
                "purpose_of_stay_ciphertext",
                "office_address_ciphertext",
                "retention_purging_at",
            ):
                connection.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
        connection.execute("ALTER TABLE residents DROP COLUMN aadhaar_last4_only")
        connection.execute("ALTER TABLE residents DROP COLUMN owner_id")
        connection.execute("DROP INDEX IF EXISTS active_booking_source_ip_reservation")
        connection.execute("ALTER TABLE bookings DROP COLUMN source_ip_hash")
        connection.execute(
            "DELETE FROM schema_migrations WHERE version IN (8, 9, 10, 11, 15, 16, 17, 18, 19, 20)"
        )
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', ?)",
            ("migration-owner", "migration-owner", "migration-owner", "hash", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("migration-hostel", "migration-owner", "Migration Hostel", "migration-owner", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO floors (id, hostel_id, floor_number, created_at) VALUES (?, ?, ?, ?)",
            ("migration-floor", "migration-hostel", 1, "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO rooms (id, floor_id, room_number, share_count, monthly_rent_paise, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("migration-room", "migration-floor", "101", 2, 900000, "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO room_type_charges (hostel_id, share_count, monthly_rent_paise, updated_at) "
            "VALUES (?, ?, ?, ?)",
            ("migration-hostel", 2, 900000, "2026-01-01T00:00:00+00:00"),
        )

    database.initialize_database()
    with database.read_connection() as connection:
        hostel = connection.execute(
            "SELECT ac_type, address_ciphertext, location_ciphertext, owner_mobile_ciphertext "
            "FROM hostels WHERE id = ?",
            ("migration-hostel",),
        ).fetchone()
        floor = connection.execute(
            "SELECT floor_type, active FROM floors WHERE id = ?", ("migration-floor",)
        ).fetchone()
        room = connection.execute(
            "SELECT ac_type FROM rooms WHERE id = ?", ("migration-room",)
        ).fetchone()
        charge = connection.execute(
            "SELECT ac_type, monthly_rent_paise FROM room_type_charges "
            "WHERE hostel_id = ? AND floor_type = 'standard' AND share_count = ?",
            ("migration-hostel", 2),
        ).fetchone()
        migrated_charge_count = connection.execute(
            "SELECT COUNT(*) FROM room_type_charges WHERE hostel_id = ? AND share_count = ?",
            ("migration-hostel", 2),
        ).fetchone()[0]
    assert hostel["ac_type"] == "mixed"
    assert hostel["address_ciphertext"] is None
    assert hostel["location_ciphertext"] is None
    assert hostel["owner_mobile_ciphertext"] is None
    assert floor["floor_type"] == "standard"
    assert floor["active"] == 1
    assert room["ac_type"] == "non_ac"
    assert charge["ac_type"] == "non_ac"
    assert charge["monthly_rent_paise"] == 900000
    assert migrated_charge_count == 4
    with database.read_connection() as connection:
        resident_columns = {row[1] for row in connection.execute("PRAGMA table_info(residents)").fetchall()}
        application_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(registration_applications)").fetchall()
        }
        migration = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 16").fetchone()
        roster_migration = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 17").fetchone()
        booking_migration = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 18").fetchone()
        tenant_migration = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 19").fetchone()
        floor_price_migration = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 20").fetchone()
        booking_columns = {row[1] for row in connection.execute("PRAGMA table_info(bookings)").fetchall()}
    assert "emergency_contact_relationship_ciphertext" in resident_columns
    assert "retention_purging_at" in resident_columns
    assert "emergency_contact_relationship_ciphertext" in application_columns
    assert "retention_purging_at" in application_columns
    assert migration
    assert "aadhaar_last4_only" in resident_columns
    assert roster_migration
    assert "source_ip_hash" in booking_columns
    assert booking_migration
    assert "owner_id" in resident_columns
    assert tenant_migration
    assert floor_price_migration


def test_dashboard_paginates_checkins_and_checkouts_separately(logged_in_client):
    client, _ = logged_in_client
    with database.transaction() as connection:
        for action, prefix in (("resident.checkin", "IN"), ("resident.checkout", "OUT")):
            for index in range(7):
                database.write_audit(
                    connection,
                    "admin-id",
                    action,
                    "resident",
                    f"{prefix}-{index}",
                    {"room_number": f"{prefix}-{index}", "hostel_name": "Test Hostel", "floor_number": 1},
                )

    checkin_page = client.get("/api/dashboard", params={"activity_type": "join", "activity_limit": 5}).json()
    checkout_page = client.get("/api/dashboard", params={"activity_type": "exit", "activity_limit": 5}).json()

    assert [item["room"] for item in checkin_page["activity"]] == [f"IN-{index}" for index in range(6, 1, -1)]
    assert [item["room"] for item in checkout_page["activity"]] == [f"OUT-{index}" for index in range(6, 1, -1)]
    assert all(item["type"] == "join" for item in checkin_page["activity"])
    assert all(item["type"] == "exit" for item in checkout_page["activity"])
    assert checkin_page["activity_pagination"] == {
        "type": "join",
        "limit": 5,
        "offset": 0,
        "total": 7,
        "has_previous": False,
        "has_next": True,
    }
    assert checkout_page["activity_pagination"]["has_next"] is True

    checkin_second_page = client.get(
        "/api/dashboard",
        params={"activity_type": "join", "activity_limit": 5, "activity_offset": 5},
    ).json()
    assert [item["room"] for item in checkin_second_page["activity"]] == ["IN-1", "IN-0"]
    assert checkin_second_page["activity_pagination"]["has_previous"] is True
    assert checkin_second_page["activity_pagination"]["has_next"] is False


def test_dashboard_and_resident_list_paginate_without_losing_aggregate_counts(logged_in_client):
    client, _ = logged_in_client
    active_count = 53
    unpaid_count = 0
    reminder_eligible_count = 0
    with database.transaction() as connection:
        for index in range(active_count):
            room_id = f"page-room-{index:02}"
            resident_id = f"page-resident-{index:02}"
            joining_date = (date(2026, 1, 1) + timedelta(days=index)).isoformat()
            payment_status = "unpaid" if index % 2 == 0 else "paid"
            whatsapp_opt_in = int(index % 3 == 0)
            amount_due_paise = 12_500 if payment_status == "unpaid" else 0
            unpaid_count += payment_status == "unpaid"
            reminder_eligible_count += payment_status == "unpaid" and bool(whatsapp_opt_in)
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, created_at) "
                "VALUES (?, ?, ?, 1, ?)",
                (room_id, "test-floor-1", f"P-{index:02}", joining_date),
            )
            connection.execute(
                "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, room_id, bed_number, "
                "joining_date, payment_due_date, payment_status, amount_due_paise, whatsapp_opt_in, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)",
                (
                    resident_id,
                    "admin-id",
                    encrypt_text(f"Page Resident {index:02}"),
                    encrypt_text(f"+91987654{index:04}"),
                    room_id,
                    joining_date,
                    "2026-02-01",
                    payment_status,
                    amount_due_paise,
                    whatsapp_opt_in,
                    "admin-id",
                    f"{joining_date}T00:00:00+00:00",
                ),
            )

    dashboard = client.get("/api/dashboard").json()
    assert len(dashboard["residents"]) == 50
    assert dashboard["resident_pagination"] == {
        "limit": 50,
        "offset": 0,
        "total": active_count,
        "has_previous": False,
        "has_next": True,
    }
    assert dashboard["summary"]["occupied"] == active_count
    assert dashboard["summary"]["paid_count"] == active_count - unpaid_count
    assert dashboard["summary"]["unpaid_count"] == unpaid_count
    assert dashboard["summary"]["outstanding_paise"] == unpaid_count * 12_500
    assert dashboard["summary"]["reminder_eligible_count"] == reminder_eligible_count
    assert dashboard["residents"][0]["id"] == "page-resident-52"
    assert dashboard["rooms"][0]["available_beds"] == 4

    second_page = client.get("/api/residents?offset=50").json()
    assert [resident["id"] for resident in second_page["residents"]] == [
        "page-resident-02",
        "page-resident-01",
        "page-resident-00",
    ]
    assert second_page["pagination"]["has_previous"] is True
    assert second_page["pagination"]["has_next"] is False
    clamped_page = client.get("/api/dashboard?resident_offset=500").json()["resident_pagination"]
    assert clamped_page["offset"] == 50
    assert client.get("/api/residents?limit=101").status_code == 422


def test_active_resident_search_filters_before_pagination(logged_in_client):
    client, _ = logged_in_client
    with database.transaction() as connection:
        for resident_id, name, mobile, bed_number, joining_date in (
            ("resident-older", "Asha Resident", "+919876543210", 1, "2026-01-01"),
            ("resident-newer", "Zed Resident", "+919876543211", 2, "2026-02-01"),
        ):
            connection.execute(
                "INSERT INTO residents (id, owner_id, name_ciphertext, mobile_ciphertext, room_id, bed_number, "
                "joining_date, payment_due_date, payment_status, amount_due_paise, whatsapp_opt_in, "
                "created_by, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'paid', 0, 0, ?, ?)",
                (
                    resident_id,
                    "admin-id",
                    encrypt_text(name),
                    encrypt_text(mobile),
                    "room-101",
                    bed_number,
                    joining_date,
                    "2026-03-01",
                    "admin-id",
                    f"{joining_date}T00:00:00+00:00",
                ),
            )

    unfiltered = client.get("/api/residents?limit=1").json()
    assert unfiltered["residents"][0]["id"] == "resident-newer"
    assert unfiltered["pagination"]["total"] == 2

    search = client.get("/api/residents", params={"limit": 1, "search": "asha resident"}).json()
    assert [resident["id"] for resident in search["residents"]] == ["resident-older"]
    assert search["pagination"] == {
        "limit": 1,
        "offset": 0,
        "total": 1,
        "has_previous": False,
        "has_next": False,
    }

    room_search = client.get("/api/residents", params={"limit": 1, "search": "101"}).json()
    assert room_search["pagination"]["total"] == 2
    assert room_search["pagination"]["has_next"] is True
    next_room_result = client.get(
        "/api/residents",
        params={"limit": 1, "offset": 1, "search": "101"},
    ).json()
    assert next_room_result["residents"][0]["id"] == "resident-older"

    mobile_search = client.get(
        "/api/residents",
        params={"limit": 1, "search": "3210"},
    ).json()
    assert [resident["id"] for resident in mobile_search["residents"]] == ["resident-older"]

    dashboard_search = client.get(
        "/api/dashboard",
        params={"resident_limit": 1, "resident_search": "asha"},
    ).json()
    assert [resident["id"] for resident in dashboard_search["residents"]] == ["resident-older"]
    assert dashboard_search["summary"]["occupied"] == 2


@pytest.mark.parametrize(
    "password",
    ["A1!abc", "lowercase1!", "UPPERCASE1!", "NoNumber!!", "NoSpecial1"],
)
def test_password_policy_requires_all_character_classes(password: str):
    assert password_policy_error(password) is not None


def test_password_policy_accepts_eight_character_mixed_password():
    assert password_policy_error("A1!bcdef") is None


def test_encryption_key_prefers_local_file_over_invalid_shell_value(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import app.setup as setup_module
    from dotenv import load_dotenv

    valid_key = Fernet.generate_key().decode("ascii")
    env_file = tmp_path / ".env"
    env_file.write_text(f"HOSTEL_ENCRYPTION_KEY={valid_key}\nHOSTEL_COOKIE_SECURE=false\n", encoding="utf-8")

    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", "not-a-valid-fernet-key")
    monkeypatch.setattr(setup_module, "ENV_FILE", env_file)
    load_dotenv(env_file, override=True)

    key = config.encryption_key()

    assert key == valid_key.encode("ascii")
    assert os.environ["HOSTEL_ENCRYPTION_KEY"] == valid_key


def test_private_blob_download_uses_read_write_token(monkeypatch: pytest.MonkeyPatch):
    key = Fernet.generate_key()
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", key.decode("ascii"))
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    encrypted_contents = Fernet(key).encrypt(PERSON_PNG)
    request_details: dict[str, object] = {}

    class BlobResponse:
        content = encrypted_contents

        def raise_for_status(self) -> None:
            return None

    def fake_get(url: str, headers: dict[str, str], timeout: int) -> BlobResponse:
        request_details.update({"url": url, "headers": headers, "timeout": timeout})
        return BlobResponse()

    monkeypatch.setattr(storage.httpx, "get", fake_get)

    assert storage.read_document("https://store.private.blob.vercel-storage.com/secure-file.enc") == PERSON_PNG
    assert request_details["headers"] == {"Authorization": "Bearer test-blob-token", "x-api-version": "7"}


def test_blob_backup_upload_has_private_access_and_expiry(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    request_details: dict[str, object] = {}

    class BlobResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"url": "https://store.private.blob.vercel-storage.com/backup.enc"}

    def fake_put(url: str, content: bytes, headers: dict[str, str], timeout: int) -> BlobResponse:
        request_details.update({"url": url, "content": content, "headers": headers, "timeout": timeout})
        return BlobResponse()

    monkeypatch.setattr(storage.httpx, "put", fake_put)

    storage.put_encrypted_blob("hostel-backups/backup.enc", b"encrypted", ttl_days=30)

    assert request_details["headers"]["x-vercel-blob-access"] == "private"
    assert request_details["headers"]["x-ttl-days"] == "30"
    assert request_details["headers"]["x-api-version"] == "13"
    with pytest.raises(ValueError, match="between 1 and 730"):
        storage.put_encrypted_blob("hostel-backups/backup.enc", b"encrypted", ttl_days=731)


def test_blob_upload_requires_private_access(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    request_details: dict[str, object] = {}

    class BlobResponse:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, str]:
            return {"url": "https://store.private.blob.vercel-storage.com/secure-file.enc"}

    def fake_put(url: str, content: bytes, headers: dict[str, str], timeout: int) -> BlobResponse:
        request_details.update({"url": url, "content": content, "headers": headers, "timeout": timeout})
        return BlobResponse()

    monkeypatch.setattr(storage.httpx, "put", fake_put)

    assert storage.put_encrypted_blob("resident-documents/secure-file.enc", b"encrypted") == (
        "https://store.private.blob.vercel-storage.com/secure-file.enc"
    )
    assert request_details["headers"]["x-vercel-blob-access"] == "private"
    with pytest.raises(ValueError):
        storage.validate_blob_url("https://store.blob.vercel-storage.com/public-file.enc")


def test_vercel_document_upload_fails_closed_without_persistent_storage(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, csrf = logged_in_client
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", True)
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")

    response = client.post(
        "/api/residents",
        data=resident_form(),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 503
    assert "Secure document storage is not configured" in response.json()["detail"]
    with database.read_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM residents").fetchone()[0] == 0
    assert list(config.DOCUMENTS_DIR.glob("*.enc")) == []


def test_vercel_document_storage_requires_blob_token(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", True)
    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://configured")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "")

    assert not storage.document_storage_ready()
    with pytest.raises(RuntimeError, match="private Vercel Blob"):
        save_encrypted_document(PERSON_PNG)


def test_postgres_backup_contains_all_tables_and_application_documents(monkeypatch: pytest.MonkeyPatch):
    table_rows = {table: [] for table in BACKUP_TABLES}
    resident_document = "https://store.private.blob.vercel-storage.com/resident.enc"
    application_photo = "https://store.private.blob.vercel-storage.com/application-photo.enc"
    application_id_photo = "https://store.private.blob.vercel-storage.com/application-id.enc"
    table_rows["documents"] = [{"id": "resident-document", "encrypted_path": resident_document}]
    table_rows["registration_applications"] = [
        {
            "id": "application-1",
            "person_photo_path": application_photo,
            "aadhaar_photo_path": application_id_photo,
        }
    ]
    encrypted_documents = {
        resident_document: b"encrypted-resident-document",
        application_photo: b"encrypted-application-photo",
        application_id_photo: b"encrypted-application-id",
    }
    stored_backups: dict[str, bytes] = {}

    class FakeConnection:
        def execute(self, query: str):
            table = query.rsplit(" ", 1)[-1]

            class FakeResult:
                def fetchall(self) -> list[dict[str, object]]:
                    return table_rows[table]

            return FakeResult()

    def fake_read(location: str) -> bytes:
        if location in stored_backups:
            return stored_backups[location]
        return encrypted_documents[location]

    def fake_put(pathname: str, encrypted_contents: bytes, ttl_days: int | None = None) -> str:
        assert ttl_days == backup_module.POSTGRES_BACKUP_TTL_DAYS
        backup_url = f"https://store.private.blob.vercel-storage.com/{pathname}"
        stored_backups[backup_url] = encrypted_contents
        return backup_url

    monkeypatch.setattr(backup_module.database, "transaction", lambda: nullcontext(object()))
    monkeypatch.setattr(backup_module.database, "read_connection", lambda: nullcontext(FakeConnection()))
    monkeypatch.setattr(backup_module.database, "write_audit", lambda *args, **kwargs: None)
    monkeypatch.setattr(backup_module, "read_encrypted_object", fake_read)
    monkeypatch.setattr(backup_module, "put_encrypted_blob", fake_put)

    backup_url = create_postgres_backup()
    encrypted_backup = stored_backups[backup_url]
    with zipfile.ZipFile(BytesIO(decrypt_bytes(encrypted_backup))) as archive:
        assert set(json.loads(archive.read("database.json"))) == set(BACKUP_TABLES)
        manifest = json.loads(archive.read("document-manifest.json"))
        assert set(manifest) == {resident_document, application_photo, application_id_photo}
        assert set(manifest.values()) <= set(archive.namelist())
        assert {archive.read(path) for path in manifest.values()} == set(encrypted_documents.values())
    declared_tables = set(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", database.SCHEMA))
    assert set(BACKUP_TABLES) == declared_tables


def test_vercel_startup_requires_persistent_storage_and_secrets(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", True)
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "")
    monkeypatch.setattr(config, "CRON_SECRET", "")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.delenv("HOSTEL_ENCRYPTION_KEY", raising=False)

    with pytest.raises(
        RuntimeError,
        match="DATABASE_URL, BLOB_READ_WRITE_TOKEN, HOSTEL_ENCRYPTION_KEY, CRON_SECRET, HOSTEL_COOKIE_SECURE=true",
    ):
        main_module.validate_vercel_configuration()


@pytest.mark.parametrize(
    ("database_url", "cron_secret", "expected_error"),
    [
        ("postgresql://configured", "too-short", "CRON_SECRET (at least 32 characters)"),
        ("sqlite:///tmp/hostel.sqlite3", "x" * 32, "DATABASE_URL (PostgreSQL URL)"),
    ],
)
def test_vercel_startup_rejects_weak_or_ephemeral_settings(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
    cron_secret: str,
    expected_error: str,
):
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", True)
    monkeypatch.setattr(config, "DATABASE_URL", database_url)
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    monkeypatch.setattr(config, "CRON_SECRET", cron_secret)
    monkeypatch.setattr(config, "COOKIE_SECURE", True)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    with pytest.raises(RuntimeError, match=re.escape(expected_error)):
        main_module.validate_vercel_configuration()


def test_content_security_policy_disallows_inline_scripts(logged_in_client):
    client, _ = logged_in_client

    response = client.get("/")

    script_policy = next(
        directive for directive in response.headers["Content-Security-Policy"].split(";")
        if directive.strip().startswith("script-src ")
    )
    assert "'unsafe-inline'" not in script_policy
    assert "tesseract.js@7.0.0/dist/" in script_policy
    assert "tesseract.js-core@7.0.0/" in script_policy


def test_scheduled_backup_requires_auth_and_persistent_postgres(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, _ = logged_in_client
    monkeypatch.setattr(config, "CRON_SECRET", "test-cron-secret")
    headers = {"Authorization": "Bearer test-cron-secret"}

    assert client.get("/api/cron/backup").status_code == 401
    assert client.get("/api/cron/backup", headers=headers).status_code == 503

    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://configured")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    monkeypatch.setattr(main_module, "create_backup", lambda: "https://private-backup-url")
    response = client.get("/api/cron/backup", headers=headers)

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_vercel_function_route_serves_frontend_shell():
    with TestClient(app) as client:
        response = client.get("/api/index")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Haven Hostel" in response.text


@pytest.mark.parametrize("invalid_kind", ["malformed", "mime_mismatch", "too_many_pixels"])
def test_resident_image_upload_rejects_invalid_images(logged_in_client, invalid_kind: str):
    client, csrf = logged_in_client
    if invalid_kind == "malformed":
        image = b"\x89PNG\r\n\x1a\nnot-an-image"
        filename, media_type = "person.png", "image/png"
    elif invalid_kind == "mime_mismatch":
        image = PERSON_PNG
        filename, media_type = "person.jpg", "image/jpeg"
    else:
        image = make_test_png((10, 20, 30), (4001, 3000))
        filename, media_type = "person.png", "image/png"

    response = client.post(
        "/api/residents",
        data=resident_form(),
        files={
            "person_photo": (filename, image, media_type),
            "aadhaar_photo": resident_uploads()["aadhaar_photo"],
        },
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 422
    with database.read_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM residents").fetchone()[0] == 0


def test_checked_out_residents_can_be_searched(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}

    checkin = client.post(
        "/api/residents",
        data=resident_form(name="Exited Search Guest"),
        files=resident_uploads(),
        headers=headers,
    )
    assert checkin.status_code == 201
    resident_id = checkin.json()["id"]

    assert client.post(f"/api/residents/{resident_id}/payment", headers=headers).status_code == 200
    checkout = client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    )
    assert checkout.status_code == 200

    found = client.get("/api/residents/checked-out?search=Exited%20Search")
    assert found.status_code == 200
    assert found.json()["pagination"]["total"] == 1
    assert found.json()["residents"][0]["id"] == resident_id
    assert found.json()["residents"][0]["name"] == "Exited Search Guest"
    assert found.json()["residents"][0]["checked_out_at"]

    mobile = found.json()["residents"][0]["mobile"]
    mobile_match = client.get("/api/residents/checked-out", params={"search": mobile[-4:]})
    assert mobile_match.status_code == 200
    assert mobile_match.json()["pagination"]["total"] == 1

    details = client.get(f"/api/residents/{resident_id}")
    assert details.status_code == 200
    assert details.json()["name"] == "Exited Search Guest"


def test_checkout_requires_settlement_records_refunds_and_lists_scheduled_exits(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    checkin = client.post(
        "/api/residents",
        data=resident_form(name="Settlement Guest"),
        files=resident_uploads(),
        headers=headers,
    )
    assert checkin.status_code == 201
    resident_id = checkin.json()["id"]

    direct_checkout = client.delete(f"/api/residents/{resident_id}", headers=headers)
    assert direct_checkout.status_code == 405

    unpaid_checkout = client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    )
    assert unpaid_checkout.status_code == 409
    assert client.get(f"/api/residents/{resident_id}").json()["checked_out_at"] is None

    assert client.post(f"/api/residents/{resident_id}/payment", headers=headers).status_code == 200
    planned_date = (date.today() + timedelta(days=1)).isoformat()
    scheduled = client.patch(
        f"/api/residents/{resident_id}/planned-checkout",
        json={"planned_checkout_date": planned_date},
        headers=headers,
    )
    assert scheduled.status_code == 200
    scheduled_exits = client.get("/api/scheduled-exits")
    assert scheduled_exits.status_code == 200
    assert scheduled_exits.json()["pagination"]["total"] == 1
    assert scheduled_exits.json()["residents"][0]["id"] == resident_id
    assert scheduled_exits.json()["residents"][0]["planned_checkout_date"] == planned_date

    too_large_refund = client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "1250.51", "settlement_confirmed": True},
        headers=headers,
    )
    assert too_large_refund.status_code == 422
    checkout = client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "150.25", "settlement_confirmed": True},
        headers=headers,
    )
    assert checkout.status_code == 200
    assert checkout.json()["refund_amount_paise"] == 15025
    assert client.get("/api/scheduled-exits").json()["pagination"]["total"] == 0

    details = client.get(f"/api/residents/{resident_id}")
    assert details.status_code == 200
    assert details.json()["net_received_paise"] == 110025
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["summary"]["received_this_month_paise"] == 110025
    refund_rows = [entry for entry in dashboard["payments"] if entry["entry_type"] == "refund"]
    assert len(refund_rows) == 1
    assert refund_rows[0]["amount_paise"] == -15025
    with database.read_connection() as connection:
        refund_entry = connection.execute(
            "SELECT entry_type, amount_paise, balance_delta_paise "
            "FROM resident_account_entries WHERE resident_ref = ? AND entry_type = 'refund'",
            (resident_id,),
        ).fetchone()
    assert tuple(refund_entry) == ("refund", 15025, 0)


def test_full_checkin_payment_checkout_and_encrypted_backup(logged_in_client, tmp_path: Path):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}

    assert client.get("/api/dashboard").status_code == 200
    assert client.post("/api/session/logout").status_code == 403
    missing_relationship = client.post(
        "/api/residents",
        data=resident_form(
            emergency_contact="91234 56789",
            emergency_contact_relationship="",
        ),
        files=resident_uploads(),
        headers=headers,
    )
    assert missing_relationship.status_code == 422
    aadhaar_pdf = b"%PDF-1.7\n% Manual resident Aadhaar test document\n"
    assert client.post(
        "/api/residents",
        data=resident_form(
            email="asha.resident@example.com",
            emergency_contact="91234 56789",
            emergency_contact_relationship="Parent",
            purpose_of_stay="Work",
            office_address="12 Example Road",
        ),
        files={
            "person_photo": ("person.png", PERSON_PNG, "image/png"),
            "aadhaar_photo": ("aadhaar.pdf", aadhaar_pdf, "application/pdf"),
        },
        headers=headers,
    ).status_code == 201

    dashboard = client.get("/api/dashboard").json()
    resident = dashboard["residents"][0]
    assert resident["room"] == "101"
    assert resident["hostel_name"] == "Test Hostel"
    assert resident["bed_number"] == 2
    assert resident["payment_due_date"] == "2026-02-28"
    assert resident["aadhaar_last4"] == "9012"
    assert "aadhaar" not in resident
    details = client.get(f"/api/residents/{resident['id']}")
    assert details.status_code == 200
    assert details.json()["aadhaar"] == "123456789012"
    assert details.json()["email"] == "asha.resident@example.com"
    assert "contact_email" not in resident
    assert "contact_email" not in details.json()
    assert resident["family_member_name"] == "Asha's Parent"
    assert resident["emergency_contact"] == "+919123456789"
    assert resident["emergency_contact_relationship"] == "Parent"
    assert resident["purpose_of_stay"] == "Work"
    assert resident["office_address"] == "12 Example Road"
    with database.read_connection() as connection:
        stored_resident = connection.execute(
            "SELECT contact_email_ciphertext, resident_email_ciphertext, resident_email_hash, family_member_name_ciphertext, "
            "emergency_contact_ciphertext, emergency_contact_relationship_ciphertext, "
            "purpose_of_stay_ciphertext, office_address_ciphertext "
            "FROM residents WHERE id = ?",
            (resident["id"],),
        ).fetchone()
    assert stored_resident["emergency_contact_ciphertext"] != "+919123456789"
    assert stored_resident["contact_email_ciphertext"] is None
    assert stored_resident["resident_email_ciphertext"] != "asha.resident@example.com"
    assert stored_resident["resident_email_hash"] == main_module._resident_email_hash("asha.resident@example.com")
    assert stored_resident["family_member_name_ciphertext"] != "Asha's Parent"
    assert stored_resident["emergency_contact_relationship_ciphertext"] != "Parent"
    assert stored_resident["purpose_of_stay_ciphertext"] != "Work"
    assert stored_resident["office_address_ciphertext"] != "12 Example Road"
    assert dashboard["summary"]["capacity"] == 4
    assert dashboard["summary"]["available"] == 3
    assert dashboard["summary"]["outstanding_paise"] == 125050
    assert dashboard["summary"]["paid_count"] == 0
    assert dashboard["summary"]["received_this_month_paise"] == 0
    assert [document["kind"] for document in resident["documents"]] == ["person_photo", "aadhaar_photo"]
    assert resident["documents"][1]["media_type"] == "application/pdf"

    planned_checkout_date = (date.today() + timedelta(days=30)).isoformat()
    planned_checkout = client.patch(
        f"/api/residents/{resident['id']}/planned-checkout",
        json={"planned_checkout_date": planned_checkout_date},
        headers=headers,
    )
    assert planned_checkout.status_code == 200
    planned_dashboard = client.get("/api/dashboard").json()
    planned_room = next(room for room in planned_dashboard["rooms"] if room["id"] == "room-101")
    assert planned_room["vacating"] == 1
    assert planned_room["beds"][1]["vacating"] is True
    assert planned_room["beds"][1]["occupied"] is True
    assert planned_dashboard["summary"]["available"] == 3
    assert planned_dashboard["residents"][0]["planned_checkout_date"] == planned_checkout_date
    assert client.patch(
        f"/api/residents/{resident['id']}/planned-checkout",
        json={"planned_checkout_date": "2020-01-01"},
        headers=headers,
    ).status_code == 422
    cancelled_checkout = client.patch(
        f"/api/residents/{resident['id']}/planned-checkout",
        json={"planned_checkout_date": None},
        headers=headers,
    )
    assert cancelled_checkout.status_code == 200
    assert client.get("/api/dashboard").json()["rooms"][0]["vacating"] == 0

    conflict = client.post(
        "/api/residents",
        data=resident_form(payment_status="paid", amount_due=""),
        files=resident_uploads(),
        headers=headers,
    )
    assert conflict.status_code == 409

    for document in resident["documents"]:
        download = client.get(document["url"])
        expected = PERSON_PNG if document["kind"] == "person_photo" else aadhaar_pdf
        assert download.status_code == 200
        assert download.content == expected
        if document["kind"] == "aadhaar_photo":
            assert download.headers["content-disposition"].endswith('.pdf"')
        encrypted_path = next(config.DOCUMENTS_DIR.glob("*.enc"))
        assert encrypted_path.read_bytes() != expected

    paid = client.post(f"/api/residents/{resident['id']}/payment", headers=headers)
    assert paid.status_code == 200
    paid_dashboard = client.get("/api/dashboard").json()
    paid_summary = paid_dashboard["summary"]
    assert paid_summary["outstanding_paise"] == 0
    assert paid_summary["paid_count"] == 1
    assert paid_summary["received_this_month_paise"] == 125050
    assert paid_dashboard["payments"] == [
        {
            "resident_id": resident["id"],
            "name": "Asha Resident",
            "payment_date": date.today().isoformat(),
            "room": "101",
            "bed_number": 2,
            "amount_paise": 125050,
            "entry_type": "payment",
            "hostel_name": "Test Hostel",
        }
    ]

    checkout = client.post(
        f"/api/residents/{resident['id']}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    )
    assert checkout.status_code == 200
    after_checkout = client.get("/api/dashboard").json()
    assert after_checkout["summary"]["occupied"] == 0
    assert after_checkout["summary"]["available"] == 4
    assert after_checkout["summary"]["paid_count"] == 0
    assert after_checkout["summary"]["received_this_month_paise"] == 125050


    assert next(room for room in after_checkout["rooms"] if room["id"] == "room-101")["beds"][1]["occupied"] is False
    assert next(room for room in after_checkout["rooms"] if room["id"] == "room-101")["beds"][1]["vacating"] is False

    audit = client.get("/api/audit").json()
    actions = {event["action"] for event in audit}
    assert {"resident.checkin", "payment.mark_paid", "resident.checkout", "document.download"} <= actions
    assert "123456789012" not in str(audit)

    with database.read_connection() as connection:
        database_bytes = config.DATABASE_PATH.read_bytes()
        stored_identifiers = connection.execute(
            "SELECT name_ciphertext, mobile_ciphertext, aadhaar_ciphertext FROM residents"
        ).fetchone()
    assert b"Asha Resident" not in database_bytes
    assert b"9876543210" not in database_bytes
    assert b"123456789012" not in database_bytes
    assert stored_identifiers["aadhaar_ciphertext"]

    backup_path = create_backup()
    encrypted_backup = backup_path.read_bytes()
    assert b"Asha Resident" not in encrypted_backup
    with zipfile.ZipFile(BytesIO(decrypt_bytes(encrypted_backup))) as archive:
        assert "hostel.sqlite3" in archive.namelist()
        assert len([name for name in archive.namelist() if name.startswith("documents/")]) == 2
        assert b"123456789012" not in archive.read("hostel.sqlite3")


def test_only_owner_can_download_resident_documents(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    created = client.post(
        "/api/residents",
        data=resident_form(),
        files=resident_uploads(),
        headers=headers,
    )
    assert created.status_code == 201
    resident = next(
        row for row in client.get("/api/dashboard").json()["residents"]
        if row["id"] == created.json()["id"]
    )
    document = resident["documents"][0]

    owner_download = client.get(document["url"])
    assert owner_download.status_code == 200
    assert owner_download.headers["content-disposition"].endswith('.png"')

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'warden', ?)",
            ("document-warden", "admin-id", "document-warden", hash_password("Warden-password1!"), "2026-01-01T00:00:00+00:00"),
        )
    warden_login = client.post(
        "/api/session",
        json={"username": "document-warden", "password": "Warden-password1!"},
    )
    assert warden_login.status_code == 200
    assert client.get(document["url"]).status_code == 403
    assert client.get(document["preview_url"]).status_code == 200


def test_aadhaar_pdf_upload_limit_is_10_mib():
    async def read_document(contents: bytes):
        upload = UploadFile(
            file=BytesIO(contents),
            filename="aadhaar.pdf",
            headers=Headers({"content-type": "application/pdf"}),
        )
        return await main_module.read_optional_aadhaar_document(upload, "Aadhaar document")

    max_bytes = 10 * 1024 * 1024
    valid_pdf = b"%PDF-1.7\n" + b"x" * (max_bytes - len(b"%PDF-1.7\n"))
    assert asyncio.run(read_document(valid_pdf)) == (valid_pdf, "application/pdf")

    with pytest.raises(HTTPException) as error:
        asyncio.run(read_document(valid_pdf + b"x"))
    assert error.value.status_code == 413


def test_add_resident_requires_only_checkin_essentials(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    essentials = {
        "name": "Minimal Check-in",
        "mobile": "9876543210",
        "room": "room-101",
        "bed_number": "1",
        "joining_date": "2026-02-01",
        "payment_status": "unpaid",
    }

    created = client.post("/api/residents", data=essentials, headers=headers)
    assert created.status_code == 201
    resident_id = created.json()["id"]
    details = client.get(f"/api/residents/{resident_id}").json()
    assert details["name"] == "Minimal Check-in"
    assert details["emergency_contact"] == ""
    assert details["aadhaar"] == ""
    assert details["purpose_of_stay"] == ""
    assert details["office_address"] == ""
    assert details["documents"] == []
    assert details["amount_due_paise"] == 0
    assert details["advance_amount_paise"] == 0
    assert details["refundable_amount_paise"] == 0

    for field in ("name", "mobile", "room", "bed_number", "joining_date", "payment_status"):
        missing_essential = dict(essentials)
        missing_essential.pop(field)
        response = client.post("/api/residents", data=missing_essential, headers=headers)
        assert response.status_code == 422, field


@pytest.mark.parametrize("blob_backed", [False, True])
def test_failed_resident_checkin_cleans_up_uploaded_documents(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
    blob_backed: bool,
):
    client, csrf = logged_in_client
    before = set(config.DOCUMENTS_DIR.glob("*.enc"))
    blob_paths = [
        "https://store.private.blob.vercel-storage.com/resident-documents/person.enc",
        "https://store.private.blob.vercel-storage.com/resident-documents/aadhaar.enc",
    ]
    deletion_requests: list[tuple[str, dict[str, object]]] = []

    def fake_blob_delete(url: str, **kwargs):
        deletion_requests.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request("POST", url))

    if blob_backed:
        monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
        upload_paths = iter(blob_paths)
        monkeypatch.setattr(main_module, "save_encrypted_document", lambda _contents: next(upload_paths))
        monkeypatch.setattr(storage.httpx, "post", fake_blob_delete)

    response = client.post(
        "/api/residents",
        data=resident_form(room="missing-room"),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 422
    if blob_backed:
        assert [request[1]["json"]["urls"][0] for request in deletion_requests] == blob_paths
        assert all(request[0] == f"{storage.BLOB_API}/delete" for request in deletion_requests)
    else:
        assert set(config.DOCUMENTS_DIR.glob("*.enc")) == before


def test_add_resident_saves_advance_and_refundable_amounts(logged_in_client):
    client, csrf = logged_in_client
    created = client.post(
        "/api/residents",
        data=resident_form(advance_amount="5000.25", refundable_amount="3000.75"),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201

    details = client.get(f"/api/residents/{created.json()['id']}").json()
    assert details["advance_amount_paise"] == 500025
    assert details["refundable_amount_paise"] == 300075

    invalid_amount = client.post(
        "/api/residents",
        data=resident_form(advance_amount="-1"),
        headers={"X-CSRF-Token": csrf},
    )
    assert invalid_amount.status_code == 422


def test_add_resident_validates_optional_details_when_provided(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    essentials = {
        "name": "Optional Detail Validation",
        "mobile": "9876543210",
        "room": "room-101",
        "bed_number": "1",
        "joining_date": "2026-02-01",
        "payment_status": "unpaid",
    }
    invalid_optional_details = (
        {"emergency_contact": "9123456789"},
        {"emergency_contact_relationship": "Parent"},
        {"aadhaar": "123"},
        {"purpose_of_stay": "Other"},
        {"purpose_other": "Internship"},
    )

    for optional_fields in invalid_optional_details:
        response = client.post(
            "/api/residents",
            data={**essentials, **optional_fields},
            headers=headers,
        )
        assert response.status_code == 422

    assert client.get("/api/dashboard").json()["summary"]["occupied"] == 0


def test_resident_profile_can_be_completed_securely_later(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    created = client.post(
        "/api/residents",
        data={
            "name": "Profile Completion",
            "mobile": "9876543210",
            "room": "room-101",
            "bed_number": "1",
            "joining_date": "2026-02-01",
            "payment_status": "paid",
        },
        headers=headers,
    )
    assert created.status_code == 201
    resident_id = created.json()["id"]

    with database.transaction() as connection:
        connection.execute(
            "UPDATE residents SET aadhaar_ciphertext = ?, aadhaar_last4_only = 1 WHERE id = ?",
            (encrypt_text("9012"), resident_id),
        )

    with database.transaction() as connection:
        legacy_guest_email = encrypt_text("guest@example.com")
        connection.execute(
            "UPDATE residents SET contact_email_ciphertext = ? WHERE id = ?",
            (legacy_guest_email, resident_id),
        )

    profile = {
        "family_member_name": "Asha Parent",
        "emergency_contact": "91234 56789",
        "emergency_contact_relationship": "Parent",
        "purpose_of_stay": "Other",
        "purpose_other": "Internship",
        "office_address": "12 Example Road",
    }
    invalid_pair = client.patch(
        f"/api/residents/{resident_id}/profile",
        json={**profile, "emergency_contact_relationship": ""},
        headers=headers,
    )
    assert invalid_pair.status_code == 422
    invalid_aadhaar = client.patch(
        f"/api/residents/{resident_id}/profile",
        json={**profile, "aadhaar": "123"},
        headers=headers,
    )
    assert invalid_aadhaar.status_code == 422
    invalid_contact_email = client.patch(
        f"/api/residents/{resident_id}/profile",
        json={**profile, "contact_email": "not-an-email"},
        headers=headers,
    )
    assert invalid_contact_email.status_code == 422

    saved = client.patch(
        f"/api/residents/{resident_id}/profile",
        json=profile,
        headers=headers,
    )
    assert saved.status_code == 200
    details = client.get(f"/api/residents/{resident_id}").json()
    assert "contact_email" not in details
    assert details["family_member_name"] == "Asha Parent"
    assert details["emergency_contact"] == "+919123456789"
    assert details["emergency_contact_relationship"] == "Parent"
    assert details["aadhaar_is_partial"] is True
    assert details["aadhaar_last4"] == "9012"
    assert details["aadhaar"] == ""
    assert details["purpose_of_stay"] == "Other: Internship"
    assert details["office_address"] == "12 Example Road"

    with database.read_connection() as connection:
        stored_profile = connection.execute(
            "SELECT contact_email_ciphertext, family_member_name_ciphertext, "
            "emergency_contact_ciphertext, emergency_contact_relationship_ciphertext, "
            "purpose_of_stay_ciphertext, office_address_ciphertext "
            "FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()
    assert stored_profile["emergency_contact_ciphertext"] != "+919123456789"
    assert stored_profile["contact_email_ciphertext"] == legacy_guest_email
    assert stored_profile["family_member_name_ciphertext"] != "Asha Parent"
    assert stored_profile["emergency_contact_relationship_ciphertext"] != "Parent"
    assert stored_profile["purpose_of_stay_ciphertext"] != "Other: Internship"
    assert stored_profile["office_address_ciphertext"] != "12 Example Road"

    full_aadhaar = client.patch(
        f"/api/residents/{resident_id}/profile",
        json={**profile, "aadhaar": "123456789012"},
        headers=headers,
    )
    assert full_aadhaar.status_code == 200
    updated = client.get(f"/api/residents/{resident_id}").json()
    assert updated["aadhaar"] == "123456789012"
    assert updated["aadhaar_is_partial"] is False
    audit = client.get("/api/audit").json()
    assert any(event["action"] == "resident.profile_update" for event in audit)
    assert "123456789012" not in str(audit)


def test_annual_report_settings_and_download_include_filterable_month_sheets(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    resident_response = client.post(
        "/api/residents",
        data=resident_form(),
        files=resident_uploads(),
        headers=headers,
    )
    assert resident_response.status_code == 201
    resident_id = resident_response.json()["id"]

    saved = client.put(
        "/api/hostels/test-hostel/monthly-report-settings",
        json={
            "email_recipients": "owner@example.com; finance@example.com",
            "whatsapp_number": "+919876543210",
        },
        headers=headers,
    )
    assert saved.status_code == 200
    settings = client.get("/api/monthly-reports/settings")
    assert settings.status_code == 200
    assert settings.json()["hostels"][0]["email_recipients"] == "owner@example.com, finance@example.com"
    assert settings.json()["hostels"][0]["whatsapp_number"] == "+919876543210"
    with database.read_connection() as connection:
        stored_settings = connection.execute(
            "SELECT email_recipients_ciphertext, whatsapp_number_ciphertext "
            "FROM monthly_report_settings WHERE hostel_id = ?",
            ("test-hostel",),
        ).fetchone()
    assert stored_settings["email_recipients_ciphertext"] != "owner@example.com, finance@example.com"
    assert stored_settings["whatsapp_number_ciphertext"] != "+919876543210"

    with database.transaction() as connection:
        assert main_module._record_resident_account_entry(
            connection,
            resident_id,
            "adjustment",
            987654,
            987654,
            date(2026, 12, 1),
            None,
            "Future-dated adjustment",
            idempotency_key="future-report-adjustment",
        )
    with database.read_connection() as connection:
        partial_report = main_module.build_annual_workbook(
            connection,
            "test-hostel",
            2026,
            through_month=3,
        )
    from openpyxl import load_workbook

    partial_workbook = load_workbook(BytesIO(partial_report), data_only=True)
    assert partial_workbook.sheetnames == ["Annual Summary", "Jan", "Feb", "Mar"]
    assert [partial_workbook["Annual Summary"].cell(row, 1).value for row in range(6, 9)] == [
        "January",
        "February",
        "March",
    ]
    assert all(
        cell.value != 9876.54
        for sheet in partial_workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
    )

    download = client.get("/api/hostels/test-hostel/reports/annual.xlsx?year=2026")
    assert download.status_code == 200
    assert download.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

    workbook = load_workbook(BytesIO(download.content), data_only=True)
    assert workbook.sheetnames == ["Annual Summary", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    january = workbook["Jan"]
    assert january.freeze_panes == "A8"
    assert january.auto_filter.ref == "A7:L8"
    assert january["A8"].value == "Asha Resident"
    assert january["B8"].value == "+919876543210"
    assert january["H8"].value == 1250.5


def test_monthly_rent_job_charges_due_residents_once_and_records_payment_ledger(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    with database.transaction() as connection:
        connection.execute("UPDATE rooms SET monthly_rent_paise = ? WHERE id = ?", (125050, "room-101"))
    created = client.post(
        "/api/residents",
        data=resident_form(monthly_rent="1250.50"),
        files=resident_uploads(),
        headers=headers,
    )
    assert created.status_code == 201
    resident_id = client.get("/api/dashboard").json()["residents"][0]["id"]
    assert client.post(f"/api/residents/{resident_id}/payment", headers=headers).status_code == 200
    today = date.today()
    with database.transaction() as connection:
        connection.execute("UPDATE rooms SET monthly_rent_paise = ? WHERE id = ?", (200000, "room-101"))
        connection.execute(
            "UPDATE residents SET next_rent_charge_date = ? WHERE id = ?",
            (today.isoformat(), resident_id),
        )

    first_run = main_module.post_due_monthly_rent(today)
    second_run = main_module.post_due_monthly_rent(today)
    assert first_run["charge_count"] == 1
    assert first_run["total_charged_paise"] == 200000
    assert second_run["charge_count"] == 0
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT payment_status, amount_due_paise, next_rent_charge_date FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()
        entries = connection.execute(
            "SELECT entry_type, amount_paise, balance_delta_paise FROM resident_account_entries "
            "WHERE resident_ref = ? ORDER BY effective_date, created_at",
            (resident_id,),
        ).fetchall()
    assert resident["payment_status"] == "unpaid"
    assert resident["amount_due_paise"] == 200000
    assert resident["next_rent_charge_date"] == main_module.add_one_month(today).isoformat()
    assert [(entry["entry_type"], entry["balance_delta_paise"]) for entry in entries] == [
        ("charge", 125050),
        ("payment", -125050),
        ("charge", 200000),
    ]


def test_negotiated_resident_rent_is_used_for_future_monthly_charges(logged_in_client):
    client, csrf = logged_in_client
    with database.transaction() as connection:
        connection.execute("UPDATE rooms SET monthly_rent_paise = ? WHERE id = ?", (750000, "room-101"))

    created = client.post(
        "/api/residents",
        data=resident_form(payment_status="paid", amount_due="", monthly_rent="6500"),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201
    resident_id = client.get("/api/dashboard").json()["residents"][0]["id"]
    resident_data = client.get(f"/api/residents/{resident_id}").json()
    assert resident_data["monthly_rent_paise"] == 650000

    today = date.today()
    with database.transaction() as connection:
        connection.execute("UPDATE rooms SET monthly_rent_paise = ? WHERE id = ?", (800000, "room-101"))
        connection.execute(
            "UPDATE residents SET next_rent_charge_date = ? WHERE id = ?",
            (today.isoformat(), resident_id),
        )

    result = main_module.post_due_monthly_rent(today)
    assert result["charge_count"] == 1
    assert result["total_charged_paise"] == 650000
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT amount_due_paise, monthly_rent_paise FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()
    assert resident["monthly_rent_paise"] == 650000
    assert resident["amount_due_paise"] == 650000


def test_existing_residents_begin_rent_charges_at_next_future_due_date(logged_in_client):
    client, csrf = logged_in_client
    today = date.today()
    joining_date = today - timedelta(days=180)
    created = client.post(
        "/api/residents",
        data=resident_form(joining_date=joining_date.isoformat()),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 201
    resident_id = client.get("/api/dashboard").json()["residents"][0]["id"]
    with database.transaction() as connection:
        connection.execute("DELETE FROM resident_account_entries WHERE resident_ref = ?", (resident_id,))
        connection.execute("UPDATE residents SET next_rent_charge_date = NULL WHERE id = ?", (resident_id,))
        connection.execute("DELETE FROM schema_migrations WHERE version = 22")

    database.initialize_database()
    with database.read_connection() as connection:
        resident = connection.execute(
            "SELECT next_rent_charge_date FROM residents WHERE id = ?", (resident_id,)
        ).fetchone()
        entry_count = connection.execute(
            "SELECT COUNT(*) FROM resident_account_entries WHERE resident_ref = ?", (resident_id,)
        ).fetchone()[0]
    assert resident["next_rent_charge_date"] > today.isoformat()
    assert entry_count >= 1
    assert main_module.post_due_monthly_rent(today)["charge_count"] == 0


def test_monthly_report_delivery_sends_both_channels_once(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    response = client.put(
        "/api/hostels/test-hostel/monthly-report-settings",
        json={
            "email_recipients": "owner@example.com",
            "whatsapp_number": "+919876543210",
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    sent = []

    def fake_email(email_addresses, hostel_name, report_year, attachment):
        sent.append(("email", email_addresses, report_year, attachment))

    async def fake_whatsapp(number, hostel_name, report_year, report_month, attachment):
        sent.append(("whatsapp", number, report_year, report_month, attachment))

    monkeypatch.setattr(main_module, "_send_monthly_report_email", fake_email)
    monkeypatch.setattr(main_module, "_send_monthly_report_whatsapp", fake_whatsapp)
    report_date = date(2026, 2, 1)
    first = asyncio.run(main_module.dispatch_monthly_reports(report_date))
    duplicate = asyncio.run(main_module.dispatch_monthly_reports(report_date))

    assert first["sent_count"] == 2
    assert duplicate["skipped_count"] == 2
    assert [item[0] for item in sent] == ["email", "whatsapp"]
    assert sent[0][1] == ["owner@example.com"]
    assert sent[1][1] == "+919876543210"
    latest = client.get("/api/monthly-reports/settings").json()["latest_deliveries"]
    assert {item["channel"]: item["status"] for item in latest} == {
        "email": "sent",
        "whatsapp": "sent",
    }


def test_monthly_report_email_attaches_the_excel_workbook(monkeypatch: pytest.MonkeyPatch):
    sent_messages = []

    class FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def send_message(self, message):
            sent_messages.append(message)

    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PORT", 465)
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "reports@example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_USE_SSL", True)
    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "")
    monkeypatch.setattr("app.main.smtplib.SMTP_SSL", FakeSMTP)
    workbook_bytes = b"example-xlsx"

    main_module._send_monthly_report_email(
        ["owner@example.com"], "Test Hostel", 2026, workbook_bytes
    )

    assert len(sent_messages) == 1
    message = sent_messages[0]
    assert message["To"] == "owner@example.com"
    attachment = message.iter_attachments().__next__()
    assert attachment.get_filename() == "Test Hostel Hostel Report - 2026.xlsx"
    assert attachment.get_payload(decode=True) == workbook_bytes


def test_monthly_report_whatsapp_uploads_document_and_uses_template(monkeypatch: pytest.MonkeyPatch):
    requests = []

    class FakeResponse:
        def __init__(self, media_response=False):
            self.media_response = media_response

        def raise_for_status(self):
            return None

        def json(self):
            return {"id": "uploaded-media-id"} if self.media_response else {"messages": [{}]}

    class FakeHTTPClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, url, **kwargs):
            requests.append((url, kwargs))
            return FakeResponse(media_response=url.endswith("/media"))

    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_MONTHLY_REPORT_TEMPLATE", "monthly_report")
    monkeypatch.setattr(config, "WHATSAPP_MONTHLY_REPORT_LANGUAGE", "en_US")
    monkeypatch.setattr(main_module.httpx, "AsyncClient", FakeHTTPClient)

    asyncio.run(
        main_module._send_monthly_report_whatsapp(
            "+919876543210", "Test Hostel", 2026, 1, b"example-xlsx"
        )
    )

    assert requests[0][0].endswith("/test-phone-id/media")
    uploaded_file = requests[0][1]["files"]["file"]
    assert uploaded_file[1] == b"example-xlsx"
    assert requests[0][1]["data"]["type"] == main_module.REPORT_MIME_TYPE
    message = requests[1][1]["json"]
    assert message["to"] == "919876543210"
    assert message["template"]["name"] == "monthly_report"
    assert message["template"]["language"]["code"] == "en_US"
    assert message["template"]["components"][0]["parameters"][0]["document"]["id"] == "uploaded-media-id"


def test_monthly_report_cron_requires_authorization(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(config, "CRON_SECRET", "test-cron-secret")

    async def fake_dispatch():
        return {"status": "ok", "sent_count": 0, "failed_count": 0, "skipped_count": 0}

    monkeypatch.setattr(main_module, "dispatch_monthly_reports", fake_dispatch)

    assert client.get("/api/cron/monthly-reports").status_code == 401
    response = client.get(
        "/api/cron/monthly-reports",
        headers={"Authorization": "Bearer test-cron-secret"},
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_roster_import_is_atomic_repeatable_and_keeps_contacts_and_payment_date(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    payload = {
        "hostel_id": "test-hostel",
        "rows": [
            {
                "name": "Existing Resident One",
                "room_number": "101",
                "mobile": "9876543210",
                "payment_due_date": "2026-03-15",
                "emergency_contact": "9123456780",
                "whatsapp_opt_in": True,
            },
            {
                "name": "Existing Resident Two",
                "room_number": "101",
                "mobile": "9876543212",
                "payment_due_date": "2026-03-16",
                "emergency_contact": "9123456781",
            },
        ],
    }

    missing_csrf = client.post("/api/residents/roster-import", json=payload)
    assert missing_csrf.status_code == 403
    imported = client.post("/api/residents/roster-import", json=payload, headers=headers)
    assert imported.status_code == 201
    assert [row["bed_number"] for row in imported.json()["assignments"]] == [1, 2]
    resident_id = imported.json()["assignments"][0]["id"]
    second_resident_id = imported.json()["assignments"][1]["id"]

    dashboard = client.get("/api/dashboard").json()
    resident = next(item for item in dashboard["residents"] if item["id"] == resident_id)
    second_resident = next(item for item in dashboard["residents"] if item["id"] == second_resident_id)
    assert resident["emergency_contact"] == "+919123456780"
    assert resident["payment_due_date"] == "2026-03-15"
    assert resident["joining_date"] == date.today().isoformat()
    assert resident["payment_status"] == "unpaid"
    assert resident["amount_due_paise"] == 0
    assert resident["whatsapp_opt_in"] is True
    assert second_resident["whatsapp_opt_in"] is False
    assert resident["documents"] == []
    details = client.get(f"/api/residents/{resident_id}").json()
    assert details["emergency_contact"] == "+919123456780"

    with database.read_connection() as connection:
        stored = connection.execute(
            "SELECT emergency_contact_ciphertext, aadhaar_ciphertext FROM residents WHERE id = ?",
            (resident_id,),
        ).fetchone()
        marker = connection.execute(
            "SELECT imported_count FROM resident_roster_imports WHERE hostel_id = ?",
            ("test-hostel",),
        ).fetchone()
        audit = connection.execute(
            "SELECT details_json FROM audit_log WHERE action = 'resident.roster_import' AND entity_id = ?",
            ("test-hostel",),
        ).fetchone()
        consent_audit = connection.execute(
            "SELECT details_json FROM audit_log "
            "WHERE action = 'resident.whatsapp_consent' AND entity_id = ?",
            (resident_id,),
        ).fetchone()
    assert decrypt_text(stored["emergency_contact_ciphertext"]) == "+919123456780"
    assert stored["aadhaar_ciphertext"] is None
    assert marker["imported_count"] == 2
    assert audit and "9123456780" not in audit["details_json"]
    assert consent_audit and json.loads(consent_audit["details_json"])["enabled"] is True

    updated_balance = client.patch(
        f"/api/residents/{resident_id}/payment",
        json={"amount_due": 2500},
        headers=headers,
    )
    assert updated_balance.status_code == 200
    assert updated_balance.json()["amount_due_paise"] == 250000

    retry = client.post("/api/residents/roster-import", json=payload, headers=headers)
    assert retry.status_code == 422
    assert "mobile number is already assigned" in retry.json()["detail"]

    next_batch = client.post(
        "/api/residents/roster-import",
        json={
            "hostel_id": "test-hostel",
            "rows": [
                {
                    "name": "Existing Resident Three",
                    "room_number": "101",
                    "mobile": "9876543214",
                    "payment_due_date": "2026-03-17",
                }
            ],
        },
        headers=headers,
    )
    assert next_batch.status_code == 201
    assert next_batch.json()["assignments"][0]["bed_number"] == 3
    with database.read_connection() as connection:
        batch_count = connection.execute(
            "SELECT COUNT(*) FROM resident_roster_imports WHERE hostel_id = ?", ("test-hostel",)
        ).fetchone()[0]
    assert batch_count == 2

    uploaded = client.post(
        f"/api/residents/{resident_id}/documents",
        data={"kind": "person_photo"},
        files={"document": ("person.png", PERSON_PNG, "image/png")},
        headers=headers,
    )
    assert uploaded.status_code == 201
    assert client.get(f"/api/residents/{resident_id}").json()["documents"][0]["kind"] == "person_photo"


def test_roster_import_allows_missing_emergency_contact(logged_in_client):
    client, csrf = logged_in_client
    response = client.post(
        "/api/residents/roster-import",
        json={
            "hostel_id": "test-hostel",
            "rows": [
                {
                    "name": "Roster Resident",
                    "room_number": "101",
                    "mobile": "9876543210",
                    "payment_due_date": date.today().isoformat(),
                }
            ],
        },
        headers={"X-CSRF-Token": csrf},
    )

    assert response.status_code == 201
    resident_id = response.json()["assignments"][0]["id"]
    resident = next(
        item for item in client.get("/api/dashboard").json()["residents"] if item["id"] == resident_id
    )
    assert resident["emergency_contact"] == ""
    assert resident["whatsapp_opt_in"] is False
    with database.read_connection() as connection:
        stored = connection.execute(
            "SELECT emergency_contact_ciphertext FROM residents WHERE id = ?", (resident_id,)
        ).fetchone()
    assert stored["emergency_contact_ciphertext"] is None


def test_roster_import_migration_allows_multiple_batches(logged_in_client):
    client, _ = logged_in_client
    with sqlite3.connect(config.DATABASE_PATH) as connection:
        connection.execute("DROP TABLE resident_roster_imports")
        connection.execute(
            "CREATE TABLE resident_roster_imports ("
            "id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL UNIQUE REFERENCES hostels(id), "
            "imported_by TEXT NOT NULL REFERENCES staff(id), imported_at TEXT NOT NULL, "
            "imported_count INTEGER NOT NULL CHECK (imported_count > 0))"
        )
        connection.execute("DELETE FROM schema_migrations WHERE version = 21")

    database.initialize_database()
    with database.transaction() as connection:
        for import_id in ("batch-one", "batch-two"):
            connection.execute(
                "INSERT INTO resident_roster_imports "
                "(id, hostel_id, imported_by, imported_at, imported_count) VALUES (?, ?, ?, ?, ?)",
                (import_id, "test-hostel", "admin-id", "2026-12-08T00:00:00+00:00", 1),
            )
    with database.read_connection() as connection:
        batch_count = connection.execute(
            "SELECT COUNT(*) FROM resident_roster_imports WHERE hostel_id = ?", ("test-hostel",)
        ).fetchone()[0]
    assert batch_count == 2
    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    hostel = next(item for item in dashboard.json()["hostels"] if item["id"] == "test-hostel")
    assert hostel["roster_import_count"] == 2


def test_roster_import_rejects_duplicate_capacity_cross_owner_and_full_aadhaar(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    rows = [
        {
            "name": f"Resident {index}",
            "room_number": "101",
            "mobile": f"98765432{index:02d}",
            "payment_due_date": "2026-03-15",
            "emergency_contact": f"91234567{index:02d}",
        }
        for index in range(6)
    ]
    rows[1]["mobile"] = rows[0]["mobile"]
    response = client.post(
        "/api/residents/roster-import",
        json={"hostel_id": "test-hostel", "rows": rows},
        headers=headers,
    )
    assert response.status_code == 422
    assert "mobile number is already assigned" in response.json()["detail"]
    assert "no unoccupied beds" in response.json()["detail"]
    with database.read_connection() as connection:
        assert connection.execute("SELECT COUNT(*) FROM residents").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM resident_roster_imports").fetchone()[0] == 0

    full_aadhaar = {
        "hostel_id": "test-hostel",
        "rows": [{
            "name": "Resident",
            "room_number": "101",
            "mobile": "9876543210",
            "payment_due_date": "2026-03-15",
            "emergency_contact": "9123456780",
            "aadhaar": "123456789012",
        }],
    }
    assert client.post("/api/residents/roster-import", json=full_aadhaar, headers=headers).status_code == 422

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', ?)",
            ("other-owner", "other-owner", "other-owner", hash_password("Other-owner-password1!"), "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("other-hostel", "other-owner", "Other Hostel", "other-owner", "2026-01-01T00:00:00+00:00"),
        )
    cross_owner = client.post(
        "/api/residents/roster-import",
        json={"hostel_id": "other-hostel", "rows": [rows[0]]},
        headers=headers,
    )
    assert cross_owner.status_code == 404


def enable_registration_whatsapp(monkeypatch: pytest.MonkeyPatch, sender=None):
    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_REGISTRATION_TEMPLATE", "registration_invite")
    monkeypatch.setattr(config, "WHATSAPP_REGISTRATION_LANGUAGE", "en")

    async def fake_send(*_args):
        return None

    monkeypatch.setattr(main_module, "_send_whatsapp_template_message", sender or fake_send)


def test_registration_invite_requires_recipient_consent_and_approved_template(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    enable_registration_whatsapp(monkeypatch)
    monkeypatch.setattr(config, "WHATSAPP_REGISTRATION_TEMPLATE", "")
    payload = {
        "hostel_id": "test-hostel",
        "whatsapp_number": "9876543210",
        "whatsapp_consent": True,
    }
    missing_template = client.post("/api/registration-invites", json=payload, headers=headers)
    assert missing_template.status_code == 503
    assert "approved WhatsApp registration template" in missing_template.json()["detail"]
    missing_template_workspace = client.get("/api/registration-workspace").json()
    assert missing_template_workspace["whatsapp_ready"] is False
    assert "WHATSAPP_REGISTRATION_TEMPLATE" in missing_template_workspace["whatsapp_configuration_message"]

    monkeypatch.setattr(config, "WHATSAPP_REGISTRATION_TEMPLATE", "registration_invite")
    payload["whatsapp_consent"] = False
    missing_consent = client.post("/api/registration-invites", json=payload, headers=headers)
    assert missing_consent.status_code == 422
    assert "joiner agreed" in missing_consent.json()["detail"]


def test_registration_invite_keeps_link_when_whatsapp_send_fails(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    async def fail_send(*_args):
        raise httpx.ConnectError("WhatsApp unavailable")

    enable_registration_whatsapp(monkeypatch, fail_send)
    client, csrf = logged_in_client
    response = client.post(
        "/api/registration-invites",
        json={
            "hostel_id": "test-hostel",
            "whatsapp_number": "9876543210",
            "whatsapp_consent": True,
        },
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201
    assert response.json()["whatsapp_status"] == "failed"
    assert "ConnectError" in response.json()["whatsapp_error"]
    assert client.get(response.json()["path"]).status_code == 200


def test_joiner_registration_invite_review_and_approval(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(main_module, "PUBLIC_REGISTRATION_SUBMIT_RATE_LIMIT", 50)
    request_started_at = datetime.now(timezone.utc)
    sent_messages = []

    async def fake_send(to: str, template_name: str, language: str, parameters: list[str]) -> None:
        sent_messages.append((to, template_name, language, parameters))

    enable_registration_whatsapp(monkeypatch, fake_send)
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    invite = client.post(
        "/api/registration-invites",
        json={
            "hostel_id": "test-hostel",
            "whatsapp_number": "9876543210",
            "whatsapp_consent": True,
        },
        headers=headers,
    )
    assert invite.status_code == 201
    assert invite.json()["whatsapp_status"] == "submitted"
    expires_at = datetime.fromisoformat(invite.json()["expires_at"])
    assert timedelta(minutes=9, seconds=59) <= expires_at - request_started_at <= timedelta(minutes=10, seconds=1)
    assert sent_messages == [
        (
            "919876543210",
            "registration_invite",
            "en",
            ["Test Hostel", f"{main_module.PUBLIC_SITE_URL}{invite.json()['path']}"],
        )
    ]
    token = invite.json()["path"].split("/")[-1]
    registration_page = client.get(invite.json()["path"])
    assert registration_page.status_code == 200
    assert 'data-photo-preview-for="guest-photo"' in registration_page.text
    assert 'data-upload-size-warning-for="guest-photo" role="alert" hidden' in registration_page.text
    assert 'data-upload-size-warning-for="aadhaar-photo" role="alert" hidden' in registration_page.text
    assert 'name="contact_email"' not in registration_page.text
    assert "Guest email" not in registration_page.text
    assert 'name="family_member_name"' in registration_page.text
    assert 'name="emergency_contact"' in registration_page.text
    assert 'name="emergency_contact_relationship"' in registration_page.text
    assert '<select id="guest-emergency-relationship" name="emergency_contact_relationship">' in registration_page.text
    assert 'name="purpose_of_stay"' in registration_page.text
    assert 'name="purpose_other"' in registration_page.text
    assert 'name="office_address"' in registration_page.text
    assert "Workplace/college address" in registration_page.text
    assert 'name="emergency_contact" type="tel" inputmode="tel" autocomplete="tel" maxlength="20" placeholder="10-digit Indian number" required' in registration_page.text
    assert 'name="aadhaar" type="password" inputmode="numeric" pattern="[0-9 ]{12,14}" maxlength="14" autocomplete="off" required' in registration_page.text
    assert 'name="purpose_of_stay" required' in registration_page.text
    assert 'name="office_address" maxlength="300" autocomplete="street-address" placeholder="Workplace or college address" required' in registration_page.text
    assert 'name="aadhaar_photo" type="file" accept="application/pdf,image/jpeg,image/png,image/webp" required' in registration_page.text
    assert registration_page.text.count("up to 10 MB.") == 2
    assert 'src="/static/vendor/browser-image-compression-2.0.2.js"' in registration_page.text
    assert 'src="/static/vendor/ssim-5.0.1.js"' in registration_page.text
    assert 'src="/static/image-compression.js"' in registration_page.text
    assert 'src="/static/registration.js?v=20261216-adaptive-image-compression"' in registration_page.text
    assert "Encrypted backups may retain older copies." in registration_page.text
    assert "<details class=" in registration_page.text
    assert 'id="registration-terms-content"' in registration_page.text
    assert 'name="terms_accepted" type="checkbox" value="true" required' in registration_page.text
    default_terms = client.get(f"/api/join/{token}").json()
    assert default_terms["hostel_name"] == "Test Hostel"
    assert default_terms["terms_version"] == "hostel-rules-v1"
    assert default_terms["terms_text"].count("\n") >= 19
    custom_terms_text = "Quiet hours are 10:00 p.m. to 6:00 a.m.\nGuests must be approved by management."
    custom_terms_response = client.put(
        "/api/hostels/test-hostel/terms",
        headers=headers,
        json={"terms_text": custom_terms_text},
    )
    assert custom_terms_response.status_code == 200
    assert custom_terms_response.json()["terms_version"] == "hostel-rules-v2"
    current_terms = client.get(f"/api/join/{token}").json()
    assert current_terms["terms_text"] == custom_terms_text
    assert current_terms["terms_version"] == "hostel-rules-v2"

    required_registration_data = {
        "name": "New Joiner",
        "mobile": "9876543210",
        "contact_email": "guest@example.com",
        "family_member_name": "Asha Parent",
        "emergency_contact": "91234 56789",
        "emergency_contact_relationship": "Parent",
        "aadhaar": "123456789012",
        "purpose_of_stay": "Work",
        "office_address": "45 College Road",
        "consent": "true",
        "terms_accepted": "true",
        "terms_version": "hostel-rules-v2",
    }
    registration_files = {
        "person_photo": ("person.png", PERSON_PNG, "image/png"),
        "aadhaar_photo": ("aadhaar.png", PERSON_PNG, "image/png"),
    }
    for required_field in (
        "family_member_name",
        "emergency_contact",
        "emergency_contact_relationship",
        "aadhaar",
        "purpose_of_stay",
        "office_address",
    ):
        missing_required_field = dict(required_registration_data)
        missing_required_field.pop(required_field)
        response = client.post(
            f"/api/join/{token}",
            data=missing_required_field,
            files=registration_files,
        )
        assert response.status_code == 422, required_field

        blank_required_field = dict(required_registration_data)
        blank_required_field[required_field] = " "
        response = client.post(
            f"/api/join/{token}",
            data=blank_required_field,
            files=registration_files,
        )
        assert response.status_code == 422, required_field

    missing_photo = client.post(
        f"/api/join/{token}",
        data=required_registration_data,
        files={"aadhaar_photo": registration_files["aadhaar_photo"]},
    )
    assert missing_photo.status_code == 422

    missing_aadhaar_photo = client.post(
        f"/api/join/{token}",
        data=required_registration_data,
        files={"person_photo": registration_files["person_photo"]},
    )
    assert missing_aadhaar_photo.status_code == 422

    missing_terms_acceptance = client.post(
        f"/api/join/{token}",
        data={key: value for key, value in required_registration_data.items() if key != "terms_accepted"},
        files=registration_files,
    )
    assert missing_terms_acceptance.status_code == 422

    outdated_terms = client.post(
        f"/api/join/{token}",
        data={**required_registration_data, "terms_version": "old-version"},
        files=registration_files,
    )
    assert outdated_terms.status_code == 409

    incomplete_aadhaar = dict(required_registration_data)
    incomplete_aadhaar["aadhaar"] = "1234"
    assert client.post(
        f"/api/join/{token}",
        data=incomplete_aadhaar,
        files=registration_files,
    ).status_code == 422

    missing_other_details = client.post(
        f"/api/join/{token}",
        data={**required_registration_data, "purpose_of_stay": "Other"},
        files=registration_files,
    )
    assert missing_other_details.status_code == 422

    pdf_registration_files = dict(registration_files)
    aadhaar_pdf = b"%PDF-1.4\n% Haven Hostel test document\n"
    pdf_registration_files["aadhaar_photo"] = ("aadhaar.pdf", aadhaar_pdf, "application/pdf")
    save_barrier = Barrier(2)
    original_save_document = main_module.save_encrypted_document

    def save_document_concurrently(contents: bytes) -> str:
        save_barrier.wait(timeout=5)
        return original_save_document(contents)

    monkeypatch.setattr(main_module, "save_encrypted_document", save_document_concurrently)
    submitted = client.post(
        f"/api/join/{token}",
        data={
            "name": "New Joiner",
            "mobile": "98765 43210",
            "contact_email": " Guest@Example.com ",
            "family_member_name": "Asha Parent",
            "emergency_contact": "91234 56789",
            "emergency_contact_relationship": "Parent",
            "aadhaar": "123456789012",
            "purpose_of_stay": "Other",
            "purpose_other": "Volunteer work",
            "office_address": "45 College Road",
            "consent": "true",
            "terms_accepted": "true",
            "terms_version": "hostel-rules-v2",
        },
        files=pdf_registration_files,
    )
    assert submitted.status_code == 201
    assert client.post(
        f"/api/join/{token}",
        data=required_registration_data,
        files=registration_files,
    ).status_code == 410

    workspace = client.get("/api/registration-workspace").json()
    application = workspace["applications"][0]
    assert application["name"] == "New Joiner"
    assert application["mobile"] == "+919876543210"
    assert "contact_email" not in application
    assert application["family_member_name"] == "Asha Parent"
    assert application["emergency_contact"] == "+919123456789"
    assert application["emergency_contact_relationship"] == "Parent"
    assert application["purpose_of_stay"] == "Other: Volunteer work"
    assert application["office_address"] == "45 College Road"
    assert application["aadhaar_last4"] == "9012"
    assert application["whatsapp_opt_in"] is False
    assert application["terms_accepted_at"]
    assert application["terms_version"] == "hostel-rules-v2"
    assert {document["kind"] for document in application["documents"]} == {"person_photo", "aadhaar_photo"}
    assert application["documents"][0]["kind"] == "person_photo"
    assert application["documents"][1]["media_type"] == "application/pdf"
    application_preview = client.get(application["documents"][0]["preview_url"])
    assert application_preview.status_code == 200
    assert application_preview.content == PERSON_PNG
    assert application_preview.headers["content-disposition"].startswith("inline")
    assert application_preview.headers["cache-control"] == "no-store"
    assert client.get(application["documents"][1]["preview_url"]).status_code == 415
    application_download = client.get(application["documents"][1]["url"])
    assert application_download.status_code == 200
    assert application_download.content == aadhaar_pdf
    assert application_download.headers["content-disposition"].endswith('.pdf"')
    with database.read_connection() as connection:
        stored_application = connection.execute(
            "SELECT name_ciphertext, mobile_ciphertext, contact_email_ciphertext, "
            "family_member_name_ciphertext, emergency_contact_ciphertext, "
            "emergency_contact_relationship_ciphertext, aadhaar_ciphertext, "
            "purpose_of_stay_ciphertext, office_address_ciphertext, terms_accepted_at, terms_version, "
            "terms_accepted_text "
            "FROM registration_applications WHERE id = ?",
            (application["id"],),
        ).fetchone()
    assert stored_application["name_ciphertext"] != "New Joiner"
    assert stored_application["mobile_ciphertext"] != "+919876543210"
    assert stored_application["contact_email_ciphertext"] is None
    assert stored_application["family_member_name_ciphertext"] != "Asha Parent"
    assert stored_application["emergency_contact_ciphertext"] != "+919123456789"
    assert stored_application["emergency_contact_relationship_ciphertext"] != "Parent"
    assert stored_application["aadhaar_ciphertext"] != "123456789012"
    assert stored_application["purpose_of_stay_ciphertext"] != "Other: Volunteer work"
    assert stored_application["office_address_ciphertext"] != "45 College Road"
    assert stored_application["terms_accepted_at"] == application["terms_accepted_at"]
    assert stored_application["terms_version"] == "hostel-rules-v2"
    assert stored_application["terms_accepted_text"] == custom_terms_text

    legacy_guest_email = encrypt_text("guest@example.com")
    with database.transaction() as connection:
        connection.execute(
            "UPDATE registration_applications SET contact_email_ciphertext = ? WHERE id = ?",
            (legacy_guest_email, application["id"]),
        )

    approval_payload = {
        "bed_number": 3,
        "joining_date": "2026-11-13",
        "payment_status": "paid",
        "monthly_rent": 7000,
        "advance_amount": 15000.25,
        "refundable_amount": 10000.25,
    }
    invalid_approval = client.post(
        f"/api/registration-applications/{application['id']}/approve",
        json={**approval_payload, "room_id": "not-this-hostel"},
        headers=headers,
    )
    assert invalid_approval.status_code == 422
    assert len(client.get("/api/registration-workspace").json()["applications"]) == 1
    approval = client.post(
        f"/api/registration-applications/{application['id']}/approve",
        json={**approval_payload, "room_id": "room-101"},
        headers=headers,
    )
    assert approval.status_code == 200
    dashboard = client.get("/api/dashboard").json()
    resident = next(item for item in dashboard["residents"] if item["id"] == approval.json()["resident_id"])
    assert resident["name"] == "New Joiner"
    assert "contact_email" not in resident
    assert resident["family_member_name"] == "Asha Parent"
    assert resident["emergency_contact"] == "+919123456789"
    assert resident["emergency_contact_relationship"] == "Parent"
    assert resident["purpose_of_stay"] == "Other: Volunteer work"
    assert resident["office_address"] == "45 College Road"
    assert resident["room"] == "101"
    assert resident["bed_number"] == 3
    assert resident["monthly_rent_paise"] == 700000
    assert resident["advance_amount_paise"] == 1500025
    assert resident["refundable_amount_paise"] == 1000025
    assert resident["whatsapp_opt_in"] is False
    assert resident["terms_accepted_at"] == application["terms_accepted_at"]
    with database.read_connection() as connection:
        stored_legacy_email = connection.execute(
            "SELECT contact_email_ciphertext FROM residents WHERE id = ?",
            (resident["id"],),
        ).fetchone()
    assert stored_legacy_email["contact_email_ciphertext"] == legacy_guest_email
    assert [document["kind"] for document in resident["documents"]] == ["person_photo", "aadhaar_photo"]
    resident_preview = client.get(resident["documents"][0]["preview_url"])
    assert resident_preview.status_code == 200
    assert resident_preview.content == PERSON_PNG
    assert resident_preview.headers["content-disposition"].startswith("inline")
    assert client.get(resident["documents"][0]["url"]).headers["content-disposition"].startswith("attachment")
    assert client.get("/api/registration-workspace").json()["applications"] == []


def test_hostel_terms_are_owner_only_and_scoped_per_hostel(logged_in_client):
    client, csrf = logged_in_client
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("second-terms-hostel", "admin-id", "Second Terms Hostel", "admin-id", "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', ?)",
            ("other-terms-owner", "other-terms-owner", "other-terms-owner", hash_password("Other-owner-password1!"), "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("foreign-terms-hostel", "other-terms-owner", "Foreign Terms Hostel", "other-terms-owner", "2026-01-01T00:00:00+00:00"),
        )

    terms_url = "/api/hostels/test-hostel/terms"
    initial = client.get(terms_url)
    assert initial.status_code == 200
    assert initial.json()["terms_version"] == "hostel-rules-v1"
    assert client.get("/api/hostels/second-terms-hostel/terms").json()["terms_version"] == "hostel-rules-v1"

    saved = client.put(
        terms_url,
        headers={"X-CSRF-Token": csrf},
        json={"terms_text": "Residents must observe quiet hours from 10 p.m. to 6 a.m."},
    )
    assert saved.status_code == 200
    assert saved.json()["terms_version"] == "hostel-rules-v2"
    assert client.get(terms_url).json()["terms_version"] == "hostel-rules-v2"
    assert client.get("/api/hostels/second-terms-hostel/terms").json()["terms_version"] == "hostel-rules-v1"
    assert client.get("/api/hostels/foreign-terms-hostel/terms").status_code == 404
    assert client.put(
        terms_url,
        headers={"X-CSRF-Token": csrf},
        json={"terms_text": "   "},
    ).status_code == 422

    dashboard = client.get("/")
    assert 'data-view="terms" data-admin-only' in dashboard.text
    assert 'id="hostel-terms-text"' in dashboard.text

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'warden', ?)",
            ("terms-warden", "admin-id", "terms-warden", hash_password("Warden-password1!"), "2026-01-01T00:00:00+00:00"),
        )
    warden_login = client.post(
        "/api/session",
        json={"username": "terms-warden", "password": "Warden-password1!"},
    )
    assert warden_login.status_code == 200
    assert client.get(terms_url).status_code == 403


def test_retention_cron_removes_expired_records_and_documents_but_keeps_backups(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    enable_registration_whatsapp(monkeypatch)
    monkeypatch.setattr(config, "CRON_SECRET", "test-cron-secret")

    checkin = client.post(
        "/api/residents",
        data=resident_form(payment_status="paid", amount_due=""),
        files=resident_uploads(),
        headers=headers,
    )
    assert checkin.status_code == 201
    resident_id = checkin.json()["id"]
    assert client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    ).status_code == 200

    invite = client.post(
        "/api/registration-invites",
        json={
            "hostel_id": "test-hostel",
            "whatsapp_number": "9876543210",
            "whatsapp_consent": True,
        },
        headers=headers,
    )
    token = invite.json()["path"].split("/")[-1]
    application_response = client.post(
        f"/api/join/{token}",
        data={
            "name": "Expired Applicant",
            "mobile": "9876543210",
            "family_member_name": "Applicant's Parent",
            "emergency_contact": "9123456789",
            "emergency_contact_relationship": "Parent",
            "aadhaar": "123456789012",
            "purpose_of_stay": "Work",
            "office_address": "45 College Road",
            "consent": "true",
            "terms_accepted": "true",
            "terms_version": "hostel-rules-v1",
        },
        files={
            "person_photo": ("person.png", PERSON_PNG, "image/png"),
            "aadhaar_photo": ("aadhaar.png", PERSON_PNG, "image/png"),
        },
    )
    assert application_response.status_code == 201, application_response.text
    application_id = client.get("/api/registration-workspace").json()["applications"][0]["id"]

    expired_at = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    with database.transaction() as connection:
        connection.execute("UPDATE residents SET checked_out_at = ? WHERE id = ?", (expired_at, resident_id))
        connection.execute(
            "UPDATE registration_applications SET submitted_at = ? WHERE id = ?",
            (expired_at, application_id),
        )
        resident_document = connection.execute(
            "SELECT id, encrypted_path FROM documents WHERE resident_id = ?",
            (resident_id,),
        ).fetchone()
        application_document = connection.execute(
            "SELECT person_photo_path, invite_id FROM registration_applications WHERE id = ?",
            (application_id,),
        ).fetchone()
        connection.execute(
            "INSERT INTO bookings (id, owner_id, hostel_id, phone, phone_hash, status, resident_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'joined', ?, ?, ?)",
            ("expired-booking", "admin-id", "test-hostel", "redacted", "hash", resident_id, expired_at, expired_at),
        )
        database.write_audit(connection, "admin-id", "booking.joined", "booking", "expired-booking")
    backup_path = create_backup()
    resident_file = config.DOCUMENTS_DIR / resident_document["encrypted_path"]
    application_file = config.DOCUMENTS_DIR / application_document["person_photo_path"]

    assert client.get("/api/cron/retention").status_code == 401
    remove_document = retention_module.remove_encrypted_document

    def fail_document_deletion(path: str) -> None:
        raise OSError("Temporary storage failure.")

    monkeypatch.setattr(retention_module, "remove_encrypted_document", fail_document_deletion)
    failed_cleanup = client.get(
        "/api/cron/retention",
        headers={"Authorization": "Bearer test-cron-secret"},
    )
    assert failed_cleanup.status_code == 503
    with database.read_connection() as connection:
        assert connection.execute("SELECT 1 FROM residents WHERE id = ?", (resident_id,)).fetchone()
        assert connection.execute(
            "SELECT 1 FROM registration_applications WHERE id = ?", (application_id,)
        ).fetchone()
        assert connection.execute(
            "SELECT retention_purging_at FROM residents WHERE id = ?", (resident_id,)
        ).fetchone()["retention_purging_at"] is None
    monkeypatch.setattr(retention_module, "remove_encrypted_document", remove_document)
    result = client.get(
        "/api/cron/retention",
        headers={"Authorization": "Bearer test-cron-secret"},
    )
    assert result.status_code == 200
    assert result.json()["deleted_residents"] == 1
    assert result.json()["deleted_pending_applications"] == 1
    assert result.json()["cleanup_failures"] == 0

    with database.read_connection() as connection:
        assert connection.execute("SELECT 1 FROM residents WHERE id = ?", (resident_id,)).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM registration_applications WHERE id = ?", (application_id,)
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM registration_invites WHERE id = ?", (application_document["invite_id"],)
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM bookings WHERE id = ?", ("expired-booking",)
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM documents WHERE id = ?", (resident_document["id"],)
        ).fetchone() is None
        assert connection.execute(
            "SELECT 1 FROM audit_log WHERE entity_id IN (?, ?, ?)",
            (resident_id, application_id, "expired-booking"),
        ).fetchone() is None
    assert not resident_file.exists()
    assert not application_file.exists()
    assert backup_path.is_file()
    with zipfile.ZipFile(BytesIO(decrypt_bytes(backup_path.read_bytes()))) as archive:
        assert resident_id.encode() in archive.read("hostel.sqlite3")


def test_remote_encrypted_document_deletion_uses_private_blob_api(monkeypatch: pytest.MonkeyPatch):
    blob_url = "https://store.private.blob.vercel-storage.com/resident-documents/test.enc"
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-blob-token")
    requests = []

    def fake_post(url: str, **kwargs):
        requests.append((url, kwargs))
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(storage.httpx, "post", fake_post)
    storage.remove_encrypted_document(blob_url)

    assert len(requests) == 1
    url, options = requests[0]
    assert url == f"{storage.BLOB_API}/delete"
    assert options["json"] == {"urls": [blob_url]}
    assert options["headers"]["Authorization"] == "Bearer test-blob-token"


def test_retention_cutoff_uses_three_calendar_months():
    current = datetime(2026, 5, 31, 3, 0, tzinfo=timezone.utc)
    assert retention_module._three_months_before(current) == datetime(2026, 2, 28, 3, 0, tzinfo=timezone.utc)


def test_whatsapp_broadcast_requires_template_configuration(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_TEMPLATE", "")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_LANGUAGE", "")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_TEMPLATE", "")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_LANGUAGE", "")

    status = client.get("/api/whatsapp/broadcast-status")
    assert status.status_code == 200
    assert status.json()["ready"] is False
    assert "approved WhatsApp broadcast template" in status.json()["reason"]
    assert status.json()["payment_reminders_ready"] is False
    assert "approved payment reminder template" in status.json()["payment_reminders_reason"]
    response = client.post(
        "/api/whatsapp/broadcast",
        json={"hostel_id": "test-hostel", "message": "Hostel announcement"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 503


def test_whatsapp_sending_requires_exact_template_languages(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_TEMPLATE", "hostel_announcement")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_LANGUAGE", "")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_TEMPLATE", "fee_reminder")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_LANGUAGE", "")

    status = client.get("/api/whatsapp/broadcast-status").json()
    assert status["ready"] is False
    assert "exact language/locale code" in status["reason"]
    assert status["payment_reminders_ready"] is False
    assert "exact language/locale code" in status["payment_reminders_reason"]

    broadcast = client.post(
        "/api/whatsapp/broadcast",
        json={"hostel_id": "test-hostel", "message": "Hostel announcement"},
        headers=headers,
    )
    assert broadcast.status_code == 503
    assert "exact language/locale code" in broadcast.json()["detail"]

    reminders = client.post("/api/whatsapp/payment-reminders", headers=headers)
    assert reminders.status_code == 503
    assert "exact language/locale code" in reminders.json()["detail"]


def test_whatsapp_delivery_failure_reason_includes_meta_code_and_details():
    response = httpx.Response(
        400,
        json={
            "error": {
                "code": 132000,
                "error_data": {"details": "Number of parameters does not match."},
            }
        },
        request=httpx.Request("POST", "https://graph.facebook.com/messages"),
    )
    error = httpx.HTTPStatusError("Bad Request", request=response.request, response=response)

    assert main_module._whatsapp_delivery_failure_reason(error) == (
        "Meta error 132000: Number of parameters does not match."
    )


def test_resident_whatsapp_consent_can_be_recorded_and_withdrawn(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    resident_response = client.post(
        "/api/residents",
        data=resident_form(mobile="9876543210", whatsapp_opt_in="false"),
        files=resident_uploads(),
        headers=headers,
    )
    assert resident_response.status_code == 201
    resident_id = resident_response.json()["id"]
    resident = next(item for item in client.get("/api/dashboard").json()["residents"] if item["id"] == resident_id)
    assert resident["mobile"] == "+919876543210"
    assert resident["whatsapp_opt_in"] is False

    recorded = client.patch(
        f"/api/residents/{resident_id}/whatsapp-consent",
        json={"enabled": True},
        headers=headers,
    )
    assert recorded.status_code == 200
    assert recorded.json()["whatsapp_opt_in"] is True
    withdrawn = client.patch(
        f"/api/residents/{resident_id}/whatsapp-consent",
        json={"enabled": False},
        headers=headers,
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["whatsapp_opt_in"] is False


def test_whatsapp_broadcast_sends_only_to_active_opted_in_guests(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    residents = []
    for bed_number, name, mobile, opted_in in (
        (1, "Opted In", "+919876543210", True),
        (2, "Opted Out", "+919876543211", False),
        (3, "Checked Out", "+919876543212", True),
    ):
        response = client.post(
            "/api/residents",
            data=resident_form(
                name=name,
                mobile=mobile,
                bed_number=str(bed_number),
                payment_status="paid",
                amount_due="",
                whatsapp_opt_in="true" if opted_in else "false",
            ),
            files=resident_uploads(),
            headers=headers,
        )
        assert response.status_code == 201
        residents.append(response.json()["id"])
    assert client.post(
        f"/api/residents/{residents[2]}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    ).status_code == 200

    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_TEMPLATE", "hostel_announcement")
    monkeypatch.setattr(config, "WHATSAPP_BROADCAST_LANGUAGE", "en")
    sent = []

    async def fake_send(to: str, template_name: str, language: str, parameters: list[str]) -> None:
        sent.append((to, template_name, language, parameters))

    monkeypatch.setattr(main_module, "_send_whatsapp_template_message", fake_send)
    response = client.post(
        "/api/whatsapp/broadcast",
        json={"hostel_id": "test-hostel", "message": "Water maintenance at 3 PM."},
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json()["recipient_count"] == 1
    assert response.json()["sent_count"] == 1
    assert response.json()["failed_count"] == 0
    assert sent == [
        ("919876543210", "hostel_announcement", "en", ["Water maintenance at 3 PM."])
    ]


def test_whatsapp_payment_reminders_send_only_to_opted_in_unpaid_guests_every_other_day(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    unpaid_resident_id = None
    for bed_number, name, payment_status, opted_in in (
        (2, "Unpaid Opted In", "unpaid", "true"),
        (3, "Unpaid Opted Out", "unpaid", "false"),
        (4, "Paid Opted In", "paid", "true"),
    ):
        response = client.post(
            "/api/residents",
            data=resident_form(
                name=name,
                bed_number=str(bed_number),
                payment_status=payment_status,
                amount_due="1250.50" if payment_status == "unpaid" else "",
                whatsapp_opt_in=opted_in,
            ),
            files=resident_uploads(),
            headers=headers,
        )
        assert response.status_code == 201
        if name == "Unpaid Opted In":
            unpaid_resident_id = response.json()["id"]

    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_TEMPLATE", "fee_reminder")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_LANGUAGE", "en_US")
    sent = []

    async def fake_send(to: str, template_name: str, language: str, parameters: list[str]) -> None:
        sent.append((to, template_name, language, parameters))

    monkeypatch.setattr(main_module, "_send_whatsapp_template_message", fake_send)

    response = client.post("/api/whatsapp/payment-reminders", headers=headers)
    assert response.status_code == 200
    assert response.json() == {
        "eligible_count": 1,
        "sent_count": 1,
        "skipped_count": 0,
        "failed_count": 0,
        "failed_residents": [],
    }
    assert len(sent) == 1
    assert sent[0][0] == "919876543210"
    assert sent[0][1:3] == ("fee_reminder", "en_US")
    assert sent[0][3][:3] == ["Unpaid Opted In", "Test Hostel", "1,250.50"]
    with database.read_connection() as connection:
        payment_due_date = connection.execute(
            "SELECT payment_due_date FROM residents WHERE id = ?",
            (unpaid_resident_id,),
        ).fetchone()["payment_due_date"]
    due_date = date.fromisoformat(payment_due_date)
    assert sent[0][3][3:] == [due_date.strftime("%d/%m/%Y")]

    with database.transaction() as connection:
        sent_date = connection.execute(
            "SELECT sent_date FROM whatsapp_payment_reminders"
        ).fetchone()["sent_date"]
    blocked_today = client.post("/api/whatsapp/payment-reminders", headers=headers)
    assert blocked_today.json()["sent_count"] == 0
    assert blocked_today.json()["skipped_count"] == 1

    with database.transaction() as connection:
        connection.execute(
            "UPDATE whatsapp_payment_reminders SET sent_date = ?",
            ((date.fromisoformat(sent_date) - timedelta(days=1)).isoformat(),),
        )
    skipped_after_yesterday = client.post("/api/whatsapp/payment-reminders", headers=headers)
    assert skipped_after_yesterday.json()["sent_count"] == 0
    assert skipped_after_yesterday.json()["skipped_count"] == 1

    with database.transaction() as connection:
        connection.execute(
            "UPDATE whatsapp_payment_reminders SET sent_date = ?",
            ((date.fromisoformat(sent_date) - timedelta(days=2)).isoformat(),),
        )
    allowed_after_two_days = client.post("/api/whatsapp/payment-reminders", headers=headers)
    assert allowed_after_two_days.json()["sent_count"] == 1
    assert len(sent) == 2


def test_scheduled_whatsapp_payment_reminders_run_every_other_day_until_paid(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, csrf = logged_in_client
    headers = {"Authorization": "Bearer test-cron-secret"}
    resident_response = client.post(
        "/api/residents",
        data=resident_form(
            name="Daily Reminder Guest",
            mobile="+919876543210",
            bed_number="2",
            payment_status="unpaid",
            amount_due="1250.50",
            whatsapp_opt_in="true",
        ),
        files=resident_uploads(),
        headers={"X-CSRF-Token": csrf},
    )
    assert resident_response.status_code == 201
    resident_id = resident_response.json()["id"]

    monkeypatch.setattr(config, "CRON_SECRET", "test-cron-secret")
    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_TEMPLATE", "fee_reminder")
    monkeypatch.setattr(config, "WHATSAPP_PAYMENT_REMINDER_LANGUAGE", "en_US")
    sent = []

    async def fake_send(to: str, template_name: str, language: str, parameters: list[str]) -> None:
        sent.append((to, template_name, language, parameters))

    monkeypatch.setattr(main_module, "_send_whatsapp_template_message", fake_send)

    assert client.get("/api/cron/payment-reminders").status_code == 401
    first_run = client.get("/api/cron/payment-reminders", headers=headers)
    assert first_run.status_code == 200
    assert first_run.json()["sent_count"] == 1
    assert len(sent) == 1

    duplicate_run = client.get("/api/cron/payment-reminders", headers=headers)
    assert duplicate_run.status_code == 200
    assert duplicate_run.json()["sent_count"] == 0
    assert duplicate_run.json()["skipped_count"] == 1
    assert len(sent) == 1

    yesterday = (
        datetime.now(ZoneInfo("Asia/Kolkata")).date() - timedelta(days=1)
    ).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE whatsapp_payment_reminders SET sent_date = ? WHERE resident_id = ?",
            (yesterday, resident_id),
        )
    skipped_day_run = client.get("/api/cron/payment-reminders", headers=headers)
    assert skipped_day_run.status_code == 200
    assert skipped_day_run.json()["sent_count"] == 0
    assert skipped_day_run.json()["skipped_count"] == 1
    assert len(sent) == 1

    two_days_ago = (
        datetime.now(ZoneInfo("Asia/Kolkata")).date() - timedelta(days=2)
    ).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE whatsapp_payment_reminders SET sent_date = ? WHERE resident_id = ?",
            (two_days_ago, resident_id),
        )
    next_allowed_run = client.get("/api/cron/payment-reminders", headers=headers)
    assert next_allowed_run.status_code == 200
    assert next_allowed_run.json()["sent_count"] == 1
    assert len(sent) == 2

    paid = client.post(
        f"/api/residents/{resident_id}/payment",
        headers={"X-CSRF-Token": csrf},
    )
    assert paid.status_code == 200
    three_days_ago = (
        datetime.now(ZoneInfo("Asia/Kolkata")).date() - timedelta(days=3)
    ).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "UPDATE whatsapp_payment_reminders SET sent_date = ? "
            "WHERE resident_id = ? AND sent_date = ?",
            (three_days_ago, resident_id, datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat()),
        )
    after_payment = client.get("/api/cron/payment-reminders", headers=headers)
    assert after_payment.status_code == 200
    assert after_payment.json()["eligible_count"] == 0
    assert after_payment.json()["sent_count"] == 0
    assert len(sent) == 2


def test_joiner_registration_invite_can_be_revoked(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, csrf = logged_in_client
    enable_registration_whatsapp(monkeypatch)
    headers = {"X-CSRF-Token": csrf}
    invite = client.post(
        "/api/registration-invites",
        json={
            "hostel_id": "test-hostel",
            "whatsapp_number": "9876543210",
            "whatsapp_consent": True,
        },
        headers=headers,
    )
    assert invite.status_code == 201
    token = invite.json()["path"].split("/")[-1]
    invite_id = invite.json()["id"]

    revoked = client.post(f"/api/registration-invites/{invite_id}/revoke", headers=headers)
    assert revoked.status_code == 200
    assert client.get(f"/api/join/{token}").status_code == 410


def test_staff_csrf_tokens_are_encrypted_and_legacy_values_are_upgraded(logged_in_client):
    client, csrf = logged_in_client
    with database.read_connection() as connection:
        stored = connection.execute(
            "SELECT csrf_token FROM sessions WHERE staff_id = ?",
            ("admin-id",),
        ).fetchone()["csrf_token"]
    assert stored.startswith("fernet:")
    assert stored != csrf
    assert client.get("/api/session").json()["csrf_token"] == csrf

    with database.transaction() as connection:
        connection.execute("UPDATE sessions SET csrf_token = ? WHERE staff_id = ?", (csrf, "admin-id"))
    assert client.get("/api/session").json()["csrf_token"] == csrf
    with database.read_connection() as connection:
        upgraded = connection.execute(
            "SELECT csrf_token FROM sessions WHERE staff_id = ?",
            ("admin-id",),
        ).fetchone()["csrf_token"]
    assert upgraded.startswith("fernet:")


def test_platform_csrf_tokens_are_encrypted_and_legacy_values_are_upgraded(logged_in_client):
    client, _ = logged_in_client
    csrf = login_platform(client)
    with database.read_connection() as connection:
        stored = connection.execute(
            "SELECT csrf_token FROM platform_sessions WHERE account_id = ?",
            ("platform-admin",),
        ).fetchone()["csrf_token"]
    assert stored.startswith("fernet:")
    assert stored != csrf
    assert client.get("/api/platform/session").json()["csrf_token"] == csrf

    with database.transaction() as connection:
        connection.execute(
            "UPDATE platform_sessions SET csrf_token = ? WHERE account_id = ?",
            (csrf, "platform-admin"),
        )
    assert client.get("/api/platform/session").json()["csrf_token"] == csrf
    with database.read_connection() as connection:
        upgraded = connection.execute(
            "SELECT csrf_token FROM platform_sessions WHERE account_id = ?",
            ("platform-admin",),
        ).fetchone()["csrf_token"]
    assert upgraded.startswith("fernet:")


def test_staff_roles_and_csrf_are_enforced(logged_in_client):
    client, csrf = logged_in_client
    admin_headers = {"X-CSRF-Token": csrf}
    created = client.post(
        "/api/staff",
        json={"username": "warden1", "password": "Another-strong-password1!", "role": "warden"},
        headers=admin_headers,
    )
    assert created.status_code == 201
    owner_creation = client.post(
        "/api/staff",
        json={"username": "owner2", "password": "Another-strong-password1!", "role": "admin"},
        headers=admin_headers,
    )
    assert owner_creation.status_code == 403

    client.cookies.clear()
    login = client.post("/api/session", json={"username": "warden1", "password": "Another-strong-password1!"})
    assert login.status_code == 200
    assert client.get("/api/dashboard").status_code == 200
    assert client.get("/api/audit").status_code == 403
    assert client.get("/api/staff").status_code == 403
    assert client.post(
        "/api/staff",
        json={"username": "warden2", "password": "Another-strong-password1!", "role": "warden"},
        headers={"X-CSRF-Token": login.json()["csrf_token"]},
    ).status_code == 403


def test_owner_admin_can_add_hostels_but_staff_cannot(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}

    created = client.post("/api/owner/hostels", json={"name": "  East Annex  "}, headers=headers)

    assert created.status_code == 201
    assert created.json()["name"] == "East Annex"
    dashboard = client.get("/api/dashboard").json()
    assert any(hostel["id"] == created.json()["id"] for hostel in dashboard["hostels"])
    duplicate = client.post("/api/owner/hostels", json={"name": "East Annex"}, headers=headers)
    assert duplicate.status_code == 409
    blank_name = client.post("/api/owner/hostels", json={"name": "  "}, headers=headers)
    assert blank_name.status_code == 422

    staff = client.post(
        "/api/staff",
        json={"username": "hostel-warden", "password": "Another-strong-password1!", "role": "warden"},
        headers=headers,
    )
    assert staff.status_code == 201
    client.cookies.clear()
    login = client.post(
        "/api/session",
        json={"username": "hostel-warden", "password": "Another-strong-password1!"},
    )
    assert login.status_code == 200
    denied = client.post(
        "/api/owner/hostels",
        json={"name": "Restricted Annex"},
        headers={"X-CSRF-Token": login.json()["csrf_token"]},
    )
    assert denied.status_code == 403


@pytest.mark.parametrize(
    "password",
    ["A1!abc", "lowercase1!", "UPPERCASE1!", "NoNumber!!", "NoSpecial1"],
)
def test_staff_creation_rejects_passwords_missing_policy_requirements(logged_in_client, password: str):
    client, csrf = logged_in_client
    response = client.post(
        "/api/staff",
        json={"username": "policy-user", "password": password, "role": "warden"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 422


def test_staff_creation_accepts_eight_character_password(logged_in_client):
    client, csrf = logged_in_client
    response = client.post(
        "/api/staff",
        json={"username": "eight-char", "password": "A1!bcdef", "role": "warden"},
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 201
    client.cookies.clear()
    login = client.post("/api/session", json={"username": "eight-char", "password": "A1!bcdef"})
    assert login.status_code == 200


def test_platform_portal_onboards_clients_and_keeps_owner_layout_access_separate(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
):
    client, owner_csrf = logged_in_client
    platform_csrf = login_platform(client)
    dashboard = client.get("/api/platform/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["user"]["role"] == "developer"
    assert dashboard.json()["summary"]["total_clients"] == 1
    assert dashboard.json()["summary"]["subscription_received_count"] == 0
    assert dashboard.json()["summary"]["subscription_pending_count"] == 0
    assert dashboard.json()["clients"][0]["client_name"] == dashboard.json()["clients"][0]["owner_username"]
    assert dashboard.json()["clients"][0]["status"] == "active"

    referral = client.post(
        "/api/platform/referral-codes",
        json={"influencer_name": "@CampusCreator", "code": "CAMPUS-2026"},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert referral.status_code == 201
    assert referral.json()["code"] == "CAMPUS-2026"
    assert referral.json()["signup_count"] == 0
    referral_dashboard = client.get("/api/platform/dashboard").json()
    assert referral_dashboard["marketing_referral_codes"][0]["influencer_name"] == "@CampusCreator"
    assert referral_dashboard["marketing_referral_codes"][0]["signup_count"] == 0
    deactivate = client.post(
        f"/api/platform/referral-codes/{referral.json()['id']}/deactivate",
        json={},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert deactivate.status_code == 200
    assert client.get("/api/platform/dashboard").json()["marketing_referral_codes"][0]["active"] is False

    missing_name = client.post(
        "/api/platform/clients",
        json={
            "owner_username": "missing-name",
            "owner_email": "missing-name@example.com",
            "password": "New-owner-password1!",
            "hostel_name": "Missing Name Hostel",
            "hostel_address": "12 Palm Street, Central District",
            "owner_mobile": "9876543210",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert missing_name.status_code == 422
    missing_email = client.post(
        "/api/platform/clients",
        json={
            "client_name": "Missing Email",
            "owner_username": "missing-email",
            "password": "New-owner-password1!",
            "hostel_name": "Missing Email Hostel",
            "hostel_address": "12 Palm Street, Central District",
            "owner_mobile": "9876543210",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert missing_email.status_code == 422

    created = client.post(
        "/api/platform/clients",
        json={
            "client_name": "  Bhanu  ",
            "owner_username": "new-owner",
            "owner_email": "Bhanu.Owner@example.com",
            "password": "New-owner-password1!",
            "hostel_name": "New Owner Hostel",
            "hostel_address": "12 Palm Street, Central District",
            "location": "Near Central Park",
            "owner_mobile": "9876543210",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert created.status_code == 201
    assert created.json()["client_name"] == "Bhanu"
    assert created.json()["owner_referral_code"].startswith("HAVEN-")
    setup_url = f"/api/platform/hostels/{created.json()['hostel_id']}/setup"
    invalid_setup = client.put(
        setup_url,
        json={"ac_type": "ac", "floor_types": ["basement", "ground", "penthouse"], "upper_floor_count": 97},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert invalid_setup.status_code == 422
    setup = client.put(
        setup_url,
        json={"ac_type": "ac", "floor_types": ["basement", "ground", "penthouse"], "upper_floor_count": 2},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert setup.status_code == 200
    assert [floor["floor_type"] for floor in setup.json()["floors"]] == [
        "basement",
        "ground",
        "standard",
        "standard",
        "penthouse",
    ]
    new_floor = setup.json()["floors"][0]
    too_many_beds = client.post(
        f"/api/platform/floors/{new_floor['id']}/rooms",
        json={"room_number": "501", "share_count": 5},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert too_many_beds.status_code == 422
    room = client.post(
        f"/api/platform/floors/{new_floor['id']}/rooms",
        json={"room_number": "501", "share_count": 4, "monthly_rent": 12500},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert room.status_code == 201
    assert room.json()["monthly_rent_paise"] == 1250000
    second_room = client.post(
        f"/api/platform/floors/{new_floor['id']}/rooms",
        json={"room_number": "502", "share_count": 2, "monthly_rent": 8000},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert second_room.status_code == 201
    assert second_room.json()["monthly_rent_paise"] == 800000
    platform_dashboard = client.get("/api/platform/dashboard").json()
    assert platform_dashboard["summary"]["total_clients"] == 2
    saved_hostel = next(hostel for hostel in platform_dashboard["hostels"] if hostel["id"] == created.json()["hostel_id"])
    saved_client = next(client_row for client_row in platform_dashboard["clients"] if client_row["hostel_id"] == created.json()["hostel_id"])
    assert saved_hostel["ac_type"] == "ac"
    assert saved_hostel["address"] == "12 Palm Street, Central District"
    assert saved_hostel["location"] == "Near Central Park"
    assert saved_hostel["owner_mobile"] == "+919876543210"
    assert saved_client["owner_mobile"] == "+919876543210"
    assert saved_client["location"] == "Near Central Park"
    assert saved_client["owner_email"] == "bhanu.owner@example.com"
    assert saved_client["client_name"] == "Bhanu"
    assert date.fromisoformat(saved_client["registered_on"]) <= datetime.now(ZoneInfo("Asia/Kolkata")).date()
    assert saved_client["age"] == "0.0"
    assert saved_client["status"] == "active"
    assert saved_client["subscription_status"] == "trial"
    assert saved_client["subscription_active"] is True
    saved_owner = next(
        owner for owner in platform_dashboard["owners"] if owner["owner_id"] == created.json()["owner_id"]
    )
    assert saved_owner["client_name"] == "Bhanu"
    with database.read_connection() as connection:
        private_client_name = connection.execute(
            "SELECT client_name_ciphertext FROM staff WHERE id = ?",
            (created.json()["owner_id"],),
        ).fetchone()["client_name_ciphertext"]
    assert "Bhanu" not in private_client_name
    assert saved_hostel["floors"][0]["rooms"][0]["monthly_rent_paise"] == 1250000
    assert saved_hostel["floors"][0]["rooms"][1]["monthly_rent_paise"] == 800000
    with database.read_connection() as connection:
        private_fields = connection.execute(
            "SELECT address_ciphertext, location_ciphertext, owner_mobile_ciphertext "
            "FROM hostels WHERE id = ?",
            (created.json()["hostel_id"],),
        ).fetchone()
    assert "12 Palm Street" not in private_fields["address_ciphertext"]
    assert "Central Park" not in private_fields["location_ciphertext"]
    assert "9876543210" not in private_fields["owner_mobile_ciphertext"]
    with database.read_connection() as connection:
        private_owner_email = connection.execute(
            "SELECT email_ciphertext, email_hash FROM staff WHERE id = ?",
            (created.json()["owner_id"],),
        ).fetchone()
    assert "bhanu.owner@example.com" not in private_owner_email["email_ciphertext"]
    assert private_owner_email["email_hash"] == main_module._owner_email_hash("bhanu.owner@example.com")

    with TestClient(app) as new_owner_client:
        owner_login = new_owner_client.post(
            "/api/session", json={"username": "new-owner", "password": "New-owner-password1!"}
        )
        assert owner_login.status_code == 200
        assert owner_login.json()["user"]["onboarding_required"] is True
        assert new_owner_client.get("/api/session").json()["user"]["email"] == "bhanu.owner@example.com"
        assert new_owner_client.get("/api/dashboard").status_code == 403
        monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
        monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
        sent_owner_codes: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            "app.main.send_owner_account_code",
            lambda email, code, purpose: sent_owner_codes.append((email, code, purpose)),
        )
        verification = new_owner_client.post(
            "/api/session/email/verification/request",
            json={"email": "Bhanu.Owner@example.com"},
            headers={"X-CSRF-Token": owner_login.json()["csrf_token"]},
        )
        assert verification.status_code == 200
        wrong_email = new_owner_client.post(
            "/api/session/email/verification/request",
            json={"email": "different@example.com"},
            headers={"X-CSRF-Token": owner_login.json()["csrf_token"]},
        )
        assert wrong_email.status_code == 422
        assert len(sent_owner_codes) == 1
        assert sent_owner_codes[0][0] == "bhanu.owner@example.com"
        assert sent_owner_codes[0][2] == "email_verification"
        code = sent_owner_codes[0][1]
        wrong_code = "00000000" if code != "00000000" else "00000001"
        invalid_verification = new_owner_client.post(
            "/api/session/email/verification/confirm",
            json={"code": wrong_code},
            headers={"X-CSRF-Token": owner_login.json()["csrf_token"]},
        )
        assert invalid_verification.status_code == 400
        verified = new_owner_client.post(
            "/api/session/email/verification/confirm",
            json={"code": code},
            headers={"X-CSRF-Token": owner_login.json()["csrf_token"]},
        )
        assert verified.status_code == 200
        assert new_owner_client.get("/api/session").json()["user"]["email_verified"] is True
        assert new_owner_client.get("/api/dashboard").status_code == 403
        with database.read_connection() as connection:
            owner_email = connection.execute(
                "SELECT email_ciphertext, email_verified_at, password_reset_required FROM staff WHERE id = ?",
                (created.json()["owner_id"],),
            ).fetchone()
        assert "bhanu.owner@example.com" not in owner_email["email_ciphertext"]
        assert owner_email["email_verified_at"]
        assert owner_email["password_reset_required"] == 1
        requested_reset = new_owner_client.post("/api/password/forgot", json={"username": "new-owner"})
        assert requested_reset.status_code == 200
        assert sent_owner_codes[-1][0] == "bhanu.owner@example.com"
        assert sent_owner_codes[-1][2] == "password_reset"
        reset_code = sent_owner_codes[-1][1]
        wrong_reset_code = "00000000" if reset_code != "00000000" else "00000001"
        invalid_reset = new_owner_client.post(
            "/api/password/reset",
            json={
                "username": "new-owner",
                "code": wrong_reset_code,
                "password": "Client-Changed-password1!",
            },
        )
        assert invalid_reset.status_code == 400
        reset_password = new_owner_client.post(
            "/api/password/reset",
            json={
                "username": "new-owner",
                "code": reset_code,
                "password": "Client-Changed-password1!",
            },
        )
        assert reset_password.status_code == 200
        assert new_owner_client.get("/api/session").status_code == 401
        assert new_owner_client.post(
            "/api/session",
            json={"username": "new-owner", "password": "New-owner-password1!"},
        ).status_code == 401
        owner_login = new_owner_client.post(
            "/api/session",
            json={"username": "new-owner", "password": "Client-Changed-password1!"},
        )
        assert owner_login.status_code == 200
        assert owner_login.json()["user"]["onboarding_required"] is False
        owner_dashboard = new_owner_client.get("/api/dashboard").json()
        assert owner_dashboard["hostels"][0]["ac_type"] == "ac"
        assert owner_dashboard["hostels"][0]["address"] == "12 Palm Street, Central District"
        assert owner_dashboard["hostels"][0]["owner_mobile"] == "+919876543210"
        assert owner_dashboard["hostels"][0]["floors"][0]["floor_type"] == "basement"
        assert owner_dashboard["summary"]["total_rooms"] == 2
        owner_rooms = owner_dashboard["hostels"][0]["floors"][0]["rooms"]
        assert [(room["share_count"], room["monthly_rent_paise"]) for room in owner_rooms] == [
            (4, 1250000),
            (2, 800000),
        ]
        assert new_owner_client.post(
            f"/api/platform/hostels/{created.json()['hostel_id']}/floors",
            json={"floor_number": 2},
            headers={"X-CSRF-Token": owner_login.json()["csrf_token"]},
        ).status_code == 401

    no_ground_client = client.post(
        "/api/platform/clients",
        json={
            "client_name": "No Ground Client",
            "owner_username": "no-ground-owner",
            "owner_email": "no-ground-owner@example.com",
            "password": "NoGround-password1!",
            "hostel_name": "No Ground Hostel",
            "hostel_address": "2 Upper Street, Central District",
            "owner_mobile": "+919876543211",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert no_ground_client.status_code == 201
    inactivity_cutoff = main_module._shift_calendar_month(
        datetime.now(ZoneInfo("Asia/Kolkata")).date(),
        -2,
    )
    boundary_registration = datetime.combine(inactivity_cutoff, datetime.min.time(), tzinfo=timezone.utc)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE staff SET created_at = ? WHERE id = ?",
            (boundary_registration.isoformat(), no_ground_client.json()["owner_id"]),
        )
    boundary_row = next(
        row
        for row in client.get("/api/platform/dashboard").json()["clients"]
        if row["owner_id"] == no_ground_client.json()["owner_id"]
    )
    assert boundary_row["status"] == "active"

    old_registration = boundary_registration - timedelta(days=1)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE staff SET created_at = ? WHERE id = ?",
            (old_registration.isoformat(), no_ground_client.json()["owner_id"]),
        )
    inactive_row = next(
        row
        for row in client.get("/api/platform/dashboard").json()["clients"]
        if row["owner_id"] == no_ground_client.json()["owner_id"]
    )
    assert inactive_row["status"] == "inactive"
    assert inactive_row["registered_on"] == old_registration.astimezone(ZoneInfo("Asia/Kolkata")).date().isoformat()
    with TestClient(app) as no_ground_login_client:
        recent_login = no_ground_login_client.post(
            "/api/session",
            json={"username": "no-ground-owner", "password": "NoGround-password1!"},
        )
        assert recent_login.status_code == 200
    active_row = next(
        row
        for row in client.get("/api/platform/dashboard").json()["clients"]
        if row["owner_id"] == no_ground_client.json()["owner_id"]
    )
    assert active_row["status"] == "active"
    no_ground_setup = client.put(
        f"/api/platform/hostels/{no_ground_client.json()['hostel_id']}/setup",
        json={"ac_type": "mixed", "upper_floor_count": 2},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert no_ground_setup.status_code == 200
    assert [floor["floor_type"] for floor in no_ground_setup.json()["floors"]] == ["standard", "standard"]
    assert [floor["floor_number"] for floor in no_ground_setup.json()["floors"]] == [1, 2]

    delete_headers = {"X-CSRF-Token": platform_csrf}
    deleted_room = client.delete(f"/api/rooms/{second_room.json()['id']}", headers=delete_headers)
    assert deleted_room.status_code == 200
    deleted_floor = client.delete(f"/api/platform/floors/{new_floor['id']}", headers=delete_headers)
    assert deleted_floor.status_code == 200
    assert deleted_floor.json()["rooms_archived"] == 1
    with database.read_connection() as connection:
        archived_floor = connection.execute("SELECT active FROM floors WHERE id = ?", (new_floor["id"],)).fetchone()
        archived_room = connection.execute("SELECT active FROM rooms WHERE id = ?", (room.json()["id"],)).fetchone()
    assert archived_floor["active"] == 0
    assert archived_room["active"] == 0
    replacement_floor = client.post(
        f"/api/platform/hostels/{created.json()['hostel_id']}/floors",
        json={"floor_number": 1},
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert replacement_floor.status_code == 201

    client.cookies.delete(config.PLATFORM_COOKIE_NAME)
    assert client.post(
        "/api/platform/hostels",
        json={"owner_id": "admin-id", "name": "Owner Must Not Create This"},
        headers={"X-CSRF-Token": owner_csrf},
    ).status_code == 401


def test_client_tenure_uses_the_requested_year_month_notation():
    assert main_module._client_tenure_label(date(2026, 12, 10), date(2026, 12, 10)) == "0.0"
    assert main_module._client_tenure_label(date(2026, 11, 10), date(2026, 12, 10)) == "0.1"
    assert main_module._client_tenure_label(date(2025, 12, 10), date(2026, 12, 10)) == "0.12"
    assert main_module._client_tenure_label(date(2025, 11, 10), date(2026, 12, 10)) == "1.1"


def test_owner_room_type_charges_flow_through_rooms_vacancy_and_booking(logged_in_client):
    client, owner_csrf = logged_in_client
    saved = client.put(
        "/api/hostels/test-hostel/room-charges",
        json={
            "charges": [
                {"share_count": 2, "ac_type": "non_ac", "monthly_rent": 10000},
                {"share_count": 2, "ac_type": "ac", "monthly_rent": 12000},
                {"share_count": 3, "monthly_rent": 8500},
                {"share_count": 4, "monthly_rent": 7500},
                {"floor_type": "basement", "share_count": 2, "ac_type": "non_ac", "monthly_rent": 11000},
                {"floor_type": "ground", "share_count": 2, "ac_type": "non_ac", "monthly_rent": 11500},
                {"floor_type": "penthouse", "share_count": 2, "ac_type": "non_ac", "monthly_rent": 15000},
            ]
        },
        headers={"X-CSRF-Token": owner_csrf},
    )
    assert saved.status_code == 200
    assert {
        (item["floor_type"], item["share_count"], item["ac_type"]): item["monthly_rent_paise"]
        for item in saved.json()["charges"]
    } == {
        ("standard", 2, "non_ac"): 1000000,
        ("standard", 2, "ac"): 1200000,
        ("standard", 3, "non_ac"): 850000,
        ("standard", 4, "non_ac"): 750000,
        ("basement", 2, "non_ac"): 1100000,
        ("ground", 2, "non_ac"): 1150000,
        ("penthouse", 2, "non_ac"): 1500000,
    }

    owner_created_ac_room = client.post(
        "/api/floors/test-floor-1/rooms",
        json={"room_number": "104", "share_count": 2, "ac_type": "ac"},
        headers={"X-CSRF-Token": owner_csrf},
    )
    assert owner_created_ac_room.status_code == 201
    assert owner_created_ac_room.json()["monthly_rent_paise"] == 1200000

    floor_room_prices = (
        ("basement", 2, "201", 1100000),
        ("ground", 3, "301", 1150000),
        ("penthouse", 4, "401", 1500000),
    )
    for floor_type, floor_number, room_number, expected_rent in floor_room_prices:
        floor = client.post(
            "/api/hostels/test-hostel/floors",
            json={"floor_number": floor_number, "floor_type": floor_type},
            headers={"X-CSRF-Token": owner_csrf},
        )
        assert floor.status_code == 201
        room = client.post(
            f"/api/floors/{floor.json()['id']}/rooms",
            json={"room_number": room_number, "share_count": 2, "ac_type": "non_ac"},
            headers={"X-CSRF-Token": owner_csrf},
        )
        assert room.status_code == 201
        assert room.json()["monthly_rent_paise"] == expected_rent

    platform_headers = {"X-CSRF-Token": login_platform(client)}
    platform_dashboard = client.get("/api/platform/dashboard").json()
    platform_basement_rate = next(
        charge
        for charge in platform_dashboard["room_type_charges"]
        if charge["hostel_id"] == "test-hostel"
        and charge["floor_type"] == "basement"
        and charge["share_count"] == 2
        and charge["ac_type"] == "non_ac"
    )
    assert platform_basement_rate["monthly_rent_paise"] == 1100000
    created_room = client.post(
        "/api/platform/floors/test-floor-1/rooms",
        json={"room_number": "102", "share_count": 2, "ac_type": "non_ac"},
        headers=platform_headers,
    )
    assert created_room.status_code == 201
    assert created_room.json()["monthly_rent_paise"] == 1000000
    dashboard = client.get("/api/dashboard").json()
    room_rates = {
        (room["floor_type"], room["share_count"], room["ac_type"]): room["monthly_rent_paise"]
        for room in dashboard["rooms"]
    }
    assert room_rates == {
        ("standard", 2, "non_ac"): 1000000,
        ("standard", 2, "ac"): 1200000,
        ("standard", 4, "non_ac"): 750000,
        ("basement", 2, "non_ac"): 1100000,
        ("ground", 2, "non_ac"): 1150000,
        ("penthouse", 2, "non_ac"): 1500000,
    }
    vacancy = client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"}).json()
    four_share_vacancy = next(item for item in vacancy["vacant_list"] if item["share_count"] == 4)
    assert four_share_vacancy["rent"] == 7500
    assert four_share_vacancy["floor_type"] == "standard"
    sharing_prices = main_module._whatsapp_sharing_prices(
        [
            {"floor_type": "basement", "share_count": 2, "rent": 11000},
            {"floor_type": "ground", "share_count": 2, "rent": 11500},
        ]
    )
    assert "2 sharing: Rs 11,000/month (Basement)" in sharing_prices
    assert "2 sharing: Rs 11,500/month (Ground floor)" in sharing_prices

    booking = client.post(
        "/api/bookings/create",
        json={
            "name": "Rate Test Resident",
            "phone": "9876543210",
            "sharing_needed": 4,
            "budget": 7500,
            "visit_time": "6pm",
            "hostel_id": "test-hostel",
        },
    )
    assert booking.status_code == 201
    confirmed = client.post(
        f"/api/bookings/confirm/{booking.json()['booking_id']}",
        headers={"X-CSRF-Token": owner_csrf},
    )
    assert confirmed.status_code == 200
    resident = next(
        item for item in client.get("/api/dashboard").json()["residents"] if item["id"] == confirmed.json()["resident_id"]
    )
    assert resident["amount_due_paise"] == 750000
    assert resident["mobile"] == "+919876543210"


def test_platform_can_delete_owner_account_and_scoped_data(logged_in_client):
    client, _ = logged_in_client
    platform_csrf = login_platform(client)
    encrypted_document = save_encrypted_document(b"dummy resident document")
    registration_person_photo = save_encrypted_document(b"registration person photo")
    registration_aadhaar_photo = save_encrypted_document(b"registration Aadhaar photo")
    now = datetime.now(timezone.utc).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff "
            "(id, owner_id, username, password_hash, role, owner_referral_code, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', ?, ?)",
            (
                "delete-owner",
                "delete-owner",
                "delete-owner",
                hash_password("Delete-owner-password1!"),
                "HAVEN-DELETEOWNER",
                now,
            ),
        )
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) VALUES (?, ?, ?, ?, ?)",
            ("delete-hostel", "delete-owner", "Delete Hostel", "delete-owner", now),
        )
        connection.execute(
            "INSERT INTO floors (id, hostel_id, floor_number, created_at) VALUES (?, ?, 1, ?)",
            ("delete-floor", "delete-hostel", now),
        )
        connection.execute(
            "INSERT INTO rooms (id, floor_id, room_number, share_count, created_at) VALUES (?, ?, '101', 2, ?)",
            ("delete-room", "delete-floor", now),
        )
        connection.execute(
            "INSERT INTO residents "
            "(id, owner_id, name_ciphertext, mobile_ciphertext, room_id, bed_number, joining_date, "
            "payment_due_date, payment_status, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'unpaid', ?, ?)",
            (
                "delete-resident",
                "delete-owner",
                encrypt_text("Delete Resident"),
                encrypt_text("+919876543211"),
                "delete-room",
                date.today().isoformat(),
                date.today().isoformat(),
                "delete-owner",
                now,
            ),
        )
        connection.execute(
            "INSERT INTO documents (id, resident_id, kind, encrypted_path, media_type, created_at) "
            "VALUES (?, ?, 'person_photo', ?, 'image/png', ?)",
            ("delete-document", "delete-resident", encrypted_document, now),
        )
        connection.execute(
            "INSERT INTO bookings "
            "(id, owner_id, hostel_id, phone, phone_hash, status, created_at, updated_at) "
            "VALUES (?, ?, ?, '9876543211', ?, 'enquiry', ?, ?)",
            ("delete-booking", "delete-owner", "delete-hostel", hash_address("9876543211"), now, now),
        )
        connection.execute(
            "INSERT INTO registration_invites "
            "(id, hostel_id, token_hash, expires_at, created_by, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (
                "delete-invite",
                "delete-hostel",
                hash_address("delete-invite-token"),
                (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                "delete-owner",
                now,
            ),
        )
        connection.execute(
            "INSERT INTO registration_applications "
            "(id, invite_id, hostel_id, name_ciphertext, mobile_ciphertext, person_photo_path, "
            "aadhaar_photo_path, submitted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "delete-application",
                "delete-invite",
                "delete-hostel",
                encrypt_text("Delete Applicant"),
                encrypt_text("+919876543212"),
                registration_person_photo,
                registration_aadhaar_photo,
                now,
            ),
        )

    subscription = client.post(
        "/api/platform/subscriptions",
        json={
            "owner_id": "delete-owner",
            "billing_period": "2026-11",
            "amount": 500,
            "due_date": "2026-11-10",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert subscription.status_code == 201

    deleted = client.delete(
        "/api/platform/owners/delete-owner",
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert deleted.status_code == 200
    assert deleted.json()["deleted"] == {"hostels": 1, "residents": 1, "staff": 1}
    assert client.delete(
        "/api/platform/owners/delete-owner",
        headers={"X-CSRF-Token": platform_csrf},
    ).status_code == 404

    with database.read_connection() as connection:
        for table in (
            "staff",
            "hostels",
            "floors",
            "rooms",
            "residents",
            "documents",
            "bookings",
            "subscription_payments",
        ):
            assert connection.execute(
                "SELECT 1 FROM " + table + " WHERE "
                + ("id = ?" if table != "subscription_payments" else "owner_id = ?"),
                ("delete-owner" if table == "staff" else "delete-hostel" if table == "hostels"
                 else "delete-floor" if table == "floors" else "delete-room" if table == "rooms"
                 else "delete-resident" if table == "residents" else "delete-document"
                 if table == "documents" else "delete-booking" if table == "bookings"
                 else "delete-owner",),
            ).fetchone() is None
        assert connection.execute("SELECT 1 FROM staff WHERE id = 'admin-id'").fetchone()
        assert connection.execute("SELECT 1 FROM hostels WHERE id = 'test-hostel'").fetchone()
    assert not (config.DOCUMENTS_DIR / encrypted_document).exists()
    assert not (config.DOCUMENTS_DIR / registration_person_photo).exists()
    assert not (config.DOCUMENTS_DIR / registration_aadhaar_photo).exists()


def test_platform_subscription_payment_moves_from_pending_to_received(logged_in_client):
    client, _ = logged_in_client
    platform_csrf = login_platform(client)
    headers = {"X-CSRF-Token": platform_csrf}
    payload = {
        "owner_id": "admin-id",
        "billing_period": "2026-10",
        "amount": 500,
        "due_date": "2026-10-31",
    }

    created = client.post("/api/platform/subscriptions", json=payload, headers=headers)
    assert created.status_code == 201
    dashboard = client.get("/api/platform/dashboard").json()
    assert dashboard["summary"]["subscription_received_count"] == 0
    assert dashboard["summary"]["subscription_received_paise"] == 0
    assert dashboard["summary"]["subscription_pending_count"] == 1
    assert dashboard["summary"]["subscription_pending_paise"] == 50000
    assert dashboard["subscriptions"][0]["status"] == "pending"

    duplicate = client.post("/api/platform/subscriptions", json=payload, headers=headers)
    assert duplicate.status_code == 409

    received = client.patch(
        f"/api/platform/subscriptions/{created.json()['id']}/received",
        headers=headers,
    )
    assert received.status_code == 200
    dashboard = client.get("/api/platform/dashboard").json()
    assert dashboard["summary"]["subscription_received_count"] == 1
    assert dashboard["summary"]["subscription_received_paise"] == 50000
    assert dashboard["summary"]["subscription_pending_count"] == 0
    assert dashboard["summary"]["subscription_pending_paise"] == 0
    assert dashboard["subscriptions"][0]["status"] == "received"


def test_new_owner_trial_expires_and_received_monthly_payment_restores_access(logged_in_client):
    client, _ = logged_in_client
    platform_csrf = login_platform(client)
    owner_id = "subscription-owner"
    hostel_id = "subscription-hostel"
    expired_at = (datetime.now(timezone.utc) - timedelta(days=16)).isoformat()
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff "
            "(id, owner_id, username, password_hash, role, active, password_reset_required, "
            "subscription_required, trial_started_at, email_verified_at, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', 1, 0, 1, ?, ?, ?)",
            (
                owner_id,
                owner_id,
                "subscription-owner",
                hash_password("Subscription-password1!"),
                expired_at,
                datetime.now(timezone.utc).isoformat(),
                datetime.now(timezone.utc).isoformat(),
            ),
        )
        connection.execute(
            "INSERT INTO hostels (id, owner_id, name, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (hostel_id, owner_id, "Subscription Hostel", owner_id, expired_at),
        )

    login = client.post(
        "/api/session",
        json={"username": "subscription-owner", "password": "Subscription-password1!"},
    )
    assert login.status_code == 200
    dashboard = client.get("/api/dashboard")
    assert dashboard.status_code == 200
    assert dashboard.json()["summary"]["subscription"]["status"] == "expired"
    assert dashboard.json()["summary"]["subscription"]["active"] is False
    assert client.get("/api/residents").status_code == 402
    assert client.get("/api/audit").status_code == 402

    payment = client.post(
        "/api/platform/subscriptions",
        json={
            "owner_id": owner_id,
            "billing_period": datetime.now(ZoneInfo("Asia/Kolkata")).strftime("%Y-%m"),
            "amount": 500,
            "due_date": datetime.now(ZoneInfo("Asia/Kolkata")).date().isoformat(),
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert payment.status_code == 201
    received = client.patch(
        f"/api/platform/subscriptions/{payment.json()['id']}/received",
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert received.status_code == 200
    assert client.get("/api/residents").status_code == 200
    assert client.get("/api/dashboard").json()["summary"]["subscription"]["status"] == "active"

    invalid_amount = client.post(
        "/api/platform/subscriptions",
        json={
            "owner_id": owner_id,
            "billing_period": "2030-01",
            "amount": 499,
            "due_date": "2030-01-31",
        },
        headers={"X-CSRF-Token": platform_csrf},
    )
    assert invalid_amount.status_code == 422


def test_platform_password_change_checks_current_password_and_revokes_other_sessions(logged_in_client):
    client, _ = logged_in_client
    csrf = login_platform(client)
    second_session_client = TestClient(app)
    second_login = second_session_client.post(
        "/api/platform/session",
        json={"username": "developer", "password": "Developer-password1!"},
    )
    assert second_login.status_code == 200

    wrong_password = client.post(
        "/api/platform/session/password",
        json={"current_password": "Wrong-password1!", "password": "Updated-password2!"},
        headers={"X-CSRF-Token": csrf},
    )
    assert wrong_password.status_code == 400
    changed = client.post(
        "/api/platform/session/password",
        json={"current_password": "Developer-password1!", "password": "Updated-password2!"},
        headers={"X-CSRF-Token": csrf},
    )
    assert changed.status_code == 200
    assert client.get("/api/platform/session").status_code == 200
    assert second_session_client.get("/api/platform/session").status_code == 401

    client.cookies.delete(config.PLATFORM_COOKIE_NAME)
    assert client.post(
        "/api/platform/session", json={"username": "developer", "password": "Developer-password1!"}
    ).status_code == 401
    assert client.post(
        "/api/platform/session", json={"username": "developer", "password": "Updated-password2!"}
    ).status_code == 200
    second_session_client.close()


def test_platform_forgot_password_sends_single_use_email_code_and_revokes_sessions(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    login_platform(client)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE platform_accounts SET recovery_email = ? WHERE username = ?",
            ("developer@example.com", "developer"),
        )
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    sent_messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.main.send_platform_password_reset_code",
        lambda email, code: sent_messages.append((email, code)),
    )

    requested = client.post("/api/platform/password/forgot", json={"username": "developer"})
    assert requested.status_code == 200
    assert "If an active Employer account" in requested.json()["message"]
    assert len(sent_messages) == 1
    assert sent_messages[0][0] == "developer@example.com"

    code = sent_messages[0][1]
    wrong_code = "00000000" if code != "00000000" else "00000001"
    invalid = client.post(
        "/api/platform/password/reset",
        json={"username": "developer", "code": wrong_code, "password": "Reset-password3!"},
    )
    assert invalid.status_code == 400
    reset = client.post(
        "/api/platform/password/reset",
        json={"username": "developer", "code": code, "password": "Reset-password3!"},
    )
    assert reset.status_code == 200
    assert client.get("/api/platform/session").status_code == 401
    assert client.post(
        "/api/platform/session", json={"username": "developer", "password": "Reset-password3!"}
    ).status_code == 200


@pytest.mark.parametrize("portal", ["owner", "platform"])
def test_password_reset_code_is_consumed_once_under_concurrent_submissions(
    logged_in_client,
    monkeypatch: pytest.MonkeyPatch,
    portal: str,
):
    client, _ = logged_in_client
    sent_codes: list[str] = []
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")

    if portal == "owner":
        with database.transaction() as connection:
            connection.execute(
                "UPDATE staff SET email_ciphertext = ?, email_hash = ?, email_verified_at = ? WHERE id = ?",
                (
                    encrypt_text("owner@example.com"),
                    main_module._owner_email_hash("owner@example.com"),
                    datetime.now(timezone.utc).isoformat(),
                    "admin-id",
                ),
            )
        monkeypatch.setattr(
            main_module,
            "send_owner_account_code",
            lambda _email, code, _purpose: sent_codes.append(code),
        )
        requested = client.post("/api/password/forgot", json={"username": "admin"})
        reset_path = "/api/password/reset"
        username = "admin"
    else:
        login_platform(client)
        with database.transaction() as connection:
            connection.execute(
                "UPDATE platform_accounts SET recovery_email = ? WHERE username = ?",
                ("platform@example.com", "developer"),
            )
        monkeypatch.setattr(
            main_module,
            "send_platform_password_reset_code",
            lambda _email, code: sent_codes.append(code),
        )
        requested = client.post("/api/platform/password/forgot", json={"username": "developer"})
        reset_path = "/api/platform/password/reset"
        username = "developer"

    assert requested.status_code == 200
    assert len(sent_codes) == 1
    reset_code = sent_codes[0]
    barrier = Barrier(2)
    passwords = ("First-reset-password1!", "Second-reset-password2!")

    def submit_reset(reset_client: TestClient, password: str):
        barrier.wait(timeout=15)
        return reset_client.post(
            reset_path,
            json={"username": username, "code": reset_code, "password": password},
        )

    first_client = TestClient(app)
    second_client = TestClient(app)
    with first_client, second_client, ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(
            executor.map(
                lambda args: submit_reset(*args),
                ((first_client, passwords[0]), (second_client, passwords[1])),
            )
        )

    assert sorted(response.status_code for response in responses) == [200, 400]


def test_platform_forgot_password_accepts_recovery_email_as_identifier(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    login_platform(client)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE platform_accounts SET recovery_email = ? WHERE username = ?",
            ("developer@example.com", "developer"),
        )
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    sent_messages: list[tuple[str, str]] = []
    monkeypatch.setattr(
        "app.main.send_platform_password_reset_code",
        lambda email, code: sent_messages.append((email, code)),
    )

    requested = client.post(
        "/api/platform/password/forgot",
        json={"username": "DEVELOPER@example.com"},
    )
    assert requested.status_code == 200
    assert len(sent_messages) == 1
    assert sent_messages[0][0] == "developer@example.com"

    reset = client.post(
        "/api/platform/password/reset",
        json={
            "username": "DEVELOPER@example.com",
            "code": sent_messages[0][1],
            "password": "Reset-password4!",
        },
    )
    assert reset.status_code == 200
    assert reset.json()["username"] == "developer"
    assert client.post(
        "/api/platform/session",
        json={"username": "developer", "password": "Reset-password4!"},
    ).status_code == 200


def test_platform_forgot_password_requires_mail_configuration(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "")

    response = client.post("/api/platform/password/forgot", json={"username": "unknown-employer"})

    assert response.status_code == 503
    assert "not configured" in response.json()["detail"].lower()


def test_platform_forgot_password_reports_email_delivery_failure(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    login_platform(client)
    with database.transaction() as connection:
        connection.execute(
            "UPDATE platform_accounts SET recovery_email = ? WHERE username = ?",
            ("developer@example.com", "developer"),
        )
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")

    def fail_delivery(_email: str, _code: str) -> None:
        raise RuntimeError("SMTP authentication failed")

    monkeypatch.setattr("app.main.send_platform_password_reset_code", fail_delivery)

    response = client.post("/api/platform/password/forgot", json={"username": "developer"})

    assert response.status_code == 503
    assert "email delivery is temporarily unavailable" in response.json()["detail"].lower()
    with database.read_connection() as connection:
        pending_codes = connection.execute(
            "SELECT COUNT(*) FROM platform_password_resets"
        ).fetchone()[0]
    assert pending_codes == 0


def test_send_platform_password_reset_code_sends_email_without_other_context(monkeypatch: pytest.MonkeyPatch):
    sent_messages = []

    class FakeSMTP:
        def __init__(self, *_args, **_kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def send_message(self, message):
            sent_messages.append(message)

    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PORT", 465)
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_USE_SSL", True)
    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "")
    monkeypatch.setattr("app.main.smtplib.SMTP_SSL", FakeSMTP)

    main_module.send_platform_password_reset_code("developer@example.com", "12345678")

    assert len(sent_messages) == 1
    assert sent_messages[0]["To"] == "developer@example.com"


def test_send_platform_password_reset_code_uses_gmail_xoauth2(monkeypatch: pytest.MonkeyPatch):
    class FakeSMTP:
        instances = []

        def __init__(self, *_args, **_kwargs):
            self.instances.append(self)
            self.sent_messages = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def ehlo(self):
            pass

        def starttls(self, **_kwargs):
            pass

        def auth(self, mechanism, authobject, initial_response_ok=False):
            self.auth_mechanism = mechanism
            self.auth_response = authobject(None)
            self.challenge_response = authobject(b"oauth-error")
            assert initial_response_ok is True

        def send_message(self, message):
            self.sent_messages.append(message)

    token_requests = []

    def fake_urlopen(request, timeout):
        token_requests.append((request, timeout))
        return BytesIO(b'{"access_token":"test-access-token"}')

    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PORT", 587)
    monkeypatch.setattr(config, "HOSTEL_SMTP_USE_SSL", False)
    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "sender@gmail.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PASSWORD", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_REFRESH_TOKEN", "test-refresh-token")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "sender@gmail.com")
    monkeypatch.setattr(main_module.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(main_module.smtplib, "SMTP", FakeSMTP)

    main_module.send_platform_password_reset_code("recipient@example.com", "12345678")

    smtp = FakeSMTP.instances[0]
    assert token_requests[0][0].full_url == "https://oauth2.googleapis.com/token"
    assert token_requests[0][1] == 10
    assert b"grant_type=refresh_token" in token_requests[0][0].data
    assert smtp.auth_mechanism == "XOAUTH2"
    assert smtp.auth_response == "user=sender@gmail.com\x01auth=Bearer test-access-token\x01\x01"
    assert smtp.challenge_response == ""
    assert smtp.sent_messages[0]["To"] == "recipient@example.com"


def test_smtp_auth_uses_password_when_oauth_is_not_configured(monkeypatch: pytest.MonkeyPatch):
    class FakeSMTP:
        def __init__(self):
            self.login_args = None

        def login(self, username, password):
            self.login_args = (username, password)

    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "sender@example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PASSWORD", "smtp-app-password")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_ID", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_REFRESH_TOKEN", "")
    smtp = FakeSMTP()

    main_module._authenticate_smtp(smtp)

    assert smtp.login_args == ("sender@example.com", "smtp-app-password")


def test_smtp_auth_rejects_partial_oauth_configuration(monkeypatch: pytest.MonkeyPatch):
    class FakeSMTP:
        def login(self, *_args):
            raise AssertionError("Password authentication must not be used with partial OAuth settings.")

    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "sender@example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_ID", "test-client-id")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_REFRESH_TOKEN", "")

    with pytest.raises(RuntimeError, match="All Google SMTP OAuth client settings are required"):
        main_module._authenticate_smtp(FakeSMTP())


def test_smtp_configuration_rejects_placeholder_credentials(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.gmail.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PORT", 587)
    monkeypatch.setattr(config, "HOSTEL_SMTP_USERNAME", "nee_gmail@gmail.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_PASSWORD", "nee_app_password")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_ID", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_CLIENT_SECRET", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_OAUTH_REFRESH_TOKEN", "")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "nee_gmail@gmail.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_USE_SSL", False)

    error = config.smtp_configuration_error()

    assert error is not None
    assert "placeholder" in error.lower()


def test_cli_password_reset_updates_hash_and_revokes_sessions(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    new_password = "Updated-owner-password1!"
    passwords = iter((new_password, new_password))
    monkeypatch.setattr("app.manage.getpass.getpass", lambda _: next(passwords))

    reset_password("admin")

    assert client.get("/api/dashboard").status_code == 401
    with database.read_connection() as connection:
        password_hash = connection.execute("SELECT password_hash FROM staff WHERE username = ?", ("admin",)).fetchone()[0]
        session_count = connection.execute("SELECT COUNT(*) FROM sessions WHERE staff_id = ?", ("admin-id",)).fetchone()[0]
    assert verify_password(password_hash, new_password)
    assert session_count == 0


def test_owner_data_is_isolated_from_other_admins(logged_in_client):
    owner_client, owner_csrf = logged_in_client
    created_resident = owner_client.post(
        "/api/residents",
        data=resident_form(payment_status="paid", amount_due=""),
        files=resident_uploads(),
        headers={"X-CSRF-Token": owner_csrf},
    )
    assert created_resident.status_code == 201
    resident_id = created_resident.json()["id"]
    dashboard = owner_client.get("/api/dashboard").json()
    document_id = dashboard["residents"][0]["documents"][0]["url"].rsplit("/", 1)[-1]
    created_booking = owner_client.post(
        "/api/bookings/create",
        json={
            "name": "Owner One Booking",
            "phone": "+919876543210",
            "sharing_needed": 4,
            "visit_time": "6pm",
            "hostel_id": "test-hostel",
        },
    )
    assert created_booking.status_code == 201

    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
            "VALUES (?, ?, ?, ?, 'admin', ?)",
            (
                "second-owner-id",
                "second-owner-id",
                "second-owner",
                hash_password("Second-owner-password1!"),
                "2026-01-01T00:00:00+00:00",
            ),
        )

    with TestClient(app) as other_owner_client:
        login = other_owner_client.post(
            "/api/session", json={"username": "second-owner", "password": "Second-owner-password1!"}
        )
        assert login.status_code == 200
        other_csrf = login.json()["csrf_token"]
        other_dashboard = other_owner_client.get("/api/dashboard").json()

        assert other_dashboard["hostels"] == []
        assert other_dashboard["rooms"] == []
        assert other_dashboard["residents"] == []
        assert other_dashboard["activity"] == []
        assert other_owner_client.get("/api/bookings").json() == []
        assert [item["username"] for item in other_owner_client.get("/api/staff").json()] == ["second-owner"]
        assert other_owner_client.get(f"/api/residents/{resident_id}").status_code == 404
        assert other_owner_client.post(
            f"/api/residents/{resident_id}/payment", headers={"X-CSRF-Token": other_csrf}
        ).status_code == 404
        assert other_owner_client.delete(
            f"/api/residents/{resident_id}", headers={"X-CSRF-Token": other_csrf}
        ).status_code == 404
        assert other_owner_client.get(f"/api/documents/{document_id}").status_code == 404
        assert other_owner_client.delete(
            "/api/hostels/test-hostel", headers={"X-CSRF-Token": other_csrf}
        ).status_code == 401

    assert owner_client.get("/api/dashboard").json()["residents"][0]["id"] == resident_id
    assert len(owner_client.get("/api/bookings").json()) == 1


def test_admin_can_add_multiple_floors_in_one_batch_and_reject_overflow(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}

    invalid_count = client.post(
        "/api/hostels/test-hostel/floors/batch",
        json={"floor_count": 0, "floor_type": "standard"},
        headers=headers,
    )
    assert invalid_count.status_code == 422

    created = client.post(
        "/api/hostels/test-hostel/floors/batch",
        json={"floor_count": 5, "floor_type": "standard"},
        headers=headers,
    )
    assert created.status_code == 201
    assert [floor["floor_number"] for floor in created.json()["floors"]] == [2, 3, 4, 5, 6]
    assert {floor["floor_type"] for floor in created.json()["floors"]} == {"standard"}

    appended = client.post(
        "/api/hostels/test-hostel/floors/batch",
        json={"floor_count": 2, "floor_type": "ground"},
        headers=headers,
    )
    assert appended.status_code == 201
    assert [floor["floor_number"] for floor in appended.json()["floors"]] == [7, 8]

    floor_99 = client.post(
        "/api/hostels/test-hostel/floors",
        json={"floor_number": 99, "floor_type": "penthouse"},
        headers=headers,
    )
    assert floor_99.status_code == 201
    overflow = client.post(
        "/api/hostels/test-hostel/floors/batch",
        json={"floor_count": 1, "floor_type": "standard"},
        headers=headers,
    )
    assert overflow.status_code == 422
    with database.read_connection() as connection:
        floor_numbers = [
            row["floor_number"]
            for row in connection.execute(
                "SELECT floor_number FROM floors WHERE hostel_id = ? AND active = 1 ORDER BY floor_number",
                ("test-hostel",),
            ).fetchall()
        ]
    assert floor_numbers == [1, 2, 3, 4, 5, 6, 7, 8, 99]


def test_admin_can_correct_room_number_without_losing_resident_assignment(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    resident = client.post(
        "/api/residents",
        data=resident_form(),
        files=resident_uploads(),
        headers=headers,
    )
    assert resident.status_code == 201
    assert client.post(
        "/api/floors/test-floor-1/rooms",
        json={"room_number": "103", "share_count": 3, "ac_type": "non_ac"},
        headers=headers,
    ).status_code == 201

    updated = client.patch(
        "/api/rooms/room-101/number",
        json={"room_number": "102"},
        headers=headers,
    )
    assert updated.status_code == 200
    assert updated.json()["previous_room_number"] == "101"
    assert updated.json()["room_number"] == "102"
    assert client.patch(
        "/api/rooms/room-101/number",
        json={"room_number": "103"},
        headers=headers,
    ).status_code == 409

    dashboard = client.get("/api/dashboard").json()
    assert dashboard["residents"][0]["id"] == resident.json()["id"]
    assert dashboard["residents"][0]["room"] == "102"
    with database.read_connection() as connection:
        room = connection.execute(
            "SELECT id, floor_id, room_number FROM rooms WHERE id = ?",
            ("room-101",),
        ).fetchone()
        stored_resident = connection.execute(
            "SELECT room_id, bed_number FROM residents WHERE id = ?",
            (resident.json()["id"],),
        ).fetchone()
    assert dict(room) == {"id": "room-101", "floor_id": "test-floor-1", "room_number": "102"}
    assert stored_resident["room_id"] == "room-101"
    assert stored_resident["bed_number"] == 2
    increased_capacity = client.patch(
        "/api/rooms/room-101/beds",
        json={"share_count": 6},
        headers=headers,
    )
    assert increased_capacity.status_code == 200
    assert increased_capacity.json()["previous_share_count"] == 4
    assert increased_capacity.json()["share_count"] == 6
    too_small_for_resident = client.patch(
        "/api/rooms/room-101/beds",
        json={"share_count": 1},
        headers=headers,
    )
    assert too_small_for_resident.status_code == 409
    assert "higher-numbered beds" in too_small_for_resident.json()["detail"]
    reduced_capacity = client.patch(
        "/api/rooms/room-101/beds",
        json={"share_count": 2},
        headers=headers,
    )
    assert reduced_capacity.status_code == 200
    capacity_dashboard = client.get("/api/dashboard").json()
    changed_room = next(room for room in capacity_dashboard["rooms"] if room["id"] == "room-101")
    assert changed_room["share_count"] == 2
    assert [bed["number"] for bed in changed_room["beds"]] == [1, 2]
    assert capacity_dashboard["residents"][0]["bed_number"] == 2


def test_admin_can_copy_existing_floor_layout_to_selected_empty_floor(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    target_floor = client.post(
        "/api/hostels/test-hostel/floors",
        json={"floor_number": 2, "floor_type": "standard"},
        headers=headers,
    )
    assert target_floor.status_code == 201
    response = client.post(
        f"/api/floors/{target_floor.json()['id']}/rooms/copy-layout",
        json={"source_floor_id": "test-floor-1"},
        headers=headers,
    )
    assert response.status_code == 201
    assert response.json()["created_count"] == 1
    assert response.json()["floor_number"] == 2
    assert [
        (room["room_number"], room["share_count"], room["ac_type"])
        for room in response.json()["rooms"]
    ] == [("201", 4, "non_ac")]
    dashboard = client.get("/api/dashboard").json()
    floor_two = next(floor for floor in dashboard["hostels"][0]["floors"] if floor["floor_number"] == 2)
    assert [room["room_number"] for room in floor_two["rooms"]] == ["201"]


def test_copy_floor_layout_requires_an_empty_target_and_rolls_back_duplicates(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    target_floor = client.post(
        "/api/hostels/test-hostel/floors",
        json={"floor_number": 2, "floor_type": "standard"},
        headers=headers,
    )
    assert target_floor.status_code == 201
    target_floor_id = target_floor.json()["id"]
    assert client.post(
        f"/api/floors/{target_floor_id}/rooms",
        json={"room_number": "201", "share_count": 2, "ac_type": "non_ac"},
        headers=headers,
    ).status_code == 201
    nonempty_target = client.post(
        f"/api/floors/{target_floor_id}/rooms/copy-layout",
        json={"source_floor_id": "test-floor-1"},
        headers=headers,
    )
    assert nonempty_target.status_code == 409

    with database.transaction() as connection:
        connection.execute("DELETE FROM rooms WHERE floor_id = ?", (target_floor_id,))
        connection.execute(
            "INSERT INTO rooms (id, floor_id, room_number, share_count, ac_type, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("source-room-201", "test-floor-1", "201", 3, "non_ac", "2026-01-01T00:00:00+00:00"),
        )
    duplicated_suffixes = client.post(
        f"/api/floors/{target_floor_id}/rooms/copy-layout",
        json={"source_floor_id": "test-floor-1"},
        headers=headers,
    )
    assert duplicated_suffixes.status_code == 409
    with database.read_connection() as connection:
        rooms = connection.execute(
            "SELECT id, room_number FROM rooms WHERE floor_id = ? AND active = 1 ORDER BY room_number",
            (target_floor_id,),
        ).fetchall()
    assert rooms == []


def test_archived_floor_and_room_numbers_can_be_reused_after_migration(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    with database.transaction() as connection:
        connection.execute(
            "INSERT INTO floors (id, hostel_id, floor_number, floor_type, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("test-floor-2", "test-hostel", 2, "standard", 1, "2026-01-01T00:00:00+00:00"),
        )
        connection.execute(
            "INSERT INTO rooms "
            "(id, floor_id, room_number, share_count, ac_type, monthly_rent_paise, active, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("room-201", "test-floor-2", "201", 4, "non_ac", 0, 0, "2026-01-01T00:00:00+00:00"),
        )
        connection.execute("CREATE UNIQUE INDEX legacy_floor_number ON floors(hostel_id, floor_number)")
        connection.execute("CREATE UNIQUE INDEX legacy_room_number ON rooms(floor_id, room_number)")
        connection.execute("UPDATE floors SET active = 0 WHERE id = 'test-floor-1'")
        connection.execute("UPDATE rooms SET active = 0 WHERE id = 'room-101'")
        connection.execute("DELETE FROM schema_migrations WHERE version = 23")

    database.initialize_database()

    recreated_floor = client.post(
        "/api/hostels/test-hostel/floors",
        json={"floor_number": 1, "floor_type": "standard"},
        headers=headers,
    )
    assert recreated_floor.status_code == 201
    recreated_room = client.post(
        "/api/floors/test-floor-2/rooms",
        json={"room_number": "201", "share_count": 4, "ac_type": "non_ac"},
        headers=headers,
    )
    assert recreated_room.status_code == 201

    dashboard = client.get("/api/dashboard").json()
    hostel = next(item for item in dashboard["hostels"] if item["id"] == "test-hostel")
    assert [floor["floor_number"] for floor in hostel["floors"]] == [1, 2]
    assert [room["room_number"] for room in hostel["floors"][1]["rooms"]] == ["201"]
    with database.read_connection() as connection:
        archived_floor = connection.execute(
            "SELECT active FROM floors WHERE id = 'test-floor-1'"
        ).fetchone()
        archived_room = connection.execute(
            "SELECT active FROM rooms WHERE id = 'room-101'"
        ).fetchone()
        foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
    assert archived_floor["active"] == 0
    assert archived_room["active"] == 0
    assert foreign_key_violations == []


def test_multiple_hostels_floors_rooms_and_sharing_are_flexible(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    platform_headers = {"X-CSRF-Token": login_platform(client)}

    hostel = client.post(
        "/api/platform/hostels", json={"owner_id": "admin-id", "name": "West Campus"}, headers=platform_headers
    )
    assert hostel.status_code == 201
    hostel_id = hostel.json()["id"]
    first_floor = client.post(
        f"/api/platform/hostels/{hostel_id}/floors", json={"floor_number": 1}, headers=platform_headers
    )
    second_floor = client.post(
        f"/api/platform/hostels/{hostel_id}/floors", json={"floor_number": 2}, headers=platform_headers
    )
    assert first_floor.status_code == 201
    assert second_floor.status_code == 201
    empty_floors = client.get("/api/dashboard").json()
    north_campus = next(item for item in empty_floors["hostels"] if item["id"] == hostel_id)
    assert [floor["rooms"] for floor in north_campus["floors"]] == [[], []]

    for room_number in range(101, 106):
        created = client.post(
            f"/api/platform/floors/{first_floor.json()['id']}/rooms",
            json={"room_number": str(room_number), "share_count": 4},
            headers=platform_headers,
        )
        assert created.status_code == 201
    for room_number in range(201, 205):
        created = client.post(
            f"/api/platform/floors/{second_floor.json()['id']}/rooms",
            json={"room_number": str(room_number), "share_count": 4 if room_number == 201 else 3},
            headers=platform_headers,
        )
        assert created.status_code == 201

    structure = client.get("/api/dashboard").json()
    west_campus = next(item for item in structure["hostels"] if item["id"] == hostel_id)
    assert [len(floor["rooms"]) for floor in west_campus["floors"]] == [5, 4]
    assert structure["summary"]["capacity"] == 37

    resident = client.post(
        "/api/residents",
        data=resident_form(
            name="Sixth Bed Resident",
            room=next(room["id"] for room in structure["rooms"] if room["room_number"] == "201"),
            bed_number="4",
            payment_status="paid",
            amount_due="",
        ),
        files=resident_uploads(),
        headers=headers,
    )
    assert resident.status_code == 201
    updated = client.get("/api/dashboard").json()
    room_201 = next(room for room in updated["rooms"] if room["room_number"] == "201")
    assert len(room_201["beds"]) == 4
    assert room_201["beds"][3]["occupied"] is True


def test_vercel_defaults_use_tmp_data_dir(monkeypatch):
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("HOSTEL_DATA_DIR", raising=False)
    import importlib

    import app.config as config_module

    reloaded = importlib.reload(config_module)
    assert reloaded.DATA_DIR.name == "hostel-data"
    assert "Hostel\\data" not in str(reloaded.DATA_DIR)
    assert reloaded.DATABASE_PATH == reloaded.DATA_DIR / "hostel.sqlite3"


def test_room_delete_requires_vacancy_and_retains_resident_history(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    platform_headers = {"X-CSRF-Token": login_platform(client)}
    created = client.post(
        "/api/residents",
        data=resident_form(payment_status="paid", amount_due=""),
        files=resident_uploads(),
        headers=headers,
    )
    assert created.status_code == 201
    resident_id = created.json()["id"]

    occupied_delete = client.delete("/api/rooms/room-101", headers=platform_headers)
    assert occupied_delete.status_code == 409

    assert client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    ).status_code == 200
    deleted = client.delete("/api/rooms/room-101", headers=platform_headers)
    assert deleted.status_code == 200
    assert deleted.json() == {"status": "deleted", "room_number": "101"}

    dashboard = client.get("/api/dashboard").json()
    assert dashboard["rooms"] == []
    assert dashboard["summary"]["capacity"] == 0
    with database.read_connection() as connection:
        room = connection.execute("SELECT active FROM rooms WHERE id = ?", ("room-101",)).fetchone()
        historical_resident = connection.execute("SELECT checked_out_at FROM residents WHERE id = ?", (resident_id,)).fetchone()
    assert room["active"] == 0
    assert historical_resident["checked_out_at"] is not None
    with database.read_connection() as connection:
        assert connection.execute("SELECT 1 FROM audit_log WHERE action = 'room.delete'").fetchone()


def test_hostel_delete_requires_vacancy_and_archives_all_rooms(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    platform_headers = {"X-CSRF-Token": login_platform(client)}
    hostel = client.post(
        "/api/platform/hostels",
        json={"owner_id": "admin-id", "name": "Archive Test Hostel"},
        headers=platform_headers,
    )
    assert hostel.status_code == 201
    hostel_id = hostel.json()["id"]
    floor = client.post(
        f"/api/platform/hostels/{hostel_id}/floors", json={"floor_number": 1}, headers=platform_headers
    )
    room = client.post(
        f"/api/platform/floors/{floor.json()['id']}/rooms",
        json={"room_number": "601", "share_count": 4},
        headers=platform_headers,
    )
    resident = client.post(
        "/api/residents",
        data=resident_form(
            name="Hostel History Resident",
            room=room.json()["id"],
            bed_number="4",
            payment_status="paid",
            amount_due="",
        ),
        files=resident_uploads(),
        headers=headers,
    )
    resident_id = resident.json()["id"]

    occupied_delete = client.delete(f"/api/hostels/{hostel_id}", headers=platform_headers)
    assert occupied_delete.status_code == 409

    assert client.post(
        f"/api/residents/{resident_id}/checkout",
        json={"refund_amount": "0.00", "settlement_confirmed": True},
        headers=headers,
    ).status_code == 200
    deleted = client.delete(f"/api/hostels/{hostel_id}", headers=platform_headers)
    assert deleted.status_code == 200
    dashboard = client.get("/api/dashboard").json()
    assert hostel_id not in {item["id"] for item in dashboard["hostels"]}
    assert room.json()["id"] not in {item["id"] for item in dashboard["rooms"]}
    with database.read_connection() as connection:
        archived = connection.execute("SELECT active FROM hostels WHERE id = ?", (hostel_id,)).fetchone()
        archived_room = connection.execute("SELECT active FROM rooms WHERE id = ?", (room.json()["id"],)).fetchone()
        history = connection.execute("SELECT checked_out_at FROM residents WHERE id = ?", (resident_id,)).fetchone()
    assert archived["active"] == 0
    assert archived_room["active"] == 0
    assert history["checked_out_at"] is not None
    with database.read_connection() as connection:
        assert connection.execute("SELECT 1 FROM audit_log WHERE action = 'hostel.delete'").fetchone()


def test_fixed_room_database_migrates_without_losing_residents(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "legacy-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    data_dir.mkdir(parents=True)

    with sqlite3.connect(config.DATABASE_PATH) as connection:
        connection.execute(
            "CREATE TABLE staff (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
            "role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE residents (id TEXT PRIMARY KEY, name_ciphertext TEXT NOT NULL, "
            "mobile_ciphertext TEXT NOT NULL, aadhaar_ciphertext TEXT, room_id TEXT NOT NULL, "
            "bed_number INTEGER NOT NULL CHECK (bed_number BETWEEN 1 AND 4), joining_date TEXT NOT NULL, "
            "payment_due_date TEXT NOT NULL, payment_status TEXT NOT NULL, amount_due_paise INTEGER NOT NULL, "
            "created_by TEXT NOT NULL REFERENCES staff(id), created_at TEXT NOT NULL, checked_out_at TEXT)"
        )
        connection.execute(
            "INSERT INTO staff (id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            ("legacy-admin", "legacy-admin", hash_password("legacy-test-password"), "admin", "2026-01-01T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO residents (id, name_ciphertext, mobile_ciphertext, room_id, bed_number, joining_date, "
            "payment_due_date, payment_status, amount_due_paise, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                "legacy-resident",
                encrypt_text("Legacy Resident"),
                encrypt_text("9876543210"),
                "101",
                1,
                "2026-01-31",
                "2026-02-28",
                "paid",
                0,
                "legacy-admin",
                "2026-01-31T00:00:00Z",
            ),
        )

    database.initialize_database()
    with database.read_connection() as connection:
        owner = connection.execute("SELECT owner_id FROM staff WHERE id = ?", ("legacy-admin",)).fetchone()
        hostel_owner = connection.execute("SELECT owner_id FROM hostels WHERE id = ?", ("legacy-hostel",)).fetchone()
        resident = connection.execute(
            "SELECT owner_id, room_id, bed_number FROM residents WHERE id = ?", ("legacy-resident",)
        ).fetchone()
        room = connection.execute("SELECT share_count FROM rooms WHERE id = ?", ("101",)).fetchone()
        foreign_key_errors = connection.execute("PRAGMA foreign_key_check").fetchall()
        bed_constraint = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'residents'"
        ).fetchone()[0]

    assert resident["room_id"] == "101"
    assert resident["bed_number"] == 1
    assert resident["owner_id"] == "legacy-admin"
    assert owner["owner_id"] == "legacy-admin"
    assert hostel_owner["owner_id"] == "legacy-admin"
    assert room["share_count"] == 4
    assert not foreign_key_errors
    assert "BETWEEN 1 AND 20" in bed_constraint


def test_existing_flexible_rooms_get_active_flag_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "room-active-data"
    data_dir.mkdir(parents=True)
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    with sqlite3.connect(config.DATABASE_PATH) as connection:
        connection.executescript(
            "CREATE TABLE staff (id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, "
            "role TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);"
            "CREATE TABLE hostels (id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE, created_by TEXT NOT NULL, created_at TEXT NOT NULL);"
            "CREATE TABLE floors (id TEXT PRIMARY KEY, hostel_id TEXT NOT NULL, floor_number INTEGER NOT NULL, created_at TEXT NOT NULL);"
            "CREATE TABLE rooms (id TEXT PRIMARY KEY, floor_id TEXT NOT NULL, room_number TEXT NOT NULL, "
            "share_count INTEGER NOT NULL, created_at TEXT NOT NULL, UNIQUE (floor_id, room_number));"
            "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL);"
            "INSERT INTO schema_migrations (version, applied_at) VALUES (1, '2026-01-01T00:00:00Z');"
        )
        connection.execute(
            "INSERT INTO staff (id, username, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            ("schema-admin", "schema-admin", hash_password("schema-test-password"), "admin", "2026-01-01T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO hostels (id, name, created_by, created_at) VALUES (?, ?, ?, ?)",
            ("schema-hostel", "Schema Hostel", "schema-admin", "2026-01-01T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO floors (id, hostel_id, floor_number, created_at) VALUES (?, ?, ?, ?)",
            ("schema-floor", "schema-hostel", 1, "2026-01-01T00:00:00Z"),
        )
        connection.execute(
            "INSERT INTO rooms (id, floor_id, room_number, share_count, created_at) VALUES (?, ?, ?, ?, ?)",
            ("schema-room", "schema-floor", "11", 6, "2026-01-01T00:00:00Z"),
        )

    database.initialize_database()
    with database.read_connection() as connection:
        room = connection.execute(
            "SELECT active, share_count, monthly_rent_paise FROM rooms WHERE id = ?", ("schema-room",)
        ).fetchone()
        hostel = connection.execute("SELECT active FROM hostels WHERE id = ?", ("schema-hostel",)).fetchone()
        version = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 2").fetchone()
        rent_version = connection.execute("SELECT 1 FROM schema_migrations WHERE version = 5").fetchone()

    assert room["active"] == 1
    assert room["share_count"] == 6
    assert room["monthly_rent_paise"] == 0
    assert hostel["active"] == 1
    assert version is not None
    assert rent_version is not None


def test_booking_reserves_room_and_confirmation_creates_resident(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}

    vacancy = client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"}).json()
    assert vacancy["total_rooms"] == 1
    assert vacancy["vacant_count"] == 1
    assert vacancy["vacant_list"][0]["room_no"] == "101"

    created = client.post(
        "/api/bookings/create",
        json={
            "name": "Booking Resident",
            "phone": "+919876543210",
            "sharing_needed": 4,
            "visit_time": "6pm",
            "hostel_id": "test-hostel",
        },
    )
    assert created.status_code == 201
    booking_id = created.json()["booking_id"]
    assert created.json()["room_no"] == "101"
    with database.read_connection() as connection:
        stored_booking = connection.execute(
            "SELECT phone_hash, source_ip_hash FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
    assert stored_booking["phone_hash"] != "+919876543210"
    assert stored_booking["source_ip_hash"]
    assert client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"}).json()["vacant_count"] == 0

    dashboard = client.get("/api/dashboard").json()
    room = dashboard["rooms"][0]
    assert room["reserved"] is True
    assert room["available_beds"] == 0
    assert dashboard["summary"]["available"] == 0
    assert dashboard["bookings"][0]["student_name"] == "Booking Resident"
    assert dashboard["bookings"][0]["phone"] == "+919876543210"
    assert client.post(
        "/api/residents",
        data=resident_form(room="room-101"),
        files=resident_uploads(),
        headers=headers,
    ).status_code == 409

    confirmed = client.post(f"/api/bookings/confirm/{booking_id}", headers=headers)
    assert confirmed.status_code == 200
    dashboard = client.get("/api/dashboard").json()
    assert dashboard["residents"][0]["name"] == "Booking Resident"
    assert dashboard["residents"][0]["room"] == "101"
    assert dashboard["residents"][0]["mobile"] == "+919876543210"
    assert dashboard["summary"]["available"] == 3
    assert dashboard["bookings"] == []
    with database.read_connection() as connection:
        booking = connection.execute(
            "SELECT status, source_ip_hash FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
        resident = connection.execute("SELECT name_ciphertext, mobile_ciphertext FROM residents WHERE id = ?", (confirmed.json()["resident_id"],)).fetchone()
    assert booking["status"] == "joined"
    assert booking["source_ip_hash"] is None
    assert "Booking Resident" not in resident["name_ciphertext"]
    assert "9876543210" not in resident["mobile_ciphertext"]


def test_public_booking_rate_limits_by_phone(logged_in_client):
    client, _ = logged_in_client
    no_match = {
        "name": "No Match",
        "sharing_needed": 20,
        "visit_time": "6pm",
        "hostel_id": "test-hostel",
    }

    for _ in range(main_module.PUBLIC_BOOKING_PHONE_RATE_LIMIT):
        response = client.post(
            "/api/bookings/create",
            json={**no_match, "phone": "+919876543210"},
        )
        assert response.status_code == 409
    phone_limited = client.post(
        "/api/bookings/create",
        json={**no_match, "phone": "+919876543210"},
    )
    assert phone_limited.status_code == 429
    assert int(phone_limited.headers["Retry-After"]) > 0


def test_public_booking_rate_limits_by_ip(logged_in_client):
    client, _ = logged_in_client
    no_match = {
        "name": "No Match",
        "sharing_needed": 20,
        "visit_time": "6pm",
        "hostel_id": "test-hostel",
    }
    for attempt in range(main_module.PUBLIC_BOOKING_IP_RATE_LIMIT):
        response = client.post(
            "/api/bookings/create",
            json={**no_match, "phone": f"+9198765{attempt:05d}"},
        )
        assert response.status_code == 409
    ip_limited = client.post(
        "/api/bookings/create",
        json={**no_match, "phone": "+919876599999"},
    )
    assert ip_limited.status_code == 429
    assert int(ip_limited.headers["Retry-After"]) > 0


def test_public_vacancy_rate_limits_by_ip(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(main_module, "PUBLIC_VACANCY_RATE_LIMIT", 1)

    first = client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"})
    limited = client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"})

    assert first.status_code == 200
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0
    assert limited.headers["X-Content-Type-Options"] == "nosniff"


def test_public_registration_rate_limit_runs_before_form_parsing(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(main_module, "PUBLIC_REGISTRATION_SUBMIT_RATE_LIMIT", 1)
    registration_path = f"/api/join/{'a' * 64}"

    invalid_form = client.post(registration_path, data={})
    limited = client.post(registration_path, data={})

    assert invalid_form.status_code == 422
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) > 0


def test_public_booking_caps_active_holds_by_phone_and_ip(logged_in_client):
    client, _ = logged_in_client
    with database.transaction() as connection:
        for index in range(4):
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    f"room-{index + 102}",
                    "test-floor-1",
                    str(index + 102),
                    4,
                    "2026-01-01T00:00:00+00:00",
                ),
            )

    def create_hold(phone: str):
        return client.post(
            "/api/bookings/create",
            json={
                "name": "Hold",
                "phone": phone,
                "visit_time": "6pm",
                "hostel_id": "test-hostel",
            },
        )

    first = create_hold("+919876543210")
    assert first.status_code == 201
    phone_limited = create_hold("+919876543210")
    assert phone_limited.status_code == 429
    assert int(phone_limited.headers["Retry-After"]) > 0

    for attempt in range(1, main_module.PUBLIC_BOOKING_MAX_ACTIVE_PER_IP):
        assert create_hold(f"+9198765{attempt:05d}").status_code == 201
    ip_limited = create_hold("+919876599999")
    assert ip_limited.status_code == 429
    assert int(ip_limited.headers["Retry-After"]) > 0


def test_vercel_booking_ip_uses_platform_forwarded_header(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", True)
    response = client.post(
        "/api/bookings/create",
        headers={
            "x-vercel-forwarded-for": "198.51.100.10",
            "x-forwarded-for": "203.0.113.99",
        },
        json={
            "name": "No Match",
            "phone": "+919876543210",
            "sharing_needed": 20,
            "visit_time": "6pm",
            "hostel_id": "test-hostel",
        },
    )
    assert response.status_code == 409
    with database.read_connection() as connection:
        ip_counter = connection.execute(
            "SELECT request_count FROM booking_rate_limits WHERE scope = 'ip' AND subject_hash = ?",
            (hash_address("public-booking-ip:198.51.100.10"),),
        ).fetchone()
        spoofed_counter = connection.execute(
            "SELECT request_count FROM booking_rate_limits WHERE scope = 'ip' AND subject_hash = ?",
            (hash_address("public-booking-ip:203.0.113.99"),),
        ).fetchone()
    assert ip_counter["request_count"] == 1
    assert spoofed_counter is None

    missing_ip = client.post(
        "/api/bookings/create",
        json={
            "name": "No Match",
            "phone": "+919876543211",
            "sharing_needed": 20,
            "visit_time": "6pm",
            "hostel_id": "test-hostel",
        },
    )
    assert missing_ip.status_code == 503


def test_booking_budget_filter_and_cancel_release_room(logged_in_client):
    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    platform_headers = {"X-CSRF-Token": login_platform(client)}
    assert client.patch(
        "/api/rooms/room-101/rent", json={"monthly_rent": 6500}, headers=platform_headers
    ).status_code == 200
    floor = client.post(
        "/api/platform/hostels/test-hostel/floors", json={"floor_number": 2}, headers=platform_headers
    )
    assert floor.status_code == 201
    second_room = client.post(
        f"/api/platform/floors/{floor.json()['id']}/rooms",
        json={"room_number": "201", "share_count": 2, "monthly_rent": 5000},
        headers=platform_headers,
    )
    assert second_room.status_code == 201

    too_low = client.post(
        "/api/bookings/create",
        json={"name": "Budget Resident", "phone": "+919876543210", "sharing_needed": 2, "budget": 4500, "visit_time": "5pm", "hostel_id": "test-hostel"},
    )
    assert too_low.status_code == 409
    matched = client.post(
        "/api/bookings/create",
        json={"name": "Budget Resident", "phone": "+919876543210", "sharing_needed": 2, "budget": 5500, "visit_time": "5pm", "hostel_id": "test-hostel"},
    )
    assert matched.status_code == 201
    assert matched.json()["room_no"] == "201"
    cancelled = client.delete(f"/api/bookings/{matched.json()['booking_id']}", headers=headers)
    assert cancelled.status_code == 200
    assert client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"}).json()["vacant_count"] == 2
    with database.read_connection() as connection:
        cancelled_booking = connection.execute(
            "SELECT source_ip_hash FROM bookings WHERE id = ?", (matched.json()["booking_id"],)
        ).fetchone()
    assert cancelled_booking["source_ip_hash"] is None


def test_expired_booking_releases_room_and_cannot_be_confirmed(logged_in_client):
    client, csrf = logged_in_client
    booking = client.post(
        "/api/bookings/create",
        json={"name": "Expired Booking", "phone": "+919876543210", "visit_time": "7pm", "hostel_id": "test-hostel"},
    )
    assert booking.status_code == 201
    booking_id = booking.json()["booking_id"]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE bookings SET reservation_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", booking_id),
        )

    assert client.get("/api/vacancy/live", params={"hostel_id": "test-hostel"}).json()["vacant_count"] == 1
    assert client.get("/api/bookings").json() == []
    assert client.post(
        f"/api/bookings/confirm/{booking_id}", headers={"X-CSRF-Token": csrf}
    ).status_code == 404
    rebooked = client.post(
        "/api/bookings/create",
        json={"name": "New Visit", "phone": "+919876543211", "visit_time": "8pm", "hostel_id": "test-hostel"},
    )
    assert rebooked.status_code == 201


def test_retention_cleanup_clears_expired_booking_identifiers(logged_in_client):
    client, _ = logged_in_client
    booking = client.post(
        "/api/bookings/create",
        json={
            "name": "Expired Booking",
            "phone": "+919876543210",
            "visit_time": "7pm",
            "hostel_id": "test-hostel",
        },
    )
    assert booking.status_code == 201
    booking_id = booking.json()["booking_id"]
    with database.transaction() as connection:
        connection.execute(
            "UPDATE bookings SET reservation_expires_at = ? WHERE id = ?",
            ("2000-01-01T00:00:00+00:00", booking_id),
        )
        connection.execute(
            "UPDATE booking_rate_limits SET window_start = ?",
            ("2000-01-01T00:00:00+00:00",),
        )

    retention_module.purge_expired_records(now=datetime.now(timezone.utc))

    with database.read_connection() as connection:
        expired_booking = connection.execute(
            "SELECT source_ip_hash FROM bookings WHERE id = ?", (booking_id,)
        ).fetchone()
        counter_count = connection.execute("SELECT COUNT(*) FROM booking_rate_limits").fetchone()[0]
    assert expired_booking["source_ip_hash"] is None
    assert counter_count == 0


def test_whatsapp_webhook_rejects_oversized_body(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    client, _ = logged_in_client
    monkeypatch.setattr(config, "WHATSAPP_APP_SECRET", "test-app-secret")
    monkeypatch.setattr(main_module, "MAX_WHATSAPP_WEBHOOK_BYTES", 1)

    response = client.post(
        "/api/webhook",
        content=b"{}",
        headers={"Content-Type": "application/json"},
    )

    assert response.status_code == 413


def test_qr_generation_and_signed_whatsapp_booking_flow(logged_in_client, monkeypatch: pytest.MonkeyPatch):
    import hashlib
    import hmac
    import json

    client, csrf = logged_in_client
    headers = {"X-CSRF-Token": csrf}
    platform_headers = {"X-CSRF-Token": login_platform(client)}
    monkeypatch.setattr(config, "WHATSAPP_BUSINESS_NUMBER", "919900001111")
    qr = client.get("/api/qr/test-hostel")
    assert qr.status_code == 200
    assert qr.headers["content-type"] == "image/png"
    assert qr.content.startswith(b"\x89PNG\r\n\x1a\n")

    monkeypatch.setattr(config, "WHATSAPP_VERIFY_TOKEN", "local-verify-token")
    verification_params = {
        "hub.mode": "subscribe",
        "hub.verify_token": "local-verify-token",
        "hub.challenge": "12345",
    }
    for path in ("/api/webhook/whatsapp", "/api/webhook"):
        verify = client.get(path, params=verification_params)
        assert verify.status_code == 200
        assert verify.text == "12345"

    assert client.patch(
        "/api/rooms/room-101/rent", json={"monthly_rent": 6500}, headers=platform_headers
    ).status_code == 200
    with database.transaction() as connection:
        for room_number in range(102, 107):
            connection.execute(
                "INSERT INTO rooms (id, floor_id, room_number, share_count, monthly_rent_paise, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    f"room-{room_number}",
                    "test-floor-1",
                    str(room_number),
                    4,
                    650000,
                    "2026-01-01T00:00:00+00:00",
                ),
            )
        connection.execute(
            "INSERT INTO rooms (id, floor_id, room_number, share_count, monthly_rent_paise, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            ("room-201", "test-floor-1", "201", 2, 500000, "2026-01-01T00:00:00+00:00"),
        )
    monkeypatch.setattr(config, "WHATSAPP_APP_SECRET", "test-app-secret")
    monkeypatch.setattr(config, "WHATSAPP_ACCESS_TOKEN", "test-access-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "test-phone-id")
    sent_messages: list[str] = []
    invalid_signature = client.post(
        "/api/webhook",
        content=b"{}",
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=invalid"},
    )
    assert invalid_signature.status_code == 403

    async def capture_message(to: str, message: str) -> None:
        sent_messages.append(message)

    monkeypatch.setattr("app.main._send_whatsapp_message", capture_message)
    incoming_messages = (
        "Hi CHECK VACANCY HOSTELID_test-hostel",
        "4 sharing",
        "my name is Rahul, visit at 6pm",
    )
    for index, text in enumerate(incoming_messages):
        body = json.dumps(
            {"entry": [{"changes": [{"value": {"messages": [{"from": "919876543210", "text": {"body": text}}]}}]}]},
            separators=(",", ":"),
        ).encode()
        signature = "sha256=" + hmac.new(b"test-app-secret", body, hashlib.sha256).hexdigest()
        response = client.post(
            "/api/webhook" if index == 0 else "/api/webhook/whatsapp",
            content=body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": signature},
        )
        assert response.status_code == 200

    assert "2 sharing: Rs 5,000/month" in sent_messages[0]
    assert "4 sharing: Rs 6,500/month" in sent_messages[0]
    assert "Room 101" not in sent_messages[0]
    assert "Room 101" in sent_messages[1]
    assert "Room 105" in sent_messages[1]
    assert "Room 106" not in sent_messages[1]
    assert sent_messages[1].count("Room ") == 5
    assert "Room 101 reserved" in sent_messages[2]
    assert len(client.get("/api/bookings").json()) == 1


def test_first_admin_signup_is_local_only_and_single_use(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    data_dir = tmp_path / "first-admin-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    with TestClient(app, client=("203.0.113.20", 5000)) as remote_client:
        assert remote_client.get("/api/setup-status").json() == {"setup_required": False}
        remote_signup = remote_client.post(
            "/api/setup-admin",
            json={"username": "first-admin", "password": "First-admin-test-password1!"},
        )
        assert remote_signup.status_code == 403

    with TestClient(app, client=("127.0.0.1", 5000)) as local_client:
        assert local_client.get("/api/setup-status").json() == {"setup_required": True}
        signup = local_client.post(
            "/api/setup-admin",
            json={"username": "first-admin", "password": "First-admin-test-password1!"},
        )
        assert signup.status_code == 201
        assert signup.json()["user"] == {"username": "first-admin", "role": "admin"}
        assert local_client.get("/api/session").json()["user"]["username"] == "first-admin"
        assert local_client.get("/api/setup-status").json() == {"setup_required": False}
        second_signup = local_client.post(
            "/api/setup-admin",
            json={"username": "second-admin", "password": "Second-admin-test-password1!"},
        )
        assert second_signup.status_code == 409


def test_owner_self_signup_requires_email_code_and_creates_first_hostel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "owner-signup-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    sent_codes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "app.main.send_owner_account_code",
        lambda email, code, purpose: sent_codes.append((email, code, purpose)),
    )

    with TestClient(app, client=("203.0.113.30", 5000)) as client:
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO staff "
                "(id, owner_id, username, password_hash, role, owner_referral_code, created_at) "
                "VALUES (?, ?, ?, ?, 'admin', ?, ?)",
                (
                    "referring-owner",
                    "referring-owner",
                    "referring-owner",
                    "unused-password-hash",
                    "HAVEN-ABCD234567",
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        invalid_referral = client.post(
            "/api/owner/sign-up",
            json={
                "owner_name": "Asha Rao",
                "hostel_name": "Green Haven",
                "hostel_address": "12 Palm Street, Central District",
                "location": "Near Central Park",
                "mobile": "9876543210",
                "email": "Asha.Owner@example.com",
                "password": "Owner-Strong1!",
                "referral_code": "HAVEN-NOTVALID",
            },
        )
        assert invalid_referral.status_code == 422
        signup = client.post(
            "/api/owner/sign-up",
            json={
                "owner_name": "Asha Rao",
                "hostel_name": "Green Haven",
                "hostel_address": "12 Palm Street, Central District",
                "location": "Near Central Park",
                "mobile": "9876543210",
                "email": "Asha.Owner@example.com",
                "password": "Owner-Strong1!",
                "referral_code": "haven-abcd234567",
            },
        )
        assert signup.status_code == 201
        assert len(sent_codes) == 1
        assert sent_codes[0][0] == "asha.owner@example.com"
        assert sent_codes[0][2] == "email_verification"
        assert client.post(
            "/api/session",
            json={"username": "asha.owner@example.com", "password": "Owner-Strong1!"},
        ).status_code == 401

        resent = client.post(
            "/api/owner/sign-up/resend",
            json={"email": "asha.owner@example.com"},
        )
        assert resent.status_code == 200
        assert len(sent_codes) == 2
        wrong_code = "00000000" if sent_codes[1][1] != "00000000" else "00000001"
        invalid = client.post(
            "/api/owner/sign-up/confirm",
            json={"email": "asha.owner@example.com", "code": wrong_code},
        )
        assert invalid.status_code == 400
        verified = client.post(
            "/api/owner/sign-up/confirm",
            json={"email": "asha.owner@example.com", "code": sent_codes[1][1]},
        )
        assert verified.status_code == 200
        assert verified.json()["user"]["email_verified"] is True
        assert client.get("/api/session").json()["user"]["onboarding_required"] is False
        dashboard = client.get("/api/dashboard")
        assert dashboard.status_code == 200
        assert dashboard.json()["hostels"][0]["name"] == "Green Haven"
        assert dashboard.json()["hostels"][0]["address"] == "12 Palm Street, Central District"
        assert dashboard.json()["hostels"][0]["location"] == "Near Central Park"
        assert dashboard.json()["hostels"][0]["owner_mobile"] == "+919876543210"
        with database.read_connection() as connection:
            owner = connection.execute(
                "SELECT subscription_required, trial_started_at FROM staff "
                "WHERE email_hash = ?",
                (main_module._owner_email_hash("asha.owner@example.com"),),
            ).fetchone()
        assert owner["subscription_required"] == 1
        assert owner["trial_started_at"]
        assert dashboard.json()["summary"]["subscription"]["status"] == "trial"
        assert dashboard.json()["summary"]["subscription"]["active"] is True
        referral_code = dashboard.json()["user"]["owner_referral_code"]
        assert referral_code.startswith("HAVEN-")
        assert len(referral_code) == 16

        with database.read_connection() as connection:
            owner = connection.execute(
                "SELECT client_name_ciphertext, email_ciphertext, email_hash, referral_code, "
                "owner_referral_code, referred_by_owner_id, active, email_verified_at, password_reset_required "
                "FROM staff WHERE email_hash IS NOT NULL"
            ).fetchone()
            hostel_private = connection.execute(
                "SELECT address_ciphertext, location_ciphertext FROM hostels WHERE name = 'Green Haven'"
            ).fetchone()
            hostel = connection.execute(
                "SELECT owner_mobile_ciphertext FROM hostels WHERE name = ?",
                ("Green Haven",),
            ).fetchone()
        assert owner["active"] == 1
        assert owner["email_verified_at"]
        assert owner["password_reset_required"] == 0
        assert owner["referral_code"] == "HAVEN-ABCD234567"
        assert owner["owner_referral_code"] == referral_code
        assert owner["referred_by_owner_id"] == "referring-owner"
        assert "Asha Rao" not in owner["client_name_ciphertext"]
        assert "asha.owner@example.com" not in owner["email_ciphertext"]
        assert "12 Palm Street" not in hostel_private["address_ciphertext"]
        assert "Central Park" not in hostel_private["location_ciphertext"]
        assert "9876543210" not in hostel["owner_mobile_ciphertext"]

    with TestClient(app) as returning_owner:
        login = returning_owner.post(
            "/api/session",
            json={"username": "asha.owner@example.com", "password": "Owner-Strong1!"},
        )
        assert login.status_code == 200
        assert login.json()["user"]["onboarding_required"] is False


def test_marketing_referral_code_is_attributed_to_owner_signup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "marketing-referral-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))
    sent_codes: list[tuple[str, str, str]] = []
    monkeypatch.setattr(
        "app.main.send_owner_account_code",
        lambda email, code, purpose: sent_codes.append((email, code, purpose)),
    )

    with TestClient(app, client=("203.0.113.31", 5000)) as client:
        platform_csrf = login_platform(client)
        with database.transaction() as connection:
            connection.execute(
                "INSERT INTO marketing_referral_codes "
                "(id, code, influencer_name, active, created_by, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, ?, ?, ?)",
                (
                    "marketing-code",
                    "INFLUENCER-1",
                    "@Influencer",
                    "platform-admin",
                    datetime.now(timezone.utc).isoformat(),
                    datetime.now(timezone.utc).isoformat(),
                ),
            )
        signup = client.post(
            "/api/owner/sign-up",
            json={
                "owner_name": "Nisha Owner",
                "hostel_name": "Influencer Hostel",
                "hostel_address": "8 Campus Road",
                "location": "University Area",
                "mobile": "9876543211",
                "email": "nisha.owner@example.com",
                "password": "Owner-Strong2!",
                "referral_code": "influencer-1",
            },
        )
        assert signup.status_code == 201
        verified = client.post(
            "/api/owner/sign-up/confirm",
            json={"email": "nisha.owner@example.com", "code": sent_codes[0][1]},
        )
        assert verified.status_code == 200
        with database.read_connection() as connection:
            attributed_owner = connection.execute(
                "SELECT marketing_referral_code_id, referral_code FROM staff "
                "WHERE email_hash = ?",
                (main_module._owner_email_hash("nisha.owner@example.com"),),
            ).fetchone()
        assert attributed_owner["marketing_referral_code_id"] == "marketing-code"
        assert attributed_owner["referral_code"] == "INFLUENCER-1"
        referral_dashboard = client.get("/api/platform/dashboard").json()
        referral = next(
            item for item in referral_dashboard["marketing_referral_codes"]
            if item["id"] == "marketing-code"
        )
        assert referral["signup_count"] == 1
        assert referral["joinings"][0]["owner_name"] == "Nisha Owner"
        assert referral["joinings"][0]["owner_email"] == "nisha.owner@example.com"
        assert referral["joinings"][0]["hostels"][0]["hostel_name"] == "Influencer Hostel"
        assert referral["joinings"][0]["hostels"][0]["address"] == "8 Campus Road"
        assert referral["joinings"][0]["hostels"][0]["location"] == "University Area"
        assert referral["joinings"][0]["hostels"][0]["owner_mobile"] == "+919876543211"


def test_existing_owner_accounts_receive_unique_referral_codes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    data_dir = tmp_path / "owner-referral-migration-data"
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    database.initialize_database()

    with database.transaction() as connection:
        for owner_id in ("existing-owner-one", "existing-owner-two"):
            connection.execute(
                "INSERT INTO staff (id, owner_id, username, password_hash, role, created_at) "
                "VALUES (?, ?, ?, ?, 'admin', ?)",
                (owner_id, owner_id, owner_id, "unused", "2026-01-01T00:00:00+00:00"),
            )
        connection.execute("DELETE FROM schema_migrations WHERE version = 28")

    database.initialize_database()
    with database.read_connection() as connection:
        codes = [
            row["owner_referral_code"]
            for row in connection.execute(
                "SELECT owner_referral_code FROM staff WHERE id LIKE 'existing-owner-%' ORDER BY id"
            ).fetchall()
        ]
    assert len(codes) == 2
    assert all(code.startswith("HAVEN-") and len(code) == 16 for code in codes)
    assert len(set(codes)) == 2


@pytest.mark.parametrize(
    ("joining", "expected"),
    [
        (date(2026, 1, 31), date(2026, 2, 28)),
        (date(2024, 1, 31), date(2024, 2, 29)),
        (date(2026, 5, 31), date(2026, 6, 30)),
        (date(2026, 12, 31), date(2027, 1, 31)),
    ],
)
def test_monthly_payment_date_clamps_to_month_end(joining: date, expected: date):
    assert due_date_after_one_month(joining) == expected


def test_postgres_schema_and_placeholders_are_serverless_compatible():
    assert "BIGSERIAL PRIMARY KEY" in POSTGRES_SCHEMA
    assert "AUTOINCREMENT" not in POSTGRES_SCHEMA
    assert "COLLATE NOCASE" not in POSTGRES_SCHEMA
    assert prepare_postgres_statement("SELECT id FROM residents WHERE room_id = ? AND bed_number = ?") == (
        "SELECT id FROM residents WHERE room_id = %s AND bed_number = %s"
    )
    assert prepare_postgres_statement("INSERT OR IGNORE INTO rooms (id) VALUES (?)").endswith(
        "VALUES (%s) ON CONFLICT DO NOTHING"
    )


def test_postgres_staff_auth_columns_are_ensured_for_existing_databases():
    statements: list[str] = []

    class RecordingConnection:
        def execute(self, statement: str, parameters=()):
            statements.append(statement)
            return None

    database._ensure_postgres_staff_auth_columns(RecordingConnection())

    for column in (
        "email_ciphertext",
        "email_hash",
        "email_verified_at",
        "password_reset_required",
        "owner_id",
        "subscription_required",
        "trial_started_at",
    ):
        assert any(
            statement.startswith(f"ALTER TABLE staff ADD COLUMN IF NOT EXISTS {column} ")
            for statement in statements
        )


def test_vercel_blob_upload_stores_only_encrypted_document_bytes(monkeypatch: pytest.MonkeyPatch):
    plaintext = b"private-resident-document-content"
    uploaded: dict[str, object] = {}
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-only-token")

    class FakeResponse:
        def raise_for_status(self):
            return None

        def json(self):
            return {"url": "https://test-store.private.blob.vercel-storage.com/resident-documents/test.enc"}

    def fake_put(url, content, headers, timeout):
        uploaded.update({"url": url, "content": content, "headers": headers})
        return FakeResponse()

    def fake_get(url, headers, timeout):
        assert headers["Authorization"] == "Bearer test-only-token"
        class DownloadResponse:
            content = uploaded["content"]

            def raise_for_status(self):
                return None

        return DownloadResponse()

    monkeypatch.setattr("app.storage.httpx.put", fake_put)
    monkeypatch.setattr("app.storage.httpx.get", fake_get)

    location = save_encrypted_document(plaintext)
    assert location == "https://test-store.private.blob.vercel-storage.com/resident-documents/test.enc"
    assert uploaded["content"] != plaintext
    assert decrypt_bytes(uploaded["content"]) == plaintext
    assert uploaded["headers"]["Authorization"] == "Bearer test-only-token"
    assert uploaded["headers"]["x-vercel-blob-access"] == "private"
    assert read_document(location) == plaintext