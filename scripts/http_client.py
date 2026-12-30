"""Bounded HTTP client and time budget for GitHub API and Pages checks."""

from __future__ import annotations

import html
import json
import re
import threading
import time
import zlib
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from http.client import InvalidURL
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, unquote, urlencode, urljoin, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

PAGE_SIZE = 100
SEARCH_LIMIT = 1000
MAX_README_BYTES = 1024 * 1024
MAX_PAGE_BYTES = 256 * 1024
MAX_JSON_BYTES = 8 * 1024 * 1024
# Where a README usually is, in the order GitHub prefers. Any other spelling
# is found by the README endpoint, one request for that repository.
README_PATHS = (
    ".github/README.md",
    "README.md",
    "readme.md",
    "Readme.md",
)
# GitHub abandons a GraphQL query after 10 seconds, and spends about 0.1 s on
# each repository in it: 100 at once timed out. These take 3 to 4 seconds.
BATCH_REPOSITORIES = 40
BATCH_READMES = 20
# REST requests kept back for the single lookups a batch leaves out.
REST_RESERVE = 150
# Bounded global/per-host concurrency and politeness spacing for Pages hosts.
MAX_CONCURRENT_PAGES = 8
MAX_CONCURRENT_PER_HOST = 2
MIN_HOST_INTERVAL = 0.25
MAX_VALIDATOR_CHARS = 512
USER_AGENT = "TheUselessVibeCatalog/1.0 (+https://github.com/abhidya/theuselessvibe)"


@dataclass(frozen=True)
class PageResult:
    """Outcome of a conditional or unconditional HTML page fetch."""

    url: str
    body: str | None
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None


def _clean_validator(headers: dict, name: str) -> str | None:
    value = headers.get(name)
    if not isinstance(value, str):
        return None
    clean = value.strip()
    if (
        not clean
        or len(clean) > MAX_VALIDATOR_CHARS
        or any(ord(c) < 32 or ord(c) == 127 for c in clean)
    ):
        return None
    return clean


class CollectorError(Exception):
    """An actionable collection failure, without credentials in its message."""


class ResponseTooLargeError(CollectorError):
    """A single resource exceeds its configured acquisition budget."""


class BudgetExpiredError(CollectorError):
    """Pause safely; the next invocation resumes from the database."""


class HttpError(CollectorError):
    def __init__(self, status: int, message: str = "Remote HTTP request failed"):
        super().__init__(f"{message} (HTTP {status})")
        self.status = status


def search_page_error(
    result: dict, page: int, expected: int | None, seen: set[str]
) -> str | None:
    """Record IDs for a consistent page, or explain why the range must split."""
    count, items = result.get("total_count"), result.get("items")
    if (
        not isinstance(count, int)
        or isinstance(count, bool)
        or count < 0
        or not isinstance(items, list)
    ):
        raise CollectorError("GitHub search returned malformed pagination metadata")
    if result.get("incomplete_results") is not False:
        return "GitHub returned incomplete_results"
    if count > SEARCH_LIMIT:
        return "Search exceeds GitHub's 1,000-result window"
    if expected is not None and expected != count:
        return "Search count changed during pagination"
    ids = {str(r["id"]) for r in items if isinstance(r, dict) and r.get("id")}
    if len(ids) != len(items) or seen.intersection(ids):
        return "Missing or repeated IDs during pagination"
    offset = PAGE_SIZE * (page - 1)
    if len(items) != min(PAGE_SIZE, max(0, count - offset)):
        return "Search page length did not match its reported total"
    if len(seen) != offset:
        return "Unique repository count did not match reported total"
    seen.update(ids)
    return None


