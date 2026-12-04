#!/usr/bin/env python3
"""
State Issue server, version 3.5.0
- Python standard library only (Python 3.8 or newer)
- SQLite database with a schema version and a migration step
- Serves the State Issue web application to computers on the local network
- Audit log: every saved change is recorded with the time, the computer
  it came from, the configured workstation name, and a count of what changed
  (no inmate or personal names are written to the log)
- Automatic backups: one per day (last 30 kept) and one per month (last 12 kept)
- Serves sw.js, the offline helper script used only by the computer that
  opens State Issue at 127.0.0.1/localhost (the host computer itself).
  Other computers on the network are unaffected.
Set STATE_ISSUE_DATA to put the database and backups in another folder.
"""
import http.server, socketserver, sqlite3, json, os, socket, webbrowser, threading, time, datetime
from urllib.parse import urlparse, parse_qs

APP_VERSION = "3.5.0"
SCHEMA_VERSION = 5
AUDIT_KEEP_DAYS = 7
# Keep program files separate from the database location so the server can
# continue using a chosen data folder without moving the application itself.
BASE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("STATE_ISSUE_DATA") or BASE
DB_PATH = os.path.join(DATA_DIR, "state_issue_v2.db")
BACKUP_DIR = os.path.join(DATA_DIR, "backups")
HTML_PATH = os.path.join(BASE, "Stateissue.html")
SEED_PATH = os.path.join(BASE, "seed.json")
SW_PATH = os.path.join(BASE, "sw.js")
HOST = "0.0.0.0"
PORT = int(os.environ.get("STATE_ISSUE_PORT", "8787"))
DAILY_KEEP = 30
MONTHLY_KEEP = 12
MANUAL_KEEP = 30
BACKUP_CHECK_SECONDS = 3600
TRACKED = [
    ("inmates", "inmate records"), ("requests", "requests"),
    ("requestItems", "request lines"), ("issues", "issues"),
    ("txns", "stock changes"), ("items", "item setup"),
    ("reminders", "reminders"), ("inventoryChecks", "inventory checks"),
    ("messages", "work queue items"), ("comments", "comments"),
    ("feedback", "feedback reports"), ("archive", "departed inmate records"),
]
# Collections whose records are editable and carry a per-record `rev`.
RECORD_COLLECTIONS = (
    "inmates", "requests", "requestItems", "issues", "txns", "reminders",
    "inventoryChecks", "messages", "comments", "feedback", "items", "archive",
)
# seq_counter key used by fixup_state for each record collection.
COLLECTION_SEQ_KEY = {
    "inmates": "inmate", "requests": "request", "requestItems": "ri",
    "issues": "issue", "txns": "txn", "reminders": "reminder",
    "inventoryChecks": "inventoryCheck", "messages": "message",
    "comments": "comment", "feedback": "feedback", "items": "item",
    "archive": "archive",
}
# ID prefix used to build record IDs for each collection.
RECORD_PREFIXES = {
    "inmates": "i", "requests": "R", "requestItems": "RI", "issues": "I",
    "txns": "T", "reminders": "RM", "inventoryChecks": "IC", "messages": "M",
    "comments": "C", "feedback": "F", "items": "item",
    "archive": "A",
}

def now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())

def _record_rev_key(collection, record_id):
    return "%s:%s" % (collection, record_id)

def _ensure_record_rev(collection, record, conn=None):
    """Make sure a record carries a `rev` and that record_rev is in sync."""
    own = conn is None
    if own:
        conn = dbconn()
    try:
        rid = record.get("id")
        if rid is None:
            return record
        existing = record.get("rev")
        if not isinstance(existing, int) or existing < 0:
            existing = 0
            record["rev"] = existing
        row = conn.execute(
            "SELECT rev FROM record_rev WHERE collection=? AND record_id=?",
            (collection, rid),
        ).fetchone()
        stored = row[0] if row else None
        if stored is None:
            conn.execute(
                "INSERT OR IGNORE INTO record_rev(collection,record_id,rev,updated_at) VALUES(?,?,?,?)",
                (collection, rid, existing, now()),
            )
        elif stored != existing:
            record["rev"] = stored
        return record
    finally:
        if own:
            conn.close()

def _backfill_record_revs(conn):
    """Populate record_rev from the current state blob during migration."""
    row = conn.execute("SELECT state_json FROM app_state WHERE id=1").fetchone()
    if not row:
        return
    try:
        state = json.loads(row[0])
    except Exception:
        return
    ts = now()
    for collection in RECORD_COLLECTIONS:
        records = state.get(collection, []) if isinstance(state, dict) else None
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, dict):
                continue
            rid = record.get("id")
            if rid is None:
                continue
            rev = record.get("rev")
            if not isinstance(rev, int) or rev < 0:
                rev = 0
                record["rev"] = rev
            conn.execute(
                "INSERT OR REPLACE INTO record_rev(collection,record_id,rev,updated_at) VALUES(?,?,?,?)",
                (collection, rid, rev, ts),
            )

def record_rev(collection, record_id):
    """Return the current per-record revision for one record."""
    c = dbconn()
    try:
        row = c.execute(
            "SELECT rev FROM record_rev WHERE collection=? AND record_id=?",
            (collection, record_id),
        ).fetchone()
        return row[0] if row else None
    finally:
        c.close()

def _touch_record_rev(conn, collection, record_id, rev, ts=None):
    """Insert or update the per-record revision inside an open transaction."""
    if ts is None:
        ts = now()
    conn.execute(
        "INSERT INTO record_rev(collection,record_id,rev,updated_at) VALUES(?,?,?,?) "
        "ON CONFLICT(collection,record_id) DO UPDATE SET rev=excluded.rev, updated_at=excluded.updated_at",
        (collection, record_id, rev, ts),
    )

