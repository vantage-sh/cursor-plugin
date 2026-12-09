"""Cursor's account-local queue and minimal OTLP ExportLogsServiceRequest encoder."""

import hashlib
import json
import os
import sqlite3
import struct
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

RETENTION = 30 * 86400
USER_AGENT = "vantage-cursor-plugin/1.2.0"


def digest(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def state_root(env):
    if env.get("VANTAGE_CURSOR_USAGE_STATE_DIR"):
        return Path(env["VANTAGE_CURSOR_USAGE_STATE_DIR"])
    home = Path(env.get("HOME") or Path.home())
    base = env.get("LOCALAPPDATA") if os.name == "nt" else env.get("XDG_STATE_HOME")
    return Path(base or home / ".local/state") / "vantage/cursor"


def connect(directory):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(directory / "outbox.sqlite3", timeout=3)
    db.executescript("""
        CREATE TABLE IF NOT EXISTS state(
            key TEXT PRIMARY KEY, value TEXT NOT NULL, updated INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS records(
            id TEXT PRIMARY KEY, payload BLOB, created INTEGER NOT NULL, status TEXT NOT NULL,
            next_attempt INTEGER NOT NULL DEFAULT 0, http_status INTEGER);
        CREATE INDEX IF NOT EXISTS pending ON records(status, next_attempt, created);
        CREATE INDEX IF NOT EXISTS record_expiry ON records(created);
        CREATE INDEX IF NOT EXISTS state_expiry ON state(updated);
    """)
    return db


def prune(db, now):
    for table, field in (("records", "created"), ("state", "updated")):
        db.execute(
            f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {field} < ? LIMIT 256)",
            (now - RETENTION,),
        )


def get(db, key, default=None, max_age=None):
    row = db.execute("SELECT value, updated FROM state WHERE key=?", (key,)).fetchone()
    if row and (max_age is None or row[1] >= time.time() - max_age):
        return json.loads(row[0])
    return default


def put(db, key, value):
    db.execute(
        "INSERT OR REPLACE INTO state VALUES (?,?,?)",
        (key, json.dumps(value), int(time.time())),
    )


def varint(number):
    data = bytearray()
    while number > 127:
        data.append((number & 127) | 128)
        number >>= 7
    data.append(number)
    return bytes(data)


def field(number, data):
    return varint(number * 8 + 2) + varint(len(data)) + data


def any_value(value):
    if isinstance(value, bool):
        return b"\x10" + varint(int(value))
    if isinstance(value, int):
        return b"\x18" + varint(value & ((1 << 64) - 1))
    if isinstance(value, list):
        return field(5, b"".join(field(1, any_value(item)) for item in value))
    return field(1, str(value).encode())


def attributes(number, pairs):
    return b"".join(
        field(number, field(1, key.encode()) + field(2, any_value(value)))
        for key, value in pairs.items()
        if value is not None
    )


def enqueue(db, event, event_id, timestamp, attrs, resource):
    record = (
        b"\x09"
        + struct.pack("<Q", timestamp)
        + field(5, any_value(event))
        + attributes(6, {**attrs, "event.name": event, "vntg.event.id": event_id})
        + field(10, bytes.fromhex(event_id[:16]))
        + field(12, event.encode())
    )
    scope_logs = field(1, field(1, b"cursor")) + field(2, record)
    request = field(1, field(1, attributes(1, resource)) + field(2, scope_logs))
    db.execute(
        "INSERT OR IGNORE INTO records(id,payload,created,status) VALUES(?,?,?,'pending')",
        (event_id, request, int(time.time())),
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def deliver(data, token, endpoint):
    url = endpoint + "/v1/logs"
    try:
        if os.name == "nt":
            request = urllib.request.Request(
                url,
                data=data,
                headers={
                    "Authorization": "Bearer " + token,
                    "Content-Type": "application/x-protobuf",
                    "User-Agent": USER_AGENT,
                },
            )
            with urllib.request.build_opener(NoRedirect).open(request, timeout=2) as response:
                return response.status
        proc = subprocess.run(
            [
                "curl",
                "--disable",
                "--silent",
                "--max-time",
                "2",
                "--request",
                "POST",
                "--header",
                "Authorization: Bearer " + token,
                "--header",
                "Content-Type: application/x-protobuf",
                "--user-agent",
                USER_AGENT,
                "--data-binary",
                "@-",
                "--output",
                os.devnull,
                "--write-out",
                "%{http_code}",
                url,
            ],
            input=data,
            capture_output=True,
            check=False,
            timeout=3,
        )
        return int(proc.stdout) if proc.returncode == 0 else 0
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def flush(db, token, endpoint, *, force=False):
    """Lease a bounded batch; an interrupted sender can replay the exact same bytes."""
    now = int(time.time())
    with db:
        db.execute("BEGIN IMMEDIATE")
        candidates = db.execute(
            "SELECT id,payload,http_status FROM records WHERE status='pending' AND next_attempt<=? "
            "ORDER BY created,rowid LIMIT 32",
            (now + 15 if force else now,),
        )
        rows, size = [], 0
        for key, data, previous_code in candidates:
            # Retry malformed or oversized batches one record at a time.
            isolate = previous_code in (400, 413)
            if rows and (isolate or size + len(data) > 512 * 1024):
                break
            rows.append((key, data))
            size += len(data)
            if isolate:
                break
        candidates.close()
        db.executemany(
            "UPDATE records SET next_attempt=? WHERE id=?",
            [(now + 15, key) for key, _ in rows],
        )
    if not rows:
        return None
    # Repeated ResourceLogs fields concatenate into one valid protobuf request.
    code = deliver(b"".join(data for _, data in rows), token, endpoint)
    permanent = 400 <= code < 500 and code not in (401, 403, 408, 429)
    split_batch = code in (400, 413) and len(rows) > 1
    status = "pending"
    if 200 <= code < 300:
        status = "sent"
    elif permanent and not split_batch:
        status = "dead"
    with db:
        db.executemany(
            "UPDATE records SET status=?, http_status=?, next_attempt=?, payload=CASE WHEN ?='sent' THEN NULL "
            "ELSE payload END WHERE id=? AND status='pending'",
            [(status, code, 0 if split_batch else now + 15, status, key) for key, _ in rows],
        )
        put(db, "last_send", code)
    return code
