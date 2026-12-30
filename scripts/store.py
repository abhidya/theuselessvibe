"""SQLite checkpoint store and schema/query helpers for catalog collection."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
import uuid
import zlib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from game_metadata import MAX_FILE_BYTES, classify, source_url
from game_metadata import VERSION as TAG_VERSION
from http_client import CollectorError, request_url

SCHEMA_VERSION = 1
# Bump when the admission rule changes so cached page checks are redone.
CHECK_VERSION = "2"
REPOSITORY_REFRESH_SECONDS = 86400
# Between full scans, a scan asks only for repositories pushed since the last.
FULL_SCAN_SECONDS = 7 * 86400
ATTRIBUTION_SCOPE = (
    "Latest 30 commits and pull requests among the latest 100 issue records"
)


def utc_iso(seconds: float | None = None) -> str:
    dt = datetime.fromtimestamp(time.time() if seconds is None else seconds, UTC)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def exclusion_url(url: str) -> str:
    """A removal covers the same route with any fragment or query string."""
    try:
        parsed = urlsplit(request_url(url.strip()))
        netloc = parsed.netloc.lower()
        if netloc.endswith(":443") and parsed.scheme.lower() == "https":
            netloc = netloc[:-4]
        return urlunsplit(
            (parsed.scheme.lower(), netloc, parsed.path.rstrip("/") or "/", "", "")
        )
    except (ValueError, UnicodeError):
        return url.strip()


def course_exercise(repo: dict, exclusions: dict) -> bool:
    """A student's copy of a GitHub training exercise, not their own game."""
    name = str(repo.get("name") or "").casefold()
    description = str(repo.get("description") or "")
    return name.startswith(tuple(exclusions.get("courseRepos", []))) or (
        description.startswith(tuple(exclusions.get("courseDescriptions", [])))
    )


def is_excluded(repo: dict, url: str | None, config: dict) -> bool:
    exclusions = config.get("exclusions", {})
    names = {
        value.strip().strip("/").casefold()
        for value in exclusions.get("repositories", [])
    }
    if str(repo.get("full_name") or "").casefold() in names or course_exercise(
        repo, exclusions
    ):
        return True
    return bool(
        url
        and exclusion_url(url)
        in {exclusion_url(value) for value in exclusions.get("urls", [])}
    )


def pack(value: dict) -> bytes:
    """Cached READMEs and source files are most of the database: deflate them."""
    return zlib.compress(json_text(value).encode())


def unpack(stored: bytes | str | None) -> dict:
    if isinstance(stored, bytes):
        stored = zlib.decompress(stored)
    return json.loads(stored or "{}")


def search_queries(config: dict) -> list[str]:
    # Keep legacy queries first so an appended discovery source can resume the
    # existing checkpoint. Enforce the same eligibility on every new query.
    # A query that needs a licence filter to stay tractable carries its own.
    legacy = [f'{config["baseQuery"]} "{term}"' for term in config["phrases"]]
    extra = [
        f"{query} stars:<2 fork:false" for query in config.get("discoveryQueries", [])
    ]
    return list(dict.fromkeys(legacy + extra))


def split_range(start: int, end: int) -> tuple[tuple[int, int], tuple[int, int]]:
    """Inclusive, disjoint ranges, down to GitHub's one-second granularity."""
    if start >= end:
        raise ValueError("Cannot split a single-second range")
    middle = (start + end) // 2
    return (start, middle), (middle + 1, end)


def compact_repository(repo: dict) -> dict:
    fields = (
        "id",
        "name",
        "full_name",
        "description",
        "homepage",
        "stargazers_count",
        "fork",
        "private",
        "license",
        "created_at",
        "updated_at",
        "pushed_at",
        "has_pages",
        "topics",
        "language",
        "default_branch",
    )
    result = {field: repo.get(field) for field in fields}
    result["owner"] = {"login": (repo.get("owner") or {}).get("login", "")}
    return result