def next_seq_id(conn, collection):
    """Atomically allocate the next ID for a collection inside a transaction.

    Uses the same seq_counter table the client's fixup_state relies on, but
    bumps it under the transaction so two simultaneous creators cannot pick
    the same ID. The caller is responsible for COMMIT.
    """
    key = COLLECTION_SEQ_KEY.get(collection, collection)
    row = conn.execute("SELECT value FROM seq_counter WHERE key=?", (key,)).fetchone()
    current = row[0] if row else 0
    if current <= 0:
        # Fall back to scanning existing records for the highest numeric ID.
        prefix = RECORD_PREFIXES.get(collection, "")
        records = conn.execute(
            "SELECT state_json FROM app_state WHERE id=1"
        ).fetchone()
        max_id = 0
        if records:
            try:
                state = json.loads(records[0])
            except Exception:
                state = {}
            for rec in state.get(collection, []) if isinstance(state, dict) else []:
                if isinstance(rec, dict):
                    rid = rec.get("id")
                    if isinstance(rid, str) and rid.startswith(prefix):
                        try:
                            max_id = max(max_id, int(rid[len(prefix):]))
                        except ValueError:
                            pass
        current = max(current, max_id)
    nxt = current + 1
    conn.execute(
        "INSERT OR REPLACE INTO seq_counter(key,value) VALUES(?,?)", (key, nxt)
    )
    return "%s%s" % (RECORD_PREFIXES.get(collection, ""), nxt)

def dbconn():
    """Open a connection with WAL mode, a busy timeout, and autocommit.

    WAL lets readers proceed while a writer is active, which is what two
    workstations saving different records at the same time needs. The busy
    timeout makes a second writer wait instead of immediately erroring with
    "database is locked". isolation_level=None means we control transactions
    explicitly with BEGIN/COMMIT so every write is atomic.
    """
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, isolation_level=None, timeout=30)
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn

