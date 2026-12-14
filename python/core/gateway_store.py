"""Local gateway credentials and owner-scoped replay data. Account credentials stay in Forge profiles."""

import base64
import hashlib
import json
import secrets
import sqlite3
import time
import zlib
from contextlib import closing
from pathlib import Path

from core.secure_store import protect_bytes, unprotect_bytes

MAX_RESOURCE = 24 * 1024 * 1024
OWNER_BUDGET = 96 * 1024 * 1024
TOTAL_BUDGET = 384 * 1024 * 1024
DEFAULT_WS_CONNECTION_LIMIT = 12
REQUEST_HISTORY_LIMIT = 100_000
REQUEST_HISTORY_RETENTION_MS = 30 * 86400 * 1000
REQUEST_HISTORY_PAGE_SIZE = 8


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _encode_key_cap(value):
    if value is None:
        return 0
    if type(value) is int:
        value = str(value)
    if isinstance(value, str):
        digits = value.strip().lstrip("0")
        if digits.isascii() and digits.isdecimal():
            # Quote large values so SQLite's INTEGER affinity and JavaScript preserve every digit.
            return int(digits) if len(digits) <= 15 else json.dumps(digits)
    raise ValueError("请输入正整数或选择不限制")


def _read_key(row):
    key = dict(row)
    cap = key["cap"]
    key["cap"] = json.loads(cap) if isinstance(cap, str) else cap or None
    return key


class GatewayStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.directory / "gateway.sqlite", isolation_level=None)
        self.history_revision = 0
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS options(k TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS owners(id TEXT PRIMARY KEY, name TEXT NOT NULL,
                hash TEXT NOT NULL UNIQUE, enabled INTEGER NOT NULL, cap INTEGER NOT NULL,
                expires INTEGER NOT NULL, calls INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS policies(profile TEXT PRIMARY KEY, enabled INTEGER NOT NULL, cap INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS session_accounts(
                session TEXT PRIMARY KEY, profile TEXT NOT NULL, identity TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS objects(owner TEXT, id TEXT, data BLOB NOT NULL, expires INTEGER NOT NULL,
                PRIMARY KEY(owner,id));
            CREATE INDEX IF NOT EXISTS objects_expiry ON objects(expires);
            CREATE TABLE IF NOT EXISTS request_history(
                seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL UNIQUE,
                at INTEGER NOT NULL, ownerId TEXT NOT NULL, owner TEXT NOT NULL,
                accountId TEXT NOT NULL, account TEXT NOT NULL, model TEXT NOT NULL,
                protocol TEXT NOT NULL, result TEXT NOT NULL, errorCode TEXT, ms INTEGER NOT NULL,
                inputTokens INTEGER, cachedTokens INTEGER, outputTokens INTEGER, continuations INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS request_history_time ON request_history(at DESC, seq DESC);
        """)
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            if not any(row["name"] == "priority" for row in self.db.execute("PRAGMA table_info(policies)")):
                self.db.execute("ALTER TABLE policies ADD COLUMN priority INTEGER NOT NULL DEFAULT 2")
            if not any(row["name"] == "websocketLimit" for row in self.db.execute("PRAGMA table_info(owners)")):
                self.db.execute(
                    f"ALTER TABLE owners ADD COLUMN websocketLimit INTEGER NOT NULL DEFAULT {DEFAULT_WS_CONNECTION_LIMIT}"
                )
        self.purge()
        self.purge_request_history()

    def purge(self):
        self.db.execute("DELETE FROM objects WHERE expires<=?", (int(time.time()),))

    def session_account(self, session):
        row = self.db.execute(
            "SELECT profile, identity FROM session_accounts WHERE session=?", (digest(json.dumps(session)),)
        ).fetchone()
        return tuple(row) if row else None

    def bind_session(self, session, binding):
        self.db.execute(
            "INSERT OR REPLACE INTO session_accounts VALUES(?,?,?)", (digest(json.dumps(session)), *binding)
        )

    def option(self, name, default=None):
        row = self.db.execute("SELECT value FROM options WHERE k=?", (name,)).fetchone()
        return json.loads(row[0]) if row else default

    def set_option(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO options VALUES (?,?)", (name, json.dumps(value)))

    def list_keys(self):
        return [
            _read_key(row)
            for row in self.db.execute("SELECT id,name,enabled,cap,expires,calls,websocketLimit FROM owners ORDER BY rowid")
        ]

    def record_request(self, record):
        owner = record["ownerId"]
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            inserted = self.db.execute("""
                INSERT INTO request_history(id, at, ownerId, owner, accountId, account, model,
                    protocol, result, errorCode, ms, inputTokens, cachedTokens, outputTokens, continuations)
                VALUES(:id, :at, :ownerId, :owner, :accountId, :account, :model, :protocol, :result,
                    :errorCode, :ms, :inputTokens, :cachedTokens, :outputTokens, :continuations)
                ON CONFLICT(id) DO NOTHING
                """, {"inputTokens": None, "cachedTokens": None, "outputTokens": None, **record})
            if inserted.rowcount:
                self.record_call(owner)
        self.history_revision += inserted.rowcount

    def record_call(self, owner):
        if owner == "local":
            self.db.execute(
                "INSERT INTO options VALUES ('localCalls', '1') "
                "ON CONFLICT(k) DO UPDATE SET value=CAST(value AS INTEGER)+1"
            )
        else:
            self.db.execute("UPDATE owners SET calls=calls+1 WHERE id=?", (owner,))

    def purge_request_history(self):
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            expired = self.db.execute("DELETE FROM request_history WHERE at <= ?", (
                time.time_ns() // 1_000_000 - REQUEST_HISTORY_RETENTION_MS,
            )).rowcount
            excess = self.db.execute("""
                DELETE FROM request_history WHERE (at, seq) <= (
                    SELECT at, seq FROM request_history ORDER BY at DESC, seq DESC LIMIT 1 OFFSET ?
                )
                """, (REQUEST_HISTORY_LIMIT,)).rowcount
        if expired or excess:
            self.history_revision += 1

    def request_history(self, query):
        uri = (self.directory.resolve() / "gateway.sqlite").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as reader:
            reader.row_factory = sqlite3.Row
            reader.execute("BEGIN")
            return self._query_request_history(reader, query)

    def _query_request_history(self, reader, query):
        page = query.get("page", 1)
        snapshot = query.get("snapshot")
        if type(page) is not int or not 1 <= page <= REQUEST_HISTORY_LIMIT // REQUEST_HISTORY_PAGE_SIZE + 1:
            raise ValueError("请求历史页码无效")
        if snapshot is None:
            snapshot = reader.execute("SELECT coalesce(max(seq), 0) FROM request_history").fetchone()[0]
        if type(snapshot) is not int or not 0 <= snapshot <= 2**53 - 1:
            raise ValueError("请求历史快照无效")
        conditions = ["seq <= ?"]
        parameters: list[int | str] = [snapshot]
        for key, condition in (("start", "at >= ?"), ("end", "at < ?")):
            value = query.get(key)
            if value is not None:
                if type(value) is not int or not 0 <= value <= 2**53 - 1:
                    raise ValueError("请求历史日期无效")
                conditions.append(condition)
                parameters.append(value)
        for field in ("owner", "account", "model", "protocol", "result"):
            value = query.get(field, "")
            if not isinstance(value, str) or len(value) > 100:
                raise ValueError("请求历史筛选条件无效")
            if value:
                conditions.append(f"instr({field}, ?) > 0")
                parameters.append(value)
        where = " AND ".join(conditions)
        total = reader.execute(f"SELECT count(*) FROM request_history WHERE {where}", parameters).fetchone()[0]
        page = min(page, max(1, (total + REQUEST_HISTORY_PAGE_SIZE - 1) // REQUEST_HISTORY_PAGE_SIZE))
        rows = reader.execute(f"""
            SELECT id, at, owner, account, model, protocol, result, errorCode, ms,
                inputTokens, cachedTokens, outputTokens, continuations
            FROM request_history WHERE {where} ORDER BY at DESC, seq DESC LIMIT ? OFFSET ?
            """, (*parameters, REQUEST_HISTORY_PAGE_SIZE, (page - 1) * REQUEST_HISTORY_PAGE_SIZE))
        return {"records": [dict(row) for row in rows], "total": total, "page": page, "snapshot": snapshot}

    def change_key(self, action, payload):
        owner = str(payload.get("id", ""))
        if action != "create" and not self.db.execute("SELECT 1 FROM owners WHERE id=?", (owner,)).fetchone():
            raise ValueError("找不到这个 Key")
        if action in ("create", "rotate"):
            key = "fg_" + secrets.token_urlsafe(32)
            if action == "create":
                name = str(payload.get("name") or "").strip()
                cap, days = _encode_key_cap(payload.get("cap", 2)), int(payload.get("days", 0))
                if not name or len(name) > 64 or not 0 <= days <= 3650:
                    raise ValueError("请检查名称和有效天数")
                owner = secrets.token_hex(12)
                self.db.execute(
                    "INSERT INTO owners(id,name,hash,enabled,cap,expires,calls) VALUES(?,?,?,1,?,?,0)",
                    (owner, name, digest(key), cap, int(time.time()) + days * 86400 if days else 0),
                )
            else:
                self.db.execute("UPDATE owners SET hash=? WHERE id=?", (digest(key), owner))
            return {"id": owner, "key": key}
        if action == "toggle":
            self.db.execute("UPDATE owners SET enabled=? WHERE id=?", (bool(payload["enabled"]), owner))
        elif action == "set_cap":
            self.db.execute("UPDATE owners SET cap=? WHERE id=?", (_encode_key_cap(payload["cap"]), owner))
        elif action == "edit":
            name = str(payload.get("name") or "").strip()
            limit = payload.get("websocketLimit")
            if not name or len(name) > 64:
                raise ValueError("请检查名称")
            if type(limit) is not int or not 1 <= limit <= 2**53 - 1:
                raise ValueError("WebSocket 连接上限必须为正整数")
            self.db.execute(
                "UPDATE owners SET name=?,cap=?,websocketLimit=? WHERE id=?",
                (name, _encode_key_cap(payload["cap"]), limit, owner),
            )
        elif action == "revoke":
            self.db.execute("DELETE FROM owners WHERE id=?", (owner,))
            self.db.execute("DELETE FROM objects WHERE owner=?", (owner,))
        else:
            raise ValueError("未知 Key 操作")
        return {}

    def identify(self, key):
        row = self.db.execute(
            "SELECT id,name,cap,websocketLimit FROM owners WHERE hash=? AND enabled AND (expires=0 OR expires>?)",
            (digest(key), int(time.time())),
        ).fetchone()
        return _read_key(row) if row else None

    def policies(self):
        return {
            r["profile"]: (bool(r["enabled"]), r["cap"], r["priority"])
            for r in self.db.execute("SELECT * FROM policies")
        }

    def put(self, owner, rid, data):
        value = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
        if len(value) > MAX_RESOURCE:
            raise ValueError("会话或文件超出网关单项存储上限")
        blob = protect_bytes(b"Z" + zlib.compress(value, level=1))
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            if owner != "local" and not self.db.execute("SELECT 1 FROM owners WHERE id=?", (owner,)).fetchone():
                raise ValueError("访问 Key 已撤销")
            self.purge()
            used, total = self.db.execute(
                """
                SELECT COALESCE(SUM(CASE WHEN owner=:owner THEN length(data) ELSE 0 END),0),
                       COALESCE(SUM(length(data)),0)
                FROM objects WHERE owner<>:owner OR id<>:rid
                """,
                {"owner": owner, "rid": rid},
            ).fetchone()
            bytes_needed = max(used + len(blob) - OWNER_BUDGET, total + len(blob) - TOTAL_BUDGET)
            if bytes_needed > 0:
                evictions = []
                if rid.startswith("response:"):
                    for old_id, size in self.db.execute(
                        """
                        SELECT id, length(data) FROM objects
                        WHERE owner=? AND id GLOB 'response:*' AND id<>?
                        ORDER BY expires, rowid
                        """,
                        (owner, rid),
                    ):
                        evictions.append((owner, old_id))
                        bytes_needed -= size
                        if bytes_needed <= 0:
                            break
                if bytes_needed > 0:
                    raise ValueError("网关临时存储已满，请稍后重试")
                self.db.executemany("DELETE FROM objects WHERE owner=? AND id=?", evictions)
            self.db.execute(
                "INSERT OR REPLACE INTO objects VALUES(?,?,?,?)", (owner, rid, blob, int(time.time()) + 86400)
            )

    def get(self, owner, rid):
        row = self.db.execute(
            "SELECT data FROM objects WHERE owner=? AND id=? AND expires>?", (owner, rid, int(time.time()))
        ).fetchone()
        if not row:
            raise ValueError("引用的资源不存在、已过期或属于其他使用者")
        value = unprotect_bytes(row[0])
        return json.loads(zlib.decompress(value[1:]) if value.startswith(b"Z") else value)

    def secret(self, name, create):
        value = self.option(name)
        if value:
            return unprotect_bytes(base64.b64decode(value))
        value = create()
        self.set_option(name, base64.b64encode(protect_bytes(value)).decode())
        return value
