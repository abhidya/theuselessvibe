"""Enrich a staged Pages export. Never read or write the collector database."""

import json
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from export_catalog import export_catalog

SEED = Path(__file__).resolve().parents[1] / "config/activity.json"
CACHE = Path(".cache/activity.json")


def _parse_ts(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def observations(seed=SEED, cache=CACHE):
    source = json.loads(seed.read_text())
    result = {
        key: [source["checkedBy"], *pair]
        for key, pair in source["repositories"].items()
        if pair
    }
    if cache.is_file():
        for key, item in json.loads(cache.read_text()).items():
            if not (isinstance(item, list) and len(item) in (3, 4)):
                continue
            observed = _parse_ts(item[3] if len(item) == 4 else item[0])
            if observed is None:
                continue
            if key not in result:
                result[key] = item
                continue
            seed_ts = _parse_ts(result[key][0])
            if item[2] is not None and (seed_ts is None or observed >= seed_ts):
                result[key] = item
    return result


def query(repos):
    fields = []
    for i, row in enumerate(repos):
        owner, name = row["repo"].split("/")
        fields.append(
            f"r{i}:repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
            "{databaseId isPrivate stargazerCount defaultBranchRef"
            "{target{...on Commit{history(first:0){totalCount}}}}}"
        )
    response = subprocess.run(
        ["gh", "api", "graphql", "--input", "-"],
        capture_output=True,
        text=True,
        timeout=35,
        check=False,
        input=json.dumps({"query": "query {" + " ".join(fields) + "}"}),
    )
    # A missing public repository can return partial data alongside GraphQL errors.
    data = json.loads(response.stdout).get("data")
    if not data:
        raise ValueError("GitHub did not return repository data")
    result = {}
    for i, row in enumerate(repos):
        repo = data.get(f"r{i}")
        if (
            not repo
            or repo.get("isPrivate") is not False
            or str(repo.get("databaseId")) != row["id"]
        ):
            continue
        target = (repo.get("defaultBranchRef") or {}).get("target") or {}
        count = target.get("history", {}).get("totalCount")
        stars = repo.get("stargazerCount")
        if type(count) is int and count >= 0 and type(stars) is int and stars >= 0:
            result[row["id"]] = [stars, count]
    return result


def refresh(index, cache=CACHE):
    values = observations(cache=cache)
    # New games first, then rotate through stale and unavailable observations.
    pending = sorted(index, key=lambda row: values.get(row["id"], [""])[0])

    checked = datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
    for offset in range(0, min(len(pending), 480), 40):
        batch = pending[offset : offset + 40]
        try:
            updates = query(batch)
        except (OSError, subprocess.TimeoutExpired, ValueError):
            print("Activity refresh paused. Retaining existing observations.")
            break
        for row in batch:
            key = row["id"]
            if key in updates:
                values[key] = [checked, *updates[key]]
            elif key not in values or values[key][1] is None:
                values[key] = [checked, None, None]
            else:
                # Preserve the original observation date and rotate failed attempts.
                previous = values[key]
                observed = previous[3] if len(previous) == 4 else previous[0]
                values[key] = [checked, *previous[1:3], observed]
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(values, separators=(",", ":")))


def prepare(directory, values, destination):
    def read(root, key):
        path = (root / key).resolve()
        if not path.is_relative_to(root.resolve()):
            raise ValueError("Invalid catalog file")
        return json.loads(path.read_text())

    manifest = read(directory, "manifest.json")
    sites = [
        site for shard in manifest["shards"] for site in read(directory, shard["key"])
    ]
    ids = {site["id"] for site in sites}
    if len(ids) != manifest["eligibleSites"] or len(ids) != len(sites):
        raise ValueError("Incomplete input catalog")
    for site in sites:
        item = values.get(site["id"])
        site.setdefault("commits", None)
        if not item or item[2] is None:
            continue
        checked = item[3] if len(item) == 4 else item[0]
        site["commits"] = item[2]
        site["commitsCheckedAt"] = checked
        if not site.get("starsCheckedAt") or checked >= site["starsCheckedAt"]:
            site.update(stars=item[1], starsCheckedAt=checked)
    result = export_catalog(sites, manifest, destination, activity=True)
    if {entry["id"] for entry in read(destination, result["indexKey"])} != ids:
        raise ValueError("Ranked export changed the collected repository IDs")
    print(
        f"Preserved {len(ids)} games, "
        f"{len(result['defaultIndices'])} in the default view."
    )


if __name__ == "__main__":
    root = Path(sys.argv[1])
    if "--refresh" in sys.argv:
        generation = json.loads((root / "manifest.json").read_text())["generation"]
        if not re.fullmatch("[a-f0-9]{20}", generation):
            raise ValueError("Expected an immutable export")
        refresh(json.loads((root / generation / "index.json").read_text()))
    else:
        prepare(root, observations(), Path(sys.argv[2]))