def migrate():
    """Create or upgrade the database to SCHEMA_VERSION. Safe to run every start."""
    c = dbconn()
    try:
        c.execute("CREATE TABLE IF NOT EXISTS schema_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        row = c.execute("SELECT value FROM schema_meta WHERE key='schema_version'").fetchone()
        current = int(row[0]) if row else 0
        if current > SCHEMA_VERSION:
            raise RuntimeError("This database was made by a newer State Issue version. Do not run this server on it.")
        if current < 1:
            # Create the core tables in one transaction so a partial first
            # startup cannot leave the database marked as ready.
            c.execute("BEGIN IMMEDIATE")
            c.execute("CREATE TABLE IF NOT EXISTS app_state (id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, state_json TEXT NOT NULL, updated_at TEXT NOT NULL)")
            c.execute("CREATE TABLE IF NOT EXISTS audit_log (id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, workstation TEXT NOT NULL, revision INTEGER NOT NULL, summary TEXT NOT NULL)")
            c.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", ("1",))
            c.execute("COMMIT")
            current = 1
        if current < 2:
            c.execute("BEGIN IMMEDIATE")
            cols = [r[1] for r in c.execute("PRAGMA table_info(audit_log)").fetchall()]
            if "who" not in cols:
                c.execute("ALTER TABLE audit_log ADD COLUMN who TEXT NOT NULL DEFAULT ''")
            c.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", ("2",))
            c.execute("COMMIT")
            current = 2
        if current < 3:
            c.execute("BEGIN IMMEDIATE")
            c.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", ("3",))
            c.execute("COMMIT")
            current = 3
        if current < 4:
            # Per-record revision tracking: a small side table records the
            # high-water mark for each editable record so single-record reads
            # and conflict checks do not have to parse the whole state blob.
            c.execute("BEGIN IMMEDIATE")
            c.execute("CREATE TABLE IF NOT EXISTS record_rev (collection TEXT NOT NULL, record_id TEXT NOT NULL, rev INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL, PRIMARY KEY (collection, record_id))")
            c.execute("CREATE INDEX IF NOT EXISTS idx_record_rev_updated ON record_rev(updated_at)")
            # Backfill per-record revisions from the current state blob so
            # existing records behave as if they were always tracked.
            _backfill_record_revs(c)
            c.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", ("4",))
            c.execute("COMMIT")
            current = 4
        if current < 5:
            c.execute("BEGIN IMMEDIATE")
            _backfill_record_revs(c)
            c.execute("INSERT OR REPLACE INTO schema_meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
            c.execute("COMMIT")
            current = 5
    finally:
        c.close()

def load_state():
    c = dbconn()
    try:
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if row:
            return row[0], json.loads(row[1])
        with open(SEED_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        state["rev"] = 0
        c.execute("INSERT OR IGNORE INTO app_state(id,revision,state_json,updated_at) VALUES(1,0,?,?)",
                  (json.dumps(state), now()))
        return 0, state
    finally:
        c.close()

def summarize(old, new):
    """Plain-language count of what changed. Counts only; never copies names."""
    parts = []
    for key, label in TRACKED:
        a = {x.get("id"): x for x in (old or {}).get(key, []) if isinstance(x, dict)}
        b = {x.get("id"): x for x in (new or {}).get(key, []) if isinstance(x, dict)}
        added = len(set(b) - set(a))
        removed = len(set(a) - set(b))
        changed = sum(1 for i in set(a) & set(b)
                      if json.dumps(a[i], sort_keys=True) != json.dumps(b[i], sort_keys=True))
        bits = []
        if added: bits.append("%d added" % added)
        if removed: bits.append("%d removed" % removed)
        if changed: bits.append("%d changed" % changed)
        if bits: parts.append("%s: %s" % (label, ", ".join(bits)))
    return "; ".join(parts) or "settings only"

_MISSING = object()

class StateMergeConflict(Exception):
    """Raised when both clients changed the same value differently."""

def _same_value(left, right):
    if left is _MISSING or right is _MISSING:
        return left is right
    return left == right

def _merge_value(base, submitted, current, path):
    """Three-way merge one JSON value, rejecting divergent edits."""
    if _same_value(submitted, base):
        return current
    if _same_value(current, base) or _same_value(current, submitted):
        return submitted
    if all(isinstance(value, dict) for value in (base, submitted, current)):
        merged = {}
        for key in set(base) | set(submitted) | set(current):
            value = _merge_value(
                base.get(key, _MISSING),
                submitted.get(key, _MISSING),
                current.get(key, _MISSING),
                path + "." + key,
            )
            if value is not _MISSING:
                merged[key] = value
        return merged
    raise StateMergeConflict(path)

def _id_map(records):
    return {
        record["id"]: record
        for record in records
        if isinstance(record, dict) and isinstance(record.get("id"), str)
    }

def _allocate_merged_id(collection, current, submitted):
    seq_key = COLLECTION_SEQ_KEY[collection]
    prefix = RECORD_PREFIXES[collection]
    counters = []
    for state in (current, submitted):
        seq = state.get("seq", {})
        value = seq.get(seq_key, 1000) if isinstance(seq, dict) else 1000
        counters.append(value if isinstance(value, int) and value >= 0 else 1000)
    for state in (current, submitted):
        for record in state.get(collection, []):
            if isinstance(record, dict):
                record_id = record.get("id")
                if isinstance(record_id, str) and record_id.startswith(prefix):
                    try:
                        counters.append(int(record_id[len(prefix):]))
                    except ValueError:
                        pass
    candidate = max(counters) + 1
    used = {
        record.get("id")
        for state in (current, submitted)
        for record in state.get(collection, [])
        if isinstance(record, dict)
    }
    while prefix + str(candidate) in used:
        candidate += 1
    seq = submitted.setdefault("seq", {})
    if isinstance(seq, dict):
        seq[seq_key] = max(seq.get(seq_key, 1000), candidate)
    return prefix + str(candidate)

def _remap_reference_values(value, id_remaps):
    if isinstance(value, dict):
        for key, child in list(value.items()):
            if key == "id" or key.endswith("Id"):
                if isinstance(child, str) and child in id_remaps:
                    value[key] = id_remaps[child]
                else:
                    _remap_reference_values(child, id_remaps)
            else:
                _remap_reference_values(child, id_remaps)
    elif isinstance(value, list):
        for child in value:
            _remap_reference_values(child, id_remaps)

def _merge_records(collection, base, submitted, current):
    base_by_id = _id_map(base)
    submitted_by_id = _id_map(submitted)
    current_by_id = _id_map(current)
    merged = [json.loads(json.dumps(record)) for record in current]
    merged_by_id = _id_map(merged)
    for record_id in set(base_by_id) | set(submitted_by_id):
        before = base_by_id.get(record_id, _MISSING)
        incoming = submitted_by_id.get(record_id, _MISSING)
        if _same_value(before, incoming):
            continue
        saved = current_by_id.get(record_id, _MISSING)
        if _same_value(saved, before):
            if incoming is _MISSING:
                merged = [record for record in merged if record.get("id") != record_id]
                merged_by_id.pop(record_id, None)
            elif record_id in merged_by_id:
                index = next(
                    i for i, record in enumerate(merged)
                    if record.get("id") == record_id
                )
                merged[index] = json.loads(json.dumps(incoming))
                merged_by_id[record_id] = merged[index]
            else:
                added = json.loads(json.dumps(incoming))
                merged.append(added)
                merged_by_id[record_id] = added
        elif _same_value(saved, incoming):
            continue
        else:
            raise StateMergeConflict("%s:%s" % (collection, record_id))
    return merged

def _merge_states(base, submitted, current):
    """Merge independent record edits from a stale client into current state."""
    incoming = json.loads(json.dumps(submitted))
    base = base if isinstance(base, dict) else {}
    id_remaps = {}
    for collection in RECORD_COLLECTIONS:
        base_ids = _id_map(base.get(collection, []))
        incoming_records = incoming.get(collection, [])
        current_ids = _id_map(current.get(collection, []))
        for record in incoming_records:
            if not isinstance(record, dict):
                continue
            record_id = record.get("id")
            saved = current_ids.get(record_id)
            if (
                isinstance(record_id, str)
                and record_id not in base_ids
                and saved is not None
                and not _same_value(record, saved)
            ):
                id_remaps[record_id] = _allocate_merged_id(
                    collection, current, incoming
                )
                record["id"] = id_remaps[record_id]
    if id_remaps:
        _remap_reference_values(incoming, id_remaps)

    merged = {}
    for key in set(base) | set(incoming) | set(current):
        if key == "rev":
            continue
        if key in RECORD_COLLECTIONS:
            merged[key] = _merge_records(
                key,
                base.get(key, []),
                incoming.get(key, []),
                current.get(key, []),
            )
        elif key == "seq":
            base_seq = base.get(key, {})
            incoming_seq = incoming.get(key, {})
            current_seq = current.get(key, {})
            values = {}
            for name in set(base_seq) | set(incoming_seq) | set(current_seq):
                before = base_seq.get(name, _MISSING)
                wanted = incoming_seq.get(name, _MISSING)
                saved = current_seq.get(name, _MISSING)
                if all(
                    isinstance(value, int)
                    for value in (before, wanted, saved)
                ):
                    values[name] = max(before, wanted, saved)
                else:
                    value = _merge_value(
                        before, wanted, saved, "seq." + name
                    )
                    if value is not _MISSING:
                        values[name] = value
            merged[key] = values
        else:
            value = _merge_value(
                base.get(key, _MISSING),
                incoming.get(key, _MISSING),
                current.get(key, _MISSING),
                key,
            )
            if value is not _MISSING:
                merged[key] = value
    return merged

def save_state(base_rev, state, workstation="unknown", who="", base_state=None):
    # Compare-and-save: accepting only the revision a client actually read
    # prevents one workstation from silently replacing another's newer edits.
    # When a base snapshot is supplied, merge independent edits instead.
    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision, state_json FROM app_state WHERE id=1").fetchone()
        current = row[0] if row else 0
        if current != base_rev and (
            not isinstance(base_state, dict) or base_rev > current
        ):
            c.execute("ROLLBACK")
            return False, current
        old = json.loads(row[1]) if row else None
        if current != base_rev:
            try:
                state = _merge_states(base_state, state, old)
            except StateMergeConflict:
                c.execute("ROLLBACK")
                return False, current
        else:
            state = json.loads(json.dumps(state))
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        payload = json.dumps(state, separators=(",", ":"))
        if row:
            cur = c.execute("UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
                            (newrev, payload, ts, current))
            if cur.rowcount != 1:
                c.execute("ROLLBACK")
                return False, current
        else:
            c.execute("INSERT INTO app_state(id,revision,state_json,updated_at) VALUES(1,?,?,?)", (newrev, payload, ts))
        c.execute("INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
                  (ts, workstation, newrev, summarize(old, state), who or ""))
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return True, newrev
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

def add_work_item(message, workstation="unknown", who=""):
    """Append a work item atomically and allocate its ID from the current state."""
    if not isinstance(message, dict):
        raise ValueError("invalid work item")
    if not isinstance(message.get("title"), str) or not message["title"].strip():
        raise ValueError("work item title is required")
    if not isinstance(message.get("body"), str) or not message["body"].strip():
        raise ValueError("work item details are required")
    kind = message.get("kind", "update")
    if not isinstance(kind, str) or kind not in {"action", "question", "fyi", "update"}:
        raise ValueError("invalid work item type")
    status = message.get("status", "open")
    if not isinstance(status, str) or status not in {"open", "in_progress", "waiting", "completed"}:
        raise ValueError("invalid work item status")
    c = dbconn()
    try:
        # SQLite serializes this write transaction. Reading the counter and
        # appending the item together gives concurrent posters distinct IDs.
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        messages = state.get("messages", [])
        if not isinstance(messages, list):
            raise ValueError("invalid work queue data")
        state["messages"] = messages
        seq = state.setdefault("seq", {})
        if not isinstance(seq, dict):
            raise ValueError("invalid sequence data")
        last_id = seq.get("message", 1000)
        last_id = last_id if isinstance(last_id, int) and last_id >= 0 else 1000
        for existing in messages:
            existing_id = str(existing.get("id", "")) if isinstance(existing, dict) else ""
            if existing_id.startswith("M") and existing_id[1:].isdigit():
                last_id = max(last_id, int(existing_id[1:]))
        item = dict(message)
        item["status"] = status
        item["kind"] = kind
        item["id"] = "M%d" % (last_id + 1)
        state["seq"]["message"] = last_id + 1
        state["messages"].append(item)

        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who or ""),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, item, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

def add_request(request, lines, submission_id, workstation="unknown", who=""):
    """Append a request and allocate its IDs atomically from shared state."""
    if not isinstance(request, dict):
        raise ValueError("invalid request")
    inmate_id = request.get("inmateId")
    if not isinstance(inmate_id, str) or not inmate_id or len(inmate_id) > 80:
        raise ValueError("invalid inmate ID")
    if not isinstance(submission_id, str) or not submission_id or len(submission_id) > 80:
        raise ValueError("invalid request submission ID")
    date = request.get("date")
    if not isinstance(date, str):
        raise ValueError("invalid request date")
    try:
        if datetime.date.fromisoformat(date).isoformat() != date:
            raise ValueError()
    except ValueError:
        raise ValueError("invalid request date")
    request_type = request.get("type")
    if not isinstance(request_type, str) or request_type not in (
        "Medical", "Administrative", "Officer", "Inmate Request", "Other"
    ):
        raise ValueError("invalid request type")
    officer = request.get("officer", "")
    notes = request.get("notes", "")
    if not isinstance(officer, str) or not isinstance(notes, str):
        raise ValueError("invalid request details")
    if request_type == "Officer" and not officer.strip():
        raise ValueError("officer name is required")
    if not isinstance(lines, list) or not lines:
        raise ValueError("add at least one request item")

    clean_lines = []
    seen = set()
    for line in lines:
        if not isinstance(line, dict):
            raise ValueError("invalid request item")
        item_id = line.get("itemId")
        size = line.get("size")
        qty = line.get("qty")
        decision = line.get("decision", "pending")
        reason = line.get("reason", "")
        decision_reason = line.get("decisionReason", "")
        issued_qty = line.get("issuedQty", 0)
        if not isinstance(item_id, str) or not item_id or len(item_id) > 80:
            raise ValueError("invalid item ID")
        if not isinstance(size, str) or len(size) > 80:
            raise ValueError("invalid item size")
        if type(qty) is not int or qty < 1:
            raise ValueError("invalid request quantity")
        if not isinstance(decision, str) or decision not in ("pending", "approved", "denied"):
            raise ValueError("invalid item decision")
        if not isinstance(reason, str) or reason not in (
            "", "Turned In", "Lost", "Damaged", "New Arrival", "Other"
        ):
            raise ValueError("invalid replacement reason")
        if not isinstance(decision_reason, str) or len(decision_reason) > 500:
            raise ValueError("invalid decision notes")
        if type(issued_qty) is not int or issued_qty != 0:
            raise ValueError("new request items cannot have issued quantities")
        key = (item_id, size)
        if key in seen:
            raise ValueError("duplicate request item")
        seen.add(key)
        clean_lines.append({
            "itemId": item_id,
            "size": size,
            "qty": qty,
            "decision": decision,
            "reason": reason,
            "decisionReason": decision_reason,
            "issuedQty": 0,
        })

    if not isinstance(who, str):
        who = ""
    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        requests = state.get("requests", [])
        request_items = state.get("requestItems", [])
        inmates = state.get("inmates", [])
        catalog = state.get("items", [])
        if not all(isinstance(value, list) for value in (requests, request_items, inmates, catalog)):
            raise ValueError("invalid request data")
        previous = next(
            (record for record in requests
             if isinstance(record, dict) and record.get("clientSubmissionId") == submission_id),
            None,
        )
        if previous is not None:
            c.execute("COMMIT")
            return current, previous, state
        inmate = next(
            (record for record in inmates if isinstance(record, dict) and record.get("id") == inmate_id),
            None,
        )
        if inmate is None:
            raise ValueError("inmate not found")
        item_names = {
            record.get("id"): record.get("name", record.get("id"))
            for record in catalog
            if isinstance(record, dict)
        }
        seq = state.setdefault("seq", {})
        if not isinstance(seq, dict):
            raise ValueError("invalid sequence data")

        def last_sequence(key, prefix, records):
            last_id = seq.get(key, 1000)
            if type(last_id) is not int or last_id < 0:
                last_id = 1000
            for record in records:
                existing_id = str(record.get("id", "")) if isinstance(record, dict) else ""
                if existing_id.startswith(prefix) and existing_id[len(prefix):].isdigit():
                    last_id = max(last_id, int(existing_id[len(prefix):]))
            return last_id

        request_id = "R%d" % (last_sequence("request", "R", requests) + 1)
        seq["request"] = int(request_id[1:])
        for line in clean_lines:
            line["id"] = "RI%d" % (last_sequence("ri", "RI", request_items) + 1)
            seq["ri"] = int(line["id"][2:])
            line["requestId"] = request_id

        if any(line["decision"] not in {"approved", "denied"} for line in clean_lines):
            status = "pending"
        elif all(line["decision"] == "approved" for line in clean_lines):
            status = "approved"
        elif all(line["decision"] == "denied" for line in clean_lines):
            status = "denied"
        else:
            status = "partial"
        risk_level = inmate.get("riskLevel")
        if risk_level not in ("review", "high", "routine"):
            risk_level = "high" if inmate.get("highRisk") else "routine"
        created_at = now()
        record = {
            "id": request_id,
            "clientSubmissionId": submission_id,
            "inmateId": inmate_id,
            "date": date,
            "type": request_type,
            "officer": officer if request_type == "Officer" else "",
            "notes": notes.strip(),
            "status": status,
            "created": created_at,
            "history": [{
                "at": created_at,
                "by": who[:80],
                "action": "Created",
                "date": date,
                "type": request_type,
                "officer": officer if request_type == "Officer" else "",
                "notes": notes.strip(),
                "status": status,
                "riskLevelAtTime": risk_level,
                "highRiskAtTime": risk_level == "high",
                "highRiskReasonAtTime": inmate.get("highRiskReason", ""),
                "items": [{
                    "itemId": line["itemId"],
                    "itemName": item_names.get(line["itemId"], line["itemId"]),
                    "size": line["size"],
                    "qty": line["qty"],
                    "decision": line["decision"],
                    "reason": line["reason"],
                    "decisionReason": line["decisionReason"],
                    "issuedQty": 0,
                } for line in clean_lines],
            }],
        }
        state["requests"] = requests + [record]
        state["requestItems"] = request_items + clean_lines
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who[:40]),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, record, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

def update_work_item_status(message_id, status, workstation="unknown", who=""):
    """Update a shared work item's status without replacing app state."""
    if not isinstance(message_id, str) or len(message_id) > 30:
        raise ValueError("invalid message ID")
    if not isinstance(status, str) or status not in {"open", "in_progress", "waiting", "completed"}:
        raise ValueError("invalid message status")
    if not isinstance(who, str):
        who = ""
    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        messages = state.get("messages", [])
        item = next((m for m in messages if isinstance(m, dict) and m.get("id") == message_id), None)
        if item is None:
            raise ValueError("message not found")
        if item.get("status", "open") == status:
            c.execute("COMMIT")
            return current, item, state
        item["status"] = status
        item["updated"] = now()
        item["updatedBy"] = who[:80]
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who[:40]),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, item, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

