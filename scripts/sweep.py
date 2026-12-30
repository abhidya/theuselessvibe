"""Find games by creation date and repository contents, without READMEs or keywords.

Each creation-date slice is searched once. Every repository that has Pages, looks
like a game and loads is logged in sweep_games; those with enough commits are
listed. Logged games have their commit, star and fork counts refreshed by ID.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import quote

from http_client import (
    BudgetExpiredError,
    CollectorError,
    HttpClient,
    PageResult,
    owned_pages_url,
    search_page_error,
)
from store import (
    compact_repository,
    is_excluded,
    json_text,
    repository_eligible,
    split_range,
    utc_iso,
)

# Repositories per GraphQL request; one that fails is retried in halves.
BATCH = 40
# GraphQL requests in flight, and Pages loads in flight for each of them.
INSPECTORS = 3
LOADERS = 8
# Left of the hourly GraphQL allowance for the other jobs in the same run.
GRAPHQL_RESERVE = 200
SLICE_SECONDS = 30 * 86400
TREES = {
    "root": "HEAD:",
    "docs": "HEAD:docs",
    "build": "HEAD:Build",
    "public": "HEAD:public",
    "src": "HEAD:src",
    "js": "HEAD:js",
    "scripts": "HEAD:scripts",
    "pages": "gh-pages:",
    "pagesBuild": "gh-pages:Build",
}
PREFIXES = {
    "docs": "docs/",
    "build": "build/",
    "public": "public/",
    "src": "src/",
    "js": "js/",
    "scripts": "scripts/",
    "pagesBuild": "build/",
}
# Contents have no connections, so they cost little. Counting commits is slow, so
# it is asked only about repositories that already look like games.
FIELDS = (
    "id databaseId isPrivate templateRepository{owner{login}} "
    'package:object(expression:"HEAD:package.json"){...on Blob{text}} '
    + " ".join(
        f"{alias}:object(expression:{json.dumps(path)})"
        "{...on Tree{entries{name type}}}"
        for alias, path in TREES.items()
    )
)
COUNTS = (
    "id databaseId isPrivate stargazerCount forkCount "
    "defaultBranchRef{target{...on Commit{history{totalCount}}}}"
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS sweep_slices(
    start_second INTEGER PRIMARY KEY, end_second INTEGER NOT NULL,
    page INTEGER NOT NULL DEFAULT 1, done INTEGER NOT NULL DEFAULT 0
);
-- Leave unsplittable seconds pending and retry on the next connection.
CREATE TEMP TABLE IF NOT EXISTS deferred_seconds(start_second INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS sweep_games(
    id TEXT PRIMARY KEY, node_id TEXT NOT NULL, payload TEXT NOT NULL,
    url TEXT NOT NULL, evidence TEXT NOT NULL, page_hash TEXT NOT NULL,
    commits INTEGER NOT NULL, stars INTEGER NOT NULL, forks INTEGER NOT NULL,
    found_at TEXT NOT NULL, refreshed_at TEXT NOT NULL, listed_at TEXT,
    etag TEXT, last_modified TEXT
);
CREATE TABLE IF NOT EXISTS sweep_restored(id TEXT PRIMARY KEY);
CREATE INDEX IF NOT EXISTS sweep_refresh ON sweep_games(refreshed_at);
"""


def ensure_schema(store) -> None:
    """Create sweep tables and idempotently migrate validator columns."""
    store.db.executescript(SCHEMA)
    columns = {row[1] for row in store.db.execute("PRAGMA table_info(sweep_games)")}
    for column in ("etag", "last_modified"):
        if column not in columns:
            store.db.execute(f"ALTER TABLE sweep_games ADD COLUMN {column} TEXT")


def inspect(client, node_ids: list[str], fields: str) -> dict:
    """Fields of many repositories in one GraphQL request."""
    query = (
        f"query{{nodes(ids:{json.dumps(node_ids)}){{...on Repository{{{fields}}}}}}}"
    )
    try:
        answer = client.github("/graphql", query=query)
        errors = answer.get("errors") or []
        nodes = (answer.get("data") or {}).get("nodes")
        if (
            not isinstance(nodes, list)
            or len(nodes) != len(node_ids)
            or any(
                node is not None
                and (not isinstance(node, dict) or node.get("id") != expected)
                for node, expected in zip(nodes, node_ids, strict=True)
            )
            or any(e.get("type") != "NOT_FOUND" for e in errors)
        ):
            # Never advance past repositories that were not actually looked at.
            raise CollectorError("GitHub GraphQL did not answer for every repository")
    except BudgetExpiredError:
        raise
    except CollectorError:
        if len(node_ids) <= 5:
            raise
        half = len(node_ids) // 2
        return inspect(client, node_ids[:half], fields) | inspect(
            client, node_ids[half:], fields
        )
    return {node["id"]: node for node in nodes if node}


