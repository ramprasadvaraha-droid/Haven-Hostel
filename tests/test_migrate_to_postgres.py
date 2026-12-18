from contextlib import contextmanager
import sqlite3

import pytest

from app import config, database
from app import migrate_to_postgres as migration


def test_migration_includes_every_persistent_application_table():
    assert len(migration.SCHEMA_TABLES) == len(set(migration.SCHEMA_TABLES))
    assert set(migration.TABLES) | set(migration.NON_TRANSFERRED_TABLES) == set(
        migration.SCHEMA_TABLES
    )
    assert {
        "resident_account_entries",
        "monthly_report_deliveries",
        "registration_applications",
        "bookings",
        "audit_log",
    } <= set(migration.TABLES)


def test_migration_refuses_nonempty_target_table():
    class Result:
        def __init__(self, rows=()):
            self.rows = rows

        def fetchall(self):
            return self.rows

        def fetchone(self):
            return (1,)

    class Connection:
        def execute(self, statement):
            if "information_schema.tables" in statement:
                return Result([{"table_name": "platform_accounts"}])
            return Result()

    with pytest.raises(RuntimeError, match="platform_accounts"):
        migration._assert_empty_target(Connection())


def test_target_schema_history_is_not_treated_as_user_data():
    class Result:
        def fetchall(self):
            return [{"table_name": "schema_migrations"}]

    class Connection:
        def execute(self, statement):
            assert "information_schema.tables" in statement
            return Result()

    migration._assert_empty_target(Connection())


def test_migration_refuses_incomplete_initialized_target():
    class Result:
        def fetchall(self):
            return [{"table_name": "staff"}]

    class Connection:
        def execute(self, _statement):
            return Result()

    with pytest.raises(RuntimeError, match="schema is incomplete"):
        migration._assert_empty_target(Connection(), require_all_tables=True)


def test_migration_copies_all_encrypted_file_references_once(monkeypatch: pytest.MonkeyPatch):
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.executescript(
        """
        CREATE TABLE documents (encrypted_path TEXT);
        CREATE TABLE hostel_photos (encrypted_path TEXT);
        CREATE TABLE resident_complaint_photos (encrypted_path TEXT);
        CREATE TABLE registration_applications (
            person_photo_path TEXT,
            aadhaar_photo_path TEXT
        );
        INSERT INTO documents VALUES ('shared.enc');
        INSERT INTO hostel_photos VALUES ('hostel.enc');
        INSERT INTO resident_complaint_photos VALUES ('complaint.enc');
        INSERT INTO registration_applications VALUES ('shared.enc', NULL);
        """
    )
    reads = []
    uploads = []

    def read_file(location: str) -> bytes:
        reads.append(location)
        return f"encrypted:{location}".encode()

    def upload_file(pathname: str, contents: bytes) -> str:
        uploads.append((pathname, contents))
        return f"https://example.private.blob.vercel-storage.com/{pathname}"

    monkeypatch.setattr(migration, "read_encrypted_object", read_file)
    monkeypatch.setattr(migration, "put_encrypted_blob", upload_file)
    try:
        migrated_paths = migration._copy_encrypted_objects(source)
    finally:
        source.close()

    assert set(migrated_paths) == {"shared.enc", "hostel.enc", "complaint.enc"}
    assert sorted(reads) == ["complaint.enc", "hostel.enc", "shared.enc"]
    assert len(uploads) == 3
    assert all(path.startswith("hostel-migration/") for path, _ in uploads)