def delete_work_item(message_id, workstation="unknown", who=""):
    """Permanently remove a shared message and its replies in one transaction."""
    if not isinstance(message_id, str) or len(message_id) > 30:
        raise ValueError("invalid message ID")
    if not isinstance(who, str):
        who = ""

    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        messages = state.get("messages", [])
        item = next((m for m in messages if isinstance(m, dict) and m.get("id") == message_id), None)
        if item is None:
            raise ValueError("message not found")
        state["messages"] = [
            message for message in messages
            if not isinstance(message, dict) or message.get("id") != message_id
        ]
        comments = state.get("comments", [])
        state["comments"] = [
            comment for comment in comments
            if not (
                isinstance(comment, dict)
                and comment.get("parentType") == "message"
                and comment.get("parentId") == message_id
            )
        ]
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who[:40]),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, item, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

FEEDBACK_FIELDS = {
    "type": 30,
    "area": 40,
    "target": 120,
    "requestId": 40,
    "title": 160,
    "details": 3000,
    "steps": 2000,
    "expected": 1500,
    "actual": 1500,
}
FEEDBACK_TYPES = {"Bug / problem", "Improvement suggestion", "Other"}
FEEDBACK_STATUSES = {"New", "Reviewing", "Planned", "Completed", "Not planned"}