def commit_count(node: dict) -> int:
    target = (node.get("defaultBranchRef") or {}).get("target") or {}
    return (target.get("history") or {}).get("totalCount") or 0


def topics(node: dict) -> list[str]:
    return [
        n["topic"]["name"]
        for n in (node.get("repositoryTopics") or {}).get("nodes", [])
    ]


def file_paths(node: dict) -> list[str]:
    return [
        PREFIXES.get(alias, "")
        + entry["name"]
        + ("/" if entry["type"] == "tree" else "")
        for alias in TREES
        for entry in (node.get(alias) or {}).get("entries", [])
    ]


def dependencies(node: dict) -> set[str]:
    try:
        manifest = json.loads((node.get("package") or {}).get("text") or "{}")
        return {
            name
            for key in ("dependencies", "devDependencies")
            for name in manifest.get(key) or {}
        }
    except (ValueError, AttributeError, TypeError):
        return set()


def game_evidence(repo: dict, node: dict, rules: dict) -> list[dict]:
    """Why this repository counts as a game: files, packages, topics or words."""
    found = []
    pattern = re.compile("|".join(rules["files"]), re.IGNORECASE)
    found += [
        {"source": "file", "value": p} for p in file_paths(node) if pattern.search(p)
    ]
    found += [
        {"source": "package", "value": name}
        for name in sorted(dependencies(node) & set(rules["packages"]))
    ]
    found += [
        {"source": "topic", "value": topic}
        for topic in sorted(set(topics(node)) & set(rules["topics"]))
    ]
    # "snake-game", "snake_game" and "SnakeGame" all contain the word.
    name = re.sub(r"(?<=[a-z])(?=[A-Z])|[-_]", " ", repo.get("name") or "")
    words = re.compile(
        rf"\b(?:{'|'.join(rules['words'])})\b|{rules['cjkWords']}", re.IGNORECASE
    )
    match = words.search(f"{name} {node.get('description') or ''}")
    if match:
        found.append({"source": "metadata", "value": match.group(0).casefold()})
    return found[:6]


def course_copy(node: dict, rules: dict) -> bool:
    """Made from a course owner's template; names are in exclusions.json."""
    template = (node.get("templateRepository") or {}).get("owner") or {}
    return str(template.get("login", "")).casefold() in rules["courseOwners"]


def load_page(
    client,
    repo: dict,
    *,
    cached_url: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    force_refresh: bool = False,
) -> PageResult | None:
    """The first of the homepage and default Pages addresses that loads."""
    owner, name = repo["owner"]["login"], repo["name"]
    path = (
        "" if name.casefold() == f"{owner}.github.io".casefold() else quote(name) + "/"
    )
    addresses = (repo.get("homepage"), f"https://{owner.lower()}.github.io/{path}")
    use_fetch = hasattr(client, "fetch_page") and (
        not isinstance(client, HttpClient)
        or type(client)._page is HttpClient._page
        or type(client).fetch_page is not HttpClient.fetch_page
    )
    for url in dict.fromkeys(owned_pages_url(a or "", repo) for a in addresses):
        if not url:
            continue
        if use_fetch:
            send_validators = not force_refresh and url == cached_url
            result = client.fetch_page(
                url,
                repo,
                etag=etag if send_validators else None,
                last_modified=last_modified if send_validators else None,
            )
            if result is not None:
                return result
        else:
            page = client.page(url, repo)
            if page:
                return PageResult(url=page[0], body=page[1], not_modified=False)
    return None


