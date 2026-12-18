import asyncio
import socket
from pathlib import Path
from threading import Thread
import time
from typing import Iterator

import pytest
import uvicorn
from cryptography.fernet import Fernet
from playwright.async_api import async_playwright, expect

from app import config
from app.main import app


@pytest.fixture
def isolated_browser_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[str]:
    data_dir = tmp_path / "browser-data"
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DATABASE_PATH", data_dir / "hostel.sqlite3")
    monkeypatch.setattr(config, "DOCUMENTS_DIR", data_dir / "documents")
    monkeypatch.setattr(config, "BACKUPS_DIR", data_dir / "backups")
    monkeypatch.setattr(config, "DATABASE_URL", "")
    monkeypatch.setattr(config, "BLOB_READ_WRITE_TOKEN", "")
    monkeypatch.setattr(config, "VERCEL_DEPLOYMENT", False)
    monkeypatch.setattr(config, "COOKIE_SECURE", False)
    monkeypatch.setenv("HOSTEL_ENCRYPTION_KEY", Fernet.generate_key().decode("ascii"))

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="error",
            access_log=False,
        )
    )
    server_thread = Thread(target=server.run, daemon=True)
    server_thread.start()
    deadline = time.monotonic() + 15
    while not server.started and server_thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.025)
    if not server.started:
        server.should_exit = True
        server_thread.join(timeout=5)
        pytest.fail("The isolated browser-test server did not start.")

    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        server_thread.join(timeout=10)
        assert not server_thread.is_alive(), "The isolated browser-test server did not stop."


def test_resident_email_code_button_blocks_rapid_duplicate_requests(isolated_browser_app: str):
    async def exercise_browser() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            context = await browser.new_context(service_workers="block")
            page = await context.new_page()
            page_errors: list[str] = []
            page.on("pageerror", lambda error: page_errors.append(str(error)))

            async def no_resident_session(route) -> None:
                await route.fulfill(status=401, json={"detail": "Sign in to continue."})

            requests: list[dict[str, str]] = []

            async def delayed_code_response(route) -> None:
                requests.append(route.request.post_data_json)
                await asyncio.sleep(0.25)
                await route.fulfill(
                    status=200,
                    json={"challenge_id": "first-challenge", "message": "A code has been sent."},
                )

            verified_payloads: list[dict[str, str]] = []

            async def reject_verification(route) -> None:
                verified_payloads.append(route.request.post_data_json)
                await route.fulfill(status=401, json={"detail": "Invalid test code."})

            await page.route("**/api/resident/session", no_resident_session)
            await page.route("**/api/resident/login/request", delayed_code_response)
            await page.route("**/api/resident/login/verify", reject_verification)
            await page.goto(f"{isolated_browser_app}/resident/")
            await page.locator("#resident-email").fill("resident@example.com")

            request_button = page.locator("#use-email-code")
            await request_button.click()
            await expect(request_button).to_be_disabled()
            await request_button.dispatch_event("click")
            await expect(page.locator("#otp-form")).to_be_visible()
            assert requests == [{"email": "resident@example.com"}]

            await page.locator("#resident-otp").fill("123456")
            await page.locator("#otp-form button[type='submit']").click()
            assert verified_payloads == [
                {"challenge_id": "first-challenge", "code": "123456"}
            ]
            assert page_errors == []
            await browser.close()

    asyncio.run(exercise_browser())


def test_resident_email_code_response_is_ignored_if_email_changes(isolated_browser_app: str):
    async def exercise_browser() -> None:
        async with async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            context = await browser.new_context(service_workers="block")
            page = await context.new_page()

            async def no_resident_session(route) -> None:
                await route.fulfill(status=401, json={"detail": "Sign in to continue."})

            async def delayed_code_response(route) -> None:
                await asyncio.sleep(0.25)
                await route.fulfill(
                    status=200,
                    json={"challenge_id": "stale-challenge", "message": "A code has been sent."},
                )

            await page.route("**/api/resident/session", no_resident_session)
            await page.route("**/api/resident/login/request", delayed_code_response)
            await page.goto(f"{isolated_browser_app}/resident/")
            await page.locator("#resident-email").fill("first@example.com")
            await page.locator("#use-email-code").click()
            await page.locator("#resident-email").fill("second@example.com")

            await expect(page.locator("#login-status")).to_have_text(
                "The email changed while the code was being sent. Request a new code."
            )
            await expect(page.locator("#password-form")).to_be_visible()
            await expect(page.locator("#otp-form")).to_be_hidden()
            await expect(page.locator("#use-email-code")).to_be_enabled()
            await browser.close()

    asyncio.run(exercise_browser())
