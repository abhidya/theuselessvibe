#!/usr/bin/env python3
"""Discover owned GitHub Pages URLs, checkpoint in SQLite, export static data.

Search is not an atomic snapshot. We detect incomplete pages, changing totals,
and duplicate/missing results within a partition instead of calling those scans
complete. A completed scan means all observed partitions and checks finished;
it does not prove that every reachable page is a game or that it remains online.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from game_metadata import MAX_FILE_BYTES, candidate_files, classify
from game_metadata import VERSION as TAG_VERSION
from http_client import (
    BATCH_READMES,
    BATCH_REPOSITORIES,
    MAX_JSON_BYTES,
    MAX_PAGE_BYTES,
    MAX_README_BYTES,
    PAGE_SIZE,
    USER_AGENT,
    Budget,
    BudgetExpiredError,
    CollectorError,
    HttpClient,
    HttpError,
    NoRedirect,
    PageResult,
    ResponseTooLargeError,
    VisibleText,
    owned_pages_url,
    request_url,
    retry_delay,
    search_page_error,
    visible_text,
)
from store import (
    ATTRIBUTION_SCOPE,
    REPOSITORY_REFRESH_SECONDS,
    SCHEMA_VERSION,
    Store,
    compact_repository,
    exclusion_url,
    is_excluded,
    json_text,
    pack,
    repository_eligible,
    search_queries,
    source_key,
    split_range,
    unpack,
    utc_iso,
    valid_stars,
)
from sweep import step_sweep

__all__ = [
    "ATTRIBUTION_SCOPE",
    "MAX_JSON_BYTES",
    "MAX_PAGE_BYTES",
    "MAX_README_BYTES",
    "PAGE_SIZE",
    "REPOSITORY_REFRESH_SECONDS",
    "SCHEMA_VERSION",
    "USER_AGENT",
    "Budget",
    "BudgetExpiredError",
    "CollectorError",
    "HttpClient",
    "HttpError",
    "NoRedirect",
    "ResponseTooLargeError",
    "Store",
    "VisibleText",
    "compact_repository",
    "exclusion_url",
    "is_excluded",
    "json_text",
    "owned_pages_url",
    "pack",
    "repository_eligible",
    "request_url",
    "retry_delay",
    "search_queries",
    "source_key",
    "split_range",
    "unpack",
    "utc_iso",
    "valid_stars",
    "visible_text",
]

PAGE_URL_PATTERN = re.compile(r"https://[^\s<>\"'`]+", re.IGNORECASE)
GAME_WORDS = re.compile(
    r"\b(?:games?|juegos?|jogos?|jeux?|spiele?|gioco|giochi|gra|oyun"
    r"|arcade|rpg|puzzle|shooter|roguelite|clicker"
    r"|pacman|tetris|minesweeper|sokoban|solitaire|breakout|platformer|roguelike"
    r"|shootemup)\b|игр[аыу]|游戏|遊戲|ゲーム|게임",
    re.IGNORECASE,
)
PLAY_CUES = (
    "playable at",
    "play here",
    "play now",
    "browser game",
    "html5 game",
    "press space",
    "press enter",
    "tap to play",
)


def parse_time(value: str | None) -> float:
    if not value:
        return 0
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0


def load_config(path: Path) -> dict:
    config = json.loads(path.read_text(encoding="utf-8"))
    base = config.get("baseQuery")
    terms = config.get("phrases")
    if not isinstance(base, str) or not base.strip():
        raise CollectorError("Search config must contain a nonempty baseQuery")
    if not isinstance(terms, list) or not terms:
        raise CollectorError("Search config must contain at least one phrase")
    normalized = []
    for term in terms:
        if not isinstance(term, str) or not term.strip() or '"' in term or "\\" in term:
            raise CollectorError(
                "Search phrases must be nonempty strings without quotes or backslashes"
            )
        clean = " ".join(term.split())
        if len(clean) > 120:
            raise CollectorError("A search phrase exceeds 120 characters")
        if clean.casefold() not in {existing.casefold() for existing in normalized}:
            normalized.append(clean)
    discovery = config.get("discoveryQueries", [])
    if (
        not isinstance(discovery, list)
        or len(discovery) > 24
        or not all(
            isinstance(q, str)
            and 0 < len(q.strip()) <= 200
            and not any(ord(c) < 32 for c in q)
            for q in discovery
        )
    ):
        raise CollectorError(
            "discoveryQueries must contain at most 24 nonempty single-line queries"
        )
    config = dict(
        config,
        baseQuery=base.strip(),
        phrases=normalized,
        discoveryQueries=list(dict.fromkeys(q.strip() for q in discovery)),
    )
    for setting in ("verificationMaxAgeDays", "attributionMaxAgeDays"):
        value = config.get(setting, 7)
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 30
        ):
            raise CollectorError(f"{setting} must be between 0 and 30 days")
        config[setting] = value
    exclusions_path = path.parent / "exclusions.json"
    exclusions = (
        json.loads(exclusions_path.read_text(encoding="utf-8"))
        if exclusions_path.exists()
        else {}
    )
    for key in ("repositories", "urls", "courseRepos", "courseDescriptions"):
        values = exclusions.get(key, [])
        if not isinstance(values, list) or not all(
            isinstance(value, str) for value in values
        ):
            raise CollectorError(f"exclusions.json {key} must be an array of strings")
    config["exclusions"] = exclusions
    sweep_path = path.parent / "sweep.json"
    if sweep_path.exists():
        sweep = json.loads(sweep_path.read_text(encoding="utf-8"))
        if sweep.get("enabled"):
            if sweep.get("restore"):
                restore = path.parent / sweep["restore"]
                sweep["restoreIds"] = json.loads(restore.read_text("utf-8"))["ids"]
            config["sweep"] = sweep
    return config


def search_url(query: str) -> str:
    return "https://github.com/search?" + urlencode(
        {"q": query, "type": "repositories", "s": "updated", "o": "desc"}
    )


def partition_query(query: str, start: int, end: int) -> str:
    return f"{query} created:{utc_iso(start)}..{utc_iso(end)}"


def candidate_urls(
    repo: dict, readme: str = "", *, include_default: bool = False
) -> list[str]:
    explicit = [repo.get("homepage") or ""]
    for match in PAGE_URL_PATTERN.finditer(html.unescape(readme)):
        raw = match.group(0).rstrip(".,;:!\"'`")
        for opening, closing in (("(", ")"), ("[", "]"), ("{", "}")):
            while raw.endswith(closing) and raw.count(closing) > raw.count(opening):
                raw = raw[:-1]
        explicit.append(raw)
    # This is only a candidate, never proof that Pages is enabled. Search
    # metadata may omit has_pages; an explicit false prevents the probe.
    default = None
    if include_default and repo.get("has_pages") is not False:
        owner = str((repo.get("owner") or {}).get("login") or "")
        name = str(repo.get("name") or "")
        if owner and name:
            path = (
                "/"
                if name.casefold() == f"{owner}.github.io".casefold()
                else f"/{quote(name, safe='')}/"
            )
            default = owned_pages_url(f"https://{owner.lower()}.github.io{path}", repo)
    result = []
    for value in explicit:
        url = owned_pages_url(value, repo)
        if url is not None and url not in result:
            result.append(url)
    # Homepage first, then shallow pages ahead of screenshots/deep documentation.
    home = owned_pages_url(repo.get("homepage") or "", repo)
    result = sorted(
        result, key=lambda url: (url != home, urlsplit(url).path.count("/"), len(url))
    )[:11]
    if default and default not in result:
        result.append(default)
    return result


def game_evidence(repo: dict, readme: str, page: str = "") -> list[dict]:
    # "puzzle-game" declares a game; "game-engine" or "game-hacking" does not.
    evidence = [
        {"source": "topic", "value": topic.casefold()}
        for topic in repo.get("topics") or []
        if isinstance(topic, str)
        and (topic.casefold().endswith(("game", "games")) or topic == "js13k")
    ]
    # Names/descriptions alone are hints; they still require an owned, reachable
    # HTML page. No canvas or 200 response alone is labelled a working game.
    for source, value in (
        (
            "metadata",
            str(repo.get("name") or "") + " " + str(repo.get("description") or ""),
        ),
        ("readme", readme),
        ("page", page),
    ):
        normalized = " ".join(value.casefold().split())
        match = GAME_WORDS.search(normalized)
        if match:
            evidence.append({"source": source, "value": match.group(0)})
        evidence.extend(
            {"source": source, "value": cue} for cue in PLAY_CUES if cue in normalized
        )
    return evidence


# Loaders that only a game engine's web export ships: enough on their own.
ENGINE_MARKS = re.compile(
    r"GODOT_CONFIG|createUnityInstance|UnityLoader|phaser[^\"'\s>]*\.js"
    r"|ka(?:play|boom)(?:[^\"'\s>]*\.m?js|\()|c3runtime|gdjs\.RuntimeGame"
    r"|pygbag|love\.js|pico8_",
    re.IGNORECASE,
)
# Charts and viewers draw on a canvas too, so this only supports other evidence.
CANVAS_MARKS = re.compile(
    r"<canvas\b|p5(?:\.min)?\.js|pixi[^\"'\s>]*\.js", re.IGNORECASE
)
# Words a game screen shows the player.
PLAY_UI = re.compile(
    r"\b(?:game over|play again|high ?scores?|new game|start game"
    r"|press (?:space|enter|any key))\b",
    re.IGNORECASE,
)
# More visible text than this, with nothing to play on the page, is a document.
DOCUMENT_CHARS = 1500


def page_marks(body: str, text: str) -> list[dict]:
    marks = [
        {"source": source, "value": mark.casefold()}
        for source, pattern in (("canvas", CANVAS_MARKS), ("engine", ENGINE_MARKS))
        for mark in list(dict.fromkeys(pattern.findall(body)))[:2]
    ]
    shown = PLAY_UI.search(text)
    if shown:
        marks.append({"source": "play", "value": shown.group(0).casefold()})
    title = re.search(r"<title[^>]*>(.*?)</title>", body, re.IGNORECASE | re.DOTALL)
    word = GAME_WORDS.search(html.unescape(title.group(1))) if title else None
    if word:
        marks.append({"source": "title", "value": word.group(0).casefold()})
    return marks


def playable(signals: list[dict], evidence: list[dict], readme: str, text: str) -> bool:
    """Admission rule, tuned on tests/validation (run scripts/evaluate.py)."""
    sources = {item["source"] for item in evidence + signals}
    # Project sites, docs and landing pages mention games without being one.
    if len(text) > DOCUMENT_CHARS and not sources & {"canvas", "engine", "play"}:
        return False
    # What the author declares, what the page calls itself, or a game on screen.
    if sources & {"topic", "metadata", "title", "engine", "play"}:
        return True
    # A README mention alone admitted tools and dashboards. It counts when the
    # README opens by calling the project a game and the page backs it up.
    opening = re.sub(r"!?\[[^\]]*\]\([^)]*\)|<[^>]+>|https?://\S+", " ", readme)
    return bool(sources & {"page", "canvas"}) and bool(GAME_WORDS.search(opening[:500]))


def detect_signals(phrases: list[str], readme: str, page: str) -> list[dict]:
    signals = []
    for source, content in (("readme", readme), ("page", page)):
        normalized = " ".join(html.unescape(content).casefold().split())
        for phrase in phrases:
            # A word boundary avoids matching WASD inside a random identifier.
            needle = re.escape(" ".join(phrase.casefold().split()))
            if re.search(r"(?<!\w)" + needle + r"(?!\w)", normalized):
                signals.append({"term": phrase, "source": source})
    return signals


def step_partition(store: Store, client: HttpClient, config: dict) -> bool:
    partition = store.next_partition()
    if partition is None:
        return False
    query = search_queries(config)[partition["query_index"]]
    if store.get("pushedSince"):
        query += " pushed:>=" + store.get("pushedSince")
    result = client.search(
        partition_query(query, partition["start_second"], partition["end_second"]),
        partition["page"],
    )
    seen = set(json.loads(partition["seen_ids"]))
    reason = search_page_error(
        result, partition["page"], partition["expected_count"], seen
    )
    count = result["total_count"]
    if (
        partition["page"] == 1
        and partition["start_second"] == 0
        and partition["end_second"] == store.get("throughSecond")
    ):
        reported = store.get("reportedMatchesByQuery", {})
        reported[str(partition["query_index"])] = {
            "query": query,
            "count": count,
            "incomplete": result.get("incomplete_results") is not False,
        }
        with store.db:
            store.put("reportedMatchesByQuery", reported)
    if reason:
        store.split_partition(partition, reason)
        return True
    observed_at = utc_iso()
    collected_items = json.loads(partition["items_json"]) + [
        dict(compact_repository(repo), _observedAt=observed_at)
        for repo in result["items"]
    ]
    final_page = len(seen) == count
    with store.db:
        # Do not publish candidates from a partition until all its pages agree.
        # A later split must not leave old, superseded page results in the union.
        if final_page:
            for repo in collected_items:
                store.add_repository(
                    repo,
                    partition["query_index"],
                    observed_at=repo.get("_observedAt") or store.get("startedAt"),
                )
        store.db.execute(
            "UPDATE partitions SET expected_count=?,seen_ids=?,items_json=?,"
            "page=?,status=? WHERE id=?",
            (
                count,
                json_text(sorted(seen)),
                "[]" if final_page else json_text(collected_items),
                partition["page"] + 1,
                "done" if final_page else "pending",
                partition["id"],
            ),
        )
    return True


def cache_fresh(checked_at: str | None, days: float) -> bool:
    age = time.time() - parse_time(checked_at)
    return 0 <= age < days * 86400


def _fetch_page_conditional(
    client: HttpClient,
    url: str,
    repo: dict,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    force_refresh: bool = False,
) -> PageResult | None:
    """Fetch a page with conditional validators when the client supports them."""
    send_etag = None if force_refresh else etag
    send_last_modified = None if force_refresh else last_modified
    use_fetch = hasattr(client, "fetch_page") and (
        not isinstance(client, HttpClient)
        or type(client)._page is HttpClient._page
        or type(client).fetch_page is not HttpClient.fetch_page
    )
    if use_fetch:
        return client.fetch_page(
            url, repo, etag=send_etag, last_modified=send_last_modified
        )
    fetched = client.page(url, repo)
    if fetched is None:
        return None
    final_url, body = fetched
    return PageResult(url=final_url, body=body, not_modified=False)


def _fetch_repo_conditional(
    client: HttpClient,
    path: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    force_refresh: bool = False,
) -> tuple[bool, object, str | None, str | None]:
    """Fetch a REST repository resource with conditional validators when supported."""
    send_etag = None if force_refresh else etag
    send_last_modified = None if force_refresh else last_modified
    use_cond = hasattr(client, "github_conditional") and (
        not isinstance(client, HttpClient)
        or type(client).github is HttpClient.github
        or type(client).github_conditional is not HttpClient.github_conditional
    )
    if use_cond:
        return client.github_conditional(
            path, etag=send_etag, last_modified=send_last_modified
        )
    return False, client.github(path), None, None


def step_repository_refresh(
    store: Store, client: HttpClient, config: dict, *, force_refresh: bool = False
) -> bool:
    """Refresh admitted repositories without relying on low-star search results.

    Each unit makes one bounded API request (with the HTTP client's normal
    retry budget) and stores every repository that request answered for. The
    persisted scheduler and oldest-first queue share runtime with discovery,
    page checks, tags and attribution.
    """
    if not refresh_repository(store, client, config, force_refresh=force_refresh):
        return False
    while client.held(store.next_repository_refresh()):
        refresh_repository(store, client, config, force_refresh=force_refresh)
    return True


def refresh_repository(
    store: Store, client: HttpClient, config: dict, *, force_refresh: bool = False
) -> bool:
    row = store.next_repository_refresh()
    if row is None:
        return False
    previous = json.loads(row["payload"])
    site = json.loads(row["site"]) if row["site"] else None

    def retire(outcome):
        with store.db:
            store.db.execute(
                """UPDATE repositories SET admitted_at=NULL,site=NULL,
                outcome=?,checked_scan=?,repository_checked_scan=?,repository_checked_at=?,
                repository_retry_after=NULL,check_fingerprint=NULL,
                etag=NULL,last_modified=NULL,repo_etag=NULL,repo_last_modified=NULL
                WHERE id=?""",
                (outcome, store.scan, store.scan, utc_iso(), row["id"]),
            )

    if is_excluded(
        previous, site.get("url") if site else previous.get("homepage"), config
    ):
        retire("excluded")
        return True
    repo_etag = None
    repo_last_modified = None
    from_batch = False
    try:
        # IDs do not change when a repo is renamed/transferred, and cannot
        # accidentally refresh a different repository reusing the old name.
        # Due repositories share one request; one the batch leaves
        # out (renamed, removed, blocked) is asked for by ID, as before.
        batched = client.batch(
            row["id"],
            lambda: [
                json.loads(due["payload"])
                for due in store.due_repository_refreshes(limit=BATCH_REPOSITORIES)
            ],
        )
        if batched is not None:
            response = batched
            from_batch = True
        else:
            not_modified, response, repo_etag, repo_last_modified = (
                _fetch_repo_conditional(
                    client,
                    "/repositories/" + quote(row["id"], safe=""),
                    etag=row["repo_etag"],
                    last_modified=row["repo_last_modified"],
                    force_refresh=force_refresh,
                )
            )
            if not_modified:
                checked_at = utc_iso()
                with store.db:
                    store.db.execute(
                        """UPDATE repositories SET stars_checked_at=?,
                        repository_checked_at=?,repository_checked_scan=?,
                        repository_retry_after=NULL,checked_scan=NULL,
                        repo_etag=?,repo_last_modified=? WHERE id=?""",
                        (
                            checked_at,
                            checked_at,
                            store.scan,
                            repo_etag,
                            repo_last_modified,
                            row["id"],
                        ),
                    )
                return True
        required = {
            "id",
            "name",
            "full_name",
            "owner",
            "fork",
            "private",
            "license",
            "stargazers_count",
        }
        if (
            not isinstance(response, dict)
            or not required.issubset(response)
            or str(response["id"]) != row["id"]
            or not response["name"]
            or not response["full_name"]
            or not isinstance(response["owner"], dict)
            or not response["owner"].get("login")
            or not isinstance(response["fork"], bool)
            or not isinstance(response["private"], bool)
            or (
                response["license"] is not None
                and not isinstance(response["license"], dict)
            )
            or not valid_stars(response["stargazers_count"])
        ):
            raise ValueError("GitHub returned incomplete repository metadata")
        repo = compact_repository(response)
    except BudgetExpiredError:
        # The row remains due; the already-persisted scheduler turn prevents
        # this API request from starving other lanes on a short resumed run.
        raise
    except HttpError as error:
        if error.status in (404, 410, 451):
            retire("repository-unavailable")
            return True
        if error.status not in (400, 409, 422):
            # Authentication, rate limits and service failures affect the
            # batch. Do not silently defer every row behind a broken token.
            raise
        with store.db:
            store.db.execute(
                "UPDATE repositories SET repository_retry_after=? WHERE id=?",
                (utc_iso(time.time() + REPOSITORY_REFRESH_SECONDS), row["id"]),
            )
        return True
    except (ResponseTooLargeError, ValueError, TypeError):
        # Keep both the last count and its original observation time. Do not
        # turn an oversized/malformed response into a zero-star count.
        with store.db:
            store.db.execute(
                "UPDATE repositories SET repository_retry_after=? WHERE id=?",
                (utc_iso(time.time() + REPOSITORY_REFRESH_SECONDS), row["id"]),
            )
        return True
    checked_at = utc_iso()
    with store.db:
        store.db.execute(
            """UPDATE repositories SET full_name=?,payload=?,updated_at=?,
            stars_checked_at=?,repository_checked_at=?,repository_checked_scan=?,
            repository_retry_after=NULL,checked_scan=NULL,
            repo_etag=?,repo_last_modified=? WHERE id=?""",
            (
                repo["full_name"],
                json_text(repo),
                repo.get("updated_at")
                or repo.get("pushed_at")
                or repo.get("created_at")
                or "",
                checked_at,
                checked_at,
                store.scan,
                None if from_batch else repo_etag,
                None if from_batch else repo_last_modified,
                row["id"],
            ),
        )
        if is_excluded(repo, site.get("url") if site else repo.get("homepage"), config):
            retire("excluded")
        elif not repository_eligible(repo, admitted=True):
            retire("no-longer-eligible")
        elif site and owned_pages_url(site["url"], repo) is None:
            # A transfer/name change invalidates the old owner's cached Pages URL.
            store.db.execute(
                "UPDATE repositories SET site=NULL,check_fingerprint=NULL,"
                "etag=NULL,last_modified=NULL WHERE id=?",
                (row["id"],),
            )
    return True


def check_cached(
    store: Store, row, repo: dict, config: dict, *, force_refresh: bool = False
) -> bool:
    """Whether the saved page check still stands, so the check needs no request."""
    if force_refresh:
        return False
    # Metadata is checked again on every full scan. Only network verification is cached.
    cache_days = config.get("verificationMaxAgeDays", 7)
    if row["outcome"] != "reachable":
        cache_days = min(cache_days, 1)
    cached_site = json.loads(row["site"]) if row["site"] else None
    return (
        row["check_fingerprint"] == store.fingerprint(repo)
        and cache_fresh(row["checked_at"], cache_days)
        and not is_excluded(
            repo, cached_site.get("url") if cached_site else None, config
        )
    )


def step_check(
    store: Store, client: HttpClient, config: dict, *, force_refresh: bool = False
) -> bool:
    row = store.next_check()
    if row is None:
        return False
    repo = json.loads(row["payload"])
    cached_site = json.loads(row["site"]) if row["site"] else None
    cached_etag = row["etag"]
    cached_last_modified = row["last_modified"]
    fingerprint = store.fingerprint(repo)
    if is_excluded(repo, None, config):
        with store.db:
            store.db.execute(
                "UPDATE repositories SET checked_scan=?,site=NULL,admitted_at=NULL,"
                "outcome='excluded',check_fingerprint=NULL,"
                "etag=NULL,last_modified=NULL WHERE id=?",
                (store.scan, row["id"]),
            )
        return True
    if check_cached(store, row, repo, config, force_refresh=force_refresh):
        with store.db:
            store.db.execute(
                "UPDATE repositories SET checked_scan=? WHERE id=?",
                (store.scan, row["id"]),
            )
        refresh_attribution_state(store, row["id"], config, force_refresh=force_refresh)
        return True
    site = None
    page_etag = None
    page_last_modified = None
    outcome = "no-owned-pages-url"
    checked_at = utc_iso()
    if repository_eligible(repo, admitted=bool(row["admitted_at"])):
        upcoming_validators: dict[str, tuple[str | None, str | None, str | None]] = {}

        def upcoming():
            # The checks queued behind this one that will also need requests.
            waiting = [
                (later, json.loads(later["payload"]))
                for later in store.upcoming_checks(100)
            ]
            selected = []
            for later, queued in waiting:
                if (
                    repository_eligible(queued, admitted=bool(later["admitted_at"]))
                    and not is_excluded(queued, None, config)
                    and not check_cached(
                        store, later, queued, config, force_refresh=force_refresh
                    )
                ):
                    later_site = json.loads(later["site"]) if later["site"] else None
                    upcoming_validators[str(queued["id"])] = (
                        later_site.get("url") if later_site else None,
                        later["etag"],
                        later["last_modified"],
                    )
                    selected.append(queued)
                    if len(selected) >= BATCH_READMES:
                        break
            return selected

        def start_pages(queued, answer):
            urls = candidate_urls(queued, answer["readme"], include_default=True)
            cached_url, q_etag, q_last_modified = upcoming_validators.get(
                str(queued["id"]), (None, None, None)
            )
            # A check tries each in turn until one passes; a README that links
            # to more pages than this loads the rest when it gets to them.
            for url in urls[:8]:
                if not is_excluded(queued, url, config):
                    use_validators = not force_refresh and url == cached_url
                    client.page_ahead(
                        url,
                        queued,
                        etag=q_etag if use_validators else None,
                        last_modified=q_last_modified if use_validators else None,
                    )

        try:
            # Their READMEs arrive in one request and their pages load side
            # by side, instead of two or more requests per check, one at a time.
            ahead = client.batch(row["id"], upcoming, readme=True, each=start_pages)
            readme = ahead["readme"] if ahead else client.readme(repo)
        except (HttpError, ResponseTooLargeError) as error:
            # These failures belong to this repository, not the batch. Keep
            # authentication, rate limits and service failures as global pauses.
            if isinstance(error, HttpError) and error.status not in (
                400,
                409,
                422,
                451,
            ):
                raise
            with store.db:
                store.db.execute(
                    """UPDATE repositories SET checked_scan=?,check_fingerprint=?,
                    checked_at=?,outcome='readme-unavailable' WHERE id=?""",
                    (store.scan, fingerprint, checked_at, row["id"]),
                )
            # An unreadable README does not invalidate a previously verified
            # page. Its existing site and original checkedAt remain unchanged.
            # The normal unsuccessful-check cache expires within a day, so a
            # later scan can reconsider the repository without a tight loop.
            return True
        # The page decides, so try the default Pages address whenever Pages is on.
        urls = candidate_urls(repo, readme, include_default=True)
        if urls:
            outcome = "pages-unavailable"
        cached_url = cached_site.get("url") if cached_site else None
        for url in urls:
            if is_excluded(repo, url, config):
                outcome = "excluded"
                continue
            use_validators = not force_refresh and url == cached_url
            verified = _fetch_page_conditional(
                client,
                url,
                repo,
                etag=cached_etag if use_validators else None,
                last_modified=cached_last_modified if use_validators else None,
                force_refresh=force_refresh,
            )
            if verified is None:
                continue
            if verified.not_modified and cached_site and verified.url == cached_url:
                # 304 Not Modified: skip HTML parsing/classification and
                # preserve prior metadata while refreshing observation times.
                site = {
                    **cached_site,
                    "repo": repo["full_name"],
                    "name": repo["name"],
                    "description": str(repo.get("description") or "")[:400],
                    "repoUrl": "https://github.com/" + repo["full_name"],
                    "stars": repo["stargazers_count"],
                    "starsCheckedAt": row["stars_checked_at"],
                    "license": (repo.get("license") or {}).get("spdx_id"),
                    "updatedAt": repo.get("updated_at")
                    or repo.get("pushed_at")
                    or repo.get("created_at"),
                    "checkedAt": checked_at,
                }
                page_etag = verified.etag or cached_etag
                page_last_modified = verified.last_modified or cached_last_modified
                outcome = "reachable"
                break
            final_url, body = verified.url, verified.body
            if body is None:
                continue
            page_text = visible_text(body)
            if is_excluded(repo, final_url, config):
                outcome = "excluded"
                continue
            signals = detect_signals(config["phrases"], readme, page_text)
            evidence = game_evidence(repo, readme, page_text) + page_marks(
                body, page_text
            )
            if not playable(signals, evidence, readme, page_text):
                outcome = "no-current-playability-signals"
                continue
            site = {
                "id": str(repo["id"]),
                "repo": repo["full_name"],
                "name": repo["name"],
                "description": str(repo.get("description") or "")[:400],
                "url": final_url,
                "repoUrl": "https://github.com/" + repo["full_name"],
                "stars": repo["stargazers_count"],
                "starsCheckedAt": row["stars_checked_at"],
                "license": (repo.get("license") or {}).get("spdx_id"),
                "updatedAt": repo.get("updated_at")
                or repo.get("pushed_at")
                or repo.get("created_at"),
                "createdAt": repo.get("created_at"),
                "checkedAt": checked_at,
                "signals": signals,
                "gameEvidence": evidence,
                "pageHash": hashlib.sha256(body.encode()).hexdigest(),
            }
            page_etag = verified.etag
            page_last_modified = verified.last_modified
            outcome = "reachable"
            break
    else:
        outcome = "no-longer-eligible"
    with store.db:
        store.db.execute(
            "UPDATE repositories SET checked_scan=?,check_fingerprint=?,"
            "checked_at=?,outcome=?,site=?,etag=?,last_modified=? WHERE id=?",
            (
                store.scan,
                fingerprint,
                checked_at,
                outcome,
                json_text(site) if site else None,
                page_etag if site else None,
                page_last_modified if site else None,
                row["id"],
            ),
        )
        if site:
            if not row["admitted_at"]:
                store.db.execute(
                    """UPDATE repositories SET admitted_at=?,repository_checked_scan=?,
                    repository_checked_at=? WHERE id=?""",
                    (checked_at, store.scan, row["stars_checked_at"], row["id"]),
                )
            store.observe_metadata(row["id"], repo, readme, checked_at)
        elif outcome in (
            "excluded",
            "no-longer-eligible",
            # Otherwise every page the stricter rule drops stays in the daily
            # star-refresh queue forever.
            "no-current-playability-signals",
        ):
            store.db.execute(
                "UPDATE repositories SET admitted_at=NULL WHERE id=?", (row["id"],)
            )
    if site:
        refresh_attribution_state(store, row["id"], config, force_refresh=force_refresh)
    return True


def step_metadata(store: Store, client: HttpClient) -> bool:
    row = store.next_metadata()
    if row is None:
        return False
    repo = json.loads(row["payload"])
    inputs = unpack(row["metadata_inputs"])
    snapshot = (
        unpack(row["metadata_snapshot"])
        if row["metadata_source_key"] == source_key(repo)
        else {}
    )
    prefix = "/repos/" + quote(repo["full_name"], safe="/")

    def checkpoint():
        with store.db:
            store.db.execute(
                """INSERT INTO game_metadata(repo_id,inputs,source_key,snapshot,status)
                VALUES(?,?,?,?,'pending') ON CONFLICT(repo_id) DO UPDATE SET
                snapshot=excluded.snapshot,source_key=excluded.source_key,status='pending'""",
                (row["id"], pack(inputs), source_key(repo), pack(snapshot)),
            )

    warnings = list(snapshot.get("warnings", []))
    # Older checkpoints marked failed reads as done. Recover those units too,
    # while retaining successful immutable blobs across retries.
    failed_paths = {
        warning.split(":", 1)[1]
        for warning in warnings
        if warning.startswith(("missing-source:", "unreadable-source:"))
    }
    if "done" in snapshot:
        snapshot["done"] = [
            path for path in snapshot["done"] if path not in failed_paths
        ]
    status = "checked"
    try:
        if not snapshot.get("revision"):
            commits = client.github(prefix + "/commits", {"per_page": 1})
            if not isinstance(commits, list) or not commits:
                raise CollectorError("No source revision available")
            if not isinstance(commits[0], dict):
                raise CollectorError("Invalid source commit")
            revision = commits[0].get("sha", "")
            tree = ((commits[0].get("commit") or {}).get("tree") or {}).get("sha", "")
            if not re.fullmatch(r"[a-f0-9]{40}", revision) or not re.fullmatch(
                r"[a-f0-9]{40}", tree
            ):
                raise CollectorError("Invalid source revision")
            snapshot.update(revision=revision, tree=tree, files={}, done=[])
            checkpoint()
        if "candidates" not in snapshot:
            tree = client.github(
                prefix + "/git/trees/" + snapshot["tree"], {"recursive": 1}
            )
            if not isinstance(tree, dict) or not isinstance(tree.get("tree"), list):
                raise CollectorError("Invalid source tree")
            snapshot["candidates"] = candidate_files(tree["tree"])
            if tree.get("truncated") is not False:
                warnings.append("source-tree-truncated")
            snapshot["warnings"] = warnings
            checkpoint()
        for entry in snapshot["candidates"]:
            path, sha = entry["path"], entry.get("sha", "")
            if path in snapshot["done"]:
                continue
            if not re.fullmatch(r"[a-f0-9]{40}", sha):
                warnings.append("invalid-blob-sha:" + path)
                snapshot["done"].append(path)
                continue
            # At most 128 KiB of raw source cached for one repository.
            used = sum(len(text.encode("utf-8")) for text in snapshot["files"].values())
            if used + entry["size"] > 131072:
                warnings.append("source-byte-budget:" + path)
                snapshot["done"].append(path)
                continue
            try:
                blob = client.github(prefix + "/git/blobs/" + sha)
                if not isinstance(blob, dict):
                    raise TypeError("Unexpected blob response")
                if (
                    blob.get("encoding") != "base64"
                    or not isinstance(blob.get("size"), int)
                    or blob["size"] > MAX_FILE_BYTES
                ):
                    raise ValueError("Non-text or oversized blob")
                content = base64.b64decode(
                    "".join(blob.get("content", "").split()), validate=True
                )
                if len(content) > MAX_FILE_BYTES or len(content) != blob["size"]:
                    raise ValueError("Unexpected blob size")
                # Verify the API response matches the immutable blob requested.
                digest = hashlib.sha1(
                    b"blob " + str(len(content)).encode() + b"\0" + content
                ).hexdigest()
                if digest != sha:
                    raise ValueError("Blob integrity mismatch")
                snapshot["files"][path] = content.decode("utf-8", errors="replace")
            except (ValueError, TypeError, UnicodeError):
                warnings = [
                    w
                    for w in warnings
                    if w not in ("unreadable-source:" + path, "missing-source:" + path)
                ]
                warnings.append("unreadable-source:" + path)
            except HttpError as error:
                if error.status not in (404, 410):
                    raise
                warnings = [
                    w
                    for w in warnings
                    if w not in ("unreadable-source:" + path, "missing-source:" + path)
                ]
                warnings.append("missing-source:" + path)
            else:
                warnings = [
                    w
                    for w in warnings
                    if w not in ("unreadable-source:" + path, "missing-source:" + path)
                ]
                snapshot["done"].append(path)
            snapshot["warnings"] = warnings
            checkpoint()
    except BudgetExpiredError:
        checkpoint()
        raise
    except (CollectorError, ValueError, KeyError, TypeError):
        # A source inspection failure must not reject an already reachable game.
        # Do not store credentials, response bodies, or exception messages.
        warnings.append("source-inspection-unavailable")
        status = "partial"
    if warnings:
        status = "partial"
    files = snapshot.get("files", {})
    readme_path = next(
        (
            p
            for p in files
            if p.lower().split("/")[-1]
            in ("readme", "readme.md", "readme.rst", "readme.txt")
        ),
        None,
    )
    readme = files[readme_path] if readme_path else inputs.get("readme", "")
    tags = classify(
        repo,
        readme,
        readme_path=readme_path or "$readme",
        files=files,
        revision=snapshot.get("revision"),
        readme_revision=snapshot.get("revision") if readme_path else None,
        observed_at=utc_iso(),
        source_status=status,
        warnings=warnings,
    )
    if tags["warnings"]:
        status = "partial"
        tags["sourceStatus"] = "partial"
    retryable = any(
        w == "source-inspection-unavailable"
        or w.startswith(("missing-source:", "unreadable-source:"))
        for w in tags["warnings"]
    )
    with store.db:
        store.db.execute(
            """INSERT INTO game_metadata(
                repo_id,inputs,source_key,snapshot,payload,
                version,status,checked_at,retry_after
            ) VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(repo_id) DO UPDATE SET
                inputs=excluded.inputs,
                source_key=excluded.source_key,
                snapshot=excluded.snapshot,
                payload=excluded.payload,
                version=excluded.version,
                status=excluded.status,
                checked_at=excluded.checked_at,
                retry_after=excluded.retry_after""",
            (
                row["id"],
                pack(inputs),
                source_key(repo),
                pack(snapshot),
                json_text(tags),
                TAG_VERSION,
                status,
                utc_iso(),
                utc_iso(time.time() + 86400) if retryable else None,
            ),
        )
    return True


def attribution_fingerprint(repo: dict) -> str:
    return hashlib.sha256(
        json_text(
            {
                "repo": repo["full_name"],
                "pushed_at": repo.get("pushed_at"),
                "scope": ATTRIBUTION_SCOPE,
            }
        ).encode()
    ).hexdigest()


def refresh_attribution_state(
    store: Store, identifier: str, config: dict, *, force_refresh: bool = False
):
    row = store.db.execute(
        "SELECT * FROM repositories WHERE id=?", (identifier,)
    ).fetchone()
    if row["site"] is None:
        return
    fingerprint = attribution_fingerprint(json.loads(row["payload"]))
    if (
        not force_refresh
        and row["attribution_status"] == "checked"
        and row["attribution_fingerprint"] == fingerprint
        and cache_fresh(
            row["attribution_checked_at"], config.get("attributionMaxAgeDays", 7)
        )
    ):
        return
    with store.db:
        store.db.execute(
            "UPDATE repositories SET attribution_status='pending' WHERE id=?",
            (identifier,),
        )


def step_attribution(store: Store, client: HttpClient) -> bool:
    row = store.next_attribution()
    if row is None:
        return False
    repo = json.loads(row["payload"])
    try:
        result = client.attribution(repo)
        status = "checked"
    except HttpError as error:
        if error.status not in (403, 404, 409, 410):
            raise
        result = {"agents": [], "agentEvidence": []}
        status = "unavailable"
    with store.db:
        store.db.execute(
            "UPDATE repositories SET attribution=?,attribution_status=?,"
            "attribution_checked_at=?,attribution_fingerprint=? WHERE id=?",
            (
                json_text(result),
                status,
                utc_iso(),
                attribution_fingerprint(repo),
                row["id"],
            ),
        )
    return True


def manifest_metadata(store: Store, config: dict) -> dict:
    store.apply_exclusions(config)
    complete = store.finish_if_complete()
    counts = store.counts()
    search_complete = (
        not counts["pendingPartitions"] and not counts["unresolvedPartitions"]
    )
    queries = search_queries(config)
    return {
        "schemaVersion": SCHEMA_VERSION,
        "query": config["baseQuery"],
        "searchQueries": queries,
        "terms": config["phrases"],
        "searchUrl": search_url(queries[0]),
        "generatedAt": utc_iso(),
        "scanStartedAt": store.get("startedAt"),
        "scanFinishedAt": store.get("finishedAt"),
        "matchedRepositories": counts["discoveredRepositories"]
        if search_complete
        else None,
        **counts,
        "complete": complete,
        "reportedMatchesByQuery": list(
            store.get("reportedMatchesByQuery", {}).values()
        ),
        "coverageNote": (
            "Search results change during collection. Previously admitted "
            "repositories remain eligible after gaining stars and are refreshed "
            "independently. Prior verified sites remain available while a refresh "
            "is incomplete; carriedForwardSites counts those not yet rechecked. "
            "Stars are last observed counts, not live values; starsCheckedAt is "
            "null when the observation time is unknown. HTML reachability and "
            "phrase signals do not prove playability."
        ),
        "attributionScope": ATTRIBUTION_SCOPE,
    }


def export(store: Store, config: dict, output: Path) -> dict:
    from export_catalog import export_catalog

    metadata = manifest_metadata(store, config)
    return export_catalog(store.sites(), metadata, output)


def step_collection(
    store: Store,
    client: HttpClient,
    config: dict,
    *,
    force_refresh: bool = False,
    force_refresh_before: str | None = None,
) -> bool:
    """Validate backlog first; reserve small slices for tags and further discovery.

    Persisting the turn keeps repeated short runs from starving any phase.
    Each successful site check also publishes cheap, declared metadata immediately.
    """
    turn = store.get("workTurn", 0)
    with store.db:
        store.put("workTurn", turn + 1)
    lanes = ("check",) * 8 + ("metadata", "discover", "stars", "attribution")
    actions = {
        "check": lambda: step_check(store, client, config, force_refresh=force_refresh),
        # Several REST requests a unit: these two stand down near the hourly
        # allowance so that it does not end a run the others could continue.
        "metadata": lambda: client.rest_to_spare() and step_metadata(store, client),
        "discover": lambda: step_partition(store, client, config),
        "stars": lambda: step_repository_refresh(
            store, client, config, force_refresh=force_refresh
        ),
        "attribution": lambda: (
            client.rest_to_spare() and step_attribution(store, client)
        ),
    }
    # Star counts come forty to a request, so they go before the tags.
    order = [
        lanes[turn % len(lanes)],
        "check",
        "stars",
        "metadata",
        "discover",
        "attribution",
    ]
    if config.get("sweep"):
        # The sweep replaces keyword discovery and README page checks.
        actions["sweep"] = lambda: step_sweep(
            store,
            client,
            config,
            force_refresh=force_refresh,
            refresh_before=force_refresh_before,
        )
        lanes = ("sweep",) * 8 + ("metadata", "stars", "attribution")
        order = [lanes[turn % len(lanes)], "sweep", "stars", "metadata", "attribution"]
    return any(actions[lane]() for lane in dict.fromkeys(order))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=Path(".cache/catalog.sqlite"))
    parser.add_argument("--output", type=Path, default=Path("site/data"))
    parser.add_argument("--config", type=Path, default=Path("config/search.json"))
    parser.add_argument(
        "--max-seconds",
        type=float,
        default=1200,
        help="Checkpoint before this runtime budget is exhausted",
    )
    parser.add_argument(
        "--refresh",
        action="store_true",
        help=(
            "Start a full new scan; reuse recent page checks "
            "and independently refresh admitted repositories"
        ),
    )
    parser.add_argument(
        "--force-refresh",
        action="store_true",
        help=(
            "Bypass freshness TTL caches and conditional HTTP validators "
            "when rechecking repositories and pages"
        ),
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Export existing SQLite state without network calls",
    )
    parser.add_argument(
        "--retry-unresolved",
        action="store_true",
        help="Retry unresolved one-second partitions from a previous run",
    )
    parser.add_argument(
        "--require-complete",
        action="store_true",
        help="Return exit code 2 if the exported scan is still partial",
    )
    args = parser.parse_args(argv)
    if args.max_seconds < 30:
        parser.error("--max-seconds must be at least 30")
    store = None
    config = None
    initialized = False
    exit_code = 0
    try:
        config = load_config(args.config)
        store = Store(args.state)
        store.start(
            config,
            refresh=args.refresh or args.force_refresh,
            export_only=args.export_only,
        )
        initialized = True
        store.apply_exclusions(config)
        if args.retry_unresolved:
            with store.db:
                store.db.execute(
                    "UPDATE partitions SET status='pending',page=1,seen_ids='[]',"
                    "items_json='[]',expected_count=NULL,reason=NULL "
                    "WHERE status='unresolved'"
                )
        if not args.export_only:
            client = HttpClient(
                Budget(args.max_seconds - 10),
                os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
            )
            force_refresh_before = utc_iso() if args.force_refresh else None
            last_report = time.monotonic()
            while True:
                client.budget.check()
                # Commit each unit of work before moving on. A killed Actions
                # runner never turns an unfinished page into a completed one.
                progressed = step_collection(
                    store,
                    client,
                    config,
                    force_refresh=args.force_refresh,
                    force_refresh_before=force_refresh_before,
                )
                if not progressed:
                    break
                if time.monotonic() - last_report >= 30:
                    print(
                        json_text(
                            {"progress": store.counts(), "httpStats": client.stats()}
                        ),
                        flush=True,
                    )
                    last_report = time.monotonic()
    except BudgetExpiredError as error:
        print(str(error), file=sys.stderr)
    except (CollectorError, sqlite3.Error, json.JSONDecodeError, OSError) as error:
        print(f"Collection paused: {error}", file=sys.stderr)
        exit_code = 1
    finally:
        if store is not None and initialized:
            try:
                manifest = export(store, config, args.output)
                print(
                    json_text(
                        {
                            "output": str(args.output),
                            "complete": manifest.get("complete"),
                            **store.counts(),
                        }
                    ),
                    flush=True,
                )
                if (
                    args.require_complete
                    and not manifest.get("complete")
                    and exit_code == 0
                ):
                    exit_code = 2
            except (OSError, ValueError, ImportError, sqlite3.Error) as error:
                print(f"Could not export the catalog: {error}", file=sys.stderr)
                exit_code = 1
            finally:
                store.db.close()
        elif store is not None:
            store.db.close()
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