def request_url(value: str) -> str:
    """Encode an IRI for urllib without decoding escaped path separators.

    Host/path ownership is checked separately before every network request.
    See urllib.parse.quote; raw Unicode cannot be sent in an HTTP request line.
    """
    if (
        not isinstance(value, str)
        or any(ord(c) < 32 or ord(c) == 127 for c in value)
        or "\\" in value
    ):
        raise ValueError("Invalid URL characters")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
    ):
        raise ValueError("Expected an HTTPS URL without credentials")
    if parsed.port not in (None, 443):
        raise ValueError("Unexpected port")
    # Current allowed origins are ASCII GitHub hosts. Do not reinterpret a
    # Unicode/lookalike hostname or silently drop malformed authority data.
    parsed.netloc.encode("ascii")
    path = quote(parsed.path or "/", safe="/%:@!$&'()*+,;=-._~")
    query = quote(parsed.query, safe="/%?:@!$&'()*+,;=-._~")
    return urlunsplit(("https", parsed.hostname, path, query, ""))


def owned_pages_url(raw: str, repo: dict) -> str | None:
    """Accept actual, explicit HTTPS URLs for this repository's own Pages path."""
    if not isinstance(raw, str) or len(raw) > 4096:
        return None
    value = html.unescape(raw.strip())
    if any(ord(char) < 32 or ord(char) == 127 for char in value) or "\\" in value:
        return None
    owner = str((repo.get("owner") or {}).get("login") or "")
    name = str(repo.get("name") or "")
    if not owner or not name:
        return None
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme.lower() != "https"
            or parsed.hostname != f"{owner.lower()}.github.io"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
        ):
            return None
        path = parsed.path or "/"
        # Disallow encoded separators/traversal before doing ownership checks.
        decoded = path
        for _ in range(3):
            next_decoded = unquote(decoded)
            if next_decoded == decoded:
                break
            decoded = next_decoded
        if "\\" in decoded or any(part in (".", "..") for part in decoded.split("/")):
            return None
        if re.search(r"%(?:2f|5c)", path, re.IGNORECASE):
            return None
        segments = [part for part in decoded.split("/") if part]
        if name.casefold() == f"{owner}.github.io".casefold():
            # A user-site README can list many other projects on the same host.
            if segments and segments not in (["index.html"], ["index.htm"]):
                return None
        elif not segments or segments[0].casefold() != name.casefold():
            return None
        return request_url(
            urlunsplit(("https", parsed.hostname, path, parsed.query, ""))
        )
    except (ValueError, UnicodeError):
        return None


def public_host(host: str | None) -> bool:
    """A DNS name with an alphabetic TLD: never an address literal or local name."""
    return bool(
        host
        and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z][a-z0-9-]+", host)
        and not host.endswith((".local", ".internal", ".localhost"))
    )


class VisibleText(HTMLParser):
    OMIT = frozenset(("script", "style", "head", "template", "noscript", "svg"))

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.hidden_depth = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in self.OMIT:
            self.hidden_depth += 1

    def handle_endtag(self, tag):
        if tag in self.OMIT and self.hidden_depth:
            self.hidden_depth -= 1

    def handle_data(self, data):
        if not self.hidden_depth:
            self.parts.append(data)


def visible_text(body: str) -> str:
    parser = VisibleText()
    parser.feed(body)
    return " ".join(" ".join(parser.parts).split())


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None


class Budget:
    def __init__(self, seconds: float, *, clock=time.monotonic, sleep=time.sleep):
        self.clock, self.sleep = clock, sleep
        self.deadline = clock() + seconds

    def check(self, minimum: float = 1) -> None:
        if self.deadline - self.clock() < minimum:
            raise BudgetExpiredError(
                "Time budget reached; collection will resume next run"
            )

    def wait(self, seconds: float) -> None:
        if seconds <= 0:
            return
        self.check(seconds + 1)
        until = self.clock() + seconds
        while until > self.clock():
            self.sleep(min(30, until - self.clock()))


def _decode_gzip_prefix(raw: bytes, limit: int) -> bytes:
    """Decode up to `limit` bytes of a gzip error body, ignoring truncation."""
    try:
        return zlib.decompressobj(16 + zlib.MAX_WBITS).decompress(raw, limit)
    except zlib.error:
        return b""