def test_migration_imports_persistent_data_without_changing_sqlite_source(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
):
    source_path = tmp_path / "source.sqlite3"
    target_path = tmp_path / "target.sqlite3"
    source = sqlite3.connect(source_path)
    source.execute("PRAGMA foreign_keys = ON")
    source.executescript(database.SCHEMA)
    source.executescript(
        """
        INSERT INTO staff (id, username, password_hash, role, created_at)
        VALUES ('staff-1', 'admin', 'hash', 'admin', '2026-01-01');
        INSERT INTO hostels (id, name, created_by, created_at)
        VALUES ('hostel-1', 'Test Hostel', 'staff-1', '2026-01-01');
        INSERT INTO floors (id, hostel_id, floor_number, created_at)
        VALUES ('floor-1', 'hostel-1', 1, '2026-01-01');
        INSERT INTO rooms (id, floor_id, room_number, share_count, created_at)
        VALUES ('room-1', 'floor-1', '101', 1, '2026-01-01');
        INSERT INTO residents (
            id, name_ciphertext, mobile_ciphertext, room_id, bed_number, joining_date,
            payment_due_date, payment_status, created_by, created_at
        ) VALUES (
            'resident-1', 'name', 'mobile', 'room-1', 1, '2026-01-01',
            '2026-02-01', 'unpaid', 'staff-1', '2026-01-01'
        );
        INSERT INTO documents (
            id, resident_id, kind, encrypted_path, media_type, created_at
        ) VALUES (
            'document-1', 'resident-1', 'person_photo', 'shared.enc', 'image/jpeg', '2026-01-01'
        );
        INSERT INTO hostel_photos (
            id, hostel_id, encrypted_path, media_type, size_bytes, created_at
        ) VALUES (
            'photo-1', 'hostel-1', 'shared.enc', 'image/jpeg', 1, '2026-01-01'
        );
        INSERT INTO sessions (token_hash, csrf_token, staff_id, expires_at, created_at)
        VALUES ('session-hash', 'csrf', 'staff-1', '2026-02-01', '2026-01-01');
        INSERT INTO login_attempts (username, address_hash, succeeded, attempted_at)
        VALUES ('admin', 'address-hash', 1, '2026-01-01');
        INSERT INTO audit_log (id, staff_id, action, entity_type, created_at)
        VALUES (7, 'staff-1', 'test', 'test', '2026-01-01');
        """
    )
    source.commit()
    source.close()

    class Destination:
        def __init__(self):
            self.connection = sqlite3.connect(target_path)
            self.connection.row_factory = sqlite3.Row

        def execute(self, statement, parameters=()):
            if "information_schema.tables" in statement:
                cursor = self.connection.execute(
                    "SELECT name AS table_name FROM sqlite_master "
                    "WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
                )
                return cursor
            if statement.startswith("LOCK TABLE ") or "pg_get_serial_sequence" in statement:
                return self.connection.execute("SELECT 1")
            return self.connection.execute(statement, parameters)

        def commit(self):
            self.connection.commit()

        def rollback(self):
            self.connection.rollback()

        def close(self):
            self.connection.close()

    def connect_destination():
        return Destination()

    @contextmanager
    def read_connection():
        connection = connect_destination()
        try:
            yield connection
        finally:
            connection.close()

    @contextmanager
    def transaction():
        connection = connect_destination()
        try:
            connection.execute("BEGIN")
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize_database():
        connection = sqlite3.connect(target_path)
        try:
            connection.executescript(database.SCHEMA)
            connection.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (40, 'initialized')"
            )
            connection.commit()
        finally:
            connection.close()

    monkeypatch.setattr(config, "DATABASE_URL", "postgresql://user:pass@db.example/test")
    monkeypatch.setattr(config, "DATABASE_PATH", source_path)
    monkeypatch.setattr(database, "read_connection", read_connection)
    monkeypatch.setattr(database, "transaction", transaction)
    monkeypatch.setattr(database, "initialize_database", initialize_database)
    monkeypatch.setattr(migration, "read_encrypted_object", lambda _path: b"encrypted")
    monkeypatch.setattr(
        migration,
        "put_encrypted_blob",
        lambda pathname, _contents: f"https://example.private.blob.vercel-storage.com/{pathname}",
    )

    imported = migration.migrate()

    assert imported["staff"] == 1
    assert imported["residents"] == 1
    assert imported["audit_log"] == 1
    with sqlite3.connect(target_path) as target:
        assert target.execute("SELECT active FROM floors WHERE id = 'floor-1'").fetchone()[0] in (1, True)
        document_path = target.execute(
            "SELECT encrypted_path FROM documents WHERE id = 'document-1'"
        ).fetchone()[0]
        photo_path = target.execute(
            "SELECT encrypted_path FROM hostel_photos WHERE id = 'photo-1'"
        ).fetchone()[0]
        assert document_path == photo_path
        assert document_path.startswith("https://example.private.blob.vercel-storage.com/")
        assert target.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
        assert target.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == 0
        assert target.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == 1
        assert target.execute(
            "SELECT version FROM schema_migrations WHERE version = 40"
        ).fetchone()[0] == 40

    with sqlite3.connect(source_path) as original:
        assert original.execute("SELECT COUNT(*) FROM staff").fetchone()[0] == 1
        assert original.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 1
        assert original.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


@pytest.mark.parametrize(
    "database_url",
    [
        "sqlite:///not-postgres",
        "postgresql://user:pass@example-pooler.example/db",
    ],
)
def test_migration_requires_direct_postgres_url(
    monkeypatch: pytest.MonkeyPatch,
    database_url: str,
):
    monkeypatch.setattr(config, "DATABASE_URL", database_url)

    with pytest.raises(RuntimeError, match="direct"):
        migration._validate_target_url()
