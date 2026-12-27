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
from datetime import UTC, datetime
from urllib.parse import quote

from http_client import PAGE_SIZE, CollectorError, owned_pages_url
from store import (
    compact_repository,
    is_excluded,
    json_text,
    repository_eligible,
    split_range,
    utc_iso,
)

# A folder listing per entry, so this stays under GitHub's 10 second query limit.
BATCH = 20
SLICE_SECONDS = 30 * 86400
TREES = {
    "root": "HEAD:",
    "docs": "HEAD:docs",
    "build": "HEAD:Build",
    "public": "HEAD:public",
    "pages": "gh-pages:",
    "pagesBuild": "gh-pages:Build",
}
PREFIXES = {
    "docs": "docs/",
    "build": "build/",
    "public": "public/",
    "pagesBuild": "build/",
}
FIELDS = (
    "id databaseId isPrivate isFork description stargazerCount forkCount "
    "templateRepository{owner{login}} "
    "repositoryTopics(first:20){nodes{topic{name}}} "
    "defaultBranchRef{target{...on Commit{history{totalCount}}}} "
    'package:object(expression:"HEAD:package.json"){...on Blob{text}} '
    + " ".join(
        f"{alias}:object(expression:{json.dumps(path)})"
        "{...on Tree{entries{name type}}}"
        for alias, path in TREES.items()
    )
)
SCHEMA = """
CREATE TABLE IF NOT EXISTS sweep_slices(
    start_second INTEGER PRIMARY KEY, end_second INTEGER NOT NULL,
    page INTEGER NOT NULL DEFAULT 1, done INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sweep_games(
    id TEXT PRIMARY KEY, node_id TEXT NOT NULL, payload TEXT NOT NULL,
    url TEXT NOT NULL, evidence TEXT NOT NULL, page_hash TEXT NOT NULL,
    commits INTEGER NOT NULL, stars INTEGER NOT NULL, forks INTEGER NOT NULL,
    found_at TEXT NOT NULL, refreshed_at TEXT NOT NULL, listed_at TEXT
);
CREATE INDEX IF NOT EXISTS sweep_refresh ON sweep_games(refreshed_at);
"""


def inspect(client, node_ids: list[str]) -> dict:
    """Contents and counts for many repositories in one GraphQL request."""
    query = (
        f"query{{nodes(ids:{json.dumps(node_ids)}){{...on Repository{{{FIELDS}}}}}}}"
    )
    answer = client.github("/graphql", query=query)
    failed = [e for e in answer.get("errors") or [] if e.get("type") != "NOT_FOUND"]
    nodes = (answer.get("data") or {}).get("nodes")
    if failed or nodes is None:
        # Never advance past repositories that were not actually looked at.
        raise CollectorError("GitHub GraphQL did not answer for every repository")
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


def course_copy(repo: dict, node: dict, rules: dict) -> bool:
    template = ((node.get("templateRepository") or {}).get("owner") or {}).get(
        "login", ""
    )
    name = (repo.get("name") or "").casefold()
    return (
        template.casefold() in rules["courseOwners"]
        or name.startswith(tuple(rules["courseRepos"]))
        or (node.get("description") or "").startswith(
            tuple(rules["courseDescriptions"])
        )
    )


def load_page(client, repo: dict) -> tuple[str, str] | None:
    """The first of the homepage and default Pages addresses that loads."""
    owner, name = repo["owner"]["login"], repo["name"]
    path = (
        "" if name.casefold() == f"{owner}.github.io".casefold() else quote(name) + "/"
    )
    addresses = (repo.get("homepage"), f"https://{owner.lower()}.github.io/{path}")
    for url in dict.fromkeys(owned_pages_url(a or "", repo) for a in addresses):
        page = client.page(url, repo) if url else None
        if page:
            return page
    return None


def publish(store, identifier: str, config: dict):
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
        "checkedAt": row["found_at"],
        "signals": [],
        "gameEvidence": json.loads(row["evidence"]),
        "pageHash": row["page_hash"],
    }
    store.db.execute(
        """INSERT INTO repositories(id,full_name,payload,updated_at,seen_scan,
            checked_scan,checked_at,outcome,site,admitted_at,stars_checked_at,
            repository_checked_at,repository_checked_scan)
        VALUES(?1,?2,?3,?4,?5,?5,?6,'reachable',?7,?6,?8,?8,?5)
        ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,site=excluded.site,
            outcome='reachable',admitted_at=excluded.admitted_at""",
        (
            identifier,
            repo["full_name"],
            row["payload"],
            site["updatedAt"] or "",
            store.scan,
            now,
            json_text(site),
            row["refreshed_at"],
        ),
    )
    store.db.execute("UPDATE sweep_games SET listed_at=? WHERE id=?", (now, identifier))