def _read_response(
    response, headers: dict, limit: int, budget: Budget, *, resource: str | None = None
) -> bytes:
    """Read a response body with bounded raw and decompressed byte budgets."""
    encoding = headers.get("content-encoding", "").strip().lower()
    read_chunk = getattr(response, "read1", response.read)
    if encoding in ("", "identity"):
        chunks, received = [], 0
        while received <= limit:
            budget.check()
            chunk = read_chunk(min(16384, limit + 1 - received))
            if not chunk:
                break
            chunks.append(chunk)
            received += len(chunk)
        body = b"".join(chunks)
        if len(body) > limit and resource:
            raise ResponseTooLargeError(
                "GitHub response exceeded the configured size limit"
            )
        return body[:limit]
    if encoding not in ("gzip", "x-gzip"):
        raise CollectorError(f"Unsupported content encoding ({encoding})")
    raw_limit = limit + 65536
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    decoded_chunks, decoded_len, raw_received = [], 0, 0
    while decoded_len <= limit:
        budget.check()
        if raw_received >= raw_limit:
            if resource:
                raise ResponseTooLargeError(
                    "GitHub response exceeded the configured size limit"
                )
            break
        chunk = read_chunk(min(16384, raw_limit - raw_received))
        if not chunk:
            break
        raw_received += len(chunk)
        try:
            data = decompressor.decompress(chunk, limit + 1 - decoded_len)
        except zlib.error as error:
            raise CollectorError("Malformed gzip response") from error
        if data:
            decoded_chunks.append(data)
            decoded_len += len(data)
        if decompressor.unconsumed_tail:
            decoded_len = limit + 1
            break
    if raw_received == 0:
        return b""
    if decoded_len <= limit:
        try:
            tail = decompressor.flush()
        except zlib.error as error:
            raise CollectorError("Malformed gzip response") from error
        if tail:
            decoded_chunks.append(tail)
            decoded_len += len(tail)
        if decoded_len <= limit and not decompressor.eof:
            raise CollectorError("Incomplete gzip response")
    if decoded_len > limit and resource:
        raise ResponseTooLargeError(
            "GitHub response exceeded the configured size limit"
        )
    return b"".join(decoded_chunks)[:limit]