def add_feedback_report(report, workstation="unknown", who=""):
    """Append a validated report atomically so it is included in normal backups."""
    if not isinstance(report, dict):
        raise ValueError("invalid feedback report")
    clean = {}
    for field, limit in FEEDBACK_FIELDS.items():
        value = report.get(field, "")
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError("invalid feedback " + field)
        clean[field] = value.strip()
    if clean["type"] not in FEEDBACK_TYPES:
        raise ValueError("choose a feedback type")
    if clean["area"] not in {
        "Dashboard", "Inmates", "Requests", "Inventory", "Reports",
        "Messages", "Setup", "Other",
    }:
        raise ValueError("choose an app area")
    if not clean["title"]:
        raise ValueError("a short summary is required")
    if not clean["details"]:
        raise ValueError("please describe the problem or suggestion")
    if not isinstance(who, str):
        who = ""

    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        reports = state.get("feedback", [])
        if not isinstance(reports, list):
            raise ValueError("invalid feedback data")
        seq = state.setdefault("seq", {})
        if not isinstance(seq, dict):
            raise ValueError("invalid sequence data")
        last_id = seq.get("feedback", 1000)
        last_id = last_id if isinstance(last_id, int) and last_id >= 0 else 1000
        for existing in reports:
            existing_id = str(existing.get("id", "")) if isinstance(existing, dict) else ""
            if existing_id.startswith("F") and existing_id[1:].isdigit():
                last_id = max(last_id, int(existing_id[1:]))
        item = dict(clean)
        item.update({
            "id": "F%d" % (last_id + 1),
            "created": now(),
            "reporter": who[:80],
            "workstation": workstation[:80],
            "status": "New",
            "updated": "",
            "updatedBy": "",
        })
        state["feedback"] = reports + [item]
        state["seq"]["feedback"] = last_id + 1
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who[:40]),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, item, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