def valid_stars(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def repository_eligible(repo: dict, *, admitted: bool = False) -> bool:
    stars = repo.get("stargazers_count")
    return (
        repo.get("fork") is False
        and repo.get("private") is False
        and valid_stars(stars)
        and (admitted or stars < 2)
        and bool(repo.get("full_name"))
        and bool(repo.get("id"))
    )


def source_key(repo: dict) -> str:
    return hashlib.sha256(
        json_text(
            {k: repo.get(k) for k in ("full_name", "pushed_at", "default_branch")}
        ).encode()
    ).hexdigest()


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path))
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode=DELETE;
            CREATE TABLE IF NOT EXISTS metadata(
                key TEXT PRIMARY KEY, value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS partitions(
                id INTEGER PRIMARY KEY, query_index INTEGER NOT NULL,
                start_second INTEGER NOT NULL, end_second INTEGER NOT NULL,
                page INTEGER NOT NULL DEFAULT 1, expected_count INTEGER,
                seen_ids TEXT NOT NULL DEFAULT '[]',
                items_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'pending', reason TEXT
            );
            CREATE TABLE IF NOT EXISTS repositories(
                id TEXT PRIMARY KEY, full_name TEXT NOT NULL, payload TEXT NOT NULL,
                updated_at TEXT NOT NULL, seen_scan TEXT NOT NULL, checked_scan TEXT,
                check_fingerprint TEXT, checked_at TEXT, outcome TEXT, site TEXT,
                attribution TEXT, attribution_checked_at TEXT,
                attribution_fingerprint TEXT,
                attribution_status TEXT NOT NULL DEFAULT 'pending'
            );
            CREATE INDEX IF NOT EXISTS repository_scan
                ON repositories(seen_scan, checked_scan, updated_at DESC);
            CREATE TABLE IF NOT EXISTS game_metadata(
                repo_id TEXT PRIMARY KEY, inputs TEXT NOT NULL DEFAULT '{}',
                input_key TEXT, source_key TEXT, snapshot TEXT,
                payload TEXT, version TEXT, status TEXT NOT NULL DEFAULT 'pending',
                checked_at TEXT, retry_after TEXT
            );
            CREATE TABLE IF NOT EXISTS query_matches(
                query_index INTEGER NOT NULL, repo_id TEXT NOT NULL,
                PRIMARY KEY(query_index, repo_id)
            );
        """)
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(partitions)")}
        if "items_json" not in columns:
            self.db.execute(
                "ALTER TABLE partitions ADD COLUMN items_json TEXT "
                "NOT NULL DEFAULT '[]'"
            )
        columns = {row[1] for row in self.db.execute("PRAGMA table_info(repositories)")}
        for column in (
            "admitted_at",
            "stars_checked_at",
            "repository_checked_at",
            "repository_checked_scan",
            "repository_retry_after",
            "etag",
            "last_modified",
            "repo_etag",
            "repo_last_modified",
        ):
            if column not in columns:
                self.db.execute(f"ALTER TABLE repositories ADD COLUMN {column} TEXT")
        if "admitted_at" not in columns:
            # Existing verified sites are evidence of an earlier low-star admission.
            # A historical page-check timestamp is not a star observation timestamp.
            self.db.execute(
                "UPDATE repositories SET admitted_at=COALESCE(checked_at, ?) "
                "WHERE site IS NOT NULL",
                (utc_iso(),),
            )
        self.db.executescript("""
            CREATE INDEX IF NOT EXISTS repository_updated
                ON repositories(updated_at DESC, id);
            CREATE INDEX IF NOT EXISTS repository_refresh
                ON repositories(COALESCE(repository_checked_at, ''), id)
                WHERE admitted_at IS NOT NULL;
            CREATE INDEX IF NOT EXISTS repository_attribution_pending
                ON repositories(updated_at DESC, id)
                WHERE site IS NOT NULL AND attribution_status='pending';
            -- The work queues are read once per unit of work. Each index holds
            -- every column its queue tests, in queue order, so finding the next
            -- item never reads the table, even when nothing is waiting.
            CREATE INDEX IF NOT EXISTS repository_check_queue
                ON repositories(seen_scan, updated_at DESC, id, checked_scan);
            CREATE INDEX IF NOT EXISTS repository_check_queue_admitted
                ON repositories(repository_checked_scan, updated_at DESC, id,
                    checked_scan) WHERE admitted_at IS NOT NULL;
            CREATE INDEX IF NOT EXISTS repository_listed
                ON repositories(updated_at DESC, id, attribution_status,
                    checked_scan, outcome) WHERE site IS NOT NULL;
            CREATE INDEX IF NOT EXISTS repository_refresh_state
                ON repositories(repository_checked_scan, repository_retry_after,
                    repository_checked_at) WHERE admitted_at IS NOT NULL;
            CREATE INDEX IF NOT EXISTS metadata_state
                ON game_metadata(repo_id, status, version, retry_after);
        """)
        self.db.commit()
        self.db.create_function(
            "deflate", 1, lambda text: zlib.compress(text.encode()), deterministic=True
        )
        plain = "typeof(inputs)='text' OR typeof(snapshot)='text'"
        if self.db.execute(
            f"SELECT 1 FROM game_metadata WHERE {plain} LIMIT 1"
        ).fetchone():
            # One pass over a checkpoint written before these were deflated.
            with self.db:
                for column in ("inputs", "snapshot"):
                    self.db.execute(
                        f"UPDATE game_metadata SET {column}=deflate({column}) "
                        f"WHERE typeof({column})='text'"
                    )
            self.db.execute("VACUUM")

    def get(self, key: str, default=None):
        row = self.db.execute(
            "SELECT value FROM metadata WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value: Any):
        self.db.execute(
            "INSERT INTO metadata VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json_text(value)),
        )

    @property
    def scan(self):
        return self.get("scanId")

    def start(
        self,
        config: dict,
        *,
        refresh: bool = False,
        now: int | None = None,
        export_only: bool = False,
    ):
        # Maintainer removals take effect immediately without restarting a scan.
        search_config = {
            key: value for key, value in config.items() if key != "exclusions"
        }
        if self.scan and config.get("sweep"):
            return  # The sweep keeps its own cursor; keyword scans stay as they are.
        last = None  # When the scan before this one began, if this one adds to it.
        config_hash = hashlib.sha256(json_text(search_config).encode()).hexdigest()
        old_hash = self.get("configHash")
        if self.scan:
            if export_only:
                if old_hash != config_hash:
                    raise CollectorError(
                        "Search configuration changed; "
                        "collect the new configuration before exporting it"
                    )
                return
            old_config = self.get("config", {})
            old_queries = (
                search_queries(old_config) if old_config.get("baseQuery") else []
            )
            new_queries = search_queries(config)

            def unchanged(value):
                return {
                    k: v
                    for k, v in value.items()
                    if k not in ("exclusions", "discoveryQueries")
                }

            if (
                not refresh
                and self.get("finishedAt") is None
                and old_queries
                and unchanged(old_config) == unchanged(config)
                and new_queries[: len(old_queries)] == old_queries
                and len(new_queries) > len(old_queries)
            ):
                with self.db:
                    for index in range(len(old_queries), len(new_queries)):
                        self.db.execute(
                            "INSERT INTO partitions("
                            "query_index,start_second,end_second) VALUES(?,?,?)",
                            (index, 0, self.get("throughSecond")),
                        )
                    self.put("configHash", config_hash)
                    self.put("config", config)
                    # Earlier rejected candidates can now qualify through new
                    # evidence/default URL checks, without discarding good sites.
                    self.db.execute(
                        "UPDATE repositories SET checked_scan=NULL "
                        "WHERE seen_scan=? AND site IS NULL",
                        (self.scan,),
                    )
                return
            if not refresh and old_hash == config_hash:
                if self.get("finishedAt") is None:
                    return
                # A push is how a repository's README or page changes, so one
                # not pushed since the last scan began keeps its verdict.
                # shortcut: a topic added or Pages switched on without a push
                # waits for the weekly full scan; shorten FULL_SCAN_SECONDS if
                # that is too long.
                last = self.get("throughSecond")
        now = int(time.time()) if now is None else now
        if (
            last is not None
            and now - self.get("fullScanSecond", 0) >= FULL_SCAN_SECONDS
        ):
            last = None
        previous = self.scan
        with self.db:
            self.db.execute("DELETE FROM partitions")
            self.db.execute("DELETE FROM query_matches")
            self.put("schemaVersion", SCHEMA_VERSION)
            self.put("configHash", config_hash)
            self.put("config", config)
            self.put("scanId", uuid.uuid4().hex)
            self.put("startedAt", utc_iso(now))
            self.put("throughSecond", now)
            self.put("finishedAt", None)
            self.put("reportedMatchesByQuery", {})
            # An hour of overlap covers GitHub's search index running behind.
            self.put("pushedSince", utc_iso(last - 3600) if last else None)
            if last:
                self.db.execute(
                    "UPDATE repositories SET seen_scan=?1,checked_scan=?1 "
                    "WHERE seen_scan=?2 AND checked_scan=?2",
                    (self.scan, previous),
                )
            else:
                self.put("fullScanSecond", now)
            for index, _ in enumerate(search_queries(config)):
                self.db.execute(
                    "INSERT INTO partitions(query_index,start_second,end_second) "
                    "VALUES(?,?,?)",
                    (index, 0, now),
                )

    def fingerprint(self, repo: dict) -> str:
        # Popularity changes should not invalidate the separate HTML cache.
        metadata = {
            key: value for key, value in repo.items() if key != "stargazers_count"
        }
        return hashlib.sha256(
            (self.get("configHash") + CHECK_VERSION + json_text(metadata)).encode()
        ).hexdigest()

    def add_repository(
        self, repo: dict, query_index: int, *, observed_at: str | None = None
    ):
        repo = compact_repository(repo)
        if not repo.get("id") or not repo.get("full_name"):
            raise CollectorError("GitHub returned a repository without an ID or name")
        identifier = str(repo["id"])
        buffered_observation = observed_at is not None
        observed_at = observed_at or utc_iso()
        previous = self.db.execute(
            "SELECT * FROM repositories WHERE id=?", (identifier,)
        ).fetchone()
        self.db.execute(
            "INSERT OR IGNORE INTO query_matches VALUES(?,?)", (query_index, identifier)
        )
        if previous and (
            max(
                previous["stars_checked_at"] or "",
                previous["repository_checked_at"] or "",
            )
            > observed_at
            or (
                buffered_observation
                and previous["repository_checked_at"]
                and previous["repository_checked_at"] >= observed_at
            )
        ):
            # A multi-page search checkpoint can be older than a direct refresh.
            # On same-second ties, prefer the independent repository check.
            self.db.execute(
                "UPDATE repositories SET seen_scan=? WHERE id=?",
                (self.scan, identifier),
            )
            return
        self.db.execute(
            """INSERT INTO repositories(
                id,full_name,payload,updated_at,seen_scan,stars_checked_at
            ) VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                full_name=excluded.full_name,
                payload=excluded.payload,
                updated_at=excluded.updated_at,
                seen_scan=excluded.seen_scan,
                stars_checked_at=excluded.stars_checked_at,
                checked_scan=CASE WHEN repositories.payload != excluded.payload
                    THEN NULL ELSE repositories.checked_scan END""",
            (
                identifier,
                repo["full_name"],
                json_text(repo),
                repo.get("updated_at")
                or repo.get("pushed_at")
                or repo.get("created_at")
                or "",
                self.scan,
                observed_at if valid_stars(repo.get("stargazers_count")) else None,
            ),
        )
        if not repository_eligible(
            repo, admitted=bool(previous and previous["admitted_at"])
        ):
            self.db.execute(
                "UPDATE repositories SET site=NULL,admitted_at=NULL,"
                "outcome='no-longer-eligible',checked_scan=?,checked_at=?,"
                "etag=NULL,last_modified=NULL WHERE id=?",
                (self.scan, utc_iso(), identifier),
            )

    def next_partition(self):
        return self.db.execute(
            "SELECT * FROM partitions WHERE status='pending' "
            "ORDER BY start_second DESC, query_index, id LIMIT 1"
        ).fetchone()

    def split_partition(self, partition, reason: str):
        with self.db:
            if partition["start_second"] == partition["end_second"]:
                self.db.execute(
                    "UPDATE partitions SET status='unresolved',reason=? WHERE id=?",
                    (reason, partition["id"]),
                )
                return
            self.db.execute(
                "UPDATE partitions SET status='split',reason=?,items_json='[]' "
                "WHERE id=?",
                (reason, partition["id"]),
            )
            for start, end in split_range(
                partition["start_second"], partition["end_second"]
            ):
                self.db.execute(
                    "INSERT INTO partitions(query_index,start_second,end_second) "
                    "VALUES(?,?,?)",
                    (partition["query_index"], start, end),
                )

    def next_check(self):
        rows = self.upcoming_checks(1)
        return rows[0] if rows else None

    def upcoming_checks(self, limit: int) -> list:
        # One walk per way into the queue, each stopping at its first match.
        # A single query over both read every row whenever little was waiting.
        first = (
            "SELECT * FROM (SELECT * FROM repositories WHERE {} "
            "AND (checked_scan IS NULL OR checked_scan!=?1) "
            "ORDER BY updated_at DESC,id LIMIT ?2)"
        )
        return self.db.execute(
            first.format("seen_scan=?1")
            + " UNION "
            + first.format("admitted_at IS NOT NULL AND repository_checked_scan=?1")
            + " ORDER BY updated_at DESC,id LIMIT ?2",
            (self.scan, limit),
        ).fetchall()

    def due_repository_refreshes(
        self, *, count: bool = False, scan_only: bool = False, limit: int = 1
    ):
        # Oldest checked first; retries back off and neither a huge catalog nor
        # a repeatedly failing entry can monopolize this lane.
        selection = "COUNT(*)" if count else "*"
        order = (
            ""
            if count
            else f" ORDER BY COALESCE(repository_checked_at, ''),id LIMIT {int(limit)}"
        )
        freshness = (
            ""
            if scan_only
            else " OR repository_checked_at IS NULL OR repository_checked_at<=?"
        )
        params = (utc_iso(), self.scan)
        if not scan_only:
            params += (utc_iso(time.time() - REPOSITORY_REFRESH_SECONDS),)
        return self.db.execute(
            f"""SELECT {selection} FROM repositories WHERE admitted_at IS NOT NULL
            AND (repository_retry_after IS NULL OR repository_retry_after<=?)
            AND (repository_checked_scan IS NULL
                OR repository_checked_scan!=?{freshness}){order}""",
            params,
        )

    def next_repository_refresh(self):
        return self.due_repository_refreshes().fetchone()

    def observe_metadata(
        self, identifier: str, repo: dict, readme: str, observed_at: str
    ):
        inputs = {
            "readme": readme.encode("utf-8")[:MAX_FILE_BYTES].decode(
                "utf-8", errors="ignore"
            ),
            "observedAt": observed_at,
        }
        input_key = hashlib.sha256(
            json_text(
                {
                    "readme": inputs["readme"],
                    "topics": repo.get("topics"),
                    "language": repo.get("language"),
                    "source": source_key(repo),
                }
            ).encode()
        ).hexdigest()
        row = self.db.execute(
            "SELECT * FROM game_metadata WHERE repo_id=?", (identifier,)
        ).fetchone()
        if row and row["input_key"] == input_key and row["version"] == TAG_VERSION:
            return
        tags = classify(repo, inputs["readme"], observed_at=observed_at)
        snapshot = (
            row["snapshot"] if row and row["source_key"] == source_key(repo) else None
        )
        self.db.execute(
            """INSERT INTO game_metadata(
                repo_id,inputs,input_key,source_key,snapshot,payload,version,status
            ) VALUES(?,?,?,?,?,?,?,'pending') ON CONFLICT(repo_id) DO UPDATE SET
                inputs=excluded.inputs,
                input_key=excluded.input_key,
                source_key=excluded.source_key,
                snapshot=excluded.snapshot,
                payload=excluded.payload,
                version=excluded.version,
                status='pending',
                retry_after=NULL""",
            (
                identifier,
                pack(inputs),
                input_key,
                source_key(repo),
                snapshot,
                json_text(tags),
                TAG_VERSION,
            ),
        )

    def next_metadata(self):
        # Find the site from the indexes alone, then read its one wide row:
        # a metadata row carries cached source, far too large to scan past.
        for partial in ("COALESCE(m.status,'')!='partial'", "m.status='partial'"):
            found = self.db.execute(
                f"""SELECT r.id FROM repositories r
                LEFT JOIN game_metadata m INDEXED BY metadata_state ON m.repo_id=r.id
                WHERE r.site IS NOT NULL AND {partial}
                    AND (m.repo_id IS NULL OR m.version!=? OR m.status='pending'
                    OR (m.retry_after IS NOT NULL AND m.retry_after<=?))
                ORDER BY r.updated_at DESC,r.id LIMIT 1""",
                (TAG_VERSION, utc_iso()),
            ).fetchone()
            if found:
                return self.db.execute(
                    """SELECT r.*, m.inputs AS metadata_inputs,
                    m.snapshot AS metadata_snapshot,
                    m.source_key AS metadata_source_key
                    FROM repositories r LEFT JOIN game_metadata m ON m.repo_id=r.id
                    WHERE r.id=?""",
                    found,
                ).fetchone()
        return None

    def next_attribution(self):
        return self.db.execute(
            "SELECT * FROM repositories "
            "WHERE site IS NOT NULL AND attribution_status='pending' "
            "ORDER BY updated_at DESC,id LIMIT 1"
        ).fetchone()

    def counts(self) -> dict:
        current = self.scan
        discovered = self.db.execute(
            "SELECT COUNT(*) FROM repositories WHERE seen_scan=?", (current,)
        ).fetchone()[0]
        checked = self.db.execute(
            "SELECT COUNT(*) FROM repositories WHERE seen_scan=? AND checked_scan=?",
            (current, current),
        ).fetchone()[0]
        current_eligible = self.db.execute(
            "SELECT COUNT(*) FROM repositories "
            "WHERE checked_scan=? AND outcome='reachable' AND site IS NOT NULL",
            (current,),
        ).fetchone()[0]
        eligible = self.db.execute(
            "SELECT COUNT(*) FROM repositories WHERE site IS NOT NULL"
        ).fetchone()[0]
        pending_checks = self.db.execute(
            """SELECT COUNT(*) FROM repositories WHERE
            (seen_scan=? OR (admitted_at IS NOT NULL AND repository_checked_scan=?))
            AND (checked_scan IS NULL OR checked_scan!=?)""",
            (current, current, current),
        ).fetchone()[0]
        pending_attr = self.db.execute(
            "SELECT COUNT(*) FROM repositories "
            "WHERE site IS NOT NULL AND attribution_status='pending'"
        ).fetchone()[0]
        unavailable_attr = self.db.execute(
            "SELECT COUNT(*) FROM repositories "
            "WHERE site IS NOT NULL AND attribution_status='unavailable'"
        ).fetchone()[0]
        pending_stars = self.due_repository_refreshes(count=True).fetchone()[0]
        pending_scan_stars = self.due_repository_refreshes(
            count=True, scan_only=True
        ).fetchone()[0]
        unavailable_stars = self.db.execute(
            "SELECT COUNT(*) FROM repositories "
            "WHERE admitted_at IS NOT NULL AND repository_retry_after IS NOT NULL"
        ).fetchone()[0]
        pending_parts = self.db.execute(
            "SELECT COUNT(*) FROM partitions WHERE status='pending'"
        ).fetchone()[0]
        unresolved = self.db.execute(
            "SELECT COUNT(*) FROM partitions WHERE status='unresolved'"
        ).fetchone()[0]
        tag_counts = self.db.execute(
            """SELECT
            SUM(CASE WHEN m.repo_id IS NULL OR m.version!=? OR m.status='pending'
                THEN 1 ELSE 0 END),
            SUM(CASE WHEN m.version=? AND m.status='checked' THEN 1 ELSE 0 END),
            SUM(CASE WHEN m.version=? AND m.status='partial' THEN 1 ELSE 0 END)
            FROM repositories r
            LEFT JOIN game_metadata m INDEXED BY metadata_state ON r.id=m.repo_id
            WHERE r.site IS NOT NULL""",
            (TAG_VERSION, TAG_VERSION, TAG_VERSION),
        ).fetchone()
        return {
            "pendingMetadataChecks": tag_counts[0] or 0,
            "metadataCheckedSites": tag_counts[1] or 0,
            "metadataPartialSites": tag_counts[2] or 0,
            "discoveredRepositories": discovered,
            "scannedRepositories": checked,
            "eligibleSites": eligible,
            "currentScanEligibleSites": current_eligible,
            "carriedForwardSites": eligible - current_eligible,
            "pendingRepositoryChecks": pending_checks,
            "pendingAttributionChecks": pending_attr,
            "pendingStarRefreshes": pending_stars,
            "unavailableStarRefreshes": unavailable_stars,
            "pendingScanStarRefreshes": pending_scan_stars,
            "unavailableAttributionChecks": unavailable_attr,
            "pendingPartitions": pending_parts,
            "unresolvedPartitions": unresolved,
        }

    def finish_if_complete(self):
        counts = self.counts()
        # Periodic freshness must not keep a long discovery scan open forever.
        # Only its first pass over retained repositories gates scan completion.
        finished = not any(
            counts[key]
            for key in (
                "pendingPartitions",
                "pendingRepositoryChecks",
                "pendingScanStarRefreshes",
            )
        )
        # Seconds GitHub never answers consistently and the attribution backlog
        # keep the manifest honest (not complete) but must not stop the next
        # scan from starting: that froze discovery of every newer repository.
        complete = finished and not (
            counts["unresolvedPartitions"] or counts["pendingAttributionChecks"]
        )
        if finished and self.get("finishedAt") is None:
            with self.db:
                self.put("finishedAt", utc_iso())
                # Admission survives search cutoff. Direct repository refreshes
                # retire deleted/private/forked records instead.
                self.db.execute(
                    "DELETE FROM repositories "
                    "WHERE seen_scan!=? AND admitted_at IS NULL",
                    (self.scan,),
                )
                self.db.execute(
                    "DELETE FROM game_metadata "
                    "WHERE repo_id NOT IN (SELECT id FROM repositories)"
                )
        return complete

    def sites(self) -> list[dict]:
        result = []
        # Keep the previous verified catalog usable while a refresh accumulates.
        # New observations can remove entries immediately. Admitted entries
        # remain refreshable even after graduating beyond discovery's star cap.
        rows = self.db.execute(
            """SELECT r.*, m.payload AS metadata_payload,
                m.version AS metadata_version
            FROM repositories r LEFT JOIN game_metadata m ON m.repo_id=r.id
            WHERE r.site IS NOT NULL ORDER BY r.updated_at DESC,r.id"""
        ).fetchall()
        # Byte-identical pages are copies of one project (course templates,
        # re-uploads). List the oldest repository only.
        # shortcut: exact HTML match only, so a copy with one edited byte stays
        # listed; upgrade to comparing the page's scripts if copies come back.
        original: dict[str, tuple] = {}
        for row in rows:
            site = json.loads(row["site"])
            key = (site.get("createdAt") or "", row["id"])
            page = site.get("pageHash")
            if page and key <= original.get(page, key):
                original[page] = key
        for row in rows:
            site = json.loads(row["site"])
            page = site.pop("pageHash", None)
            if page and original[page] != (site.get("createdAt") or "", row["id"]):
                continue
            payload = json.loads(row["payload"])
            stars = payload.get("stargazers_count")
            if not valid_stars(stars):
                stars = site.get("stars")
            site.update(
                stars=stars if valid_stars(stars) else None,
                starsCheckedAt=row["stars_checked_at"],
            )
            attribution = (
                json.loads(row["attribution"])
                if row["attribution"]
                else {"agents": [], "agentEvidence": []}
            )
            site.update(attribution)
            # A repository can be renamed before metadata or site checks catch up.
            # Keep evidence URLs aligned with site["repo"] for browser checks.
            repo_for_site = {**payload, "full_name": site["repo"]}
            if row["metadata_payload"] and row["metadata_version"] == TAG_VERSION:
                site["metadata"] = json.loads(row["metadata_payload"])
                for item in site["metadata"]["evidence"]:
                    item["url"] = source_url(
                        repo_for_site, item["path"], item["revision"]
                    )
            else:
                site["metadata"] = classify(repo_for_site, source_status="pending")
            site.update(
                attributionStatus=row["attribution_status"],
                attributionCheckedAt=row["attribution_checked_at"],
                attributionScope=ATTRIBUTION_SCOPE,
            )
            result.append(site)
        return result

    def apply_exclusions(self, config: dict):
        exclusions = config.get("exclusions", {})
        names = {
            value.strip().strip("/").casefold()
            for value in exclusions.get("repositories", [])
        }
        urls = {exclusion_url(value) for value in exclusions.get("urls", [])}
        if not any(exclusions.values()):
            return
        removals = []
        for row in self.db.execute("SELECT id,payload,site FROM repositories"):
            repo = json.loads(row["payload"])
            site = json.loads(row["site"]) if row["site"] else None
            url = site.get("url") if site else None
            if (
                str(repo.get("full_name") or "").casefold() in names
                or (url and exclusion_url(url) in urls)
                or course_exercise(repo, exclusions)
            ):
                removals.append((self.scan, row["id"]))
        if not removals:
            return
        with self.db:
            self.db.executemany(
                "UPDATE repositories SET site=NULL,admitted_at=NULL,"
                "outcome='excluded',checked_scan=?,check_fingerprint=NULL,"
                "etag=NULL,last_modified=NULL WHERE id=?",
                removals,
            )
