"""Verify the Pages ranking independently of scan state and the network."""

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import activity
from check_export import check
from export_catalog import export_catalog
from test_export_catalog import metadata, site


class ActivityTests(unittest.TestCase):
    def test_ranking_is_lossless_and_observations_do_not_overwrite_newer_stars(self):
        with tempfile.TemporaryDirectory() as temp:
            source, output = Path(temp) / "input", Path(temp) / "bundle"
            sites = [site(i) for i in range(8)]
            sites[6].update(stars=5, starsCheckedAt="2026-11-10T00:00:00Z")
            manifest = export_catalog(sites, metadata(), source)
            observed = "2026-11-07T00:00:00Z"
            counts = [
                (0, 1000),
                (1, 1000),
                (2, 9999),
                (0, 1001),
                (1, 999),
                (0, 0),
                (1, 1000),
            ]
            values = {str(i): [observed, *pair] for i, pair in enumerate(counts)}
            activity.prepare(source, values, output)
            check(output)
            self.assertEqual(
                manifest, json.loads((source / "manifest.json").read_text())
            )
            published = json.loads((output / "manifest.json").read_text())
            rows = json.loads((output / published["indexKey"]).read_text())
            self.assertEqual([row["id"] for row in rows], list("23610457"))
            self.assertEqual(
                [rows[i]["id"] for i in published["defaultIndices"]], list("310")
            )
            self.assertIsNone(rows[-1]["commits"])
            self.assertEqual(rows[2]["stars"], 5)

    def test_partial_and_failed_activity_refresh_preserve_last_observation(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = Path(temp) / "observations.json"
            previous = ["2026-11-07T00:00:00Z", 0, 1000]
            cache.write_text(json.dumps({"1": previous}))
            rows = [{"id": str(i)} for i in range(3)]
            with patch.object(activity, "query", return_value={"2": [1, 77]}):
                activity.refresh(rows, cache)
            updated = json.loads(cache.read_text())
            self.assertEqual(updated["1"][1:], [0, 1000, previous[0]])
            self.assertEqual(updated["0"][1:], [None, None])
            self.assertEqual(updated["2"][1:], [1, 77])
            with patch.object(activity, "query", side_effect=ValueError):
                activity.refresh(rows, cache)
            self.assertEqual(json.loads(cache.read_text()), updated)

    def test_query_accepts_only_matching_public_repository_ids(self):
        repo = {
            "databaseId": 123,
            "isPrivate": False,
            "stargazerCount": 0,
            "defaultBranchRef": {"target": {"history": {"totalCount": 1234}}},
        }
        data = {
            "r0": repo,
            "r1": repo,
            "r2": {**repo, "isPrivate": True, "databaseId": 125},
            "r3": None,
        }
        with patch.object(activity.subprocess, "run") as call:
            call.return_value.stdout = json.dumps({"data": data})
            rows = [{"id": str(i), "repo": f"demo/test{i}"} for i in range(123, 127)]
            self.assertEqual(activity.query(rows), {"123": [0, 1234]})

    def test_observations_preserve_newer_seed_entries_over_older_cache(self):
        with tempfile.TemporaryDirectory() as temp:
            seed = Path(temp) / "seed.json"
            cache = Path(temp) / "cache.json"
            seed.write_text(
                json.dumps(
                    {
                        "checkedBy": "2026-12-01T00:00:00Z",
                        "repositories": {
                            "1": [2, 100],
                            "2": [1, 200],
                            "3": [0, 300],
                            "5": [1, 400],
                        },
                    }
                )
            )
            cache.write_text(
                json.dumps(
                    {
                        "1": ["2026-11-15T00:00:00Z", 1, 90],
                        "2": [
                            "2026-12-10T00:00:00Z",
                            1,
                            199,
                            "2026-11-20T00:00:00Z",
                        ],
                        "3": ["2026-12-10T00:00:00Z", 5, 350],
                        "4": ["2026-11-15T00:00:00Z", None, None],
                        "5": ["2026-12-01T00:00:00+00:00", 3, 450],
                        "6": "bad",
                        "7": ["2026-12-10T00:00:00Z", 1],
                    }
                )
            )
            merged = activity.observations(seed=seed, cache=cache)
            self.assertEqual(merged["1"], ["2026-12-01T00:00:00Z", 2, 100])
            self.assertEqual(merged["2"], ["2026-12-01T00:00:00Z", 1, 200])
            self.assertEqual(merged["3"], ["2026-12-10T00:00:00Z", 5, 350])
            self.assertEqual(merged["4"], ["2026-11-15T00:00:00Z", None, None])
            self.assertEqual(merged["5"], ["2026-12-01T00:00:00+00:00", 3, 450])
            self.assertNotIn("6", merged)
            self.assertNotIn("7", merged)