def publish(store, identifier: str, config: dict, *, checked_at: str | None = None):
    """Add a logged game to the listed catalog."""
    row = store.db.execute(
        "SELECT * FROM sweep_games WHERE id=?", (identifier,)
    ).fetchone()
    repo = json.loads(row["payload"])
    if is_excluded(repo, row["url"], config):
        return
    now = utc_iso()
    site = {
        "id": identifier,
        "repo": repo["full_name"],
        "name": repo["name"],
        "description": str(repo.get("description") or "")[:400],
        "url": row["url"],
        "repoUrl": "https://github.com/" + repo["full_name"],
        "stars": row["stars"],
        "starsCheckedAt": row["refreshed_at"],
        "license": (repo.get("license") or {}).get("spdx_id"),
        "updatedAt": repo.get("updated_at")
        or repo.get("pushed_at")
        or repo.get("created_at"),
        "createdAt": repo.get("created_at"),
        "checkedAt": checked_at or row["refreshed_at"],
        "signals": [],
        "gameEvidence": json.loads(row["evidence"]),
        "pageHash": row["page_hash"],
    }
    store.db.execute(
        """INSERT INTO repositories(id,full_name,payload,updated_at,seen_scan,
            checked_scan,checked_at,outcome,site,admitted_at,stars_checked_at,
            repository_checked_at,repository_checked_scan,etag,last_modified)
        VALUES(?1,?2,?3,?4,?5,?5,?6,'reachable',?7,?6,?8,?8,?5,?9,?10)
        ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,site=excluded.site,
            outcome='reachable',admitted_at=excluded.admitted_at,
            stars_checked_at=excluded.stars_checked_at,
            etag=excluded.etag,last_modified=excluded.last_modified""",
        (
            identifier,
            repo["full_name"],
            row["payload"],
            site["updatedAt"] or "",
            store.scan,
            now,
            json_text(site),
            row["refreshed_at"],
            row["etag"],
            row["last_modified"],
        ),
    )
    store.db.execute("UPDATE sweep_games SET listed_at=? WHERE id=?", (now, identifier))


def node_ids(client, repos: list[dict]) -> dict:
    """Node IDs of saved repositories, by name; gone or replaced ones are absent."""
    aliases = " ".join(
        f"r{index}: repository(owner:{json.dumps(repo['owner']['login'])},"
        f"name:{json.dumps(repo['name'])}){{id databaseId}}"
        for index, repo in enumerate(repos)
    )
    answer = client.github("/graphql", query=f"query{{{aliases}}}")
    data, errors = answer.get("data"), answer.get("errors") or []
    if data is None or any(e.get("type") != "NOT_FOUND" for e in errors):
        raise CollectorError("GitHub GraphQL did not answer for every repository")
    found = {}
    for index, repo in enumerate(repos):
        node = data.get(f"r{index}")
        if node and str(node["databaseId"]) == str(repo["id"]):
            found[str(repo["id"])] = node["id"]
    return found


def step_restore(store, client, config: dict) -> bool:
    """Re-check formerly listed games; list those that pass, whatever their size."""
    done = {row[0] for row in store.db.execute("SELECT id FROM sweep_restored")}
    batch = [i for i in config["sweep"].get("restoreIds", []) if i not in done][:BATCH]
    if not batch:
        return False
    repos = []
    for identifier in batch:
        row = store.db.execute(
            "SELECT payload FROM repositories WHERE id=? AND site IS NULL",
            (identifier,),
        ).fetchone()
        if row:
            repo = json.loads(row["payload"])
            if not is_excluded(repo, None, config):
                repos.append(repo)
    ids = node_ids(client, repos) if repos else {}
    items = [
        repo | {"node_id": ids[str(repo["id"])]}
        for repo in repos
        if str(repo["id"]) in ids
    ]
    games = examine(client, config["sweep"], items)
    with store.db:
        for game in games:
            publish(store, log_game(store, *game), config)
        store.db.executemany(
            "INSERT OR IGNORE INTO sweep_restored VALUES(?)", [(i,) for i in batch]
        )
    return True


