import hashlib
import re
import sqlite3
import uuid
from urllib.parse import urlsplit

from app import config, database
from app.storage import put_encrypted_blob, read_encrypted_object


SCHEMA_TABLES = tuple(
    dict.fromkeys(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", database.SCHEMA))
)
NON_TRANSFERRED_TABLES = frozenset(
    {
        "sessions",
        "platform_sessions",
        "platform_password_resets",
        "staff_email_verifications",
        "staff_password_resets",
        "resident_login_challenges",
        "resident_login_sessions",
        "resident_login_rate_limits",
        "booking_rate_limits",
        "login_attempts",
        "schema_migrations",
    }
)
TABLES = tuple(table for table in SCHEMA_TABLES if table not in NON_TRANSFERRED_TABLES)
DATA_TABLES = tuple(table for table in SCHEMA_TABLES if table != "schema_migrations")
FILE_COLUMNS = {
    "documents": ("encrypted_path",),
    "hostel_photos": ("encrypted_path",),
    "resident_complaint_photos": ("encrypted_path",),
    "registration_applications": ("person_photo_path", "aadhaar_photo_path"),
}


def _assert_empty_target(connection, require_all_tables: bool = False) -> None:
    existing_tables = {
        row["table_name"]
        for row in connection.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_type = 'BASE TABLE'"
        ).fetchall()
    }
    application_tables = set(SCHEMA_TABLES) & existing_tables
    missing_tables = set(SCHEMA_TABLES) - application_tables
    if require_all_tables and missing_tables:
        raise RuntimeError("Postgres application schema is incomplete after initialization.")

    nonempty_tables = [
        table
        for table in DATA_TABLES
        if table in application_tables
        and connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    ]
    if nonempty_tables:
        raise RuntimeError(
            "The Postgres target contains application data; migration stopped without "
            f"changing either database. Non-empty tables: {', '.join(nonempty_tables)}."
        )


def _validate_target_url() -> None:
    parsed_url = urlsplit(config.DATABASE_URL)
    if parsed_url.scheme not in {"postgres", "postgresql"} or not parsed_url.hostname:
        raise RuntimeError("DATABASE_URL must be a direct Postgres connection string.")
    if "-pooler" in parsed_url.hostname:
        raise RuntimeError("Use a direct, non-pooler Postgres connection string for migration.")


def _copy_encrypted_objects(source: sqlite3.Connection) -> dict[str, str]:
    source_paths: set[str] = set()
    for table, columns in FILE_COLUMNS.items():
        for row in source.execute(
            f"SELECT {', '.join(columns)} FROM {table}"
        ).fetchall():
            source_paths.update(str(row[column]) for column in columns if row[column])

    migration_id = uuid.uuid4().hex
    migrated_paths: dict[str, str] = {}
    for source_path in sorted(source_paths):
        digest = hashlib.sha256(source_path.encode("utf-8")).hexdigest()
        encrypted_contents = read_encrypted_object(source_path)
        migrated_paths[source_path] = put_encrypted_blob(
            f"hostel-migration/{migration_id}/{digest}.enc",
            encrypted_contents,
        )
    return migrated_paths


def migrate() -> dict[str, int]:
    if not config.DATABASE_URL:
        raise RuntimeError("Set DATABASE_URL to the Neon Postgres connection string before migrating.")
    _validate_target_url()
    if not config.DATABASE_PATH.is_file():
        raise RuntimeError(f"Local SQLite database not found at {config.DATABASE_PATH}.")

    source = sqlite3.connect(f"{config.DATABASE_PATH.as_uri()}?mode=ro", uri=True)
    source.row_factory = sqlite3.Row
    try:
        source_tables = {row[0] for row in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(SCHEMA_TABLES).issubset(source_tables):
            raise RuntimeError("The local database schema is incomplete; start the local app once to run migrations.")
        room_columns = {row[1] for row in source.execute("PRAGMA table_info(rooms)")}
        hostel_columns = {row[1] for row in source.execute("PRAGMA table_info(hostels)")}
        if "active" not in room_columns or "active" not in hostel_columns:
            raise RuntimeError("Run the latest local app migration before transferring data to Neon.")

        with database.read_connection() as destination:
            _assert_empty_target(destination)

        database.initialize_database()
        migrated_file_paths = _copy_encrypted_objects(source)
        row_counts: dict[str, int] = {}
        with database.transaction() as destination:
            destination.execute(
                f"LOCK TABLE {', '.join(SCHEMA_TABLES)} IN SHARE ROW EXCLUSIVE MODE"
            )
            _assert_empty_target(destination, require_all_tables=True)

            for table in TABLES:
                columns = [row[1] for row in source.execute(f"PRAGMA table_info({table})").fetchall()]
                if not columns or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", column) for column in columns):
                    raise RuntimeError(f"The local {table} table has invalid column names.")
                placeholders = ", ".join("?" for _ in columns)
                column_list = ", ".join(columns)
                rows = source.execute(f"SELECT {column_list} FROM {table}").fetchall()
                for row in rows:
                    values = [row[column] for column in columns]
                    for column in FILE_COLUMNS.get(table, ()):
                        path_index = columns.index(column)
                        if values[path_index]:
                            values[path_index] = migrated_file_paths[str(values[path_index])]
                    if table == "floors":
                        active_index = columns.index("active")
                        values[active_index] = bool(values[active_index])
                    destination.execute(
                        f"INSERT INTO {table} ({column_list}) VALUES ({placeholders})",
                        values,
                    )
                row_counts[table] = len(rows)

            for table, expected_count in row_counts.items():
                actual_count = destination.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                if actual_count != expected_count:
                    raise RuntimeError(f"Row-count verification failed for {table}.")

            max_audit_id = destination.execute("SELECT COALESCE(MAX(id), 0) FROM audit_log").fetchone()[0]
            if max_audit_id:
                destination.execute(
                    "SELECT setval(pg_get_serial_sequence('audit_log', 'id'), ?, true)",
                    (max_audit_id,),
                )
        return row_counts
    finally:
        source.close()


def main() -> None:
    imported = migrate()
    print("Migration complete. Imported row counts:")
    for table, count in imported.items():
        print(f"  {table}: {count}")
    print(
        "Sessions, login codes, rate limits, login-attempt history, and source migration metadata "
        "were not transferred; staff and residents must sign in again."
    )


if __name__ == "__main__":
    main()