def update_feedback_status(report_id, status, workstation="unknown", who=""):
    """Change a report's shared triage status without replacing app state."""
    if not isinstance(report_id, str) or len(report_id) > 30:
        raise ValueError("invalid feedback report ID")
    if not isinstance(status, str) or status not in FEEDBACK_STATUSES:
        raise ValueError("invalid feedback status")
    if not isinstance(who, str):
        who = ""

    c = dbconn()
    try:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("SELECT revision,state_json FROM app_state WHERE id=1").fetchone()
        if not row:
            raise RuntimeError("application state is not initialized")
        current, raw = row
        old = json.loads(raw)
        state = json.loads(raw)
        reports = state.get("feedback", [])
        item = next((r for r in reports if isinstance(r, dict) and r.get("id") == report_id), None)
        if item is None:
            raise ValueError("feedback report not found")
        if item.get("status") == status:
            c.execute("COMMIT")
            return current, item, state
        item["status"] = status
        item["updated"] = now()
        item["updatedBy"] = who[:80]
        newrev = current + 1
        state["rev"] = newrev
        ts = now()
        c.execute(
            "UPDATE app_state SET revision=?,state_json=?,updated_at=? WHERE id=1 AND revision=?",
            (newrev, json.dumps(state, separators=(",", ":")), ts, current),
        )
        c.execute(
            "INSERT INTO audit_log(at,workstation,revision,summary,who) VALUES(?,?,?,?,?)",
            (ts, workstation, newrev, summarize(old, state), who[:40]),
        )
        c.execute("COMMIT")
        with CHANGED:
            CHANGED.notify_all()
        return newrev, item, state
    except Exception:
        try:
            c.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        c.close()

# Live updates: waiting clients are woken as soon as a save commits.
CHANGED = threading.Condition()

def current_revision():
    c = dbconn()
    try:
        row = c.execute("SELECT revision FROM app_state WHERE id=1").fetchone()
        return row[0] if row else 0
    finally:
        c.close()

def wait_for_revision(since, timeout):
    """Return as soon as the revision is newer than `since`, or after `timeout` seconds."""
    deadline = time.time() + timeout
    while True:
        rev = current_revision()
        if rev > since:
            return rev
        remaining = deadline - time.time()
        if remaining <= 0:
            return rev
        with CHANGED:
            CHANGED.wait(min(remaining, 1.0))

def prune_audit():
    cutoff = (
        datetime.datetime.now(datetime.timezone.utc)
        - datetime.timedelta(days=AUDIT_KEEP_DAYS)
    ).strftime("%Y-%m-%dT%H:%M:%SZ")
    c = dbconn()
    try:
        c.execute("DELETE FROM audit_log WHERE at < ?", (cutoff,))
    finally:
        c.close()

def recent_audit(limit=500):
    prune_audit()
    c = dbconn()
    try:
        rows = c.execute("SELECT at,workstation,revision,summary,who FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{"at": r[0], "workstation": r[1], "revision": r[2], "summary": r[3], "who": r[4]} for r in rows]
    finally:
        c.close()

def boot_json(rev, state):
    """JSON for the page. Escaped so text like '</script>' typed into a note cannot break the page."""
    raw = json.dumps({"rev": rev, "state": state}, separators=(",", ":"))
    return (raw.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
               .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))

# ---------- backups ----------
def backup_now(name):
    # SQLite's backup API copies a consistent snapshot even if the server is
    # receiving saves while the copy is being made.
    os.makedirs(BACKUP_DIR, exist_ok=True)
    dest = os.path.join(BACKUP_DIR, name)
    tmp = dest + ".tmp"
    if os.path.exists(tmp):
        os.remove(tmp)
    src = dbconn()
    dst = sqlite3.connect(tmp)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    os.replace(tmp, dest)
    return dest

def create_manual_backup():
    """Create a uniquely named SQLite snapshot in the host backup directory."""
    name = "manual_%s.db" % datetime.datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
    path = backup_now(name)
    prune_backups()
    return path