class HttpClient:
    def __init__(
        self,
        budget: Budget,
        token: str | None = None,
        timeout: float = 20,
        *,
        max_concurrent_pages: int = MAX_CONCURRENT_PAGES,
        max_per_host: int = MAX_CONCURRENT_PER_HOST,
        min_host_interval: float = MIN_HOST_INTERVAL,
    ):
        self.budget, self.token, self.timeout = budget, token, timeout
        self.opener = build_opener(NoRedirect())
        self.max_per_host = max(1, max_per_host)
        self.min_host_interval = max(0.0, min_host_interval)
        self._lock = threading.Lock()
        self._global_page_sem = threading.Semaphore(max(1, max_concurrent_pages))
        self._host_active: dict[str, tuple[threading.Semaphore, int]] = {}
        self.host_not_before: dict[str, float] = {}
        self.host_last_request: dict[str, float] = {}
        self.next_search = 0.0
        self.not_before: dict[str, float] = {}
        self.remaining: dict[str, int] = {}
        self._stats = {"requests": 0, "notModified": 0, "rateLimited": 0}
        # Answers fetched ahead of the unit of work that will use them.
        self.asked: set[tuple[bool, str]] = set()
        self.batched: dict[tuple[bool, str], dict] = {}
        self.ahead: dict[str, tuple[tuple[str | None, str | None], Future]] = {}
        self.pool = ThreadPoolExecutor(max(1, max_concurrent_pages))

    def stats(self) -> dict[str, int]:
        with self._lock:
            return dict(self._stats)

    def _prune_host_state_locked(self, now: float) -> None:
        if len(self.host_last_request) > 4096:
            cutoff = now - max(60.0, self.min_host_interval * 4)
            self.host_last_request = {
                host: ts for host, ts in self.host_last_request.items() if ts > cutoff
            }
        if len(self.host_not_before) > 4096:
            self.host_not_before = {
                host: ts for host, ts in self.host_not_before.items() if ts > now
            }

    def _reserve_host_slot(self, host: str) -> float:
        with self._lock:
            now = self.budget.clock()
            self._prune_host_state_locked(now)
            last = self.host_last_request.get(host)
            earliest = max(
                now,
                self.host_not_before.get(host, 0.0),
                (last + self.min_host_interval) if last is not None else now,
            )
            self.host_last_request[host] = earliest
            return earliest - now

    def _acquire_host(self, host: str) -> threading.Semaphore:
        with self._lock:
            sem, count = self._host_active.get(host, (None, 0))
            if sem is None:
                sem = threading.Semaphore(self.max_per_host)
            self._host_active[host] = (sem, count + 1)
        sem.acquire()
        return sem

    def _release_host(self, host: str, sem: threading.Semaphore) -> None:
        sem.release()
        with self._lock:
            entry = self._host_active.get(host)
            if entry is not None:
                current_sem, count = entry
                if count <= 1:
                    self._host_active.pop(host, None)
                else:
                    self._host_active[host] = (current_sem, count - 1)

    def _request_with_status(
        self,
        url: str,
        *,
        headers: dict,
        allowed: Callable[[str], bool],
        limit: int,
        resource: str | None = None,
        data: bytes | None = None,
        if_none_match: str | None = None,
        if_modified_since: str | None = None,
        allow_not_modified: bool = False,
        throttle_host: bool = False,
    ) -> tuple[int, bytes, dict, str]:
        for attempt in range(4):
            self.budget.check(self.timeout + 1)
            if resource:
                with self._lock:
                    wait_res = self.not_before.get(resource, 0) - time.time()
                self.budget.wait(wait_res)
            if resource == "search":
                with self._lock:
                    now_mono = self.budget.clock()
                    wait_search = self.next_search - now_mono
                    slot = max(now_mono, self.next_search)
                    self.next_search = slot + (2.1 if self.token else 6.1)
                self.budget.wait(wait_search)
            target = url
            retry_wait: float | None = None
            try:
                for hop in range(6):
                    self.budget.check(self.timeout + 1)
                    try:
                        target = request_url(target)
                    except (ValueError, UnicodeError) as error:
                        raise HttpError(400, "Malformed URL") from error
                    if not allowed(target):
                        raise HttpError(
                            400, "URL or redirect is outside the permitted host/path"
                        )
                    host = (urlsplit(target).hostname or "").lower()
                    request_headers = {"Accept-Encoding": "gzip", **headers}
                    # Send validators only on the initial requested URI; never
                    # forward them across redirects (even same-host path changes).
                    if hop == 0:
                        if if_none_match:
                            request_headers["If-None-Match"] = if_none_match
                        if if_modified_since:
                            request_headers["If-Modified-Since"] = if_modified_since
                    request = Request(target, data=data, headers=request_headers)
                    host_sem = None
                    global_acquired = False
                    if throttle_host and host:
                        # Acquire per-host slot first, then reserve/wait for the
                        # host slot (re-checking host_not_before after queuing)
                        # before taking a global slot so busy/backoff hosts never
                        # starve unrelated hosts or bypass Retry-After.
                        host_sem = self._acquire_host(host)
                        try:
                            self.budget.wait(self._reserve_host_slot(host))
                            self._global_page_sem.acquire()
                            global_acquired = True
                        except BaseException:
                            if global_acquired:
                                self._global_page_sem.release()
                            self._release_host(host, host_sem)
                            raise
                    try:
                        with self._lock:
                            self._stats["requests"] += 1
                        try:
                            response = self.opener.open(request, timeout=self.timeout)
                        except HTTPError as error:
                            response = error
                        except (InvalidURL, UnicodeError, ValueError) as error:
                            raise HttpError(400, "Malformed URL") from error
                        with response:
                            status = response.code
                            response_headers = {
                                key.lower(): value
                                for key, value in response.headers.items()
                            }
                            left = response_headers.get("x-ratelimit-remaining", "")
                            if resource and left.isdigit():
                                with self._lock:
                                    self.remaining[resource] = int(left)
                            if (
                                resource
                                and response_headers.get("x-ratelimit-remaining") == "0"
                            ):
                                reset_at = (
                                    float(
                                        response_headers.get(
                                            "x-ratelimit-reset", time.time() + 60
                                        )
                                    )
                                    + 1
                                )
                                with self._lock:
                                    self.not_before[resource] = reset_at
                            if status == 304 and allow_not_modified:
                                with self._lock:
                                    self._stats["notModified"] += 1
                                return 304, b"", response_headers, target
                            if status in (301, 302, 303, 307, 308):
                                location = response_headers.get("location")
                                if not location:
                                    raise HttpError(
                                        status, "Redirect has no destination"
                                    )
                                target = urljoin(target, location)
                                continue
                            rate_message = ""
                            if resource and status == 403:
                                rate_raw = response.read(8192)
                                if response_headers.get(
                                    "content-encoding", ""
                                ).strip().lower() in ("gzip", "x-gzip"):
                                    rate_raw = _decode_gzip_prefix(rate_raw, 8192)
                                rate_message = rate_raw.decode(
                                    "utf-8", errors="replace"
                                ).lower()
                            if "repository access blocked" in rate_message:
                                # GitHub's answer for a repository it took down. That
                                # is this repository's state, like 451, not a broken
                                # token, and must not pause the whole collection.
                                raise HttpError(451, "Repository access blocked")
                            if status == 429 or (
                                resource
                                and status == 403
                                and (
                                    "retry-after" in response_headers
                                    or response_headers.get("x-ratelimit-remaining")
                                    == "0"
                                    or "rate limit" in rate_message
                                    or "abuse detection" in rate_message
                                )
                            ):
                                delay = retry_delay(response_headers)
                                with self._lock:
                                    self._stats["rateLimited"] += 1
                                    if resource:
                                        self.not_before[resource] = time.time() + delay
                                    elif throttle_host and host:
                                        backoff_until = self.budget.clock() + delay
                                        self.host_not_before[host] = max(
                                            self.host_not_before.get(host, 0.0),
                                            backoff_until,
                                        )
                                if attempt < 3:
                                    retry_wait = delay
                                break
                            if status >= 500 and attempt < 3:
                                retry_wait = 2 ** (attempt + 1)
                                break
                            if not 200 <= status < 300:
                                raise HttpError(status)
                            body = _read_response(
                                response,
                                response_headers,
                                limit,
                                self.budget,
                                resource=resource,
                            )
                            return status, body, response_headers, target
                    finally:
                        if host_sem is not None:
                            if global_acquired:
                                self._global_page_sem.release()
                            self._release_host(host, host_sem)
                else:
                    raise HttpError(400, "Too many redirects")
                # Sleep only after closing response and releasing both semaphores.
                if retry_wait is not None:
                    self.budget.wait(retry_wait)
            except (URLError, TimeoutError, OSError) as error:
                if attempt == 3:
                    raise CollectorError(
                        f"Network request failed ({type(error).__name__})"
                    ) from None
                self.budget.wait(2 ** (attempt + 1))
        raise CollectorError(
            "Remote request remained rate limited or unavailable after retries"
        )

    def _request(
        self,
        url: str,
        *,
        headers: dict,
        allowed: Callable[[str], bool],
        limit: int,
        resource: str | None = None,
        data: bytes | None = None,
    ) -> tuple[bytes, dict, str]:
        _, body, response_headers, target = self._request_with_status(
            url,
            headers=headers,
            allowed=allowed,
            limit=limit,
            resource=resource,
            data=data,
        )
        return body, response_headers, target

    def _github_request(
        self,
        path: str,
        params: dict | None = None,
        *,
        raw: bool = False,
        query: str | None = None,
        if_none_match: str | None = None,
        if_modified_since: str | None = None,
        allow_not_modified: bool = False,
    ) -> tuple[int, bytes, dict]:
        resource = "search" if path.startswith("/search/") else "core"
        if query:
            resource = "graphql"
        url = "https://api.github.com" + path
        if params:
            url += "?" + urlencode(params)
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/vnd.github.raw+json"
            if raw
            else "application/vnd.github+json",
            "X-GitHub-Api-Version": "2026-03-10",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if query:
            headers["Content-Type"] = "application/json"

        def allowed(candidate):
            parsed = urlsplit(candidate)
            return (
                parsed.scheme == "https"
                and parsed.hostname == "api.github.com"
                and parsed.username is None
                and parsed.port in (None, 443)
            )

        status, body, response_headers, _ = self._request_with_status(
            url,
            headers=headers,
            allowed=allowed,
            limit=MAX_README_BYTES if raw else MAX_JSON_BYTES,
            resource=resource,
            data=json.dumps({"query": query}).encode() if query else None,
            if_none_match=if_none_match,
            if_modified_since=if_modified_since,
            allow_not_modified=allow_not_modified,
        )
        return status, body, response_headers

    def github(
        self,
        path: str,
        params: dict | None = None,
        *,
        raw: bool = False,
        query: str | None = None,
    ) -> Any:
        _, body, _ = self._github_request(path, params, raw=raw, query=query)
        return body.decode("utf-8", errors="replace") if raw else json.loads(body)

    def github_conditional(
        self,
        path: str,
        params: dict | None = None,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> tuple[bool, Any, str | None, str | None]:
        """GET a GitHub REST JSON endpoint with optional HTTP validators.

        Returns (not_modified, data, etag, last_modified). A 304 response skips
        JSON decoding and preserves the prior validator if no new one is sent.
        """
        status, body, response_headers = self._github_request(
            path,
            params,
            if_none_match=etag,
            if_modified_since=last_modified,
            allow_not_modified=bool(etag or last_modified),
        )
        new_etag = _clean_validator(response_headers, "etag")
        new_last_modified = _clean_validator(response_headers, "last-modified")
        if status == 304:
            return True, None, new_etag or etag, new_last_modified or last_modified
        return False, json.loads(body), new_etag, new_last_modified

    def repositories(self, repos: list[dict], *, readme: bool = False) -> dict:
        """Many repositories in one GraphQL request.

        Returns {id: repository worded as the REST API words it}, or with
        `readme`, {id: {"readme": text}}: GitHub spends longer on every field,
        and a page check needs only the README. Whatever is renamed, removed,
        blocked or has no usual README is left out, to be requested singly
        where each failure already has its meaning.
        """
        fields = (
            "databaseId name nameWithOwner owner{login} description homepageUrl "
            "stargazerCount isFork isPrivate createdAt updatedAt pushedAt "
            "licenseInfo{id key name spdxId} primaryLanguage{name} "
            "defaultBranchRef{name} repositoryTopics(first:20){nodes{topic{name}}}"
        )
        if readme:
            fields = "databaseId" + "".join(
                f" f{index}: object(expression:{json.dumps('HEAD:' + path)})"
                "{... on Blob{text isTruncated byteSize}}"
                for index, path in enumerate(README_PATHS)
            )
        query = "".join(
            f"r{index}: repository(owner:{json.dumps(repo['owner']['login'])},"
            f"name:{json.dumps(repo['name'])}){{{fields}}} "
            for index, repo in enumerate(repos)
        )
        answer = self.github("/graphql", query=f"query{{{query}}}").get("data") or {}
        found = {}
        for index, old in enumerate(repos):
            node = answer.get(f"r{index}")
            if not node or str(node["databaseId"]) != str(old["id"]):
                continue
            if readme:
                blob = next(
                    filter(None, (node.get(f"f{i}") for i in range(len(README_PATHS)))),
                    None,
                )
                if (
                    blob
                    and blob["text"] is not None
                    and not blob["isTruncated"]
                    and blob["byteSize"] <= MAX_README_BYTES
                ):
                    found[str(old["id"])] = {"readme": blob["text"]}
                continue
            license = node["licenseInfo"]
            if license and license["spdxId"] == (old.get("license") or {}).get(
                "spdx_id"
            ):
                # REST words this object differently; an unchanged licence must
                # not look like a change that redoes the page check.
                license = old["license"]
            elif license:
                license = {
                    "key": license["key"],
                    "name": license["name"],
                    "spdx_id": license["spdxId"],
                    "node_id": license["id"],
                }
            found[str(old["id"])] = {
                "id": node["databaseId"],
                "name": node["name"],
                "full_name": node["nameWithOwner"],
                "owner": {"login": node["owner"]["login"]},
                "description": node["description"],
                "homepage": node["homepageUrl"],
                "stargazers_count": node["stargazerCount"],
                "fork": node["isFork"],
                "private": node["isPrivate"],
                "license": license,
                "created_at": node["createdAt"],
                "updated_at": node["updatedAt"],
                "pushed_at": node["pushedAt"],
                # GraphQL does not report Pages; a page check finds it switched off.
                "has_pages": old.get("has_pages"),
                # REST lists topics in alphabetical order.
                "topics": sorted(
                    topic["topic"]["name"]
                    for topic in node["repositoryTopics"]["nodes"]
                ),
                "language": (node["primaryLanguage"] or {}).get("name"),
                "default_branch": (node["defaultBranchRef"] or {}).get("name"),
            }
        return found

    def batch(
        self,
        identifier: str,
        upcoming: Callable[[], list[dict]],
        *,
        readme: bool = False,
        each: Callable[[dict, dict], None] | None = None,
    ) -> dict | None:
        """One repository's answer from a request shared with those queued behind it.

        The first time a repository that was not yet asked for comes up, it and
        `upcoming()` go out together. Each is asked this way once, so what a
        batch leaves out is requested singly by the caller and never batched
        again in this run.
        """
        key = (readme, str(identifier))
        if key not in self.asked and self.token:
            repos = upcoming()
            self.asked.add(key)
            if readme:
                # Pages started for the batch before this one and never needed.
                with self._lock:
                    pending = list(self.ahead.values())
                    self.ahead.clear()
                for _, unused in pending:
                    unused.cancel()
            self.asked.update((readme, str(repo["id"])) for repo in repos)
            try:
                found = self.repositories(repos, readme=readme)
            except BudgetExpiredError:
                raise
            except (CollectorError, ValueError, KeyError, TypeError):
                found = {}
            by_id = {str(repo["id"]): repo for repo in repos}
            for name, answer in found.items():
                self.batched[readme, name] = answer
                if each:
                    each(by_id[name], answer)
        return self.batched.pop(key, None)

    def held(self, row, *, readme: bool = False) -> bool:
        """Whether a batch already answered for this queued repository."""
        return row is not None and (readme, str(row["id"])) in self.batched

    def rest_to_spare(self) -> bool:
        """Whether work that takes several REST requests a unit may go on.

        GitHub allows a workflow 1,000 REST requests an hour. The work that
        needs almost none (page checks, star counts) carries on past that.
        """
        with self._lock:
            return self.remaining.get("core", REST_RESERVE + 1) > REST_RESERVE

    def search(self, query: str, page: int) -> dict:
        return self.github(
            "/search/repositories",
            {
                "q": query,
                "sort": "updated",
                "order": "desc",
                "per_page": PAGE_SIZE,
                "page": page,
            },
        )

    def readme(self, repo: dict) -> str:
        path = "/repos/" + quote(repo["full_name"], safe="/") + "/readme"
        try:
            return self.github(path, raw=True)
        except HttpError as error:
            if error.status in (404, 410):
                return ""
            raise

    def page_ahead(
        self,
        url: str,
        repo: dict,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        """Start fetching a page that an upcoming check will ask for."""
        if type(self)._page is not HttpClient._page:

            def runner():
                fetched = self._page(url, repo)
                return (
                    PageResult(url=fetched[0], body=fetched[1])
                    if fetched is not None
                    else None
                )

            future = self.pool.submit(runner)
        else:
            future = self.pool.submit(
                self._fetch_page, url, repo, etag=etag, last_modified=last_modified
            )
        with self._lock:
            self.ahead[url] = ((etag, last_modified), future)

    def fetch_page(
        self,
        url: str,
        repo: dict,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> PageResult | None:
        """Fetch an owned Pages URL with optional conditional validators."""
        with self._lock:
            entry = self.ahead.pop(url, None)
        if entry is not None:
            validators, started = entry
            if validators == (etag, last_modified):
                return started.result()
            started.cancel()
        return self._fetch_page(url, repo, etag=etag, last_modified=last_modified)

    def page(self, url: str, repo: dict) -> tuple[str, str] | None:
        with self._lock:
            entry = self.ahead.pop(url, None)
        if entry is not None:
            _, started = entry
            result = started.result()
            if (
                result is not None
                and not result.not_modified
                and result.body is not None
            ):
                return result.url, result.body
            if result is None:
                return None
            # Prefetch returned 304 for conditional headers, but caller needs a body.
            fresh = self._fetch_page(url, repo)
            return (
                (fresh.url, fresh.body)
                if fresh is not None and fresh.body is not None
                else None
            )
        return self._page(url, repo)

    def _page(self, url: str, repo: dict) -> tuple[str, str] | None:
        """Fetch an owned Pages URL; return (owned URL, raw HTML)."""
        result = self._fetch_page(url, repo)
        return (
            (result.url, result.body)
            if result is not None and result.body is not None
            else None
        )

    def _fetch_page(
        self,
        url: str,
        repo: dict,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> PageResult | None:
        """Fetch an owned Pages URL with optional ETag/Last-Modified validation."""
        owned_hops = []

        def allowed(candidate):
            # A Pages custom domain is reached by redirect from the owned URL.
            # request_url() already required HTTPS, so an http-only domain (which
            # the catalog's iframe could not load) still fails here.
            # Another github.io path is someone else's project, never a redirect
            # target GitHub issues for this repository.
            owned_hops.append(owned_pages_url(candidate, repo) is not None)
            host = urlsplit(candidate).hostname or ""
            return owned_hops[-1] or (
                owned_hops[0] and public_host(host) and not host.endswith(".github.io")
            )

        try:
            status, body, headers, final_url = self._request_with_status(
                url,
                headers={
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml",
                },
                allowed=allowed,
                limit=MAX_PAGE_BYTES,
                if_none_match=etag,
                if_modified_since=last_modified,
                allow_not_modified=bool(etag or last_modified),
                throttle_host=True,
            )
        except BudgetExpiredError:
            raise
        except CollectorError:
            return None
        resolved_url = owned_pages_url(final_url, repo) or owned_pages_url(url, repo)
        if not resolved_url:
            return None
        new_etag = _clean_validator(headers, "etag")
        new_last_modified = _clean_validator(headers, "last-modified")
        if status == 304:
            return PageResult(
                url=resolved_url,
                body=None,
                not_modified=True,
                etag=new_etag or etag,
                last_modified=new_last_modified or last_modified,
            )
        mime = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if mime not in ("text/html", "application/xhtml+xml") or not body.strip():
            return None
        # The catalog links the owned URL; the browser follows the same redirect.
        return PageResult(
            url=resolved_url,
            body=body.decode("utf-8", errors="replace"),
            not_modified=False,
            etag=new_etag,
            last_modified=new_last_modified,
        )

    def attribution(self, repo: dict) -> dict:
        from attribution import detect_attribution

        prefix = "/repos/" + quote(repo["full_name"], safe="/")
        commits = self.github(prefix + "/commits", {"per_page": 30})
        pulls = self.github(
            prefix + "/issues",
            {"state": "all", "sort": "created", "direction": "desc", "per_page": 100},
        )
        return detect_attribution(commits, pulls)


def retry_delay(headers: dict) -> float:
    retry = headers.get("retry-after")
    if retry:
        try:
            return max(1, float(retry))
        except ValueError:
            try:
                return max(1, parsedate_to_datetime(retry).timestamp() - time.time())
            except (ValueError, TypeError):
                pass
    if headers.get("x-ratelimit-remaining") == "0":
        try:
            return max(1, float(headers["x-ratelimit-reset"]) - time.time() + 1)
        except (KeyError, ValueError):
            pass
    return 60