def step_refresh(
    store,
    client,
    config: dict,
    *,
    force_refresh: bool = False,
    refresh_before: str | None = None,
) -> bool:
    """Recount logged games by ID; list those that have reached the minimum."""
    ensure_schema(store)
    rules = config["sweep"]
    if force_refresh:
        cutoff = refresh_before or utc_iso()
        rows = store.db.execute(
            "SELECT * FROM sweep_games WHERE refreshed_at<? "
            "ORDER BY refreshed_at, id LIMIT ?",
            (cutoff, BATCH),
        ).fetchall()
    else:
        cutoff = None
        rows = store.db.execute(
            "SELECT * FROM sweep_games WHERE refreshed_at<? "
            "ORDER BY refreshed_at, id LIMIT ?",
            (utc_iso(time.time() - rules["refreshDays"] * 86400), BATCH),
        ).fetchall()
    if not rows:
        return False
    nodes = inspect(client, [row["node_id"] for row in rows], COUNTS)
    candidates = []
    for row in rows:
        node = nodes.get(row["node_id"])
        if node and not node["isPrivate"] and not row["listed_at"]:
            if commit_count(node) < rules["minCommits"]:
                continue
            candidates.append((row, json.loads(row["payload"])))
    pages: dict[str, PageResult] = {}
    if candidates:

        def fetch(entry):
            row, repo = entry
            return row["id"], load_page(
                client,
                repo,
                cached_url=row["url"],
                etag=row["etag"],
                last_modified=row["last_modified"],
                force_refresh=force_refresh,
            )

        with ThreadPoolExecutor(min(LOADERS, len(candidates))) as pool:
            pages = {
                row_id: page
                for row_id, page in pool.map(fetch, candidates)
                if page is not None
            }
    ready = []
    for row, _ in candidates:
        page = pages.get(row["id"])
        if page is None:
            continue
        if page.not_modified and page.url == row["url"]:
            page_hash = row["page_hash"]
            etag = page.etag or row["etag"]
            last_modified = page.last_modified or row["last_modified"]
        elif page.body is not None:
            page_hash = hashlib.sha256(page.body.encode()).hexdigest()
            etag = page.etag
            last_modified = page.last_modified
        else:
            continue
        ready.append((row["id"], page.url, page_hash, utc_iso(), etag, last_modified))
    with store.db:
        refreshed_at = max(utc_iso(), cutoff) if cutoff else utc_iso()
        for row in rows:
            node = nodes.get(row["node_id"])
            counts = (
                (commit_count(node), node["stargazerCount"], node["forkCount"])
                if node
                else (row["commits"], row["stars"], row["forks"])
            )
            store.db.execute(
                "UPDATE sweep_games SET commits=?,stars=?,forks=?,"
                "refreshed_at=?,payload=? WHERE id=?",
                # The listing reads stars from the payload.
                (
                    *counts,
                    refreshed_at,
                    json_text(
                        json.loads(row["payload"]) | {"stargazers_count": counts[1]}
                    ),
                    row["id"],
                ),
            )
        for identifier, url, page_hash, checked_at, etag, last_modified in ready:
            store.db.execute(
                "UPDATE sweep_games SET url=?,page_hash=?,etag=?,last_modified=? "
                "WHERE id=?",
                (url, page_hash, etag, last_modified, identifier),
            )
            publish(store, identifier, config, checked_at=checked_at)
    return True


def next_slice(store, rules: dict, now: float):
    """The oldest unfinished slice, or the next one that is old enough to search."""
    row = store.db.execute(
        "SELECT * FROM sweep_slices WHERE done=0 "
        "AND start_second NOT IN (SELECT start_second FROM deferred_seconds) "
        "ORDER BY start_second LIMIT 1"
    ).fetchone()
    if row:
        return row
    last = store.db.execute("SELECT MAX(end_second) FROM sweep_slices").fetchone()[0]
    start = (
        int(datetime.fromisoformat(rules["start"]).replace(tzinfo=UTC).timestamp())
        if last is None
        else last + 1
    )
    limit = int(now - rules["lagDays"] * 86400)
    if limit - start < 86400:
        return None
    with store.db:
        store.db.execute(
            "INSERT INTO sweep_slices(start_second,end_second) VALUES(?,?)",
            (start, min(start + SLICE_SECONDS - 1, limit)),
        )
    return next_slice(store, rules, now)


def examine(client, rules: dict, items: list[dict]) -> list[tuple]:
    """The games among some search results, with their counts and loaded pages."""
    likely = []
    for offset in range(0, len(items), BATCH):
        batch = items[offset : offset + BATCH]
        nodes = inspect(client, [item["node_id"] for item in batch], FIELDS)
        for item in batch:
            node = nodes.get(item["node_id"])
            if not node or course_copy(node, rules):
                continue
            repo = compact_repository(item)
            # The search result already carries the description and topics.
            node["description"] = repo.get("description")
            node["repositoryTopics"] = {
                "nodes": [{"topic": {"name": t}} for t in repo.get("topics") or []]
            }
            evidence = game_evidence(repo, node, rules)
            if evidence:
                likely.append((item["node_id"], repo, evidence))
    if not likely:
        return []
    counts = inspect(client, [node_id for node_id, _, _ in likely], COUNTS)
    with ThreadPoolExecutor(LOADERS) as pool:
        pages = pool.map(lambda found: load_page(client, found[1]), likely)
        return [
            (node_id, repo, counts[node_id], evidence, page)
            for (node_id, repo, evidence), page in zip(likely, pages, strict=True)
            if page and node_id in counts
        ]