def latest_backup():
    """Return metadata for the newest managed backup without exposing its path."""
    if not os.path.isdir(BACKUP_DIR):
        return None
    candidates = [
        os.path.join(BACKUP_DIR, name)
        for name in os.listdir(BACKUP_DIR)
        if name.startswith(("daily_", "monthly_", "manual_"))
        and name.endswith(".db")
        and os.path.isfile(os.path.join(BACKUP_DIR, name))
    ]
    if not candidates:
        return None
    newest = max(candidates, key=os.path.getmtime)
    return {
        "name": os.path.basename(newest),
        "created": datetime.datetime.fromtimestamp(
            os.path.getmtime(newest)
        ).astimezone().isoformat(timespec="seconds"),
    }

def verify_backup(path):
    """Check that a backup (or the live database) is intact and readable.
    Opens it read-only so it is never modified, prints a plain-language report,
    and returns True if the file passed every check, False otherwise."""
    if not os.path.exists(path):
        print("FILE NOT FOUND: %s" % path)
        return False
    try:
        c = sqlite3.connect("file:%s?mode=ro" % path, uri=True)
    except Exception as e:
        print("COULD NOT OPEN FILE: %s" % e)
        return False
    try:
        ok = True
        try:
            result = c.execute("PRAGMA integrity_check").fetchone()[0]
        except Exception as e:
            print("INTEGRITY CHECK FAILED TO RUN: %s" % e)
            return False
        if result != "ok":
            print("INTEGRITY CHECK FAILED: %s" % result)
            print("This file is damaged. Try an older backup instead.")
            return False
        print("Integrity check: OK")
        try:
            row = c.execute("SELECT revision, state_json, updated_at FROM app_state WHERE id=1").fetchone()
        except Exception as e:
            print("COULD NOT READ APPLICATION DATA: %s" % e)
            return False
        if not row:
            print("COULD NOT READ APPLICATION DATA: no saved state found in this file.")
            return False
        revision, state_json, updated_at = row
        try:
            state = json.loads(state_json)
        except Exception as e:
            print("APPLICATION DATA IS NOT READABLE: %s" % e)
            return False
        print("Last change saved: %s (revision %s)" % (updated_at, revision))
        print()
        print("Record counts in this file:")
        for key, label in (("inmates", "Inmates"), ("items", "Inventory items"),
                            ("requests", "Requests"), ("issues", "Issues"),
                            ("txns", "Stock transactions"), ("reminders", "Reminders"),
                            ("inventoryChecks", "Inventory checks")):
            value = state.get(key)
            print("  %-20s %s" % (label + ":", len(value) if isinstance(value, list) else "(missing)"))
            if not isinstance(value, list):
                ok = False
        feedback = state.get("feedback")
        print("  %-20s %s" % (
            "Feedback reports:",
            len(feedback) if isinstance(feedback, list) else "(not in older backup)",
        ))
        try:
            audit_rows = c.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
            print("  %-20s %s" % ("Change log entries:", audit_rows))
        except Exception:
            pass
        return ok
    finally:
        c.close()

def prune_backups():
    def old_files(prefix, keep):
        files = sorted(f for f in os.listdir(BACKUP_DIR) if f.startswith(prefix) and f.endswith(".db"))
        for f in files[:-keep] if keep else files:
            os.remove(os.path.join(BACKUP_DIR, f))
    old_files("daily_", DAILY_KEEP)
    old_files("monthly_", MONTHLY_KEEP)
    old_files("manual_", MANUAL_KEEP)

def run_backups_if_due():
    if not os.path.exists(DB_PATH):
        return
    today = datetime.date.today()
    os.makedirs(BACKUP_DIR, exist_ok=True)
    daily = "daily_%s.db" % today.isoformat()
    if not os.path.exists(os.path.join(BACKUP_DIR, daily)):
        backup_now(daily)
    monthly = "monthly_%s.db" % today.strftime("%Y-%m")
    if not os.path.exists(os.path.join(BACKUP_DIR, monthly)):
        backup_now(monthly)
    prune_backups()

def backup_loop():
    while True:
        try:
            run_backups_if_due()
        except Exception as e:
            print("[backup] ERROR:", e)
        try:
            prune_audit()
        except Exception as e:
            print("[audit] Cleanup failed:", e)
        time.sleep(BACKUP_CHECK_SECONDS)

def initialize():
    migrate()
    load_state()
    try:
        run_backups_if_due()
    except Exception as e:
        print("Backup warning:", e)
    try:
        prune_audit()
    except Exception as e:
        print("Audit log cleanup warning:", e)
    threading.Thread(target=backup_loop, daemon=True).start()

