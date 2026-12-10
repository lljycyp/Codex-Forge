import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from core.gateway_store import REQUEST_HISTORY_LIMIT, REQUEST_HISTORY_RETENTION_MS, GatewayStore


class RequestHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = GatewayStore(Path(directory))
        self.addCleanup(self.store.db.close)
        self.now = time.time_ns() // 1_000_000

    def record(self, request_id, **fields):
        self.store.record_request({
            "id": str(request_id), "at": self.now, "ownerId": "local", "owner": "本机",
            "accountId": "a", "account": "A", "model": "model", "protocol": "HTTP",
            "result": "response.completed", "errorCode": None, "ms": 12, "continuations": 0,
            **fields,
        })

    def test_filtered_pages_use_a_snapshot_and_order_equal_times_by_sequence(self):
        for number in range(10):
            self.record(number)
        self.record("other model", model="other")
        query = {"start": self.now, "end": self.now + 1, "owner": "本机", "account": "A",
                 "model": "model", "protocol": "HTTP", "result": "completed"}
        first = self.store.request_history(query)
        self.assertEqual(first["total"], 10)
        self.assertEqual([row["id"] for row in first["records"]], [str(i) for i in range(9, 1, -1)])
        self.record("new")
        second = self.store.request_history({**query, "page": 2, "snapshot": first["snapshot"]})
        self.assertEqual(second["total"], 10)
        self.assertEqual([row["id"] for row in second["records"]], ["1", "0"])
        self.assertEqual(self.store.request_history(query)["records"][0]["id"], "new")

    def test_request_and_usage_count_commit_together_without_double_counting(self):
        owner = self.store.change_key("create", {"name": "Someone"})["id"]
        self.record("saved", ownerId=owner, owner="Someone", inputTokens=0)
        self.record("saved", ownerId=owner, owner="Someone")
        self.assertEqual(self.store.list_keys()[0]["calls"], 1)
        self.store.db.execute("""
            CREATE TRIGGER counter_failure BEFORE UPDATE OF calls ON owners
            BEGIN SELECT raise(ABORT, 'counter write failed'); END
            """)
        with self.assertRaises(sqlite3.Error):
            self.record("not saved", ownerId=owner)
        self.assertEqual(self.store.list_keys()[0]["calls"], 1)
        saved, = self.store.request_history({})["records"]
        self.assertEqual((saved["id"], saved["inputTokens"], saved["outputTokens"]), ("saved", 0, None))

    def test_maintenance_enforces_the_actual_age_and_row_limits(self):
        self.record("expired", at=self.now - REQUEST_HISTORY_RETENTION_MS)
        self.record("oldest live", at=self.now - 60_000)
        self.store.db.execute("BEGIN IMMEDIATE")
        with self.store.db:
            self.store.db.executemany("""
                INSERT INTO request_history(id, at, ownerId, owner, accountId, account, model, protocol, result, ms, continuations)
                VALUES(?, ?, 'local', 'owner', 'a', 'A', 'm', 'HTTP', 'response.completed', 1, 0)
                """, ((str(i), self.now) for i in range(REQUEST_HISTORY_LIMIT)))
        self.store.purge_request_history()
        self.assertEqual(self.store.request_history({})["total"], REQUEST_HISTORY_LIMIT)
        self.assertEqual(self.store.option("localCalls"), 2)
        self.assertFalse(self.store.db.execute("SELECT 1 FROM request_history WHERE id IN ('expired', 'oldest live')").fetchone())

    def test_old_rows_expire_even_below_the_row_limit(self):
        self.record("expired", at=self.now - REQUEST_HISTORY_RETENTION_MS)
        self.record("within retention", at=self.now - REQUEST_HISTORY_RETENTION_MS + 60_000)
        self.store.purge_request_history()
        self.assertEqual([row["id"] for row in self.store.request_history({})["records"]], ["within retention"])
