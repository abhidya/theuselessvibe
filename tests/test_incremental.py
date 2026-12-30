"""Incremental scraping: validator migrations, 304 fast path, concurrency."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from collect import (
    Budget,
    HttpClient,
    PageResult,
    Store,
    check_cached,
    refresh_attribution_state,
    step_check,
    step_repository_refresh,
)
from store import utc_iso
from sweep import SCHEMA as SWEEP_SCHEMA
from sweep import ensure_schema, step_refresh
from test_collector import CONFIG, FakeClient, Opener, Response, repository

ROOT = Path(__file__).resolve().parents[1]
SWEEP_RULES = json.loads((ROOT / "config/sweep.json").read_text(encoding="utf-8")) | {
    "start": "2020-01-01",
    "lagDays": 0,
    "restoreIds": [],
}


class SchemaMigrationTests(unittest.TestCase):
    def test_idempotent_repositories_migration_preserves_existing_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            db_path = Path(folder) / "legacy.sqlite"
            conn = sqlite3.connect(db_path)
            conn.executescript("""
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE partitions(
                    id INTEGER PRIMARY KEY, query_index INTEGER NOT NULL,
                    start_second INTEGER NOT NULL, end_second INTEGER NOT NULL,
                    page INTEGER NOT NULL DEFAULT 1, expected_count INTEGER,
                    seen_ids TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'pending', reason TEXT
                );
                CREATE TABLE repositories(
                    id TEXT PRIMARY KEY, full_name TEXT NOT NULL, payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL, seen_scan TEXT NOT NULL,
                    checked_scan TEXT, check_fingerprint TEXT, checked_at TEXT,
                    outcome TEXT, site TEXT, attribution TEXT,
                    attribution_checked_at TEXT, attribution_fingerprint TEXT,
                    attribution_status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE TABLE game_metadata(
                    repo_id TEXT PRIMARY KEY, inputs TEXT NOT NULL DEFAULT '{}',
                    input_key TEXT, source_key TEXT, snapshot TEXT,
                    payload TEXT, version TEXT, status TEXT NOT NULL DEFAULT 'pending',
                    checked_at TEXT, retry_after TEXT
                );
                CREATE TABLE query_matches(
                    query_index INTEGER NOT NULL, repo_id TEXT NOT NULL,
                    PRIMARY KEY(query_index, repo_id)
                );
            """)
            repo = repository(42)
            site = {
                "id": "42",
                "repo": repo["full_name"],
                "name": repo["name"],
                "description": repo["description"],
                "url": repo["homepage"],
                "repoUrl": "https://github.com/" + repo["full_name"],
                "stars": 1,
                "starsCheckedAt": "2026-01-01T00:00:00Z",
                "license": "MIT",
                "updatedAt": repo["updated_at"],
                "createdAt": repo["created_at"],
                "checkedAt": "2026-01-01T00:00:00Z",
                "signals": [],
                "gameEvidence": [],
                "pageHash": "abc123",
            }
            conn.execute(
                "INSERT INTO repositories VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "42",
                    repo["full_name"],
                    json.dumps(repo),
                    repo["updated_at"],
                    "scan-1",
                    "scan-1",
                    "fp",
                    "2026-01-01T00:00:00Z",
                    "reachable",
                    json.dumps(site),
                    None,
                    None,
                    None,
                    "pending",
                ),
            )
            conn.commit()
            conn.close()

            # First open migrates schema without data loss.
            first = Store(db_path)
            cols = {r[1] for r in first.db.execute("PRAGMA table_info(repositories)")}
            self.assertTrue(
                {"etag", "last_modified", "repo_etag", "repo_last_modified"}.issubset(
                    cols
                )
            )
            self.assertEqual([s["id"] for s in first.sites()], ["42"])
            with first.db:
                first.db.execute(
                    "UPDATE repositories SET etag='\"v1\"',"
                    "last_modified='Mon, 01 Jan 2026 00:00:00 GMT' WHERE id='42'"
                )
            first.db.close()

            # Second open is idempotent and preserves stored validators.
            second = Store(db_path)
            self.addCleanup(second.db.close)
            row = second.db.execute(
                "SELECT etag, last_modified, site FROM repositories WHERE id='42'"
            ).fetchone()
            self.assertEqual(row["etag"], '"v1"')
            self.assertEqual(row["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")
            self.assertEqual(json.loads(row["site"])["pageHash"], "abc123")

    def test_idempotent_sweep_games_migration_preserves_rows(self):
        store = Store(":memory:")
        self.addCleanup(store.db.close)
        # Simulate pre-TV-3 sweep_games table without etag/last_modified.
        store.db.execute("""
            CREATE TABLE sweep_games(
                id TEXT PRIMARY KEY, node_id TEXT NOT NULL, payload TEXT NOT NULL,
                url TEXT NOT NULL, evidence TEXT NOT NULL, page_hash TEXT NOT NULL,
                commits INTEGER NOT NULL, stars INTEGER NOT NULL,
                forks INTEGER NOT NULL,
                found_at TEXT NOT NULL, refreshed_at TEXT NOT NULL, listed_at TEXT
            )
        """)
        store.db.execute(
            "INSERT INTO sweep_games VALUES('1','N1','{}',"
            "'https://alice.github.io/g/','[]','hash1',5,1,0,"
            "'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',NULL)"
        )
        ensure_schema(store)
        ensure_schema(store)
        cols = {r[1] for r in store.db.execute("PRAGMA table_info(sweep_games)")}
        self.assertTrue({"etag", "last_modified"}.issubset(cols))
        row = store.db.execute(
            "SELECT url, page_hash, etag, last_modified FROM sweep_games WHERE id='1'"
        ).fetchone()
        self.assertEqual(
            tuple(row), ("https://alice.github.io/g/", "hash1", None, None)
        )


class ConditionalHttpTests(unittest.TestCase):
    def test_fetch_page_stores_validators_and_handles_304(self):
        client = HttpClient(Budget(60), timeout=1, min_host_interval=0)
        client.opener = Opener(
            [
                Response(
                    200,
                    {
                        "Content-Type": "text/html",
                        "ETag": '"abc-123"',
                        "Last-Modified": "Wed, 01 Jan 2026 00:00:00 GMT",
                    },
                    b"<canvas></canvas> Play online",
                ),
                Response(304, {"ETag": '"abc-124"'}),
                Response(304, {}),
            ]
        )
        repo = repository(1)
        first = client.fetch_page(repo["homepage"], repo)
        self.assertFalse(first.not_modified)
        self.assertEqual(first.etag, '"abc-123"')
        self.assertEqual(first.last_modified, "Wed, 01 Jan 2026 00:00:00 GMT")
        self.assertIn("Play online", first.body)

        second = client.fetch_page(
            repo["homepage"],
            repo,
            etag=first.etag,
            last_modified=first.last_modified,
        )
        self.assertTrue(second.not_modified)
        self.assertIsNone(second.body)
        self.assertEqual(second.etag, '"abc-124"')
        self.assertEqual(second.last_modified, "Wed, 01 Jan 2026 00:00:00 GMT")
        req2 = client.opener.calls[1]
        self.assertEqual(req2.get_header("If-none-match"), '"abc-123"')
        self.assertEqual(
            req2.get_header("If-modified-since"), "Wed, 01 Jan 2026 00:00:00 GMT"
        )

        third = client.fetch_page(
            repo["homepage"],
            repo,
            etag=second.etag,
            last_modified=second.last_modified,
        )
        self.assertTrue(third.not_modified)
        self.assertEqual(third.etag, '"abc-124"')
        self.assertEqual(client.stats()["notModified"], 2)

    def test_validators_are_not_sent_across_cross_host_redirects(self):
        client = HttpClient(Budget(60), timeout=1, min_host_interval=0)
        client.opener = Opener(
            [
                Response(301, {"Location": "https://game.example/"}),
                Response(200, {"Content-Type": "text/html"}, b"<canvas></canvas>"),
            ]
        )
        repo = repository(1)
        result = client.fetch_page(
            repo["homepage"],
            repo,
            etag='"origin-tag"',
            last_modified="Wed, 01 Jan 2026 00:00:00 GMT",
        )
        self.assertIsNotNone(result)
        self.assertEqual(
            client.opener.calls[0].get_header("If-none-match"), '"origin-tag"'
        )
        self.assertIsNone(client.opener.calls[1].get_header("If-none-match"))
        self.assertIsNone(client.opener.calls[1].get_header("If-modified-since"))

    def test_validators_are_not_sent_across_same_host_redirects(self):
        client = HttpClient(Budget(60), timeout=1, min_host_interval=0)
        client.opener = Opener(
            [
                Response(301, {"Location": "https://alice1.github.io/game/play.html"}),
                Response(
                    200,
                    {"Content-Type": "text/html", "ETag": '"new-path"'},
                    b"<canvas></canvas> Play online",
                ),
            ]
        )
        repo = repository(1)
        result = client.fetch_page(
            repo["homepage"],
            repo,
            etag='"old-path"',
            last_modified="Wed, 01 Jan 2026 00:00:00 GMT",
        )
        self.assertIsNotNone(result)
        self.assertFalse(result.not_modified)
        self.assertEqual(result.url, "https://alice1.github.io/game/play.html")
        self.assertEqual(result.etag, '"new-path"')
        self.assertEqual(
            client.opener.calls[0].get_header("If-none-match"), '"old-path"'
        )
        self.assertIsNone(client.opener.calls[1].get_header("If-none-match"))
        self.assertIsNone(client.opener.calls[1].get_header("If-modified-since"))

    def test_invalid_validators_are_sanitized(self):
        client = HttpClient(Budget(60), timeout=1, min_host_interval=0)
        client.opener = Opener(
            [
                Response(
                    200,
                    {
                        "Content-Type": "text/html",
                        "ETag": "bad\r\nheader",
                        "Last-Modified": "x" * 600,
                    },
                    b"<canvas></canvas>",
                )
            ]
        )
        result = client.fetch_page(repository(1)["homepage"], repository(1))
        self.assertIsNone(result.etag)
        self.assertIsNone(result.last_modified)

    def test_github_conditional_handles_200_and_304(self):
        client = HttpClient(Budget(60), token="tok", timeout=1)
        payload = json.dumps(repository(1)).encode()
        client.opener = Opener(
            [
                Response(
                    200,
                    {
                        "ETag": 'W/"repo-1"',
                        "Last-Modified": "Thu, 02 Jan 2026 00:00:00 GMT",
                    },
                    payload,
                ),
                Response(304, {"ETag": 'W/"repo-1"'}),
            ]
        )
        not_mod, data, etag, lm = client.github_conditional("/repositories/1")
        self.assertFalse(not_mod)
        self.assertEqual(data["id"], 1)
        self.assertEqual(etag, 'W/"repo-1"')
        self.assertEqual(lm, "Thu, 02 Jan 2026 00:00:00 GMT")

        not_mod, data, etag, lm = client.github_conditional(
            "/repositories/1", etag=etag, last_modified=lm
        )
        self.assertTrue(not_mod)
        self.assertIsNone(data)
        self.assertEqual(etag, 'W/"repo-1"')
        self.assertEqual(
            client.opener.calls[1].get_header("If-none-match"), 'W/"repo-1"'
        )


class ConditionalCollectorFlowTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.start(CONFIG, now=1000)

    def seed(self, repo=None):
        with self.store.db:
            self.store.add_repository(repo or repository(1), 0)
            self.store.db.execute("UPDATE partitions SET status='done'")

    def test_200_stores_validators_and_304_skips_parsing_and_preserves_data(self):
        self.seed()

        class CondClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.calls = []
                self.mode = "200"

            def fetch_page(self, url, repo, *, etag=None, last_modified=None):
                self.calls.append((url, etag, last_modified))
                if self.mode == "304":
                    return PageResult(
                        url=url,
                        body=None,
                        not_modified=True,
                        etag='"v2"',
                        last_modified=last_modified,
                    )
                return PageResult(
                    url=url,
                    body="<canvas></canvas> Play online using arrow keys",
                    not_modified=False,
                    etag='"v1"',
                    last_modified="Mon, 01 Jan 2026 00:00:00 GMT",
                )

        client = CondClient()
        self.assertTrue(step_check(self.store, client, CONFIG))
        row = self.store.db.execute(
            "SELECT etag, last_modified, site, checked_at "
            "FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(row["etag"], '"v1"')
        self.assertEqual(row["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")
        original_site = json.loads(row["site"])
        old_checked = "2020-01-01T00:00:00Z"

        # Expire check freshness TTL and re-queue so step_check runs a 304 recheck.
        with self.store.db:
            self.store.db.execute(
                "UPDATE repositories SET checked_at=?, checked_scan=NULL WHERE id='1'",
                (old_checked,),
            )
        client.mode = "304"
        with (
            patch("collect.visible_text", side_effect=AssertionError("must skip")),
            patch("collect.detect_signals", side_effect=AssertionError("must skip")),
            patch("collect.page_marks", side_effect=AssertionError("must skip")),
        ):
            self.assertTrue(step_check(self.store, client, CONFIG))

        self.assertEqual(
            client.calls[-1],
            (
                original_site["url"],
                '"v1"',
                "Mon, 01 Jan 2026 00:00:00 GMT",
            ),
        )
        updated = self.store.db.execute(
            "SELECT etag, last_modified, site, checked_at "
            "FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(updated["etag"], '"v2"')
        self.assertEqual(updated["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")
        self.assertGreater(updated["checked_at"], old_checked)
        updated_site = json.loads(updated["site"])
        self.assertEqual(updated_site["pageHash"], original_site["pageHash"])
        self.assertEqual(updated_site["signals"], original_site["signals"])
        self.assertEqual(updated_site["gameEvidence"], original_site["gameEvidence"])
        self.assertEqual(updated_site["url"], original_site["url"])

    def test_304_preserves_same_owner_rename_evidence_url_alignment(self):
        self.seed(
            repository(
                1,
                name="alice1.github.io",
                full_name="alice1/alice1.github.io",
                homepage="https://alice1.github.io/",
            )
        )

        class CondClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.mode = "200"

            def fetch_page(self, url, repo, *, etag=None, last_modified=None):
                if self.mode == "304":
                    return PageResult(url=url, body=None, not_modified=True, etag=etag)
                return PageResult(
                    url=url,
                    body="<canvas></canvas> Play online using arrow keys",
                    etag='"u1"',
                )

        client = CondClient()
        step_check(self.store, client, CONFIG)
        # Seed a metadata evidence entry under the original repository name.
        with self.store.db:
            self.store.db.execute(
                "INSERT OR REPLACE INTO game_metadata(repo_id,payload,version,status) "
                "VALUES(?,?,?,?)",
                (
                    "1",
                    json.dumps(
                        {
                            "schemaVersion": 1,
                            "engines": ["phaser"],
                            "evidence": [
                                {
                                    "field": "engines",
                                    "value": "phaser",
                                    "path": "package.json",
                                    "revision": "a" * 40,
                                    "strength": "detected",
                                    "url": "https://github.com/alice1/alice1.github.io/blob/"
                                    + "a" * 40
                                    + "/package.json",
                                }
                            ],
                        }
                    ),
                    self.store.sites()[0]["metadata"]["rulesVersion"],
                    "checked",
                ),
            )
            renamed = repository(
                1,
                name="alice1.github.io",
                full_name="alice1/renamed-site",
                homepage="https://alice1.github.io/",
            )
            self.store.db.execute(
                "UPDATE repositories SET full_name=?, payload=?, checked_at=?, "
                "checked_scan=NULL WHERE id='1'",
                (renamed["full_name"], json.dumps(renamed), "2020-01-01T00:00:00Z"),
            )
        client.mode = "304"
        step_check(self.store, client, CONFIG)
        # Re-insert stale metadata evidence (simulating metadata lagging behind
        # the renamed repo) and verify store.sites() aligns URLs with site.repo.
        with self.store.db:
            self.store.db.execute(
                "INSERT OR REPLACE INTO game_metadata(repo_id,payload,version,status) "
                "VALUES(?,?,?,?)",
                (
                    "1",
                    json.dumps(
                        {
                            "schemaVersion": 1,
                            "engines": ["phaser"],
                            "evidence": [
                                {
                                    "field": "engines",
                                    "value": "phaser",
                                    "path": "package.json",
                                    "revision": "a" * 40,
                                    "strength": "detected",
                                    "url": "https://github.com/alice1/alice1.github.io/blob/"
                                    + "a" * 40
                                    + "/package.json",
                                }
                            ],
                        }
                    ),
                    self.store.sites()[0]["metadata"]["rulesVersion"],
                    "checked",
                ),
            )
        listed = self.store.sites()[0]
        self.assertEqual(listed["repo"], "alice1/renamed-site")
        self.assertEqual(listed["repoUrl"], "https://github.com/alice1/renamed-site")
        self.assertIn(
            "https://github.com/alice1/renamed-site/blob/",
            listed["metadata"]["evidence"][0]["url"],
        )

    def test_freshness_ttl_skip_and_force_refresh(self):
        self.seed()
        client = FakeClient()
        step_check(self.store, client, CONFIG)
        row = self.store.db.execute(
            "SELECT * FROM repositories WHERE id='1'"
        ).fetchone()
        repo = json.loads(row["payload"])
        self.assertTrue(check_cached(self.store, row, repo, CONFIG))
        self.assertFalse(
            check_cached(self.store, row, repo, CONFIG, force_refresh=True)
        )

        # Mark attribution checked and fresh, verify force_refresh re-queues it.
        with self.store.db:
            self.store.db.execute(
                "UPDATE repositories SET attribution_status='checked',"
                "attribution_checked_at=?,attribution_fingerprint=? WHERE id='1'",
                (
                    utc_iso(),
                    __import__("collect").attribution_fingerprint(repo),
                ),
            )
        refresh_attribution_state(self.store, "1", CONFIG)
        status = self.store.db.execute(
            "SELECT attribution_status FROM repositories WHERE id='1'"
        ).fetchone()[0]
        self.assertEqual(status, "checked")
        refresh_attribution_state(self.store, "1", CONFIG, force_refresh=True)
        status = self.store.db.execute(
            "SELECT attribution_status FROM repositories WHERE id='1'"
        ).fetchone()[0]
        self.assertEqual(status, "pending")

    def test_force_refresh_omits_conditional_headers_in_step_check(self):
        self.seed()
        seen = []

        class CondClient(FakeClient):
            def fetch_page(self, url, repo, *, etag=None, last_modified=None):
                seen.append((etag, last_modified))
                return PageResult(
                    url=url,
                    body="<canvas></canvas> Play online using arrow keys",
                    etag='"fresh"',
                    last_modified="Tue, 02 Jan 2026 00:00:00 GMT",
                )

        client = CondClient()
        step_check(self.store, client, CONFIG)
        step_check(self.store, client, CONFIG, force_refresh=True)
        self.assertEqual(seen[-1], (None, None))

    def test_repository_rest_refresh_uses_conditional_304(self):
        self.seed()
        with self.store.db:
            self.store.db.execute("UPDATE repositories SET admitted_at='2026'")

        class CondRestClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.calls = []
                self.mode = "200"

            def github_conditional(
                self, path, params=None, *, etag=None, last_modified=None
            ):
                self.calls.append((path, etag, last_modified))
                if self.mode == "304":
                    return True, None, '"r1"', last_modified
                return (
                    False,
                    repository(1, stargazers_count=5),
                    '"r1"',
                    "Wed, 01 Jan 2026 00:00:00 GMT",
                )

        client = CondRestClient()
        self.assertTrue(step_repository_refresh(self.store, client, CONFIG))
        row = self.store.db.execute(
            "SELECT repo_etag, repo_last_modified, payload "
            "FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(row["repo_etag"], '"r1"')
        self.assertEqual(json.loads(row["payload"])["stargazers_count"], 5)

        with self.store.db:
            self.store.db.execute(
                "UPDATE repositories SET repository_checked_at='2020-01-01T00:00:00Z'"
            )
        client.mode = "304"
        self.assertTrue(step_repository_refresh(self.store, client, CONFIG))
        self.assertEqual(
            client.calls[-1],
            ("/repositories/1", '"r1"', "Wed, 01 Jan 2026 00:00:00 GMT"),
        )
        updated = self.store.db.execute(
            "SELECT payload, repository_checked_at FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(json.loads(updated["payload"])["stargazers_count"], 5)
        self.assertGreater(updated["repository_checked_at"], "2020-01-01T00:00:00Z")

    def test_sweep_refresh_sends_validators_and_runs_bounded_concurrently(self):
        self.store.db.executescript(SWEEP_SCHEMA)
        config = CONFIG | {"sweep": SWEEP_RULES}
        with self.store.db:
            for i in range(1, 5):
                repo = repository(
                    i,
                    name=f"g{i}",
                    full_name=f"alice/g{i}",
                    owner={"login": "alice"},
                    homepage=f"https://alice.github.io/g{i}/",
                )
                self.store.db.execute(
                    "INSERT INTO sweep_games VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                    (
                        str(i),
                        f"N{i}",
                        json.dumps(repo),
                        repo["homepage"],
                        "[]",
                        f"hash-{i}",
                        10,
                        1,
                        0,
                        "2020-01-01T00:00:00Z",
                        "2020-01-01T00:00:00Z",
                        f'"etag-{i}"',
                        "Mon, 01 Jan 2026 00:00:00 GMT",
                    ),
                )

        lock = threading.Lock()
        active = [0]
        peak = [0]
        seen = {}

        class SweepClient:
            def github(self, _path, *, query):
                wanted = json.loads(query[query.index("[") : query.index("]") + 1])
                return {
                    "data": {
                        "nodes": [
                            {
                                "id": n,
                                "isPrivate": False,
                                "stargazerCount": 2,
                                "forkCount": 0,
                                "defaultBranchRef": {
                                    "target": {"history": {"totalCount": 1500}}
                                },
                            }
                            for n in wanted
                        ]
                    }
                }

            def fetch_page(self, url, repo, *, etag=None, last_modified=None):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                    seen[url] = (etag, last_modified)
                try:
                    time.sleep(0.03)
                    return PageResult(
                        url=url,
                        body=None,
                        not_modified=True,
                        etag=etag,
                        last_modified=last_modified,
                    )
                finally:
                    with lock:
                        active[0] -= 1

        self.assertTrue(step_refresh(self.store, SweepClient(), config))
        self.assertGreaterEqual(peak[0], 2)
        for i in range(1, 5):
            url = f"https://alice.github.io/g{i}/"
            self.assertEqual(
                seen[url], (f'"etag-{i}"', "Mon, 01 Jan 2026 00:00:00 GMT")
            )
        hashes = {
            r["id"]: r["page_hash"]
            for r in self.store.db.execute("SELECT id, page_hash FROM sweep_games")
        }
        self.assertEqual(hashes, {str(i): f"hash-{i}" for i in range(1, 5)})
        # Promoted repositories receive the sweep's fresh validators.
        repo_row = self.store.db.execute(
            "SELECT etag, last_modified FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(repo_row["etag"], '"etag-1"')
        self.assertEqual(repo_row["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")

    def test_sweep_force_refresh_terminates_after_one_pass(self):
        self.store.db.executescript(SWEEP_SCHEMA)
        config = CONFIG | {"sweep": SWEEP_RULES}
        repo = repository(1, name="g1", full_name="alice/g1", owner={"login": "alice"})
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO sweep_games VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                (
                    "1",
                    "N1",
                    json.dumps(repo),
                    repo["homepage"],
                    "[]",
                    "hash-1",
                    10,
                    1,
                    0,
                    "2020-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                    '"e1"',
                    None,
                ),
            )

        class NodesClient:
            def github(self, _path, *, query):
                return {
                    "data": {
                        "nodes": [
                            {
                                "id": "N1",
                                "isPrivate": False,
                                "stargazerCount": 2,
                                "forkCount": 0,
                                "defaultBranchRef": {
                                    "target": {"history": {"totalCount": 10}}
                                },
                            }
                        ]
                    }
                }

        cutoff = utc_iso()
        self.assertTrue(
            step_refresh(
                self.store,
                NodesClient(),
                config,
                force_refresh=True,
                refresh_before=cutoff,
            )
        )
        self.assertFalse(
            step_refresh(
                self.store,
                NodesClient(),
                config,
                force_refresh=True,
                refresh_before=cutoff,
            )
        )

    def test_sweep_publish_overwrites_stale_repository_validators(self):
        self.store.db.executescript(SWEEP_SCHEMA)
        config = CONFIG | {"sweep": SWEEP_RULES}
        repo = repository(1, name="g1", full_name="alice/g1", owner={"login": "alice"})
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO repositories(id,full_name,payload,updated_at,"
                "seen_scan,etag,last_modified) VALUES('1','alice/g1',?,'','s',"
                "'\"stale\"','Sun, 01 Jan 2023 00:00:00 GMT')",
                (json.dumps(repo),),
            )
            self.store.db.execute(
                "INSERT INTO sweep_games VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)",
                (
                    "1",
                    "N1",
                    json.dumps(repo),
                    repo["homepage"],
                    "[]",
                    "hash-1",
                    1500,
                    2,
                    0,
                    "2026-01-01T00:00:00Z",
                    "2026-01-01T00:00:00Z",
                    '"fresh"',
                    "Mon, 01 Jan 2026 00:00:00 GMT",
                ),
            )
            from sweep import publish

            publish(self.store, "1", config)
        row = self.store.db.execute(
            "SELECT etag, last_modified FROM repositories WHERE id='1'"
        ).fetchone()
        self.assertEqual(row["etag"], '"fresh"')
        self.assertEqual(row["last_modified"], "Mon, 01 Jan 2026 00:00:00 GMT")


class ConcurrencyAndRateLimitTests(unittest.TestCase):
    def test_per_host_and_global_concurrency_caps_and_429_backoff(self):
        lock = threading.Lock()
        host_active: dict[str, int] = {}
        host_peak: dict[str, int] = {}
        global_active = [0]
        global_peak = [0]

        class SlowOpener:
            def open(self, request, timeout=1):
                host = request.host.lower()
                with lock:
                    host_active[host] = host_active.get(host, 0) + 1
                    host_peak[host] = max(host_peak.get(host, 0), host_active[host])
                    global_active[0] += 1
                    global_peak[0] = max(global_peak[0], global_active[0])
                try:
                    time.sleep(0.03)
                    return Response(
                        200, {"Content-Type": "text/html"}, b"<canvas></canvas>"
                    )
                finally:
                    with lock:
                        host_active[host] -= 1
                        global_active[0] -= 1

        client = HttpClient(
            Budget(60),
            timeout=1,
            max_concurrent_pages=4,
            max_per_host=2,
            min_host_interval=0.0,
        )
        client.opener = SlowOpener()

        urls = [
            (f"https://alice1.github.io/g{i}/", repository(1, name=f"g{i}"))
            for i in range(6)
        ] + [
            (
                f"https://bob{i}.github.io/g/",
                repository(i, owner={"login": f"bob{i}"}, name="g"),
            )
            for i in range(2, 6)
        ]
        threads = [
            threading.Thread(target=client.fetch_page, args=(url, repo))
            for url, repo in urls
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertLessEqual(host_peak["alice1.github.io"], 2)
        self.assertLessEqual(global_peak[0], 4)

    def test_host_retry_after_applies_to_subsequent_request_for_same_host(self):
        now = [0.0]
        waits = []

        def sleep(seconds):
            waits.append(seconds)
            now[0] += seconds

        client = HttpClient(
            Budget(60, clock=lambda: now[0], sleep=sleep),
            timeout=1,
            min_host_interval=0.5,
        )
        client.opener = Opener(
            [Response(429, {"Retry-After": "3"}) for _ in range(4)]
            + [Response(200, {"Content-Type": "text/html"}, b"<canvas></canvas>")]
        )
        repo = repository(1)
        self.assertIsNone(client.fetch_page(repo["homepage"], repo))
        self.assertEqual(waits, [3, 3, 3])
        self.assertEqual(client.not_before, {})
        self.assertEqual(client.host_not_before["alice1.github.io"], 12.0)

        # Next request to the same host waits until Retry-After window expires.
        res = client.fetch_page(repo["homepage"], repo)
        self.assertIsNotNone(res)
        self.assertEqual(waits, [3, 3, 3, 3.0])

    def test_backoff_releases_global_slot_and_queued_threads_honor_not_before(self):
        bob_finished = threading.Event()
        alice_hit_429 = threading.Event()
        alice_times: list[float] = []
        lock = threading.Lock()
        alice_calls = [0]

        class BackoffOpener:
            def open(self, request, timeout=1):
                host = request.host.lower()
                if host == "alice1.github.io":
                    with lock:
                        alice_calls[0] += 1
                        call_num = alice_calls[0]
                        alice_times.append(time.monotonic())
                    if call_num == 1:
                        alice_hit_429.set()
                        return Response(429, {"Retry-After": "1"})
                    return Response(
                        200, {"Content-Type": "text/html"}, b"<canvas></canvas>"
                    )
                # Bob must finish while Alice is sleeping on Retry-After.
                alice_hit_429.wait(timeout=2)
                bob_finished.set()
                return Response(
                    200, {"Content-Type": "text/html"}, b"<canvas></canvas>"
                )

        # global limit = 1 proves Alice does not hold the global slot during backoff.
        client = HttpClient(
            Budget(30),
            timeout=1,
            max_concurrent_pages=1,
            max_per_host=1,
            min_host_interval=0.0,
        )
        client.opener = BackoffOpener()

        alice_repo = repository(1)
        bob_repo = repository(
            2,
            owner={"login": "bob2"},
            full_name="bob2/game",
            homepage="https://bob2.github.io/game/",
        )
        results = {}

        def run(name, repo):
            results[name] = client.fetch_page(repo["homepage"], repo)

        t1 = threading.Thread(target=run, args=("a1", alice_repo))
        t2 = threading.Thread(target=run, args=("a2", alice_repo))
        t3 = threading.Thread(target=run, args=("bob", bob_repo))
        t1.start()
        alice_hit_429.wait(timeout=2)
        t2.start()
        t3.start()
        self.assertTrue(bob_finished.wait(timeout=0.5))
        for t in (t1, t2, t3):
            t.join(timeout=5)
        self.assertIsNotNone(results["a1"])
        self.assertIsNotNone(results["a2"])
        self.assertIsNotNone(results["bob"])
        # Both subsequent Alice calls must occur after the Retry-After delay.
        self.assertGreaterEqual(alice_times[1] - alice_times[0], 0.9)
        self.assertGreaterEqual(alice_times[2] - alice_times[0], 0.9)


if __name__ == "__main__":
    unittest.main()