def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "StateIssue/" + APP_VERSION
    def log_message(self, fmt, *args):
        print("[%s] %s" % (self.address_string(), fmt % args))

    def send_json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        # API responses always reflect current shared state; only the static
        # page shell is eligible for offline caching by the service worker.
        path = urlparse(self.path).path
        if path == "/api/state":
            rev, state = load_state()
            self.send_json(200, {"rev": rev, "state": state}); return
        if path == "/api/ping":
            self.send_json(200, {"ok": True, "rev": load_state()[0], "version": APP_VERSION}); return
        if path == "/api/changes":
            q = parse_qs(urlparse(self.path).query)
            since = int(q.get("since", ["0"])[0])
            wait = min(float(q.get("wait", ["25"])[0]), 30.0)
            self.send_json(200, {"rev": wait_for_revision(since, wait)}); return
        if path == "/api/audit":
            self.send_json(200, {"rows": recent_audit()}); return
        if path == "/api/backups/status":
            self.send_json(200, {"latest": latest_backup()}); return
        if path == "/sw.js":
            if not os.path.exists(SW_PATH):
                self.send_error(404); return
            with open(SW_PATH, "r", encoding="utf-8") as f:
                raw = f.read().encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Service-Worker-Allowed", "/")
            self.end_headers()
            self.wfile.write(raw)
            return
        if path in ("/", "/Stateissue.html"):
            rev, state = load_state()
            with open(HTML_PATH, "r", encoding="utf-8") as f:
                page = f.read()
            marker = "<script>window.__STATE_ISSUE_SERVER_STATE__=" + boot_json(rev, state) + ";</script>"
            page = page.replace("<script>", marker + "<script>", 1)
            raw = page.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(raw)
            return
        self.send_error(404)

    def do_POST(self):
        # Work queue posts use a narrow append operation; other edits use the
        # revision-checked full-state endpoint below.
        path = urlparse(self.path).path
        if path == "/api/backups":
            try:
                backup_path = create_manual_backup()
                self.send_json(
                    200,
                    {
                        "ok": True,
                        "name": os.path.basename(backup_path),
                        "latest": latest_backup(),
                    },
                )
            except Exception as e:
                self.log_error("Host backup failed: %s", e)
                self.send_json(
                    500,
                    {
                        "ok": False,
                        "error": "The host could not create a backup. Check available disk space and backup-folder permissions.",
                    },
                )
            return
        if path in ("/api/feedback", "/api/feedback/status"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                who = payload.get("who", "")
                if not isinstance(who, str):
                    who = ""
                who = who[:80]
                if path == "/api/feedback":
                    rev, report, state = add_feedback_report(
                        payload.get("report"), self.client_address[0], who
                    )
                else:
                    rev, report, state = update_feedback_status(
                        payload.get("id"),
                        payload.get("status"),
                        self.client_address[0],
                        who,
                    )
                self.send_json(200, {"ok": True, "rev": rev, "report": report, "state": state})
            except Exception as e:
                self.send_json(400, {"ok": False, "error": str(e)})
            return
        if path == "/api/requests":
            try:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                who = payload.get("who", "")
                if not isinstance(who, str):
                    who = ""
                who = who[:80]
                rev, request, state = add_request(
                    payload.get("request"),
                    payload.get("items"),
                    payload.get("submissionId"),
                    self.client_address[0],
                    who,
                )
                self.send_json(
                    200,
                    {"ok": True, "rev": rev, "request": request, "state": state},
                )
            except Exception as e:
                self.send_json(400, {"ok": False, "error": str(e)})
            return
        if path in ("/api/messages", "/api/messages/status", "/api/messages/delete"):
            try:
                n = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(n).decode("utf-8"))
                who = payload.get("who", "")
                if not isinstance(who, str):
                    who = ""
                who = who[:40]
                if path == "/api/messages":
                    rev, message, state = add_work_item(
                        payload.get("message"), self.client_address[0], who
                    )
                elif path == "/api/messages/status":
                    rev, message, state = update_work_item_status(
                        payload.get("id"),
                        payload.get("status"),
                        self.client_address[0],
                        who,
                    )
                else:
                    rev, message, state = delete_work_item(
                        payload.get("id"), self.client_address[0], who
                    )
                self.send_json(200, {"ok": True, "rev": rev, "message": message, "state": state})
            except Exception as e:
                self.send_json(400, {"ok": False, "error": str(e)})
            return
        if path != "/api/state":
            self.send_error(404); return
        try:
            n = int(self.headers.get("Content-Length", "0"))
            payload = json.loads(self.rfile.read(n).decode("utf-8"))
            base_rev = int(payload["baseRev"])
            state = payload["state"]
            who = payload.get("who", "")
            if not isinstance(who, str):
                who = ""
            who = who[:40]
            if not isinstance(state, dict) or not isinstance(state.get("inmates"), list):
                raise ValueError("invalid state")
            base_state = payload.get("baseState")
            if base_state is not None and not isinstance(base_state, dict):
                raise ValueError("invalid base state")
            ok, rev = save_state(
                base_rev, state, self.client_address[0], who, base_state
            )
            if not ok:
                self.send_json(409, {"ok": False, "rev": rev, "error": "CONFLICT"}); return
            saved_rev, saved_state = load_state()
            self.send_json(
                200,
                {
                    "ok": True,
                    "rev": saved_rev,
                    "state": saved_state,
                    "merged": rev > base_rev + 1,
                },
            )
        except Exception as e:
            self.send_json(400, {"ok": False, "error": str(e)})

def main():
    initialize()
    with Server((HOST, PORT), Handler) as httpd:
        print()
        print("==============================================")
        print(" STATE ISSUE V%s - CONNECTED SERVER" % APP_VERSION)
        print("==============================================")
        print(" This computer:   http://127.0.0.1:%d" % PORT)
        print(" Other computers: http://%s:%d" % (local_ip(), PORT))
        print(" Database: %s" % DB_PATH)
        print(" Backups:  %s" % BACKUP_DIR)
        print()
        print("Keep this window running while State Issue is in use.")
        print("Press Ctrl+C to stop the server.")
        print()
        try:
            webbrowser.open("http://127.0.0.1:%d/" % PORT)
        except Exception:
            pass
        httpd.serve_forever()

if __name__ == "__main__":
    import sys
    if len(sys.argv) >= 3 and sys.argv[1] == "--verify":
        print()
        print("==============================================")
        print(" STATE ISSUE - CHECKING: %s" % sys.argv[2])
        print("==============================================")
        print()
        passed = verify_backup(sys.argv[2])
        print()
        print("RESULT: %s" % ("PASSED - this file is safe to use" if passed else "FAILED - do not use this file, try an older backup"))
        sys.exit(0 if passed else 1)
    try:
        main()
    except KeyboardInterrupt:
        # A deliberate Ctrl+C stop. Exit cleanly (code 0) so the launcher
        # script can tell this apart from a crash and NOT auto-restart it.
        print()
        print("Stopped.")
