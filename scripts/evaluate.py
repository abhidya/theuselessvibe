#!/usr/bin/env python3
"""Run the page check over the labeled validation set; report precision and recall.

HTTP responses are recorded in SQLite on first use, so a second run (for example
`--code ../other-checkout/scripts`, to A/B two versions of the collector) sees
exactly the same READMEs and pages. Labels live in tests/validation/labels.json.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sqlite3
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError

ROOT = Path(__file__).resolve().parent.parent
MAX_BODY = 1024 * 1024 + 1


class Recorded(io.BytesIO):
    def __init__(self, code: int, headers: dict, body: bytes):
        super().__init__(body)
        self.code, self.headers = code, headers


class RecordingOpener:
    def __init__(self, path: Path | str, live):
        self.live = live
        self.db = sqlite3.connect(str(path))
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS http("
            "key TEXT PRIMARY KEY, code INTEGER, headers TEXT, body BLOB)"
        )

    def open(self, request, timeout: float = 20):
        key = request.full_url + " " + request.get_header("Accept", "")
        row = self.db.execute(
            "SELECT code,headers,body FROM http WHERE key=?", (key,)
        ).fetchone()
        if row is None:
            try:
                with self.live.open(request, timeout=timeout) as response:
                    found = response.code, response.headers, response.read(MAX_BODY)
            except HTTPError as error:
                found = error.code, error.headers, error.read(MAX_BODY)
            except (URLError, OSError):
                # A dead host is recorded as missing so every run sees the same miss.
                found = 404, {}, b""
            row = found[0], json.dumps(dict(found[1].items())), found[2]
            if row[0] not in (403, 429) and row[0] < 500:
                with self.db:
                    self.db.execute("INSERT INTO http VALUES(?,?,?,?)", (key, *row))
        return Recorded(row[0], json.loads(row[1]), row[2])


def score(items: list[dict], admitted: set[str], strata: dict) -> dict:
    """Population-weighted precision/recall; each stratum was sampled at random."""
    totals = dict.fromkeys(("tp", "fp", "fn"), 0.0)
    rows = {}
    for name, stratum in strata.items():
        members = [i for i in items if i["stratum"] == name]
        judged = [i for i in members if i["label"] in ("game", "not")]
        if not judged:
            continue
        tp = sum(i["label"] == "game" and i["id"] in admitted for i in judged)
        fp = sum(i["label"] == "not" and i["id"] in admitted for i in judged)
        fn = sum(i["label"] == "game" and i["id"] not in admitted for i in judged)
        rows[name] = {
            "judged": len(judged),
            "games": tp + fn,
            "admitted": tp + fp,
            "admittedGames": tp,
            "admittedClones": sum(
                i["label"] == "clone" and i["id"] in admitted for i in members
            ),
        }
        weight = stratum.get("population", 0) / len(members)
        totals["tp"] += tp * weight
        totals["fp"] += fp * weight
        totals["fn"] += fn * weight
    tp, fp, fn = totals["tp"], totals["fp"], totals["fn"]
    return {
        "precision": round(tp / (tp + fp), 3) if tp + fp else None,
        "recall": round(tp / (tp + fn), 3) if tp + fn else None,
        "strata": rows,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--code", type=Path, default=ROOT / "scripts")
    parser.add_argument(
        "--labels", type=Path, default=ROOT / "tests/validation/labels.json"
    )
    parser.add_argument(
        "--cache", type=Path, default=ROOT / ".cache/validation-http.sqlite"
    )
    parser.add_argument("--out", type=Path, help="Write per-repository decisions")
    args = parser.parse_args(argv)
    sys.path.insert(0, str(args.code.resolve()))
    import collect
    from http_client import Budget, HttpClient
    from store import Store

    data = json.loads(args.labels.read_text(encoding="utf-8"))
    config = collect.load_config(args.code.resolve().parent / "config/search.json")
    store = Store(":memory:")
    store.start(config)
    with store.db:
        for item in data["items"]:
            store.add_repository(item["repo"], 0)
    args.cache.parent.mkdir(parents=True, exist_ok=True)
    client = HttpClient(
        Budget(86400), os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    )
    client.opener = RecordingOpener(args.cache, client.opener)
    while collect.step_check(store, client, config):
        pass
    sites = {site["id"]: site for site in store.sites()}
    outcomes = dict(store.db.execute("SELECT id,outcome FROM repositories"))
    items = [dict(item, id=str(item["repo"]["id"])) for item in data["items"]]
    # Strata of one group share a candidate pool, so only they are weighed together.
    report = {}
    for group in dict.fromkeys(s["group"] for s in data["strata"].values()):
        strata = {k: v for k, v in data["strata"].items() if v["group"] == group}
        report[group] = {"all": score(items, set(sites), strata)}
        for half, name in enumerate(("tune", "holdout")):
            part = [i for i in items if int(i["id"]) % 2 == half]
            report[group][name] = score(part, set(sites), strata)
    print(json.dumps(report, indent=1))
    if args.out:
        args.out.write_text(
            json.dumps(
                {
                    i["id"]: {
                        "repo": i["repo"]["full_name"],
                        "stratum": i["stratum"],
                        "label": i["label"],
                        "outcome": outcomes.get(i["id"]),
                        "site": sites.get(i["id"]),
                    }
                    for i in items
                },
                indent=1,
            ),
            encoding="utf-8",
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