def step_refresh(store, client, config: dict) -> bool:
    """Recount logged games by ID; list those that have reached the minimum."""
    rules = config["sweep"]
    rows = store.db.execute(
        "SELECT * FROM sweep_games WHERE refreshed_at<? ORDER BY refreshed_at LIMIT ?",
        (utc_iso(time.time() - rules["refreshDays"] * 86400), BATCH),
    ).fetchall()
    if not rows:
        return False
    nodes = inspect(client, [row["node_id"] for row in rows])
    ready = []
    for row in rows:
        node = nodes.get(row["node_id"])
        if node and not node["isPrivate"] and not row["listed_at"]:
            repo = json.loads(row["payload"])
            if commit_count(node) >= rules["minCommits"] and load_page(client, repo):
                ready.append(row["id"])
    with store.db:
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
                    utc_iso(),
                    json_text(
                        json.loads(row["payload"]) | {"stargazers_count": counts[1]}
                    ),
                    row["id"],
                ),
            )
        for identifier in ready:
            publish(store, identifier, config)
    return True


def next_slice(store, rules: dict, now: float):
    """The oldest unfinished slice, or the next one that is old enough to search."""
    row = store.db.execute(
        "SELECT * FROM sweep_slices WHERE done=0 ORDER BY start_second LIMIT 1"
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


def step_search(store, client, config: dict, *, now: float | None = None) -> bool:
    """Search one result page, and log the games on it, as one resumable unit."""
    rules = config["sweep"]
    part = next_slice(store, rules, time.time() if now is None else now)
    if part is None:
        return False
    start, end = part["start_second"], part["end_second"]
    result = client.search(
        f"stars:<2 fork:false template:false size:>={rules['minSizeKb']} "
        f"created:{utc_iso(start)}..{utc_iso(end)}",
        part["page"],
    )
    total, items = result.get("total_count"), result.get("items")
    if not isinstance(total, int) or not isinstance(items, list):
        raise CollectorError("GitHub search returned malformed pagination metadata")
    if (total > 1000 or result.get("incomplete_results")) and start < end:
        first, second = split_range(start, end)
        with store.db:
            store.db.execute("DELETE FROM sweep_slices WHERE start_second=?", (start,))
            store.db.executemany(
                "INSERT INTO sweep_slices(start_second,end_second) VALUES(?,?)",
                (first, second),
            )
        return True
    known = """SELECT 1 FROM sweep_games WHERE id=?1
        UNION SELECT 1 FROM repositories WHERE id=?1 AND site IS NOT NULL"""
    wanted = [
        item
        for item in items
        if item.get("has_pages")
        and repository_eligible(item)
        and not is_excluded(item, None, config)
        and not store.db.execute(known, (str(item["id"]),)).fetchone()
    ]
    games = []
    for offset in range(0, len(wanted), BATCH):
        batch = wanted[offset : offset + BATCH]
        nodes = inspect(client, [item["node_id"] for item in batch])
        for item in batch:
            node = nodes.get(item["node_id"])
            repo = compact_repository(item)
            if not node or course_copy(repo, node, rules):
                continue
            evidence = game_evidence(repo, node, rules)
            page = load_page(client, repo) if evidence else None
            if page:
                games.append((item["node_id"], repo, node, evidence, page))
    with store.db:
        for node_id, repo, node, evidence, (url, body) in games:
            now_text = utc_iso()
            store.db.execute(
                "INSERT OR IGNORE INTO sweep_games VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (
                    str(repo["id"]),
                    node_id,
                    json_text(repo),
                    url,
                    json_text(evidence),
                    hashlib.sha256(body.encode()).hexdigest(),
                    commit_count(node),
                    node["stargazerCount"],
                    node["forkCount"],
                    now_text,
                    now_text,
                ),
            )
            if commit_count(node) >= rules["minCommits"]:
                publish(store, str(repo["id"]), config)
        store.db.execute(
            "UPDATE sweep_slices SET page=page+1,done=? WHERE start_second=?",
            (part["page"] * PAGE_SIZE >= min(total, 1000), start),
        )
    return True


def step_sweep(store, client, config: dict) -> bool:
    store.db.executescript(SCHEMA)
    return step_refresh(store, client, config) or step_search(store, client, config)