def log_game(store, node_id, repo, node, evidence, page) -> str:
    """Record fresh evidence, preserving the original discovery time on restore."""
    if isinstance(page, PageResult):
        url, body, etag, last_modified = (
            page.url,
            page.body or "",
            page.etag,
            page.last_modified,
        )
    else:
        url, body = page
        etag, last_modified = None, None
    now = utc_iso()
    store.db.execute(
        """INSERT INTO sweep_games(
            id,node_id,payload,url,evidence,page_hash,commits,stars,forks,
            found_at,refreshed_at,listed_at,etag,last_modified
        ) VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?,?)
        ON CONFLICT(id) DO UPDATE SET
            node_id=excluded.node_id,payload=excluded.payload,url=excluded.url,
            evidence=excluded.evidence,page_hash=excluded.page_hash,
            commits=excluded.commits,stars=excluded.stars,forks=excluded.forks,
            refreshed_at=excluded.refreshed_at,
            etag=excluded.etag,last_modified=excluded.last_modified""",
        (
            str(repo["id"]),
            node_id,
            json_text(repo | {"stargazers_count": node["stargazerCount"]}),
            url,
            json_text(evidence),
            hashlib.sha256(body.encode()).hexdigest(),
            commit_count(node),
            node["stargazerCount"],
            node["forkCount"],
            now,
            now,
            etag,
            last_modified,
        ),
    )
    return str(repo["id"])


def step_search(store, client, config: dict, *, now: float | None = None) -> bool:
    """Search one creation-date slice and log its games, as one resumable unit."""
    rules = config["sweep"]
    part = next_slice(store, rules, time.time() if now is None else now)
    if part is None:
        return False
    start, end = part["start_second"], part["end_second"]
    query = (
        f"stars:<2 fork:false template:false created:{utc_iso(start)}..{utc_iso(end)}"
    )
    known = """SELECT 1 FROM sweep_games WHERE id=?1
        UNION SELECT 1 FROM repositories WHERE id=?1 AND site IS NOT NULL"""
    seen, expected, found = set(), None, []
    # Repositories are inspected while the next search page is on its way.
    with ThreadPoolExecutor(INSPECTORS) as pool:
        while expected is None or len(seen) < expected:
            number = len(found) + 1
            result = client.search(query, number)
            reason = search_page_error(result, number, expected, seen)
            if reason:
                with store.db:
                    if start == end:
                        store.db.execute(
                            "INSERT INTO deferred_seconds VALUES(?)", (start,)
                        )
                        return True
                    store.db.execute(
                        "DELETE FROM sweep_slices WHERE start_second=?", (start,)
                    )
                    store.db.executemany(
                        "INSERT INTO sweep_slices(start_second,end_second) VALUES(?,?)",
                        split_range(start, end),
                    )
                return True
            expected = result["total_count"]
            wanted = [
                item
                for item in result["items"]
                if item.get("has_pages")
                and repository_eligible(item)
                and not is_excluded(item, None, config)
                and not store.db.execute(known, (str(item["id"]),)).fetchone()
            ]
            found.append(pool.submit(examine, client, rules, wanted))
        games = [game for future in found for game in future.result()]
    with store.db:
        for game in games:
            new = not store.db.execute(
                "SELECT 1 FROM sweep_games WHERE id=?", (str(game[1]["id"]),)
            ).fetchone()
            if not new:
                continue
            identifier = log_game(store, *game)
            if commit_count(game[2]) >= rules["minCommits"]:
                publish(store, identifier, config)
        store.db.execute(
            "UPDATE sweep_slices SET done=1 WHERE start_second=?", (start,)
        )
    return True


def step_sweep(
    store,
    client,
    config: dict,
    *,
    force_refresh: bool = False,
    refresh_before: str | None = None,
) -> bool:
    ensure_schema(store)
    if getattr(client, "remaining", {}).get("graphql", 1000) < GRAPHQL_RESERVE:
        return False
    return (
        step_restore(store, client, config)
        or step_refresh(
            store,
            client,
            config,
            force_refresh=force_refresh,
            refresh_before=refresh_before,
        )
        or step_search(store, client, config)
    )
