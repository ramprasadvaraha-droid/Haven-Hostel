import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
import uuid

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg import sql
from cryptography.fernet import Fernet

from app import config, database, main as main_module
from app.main import app
from app.security import encrypt_text, hash_password


@pytest.fixture
def isolated_postgres_schema(monkeypatch: pytest.MonkeyPatch):
    database_url = os.environ.get("HOSTEL_TEST_POSTGRES_URL")
    if not database_url:
        pytest.skip("Set HOSTEL_TEST_POSTGRES_URL to a dedicated Postgres test database.")

    parsed_url = urlsplit(database_url)
    if not parsed_url.hostname or "-pooler" in parsed_url.hostname:
        pytest.fail("HOSTEL_TEST_POSTGRES_URL must use a direct Postgres connection.")

    schema_name = f"haven_test_{uuid.uuid4().hex}"
    with psycopg.connect(database_url, autocommit=True) as connection:
        connection.execute(
            sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name))
        )

    query = [(key, value) for key, value in parse_qsl(parsed_url.query) if key != "options"]
    query.append(("options", f"-csearch_path={schema_name}"))
    isolated_url = urlunsplit(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            parsed_url.path,
            urlencode(query),
            parsed_url.fragment,
        )
    )
    monkeypatch.setattr(config, "DATABASE_URL", isolated_url)
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "test-only-blob-token")
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", False)
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    try:
        yield
    finally:
        with psycopg.connect(database_url, autocommit=True) as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema_name))
            )


@pytest.mark.parametrize("portal", ["owner", "platform"])
def test_postgres_password_reset_code_is_single_use_under_concurrency(
    isolated_postgres_schema,
    monkeypatch: pytest.MonkeyPatch,
    portal: str,
):
    sent_codes: list[str] = []
    monkeypatch.setattr(config, "HOSTEL_SMTP_HOST", "smtp.example.com")
    monkeypatch.setattr(config, "HOSTEL_SMTP_FROM", "no-reply@example.com")

    with TestClient(app) as setup_client:
        if portal == "owner":
            now = main_module.datetime.now(main_module.timezone.utc).isoformat()
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO staff "
                    "(id, owner_id, username, email_ciphertext, email_hash, email_verified_at, "
                    "password_hash, role, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'admin', ?)",
                    (
                        "owner-test",
                        "owner-test",
                        "owner-test",
                        encrypt_text("owner@example.com"),
                        main_module._owner_email_hash("owner@example.com"),
                        now,
                        hash_password("Owner-Initial1!"),
                        now,
                    ),
                )
            monkeypatch.setattr(
                main_module,
                "send_owner_account_code",
                lambda _email, code, _purpose: sent_codes.append(code),
            )
            request = setup_client.post("/api/password/forgot", json={"username": "owner-test"})
            reset_path = "/api/password/reset"
            username = "owner-test"
        else:
            now = main_module.datetime.now(main_module.timezone.utc).isoformat()
            with database.transaction() as connection:
                connection.execute(
                    "INSERT INTO platform_accounts "
                    "(id, username, password_hash, recovery_email, created_at) VALUES (?, ?, ?, ?, ?)",
                    (
                        "platform-test",
                        "platform-test",
                        hash_password("Platform-Initial1!"),
                        "platform@example.com",
                        now,
                    ),
                )
            monkeypatch.setattr(
                main_module,
                "send_platform_password_reset_code",
                lambda _email, code: sent_codes.append(code),
            )
            request = setup_client.post(
                "/api/platform/password/forgot",
                json={"username": "platform-test"},
            )
            reset_path = "/api/platform/password/reset"
            username = "platform-test"

        assert request.status_code == 200
        assert len(sent_codes) == 1
        reset_code = sent_codes[0]
        barrier = Barrier(2)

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
                    (
                        (first_client, "First-reset-password1!"),
                        (second_client, "Second-reset-password2!"),
                    ),
                )
            )

    assert sorted(response.status_code for response in responses) == [200, 400]
