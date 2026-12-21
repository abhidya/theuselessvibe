import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import export_catalog as exporter
from check_export import check


def metadata(**extra):
    return {
        "query": '"github.io" in:readme stars:<2 license:mit',
        "searchUrl": "https://github.com/search?q=game&type=repositories&s=updated&o=desc",
        "generatedAt": "2026-11-06T00:00:00Z",
        "matchedRepositories": None,
        "scannedRepositories": 38400,
        "complete": False,
        "pendingAttributionChecks": 1,
        **extra,
    }


def site(index, **extra):
    return {
        "id": str(index),
        "repo": f"alice/game-{index}",
        "name": f"Game {index}",
        "description": "A puzzle " * 40,
        "url": f"https://alice.github.io/game-{index}/",
        "repoUrl": f"https://github.com/alice/game-{index}",
        "stars": 0,
        "license": "MIT",
        "updatedAt": "2026-11-06T00:00:00Z",
        "createdAt": "2026-11-01T00:00:00Z",
        "checkedAt": "2026-11-06T00:00:00Z",
        "agents": [],
        "agentEvidence": [],
        "signals": [],
        "attributionStatus": "pending",
        "attributionCheckedAt": None,
        "attributionScope": "Latest 30 commits and recent pull requests",
        **extra,
    }


class ExportCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary.name)
        self.addCleanup(self.temporary.cleanup)

    def read(self, key):
        return json.loads((self.directory / key).read_text())

    def test_shards_order_index_and_attribution_coverage(self):
        sites = [site(i) for i in range(257)]
        sites[256].update(
            {
                "updatedAt": "2026-11-06T01:00:00Z",
                "agents": ["codex"],
                "signals": [
                    {"term": "WASD", "source": "page"},
                    {"term": "play online", "source": "readme"},
                ],
            }
        )
        manifest = exporter.export_catalog(
            sites, metadata(phrases=["start game"]), self.directory
        )
        self.assertEqual([entry["count"] for entry in manifest["shards"]], [256, 1])
        self.assertEqual(manifest["eligibleSites"], 257)
        self.assertIsNone(manifest["matchedRepositories"])
        self.assertEqual(manifest["agentCounts"], {"codex": 1, "claude": 0})
        self.assertEqual(manifest["pendingAttributionChecks"], 1)
        self.assertEqual(manifest["terms"], ["play online", "start game", "wasd"])
        index = self.read(manifest["indexKey"])
        self.assertEqual(index[0]["id"], "256")
        self.assertEqual(index[0]["index"], 0)
        self.assertEqual(index[0]["pageTerms"], ["wasd"])
        self.assertEqual(index[0]["readmeTerms"], ["play online"])
        self.assertLessEqual(len(index[0]["description"]), 160)
        full_site = self.read(manifest["shards"][0]["key"])[0]
        self.assertEqual(full_site["attributionStatus"], "pending")
        self.assertEqual(full_site["description"], sites[256]["description"])
        self.assertEqual(manifest, self.read("manifest.json"))

    def test_evidence_heavy_records_fit_browser_detail_response_budget(self):
        # Patch the budget small to exercise packing without allocating megabytes.
        with patch.object(exporter, "MAX_SHARD_BYTES", 6000):
            manifest = exporter.export_catalog(
                [site(i) for i in range(20)], metadata(), self.directory
            )
        self.assertGreater(len(manifest["shards"]), 1)
        self.assertEqual(sum(shard["count"] for shard in manifest["shards"]), 20)
        for shard in manifest["shards"]:
            self.assertLessEqual((self.directory / shard["key"]).stat().st_size, 6000)
        self.assertEqual(len(self.read(manifest["indexKey"])), 20)

    def test_empty_export_is_valid_and_deterministic(self):
        first = exporter.export_catalog([], metadata(), self.directory)
        second = exporter.export_catalog([], metadata(), self.directory)
        self.assertEqual(first, second)
        self.assertEqual(first["eligibleSites"], 0)
        self.assertEqual(first["shards"], [])
        self.assertEqual(self.read(first["indexKey"]), [])

    def test_scan_lifecycle_metadata_is_preserved(self):
        lifecycle = {
            "carriedForwardSites": 0,
            "currentScanEligibleSites": 0,
            "discoveredRepositories": 12,
            "pendingRepositoryChecks": 12,
            "pendingPartitions": 3,
            "scanStartedAt": "2026-11-06T00:00:00Z",
            "scanFinishedAt": None,
            "reportedMatchesByQuery": [
                {"query": "game", "count": 38, "incomplete": False}
            ],
            "attributionScope": "Latest 30 commits and recent pull requests",
            "pendingStarRefreshes": 12,
            "pendingScanStarRefreshes": 5,
            "unavailableStarRefreshes": 2,
        }
        manifest = exporter.export_catalog([], metadata(**lifecycle), self.directory)
        for key, value in lifecycle.items():
            self.assertEqual(manifest[key], value, key)

    def test_failed_new_generation_does_not_replace_working_manifest(self):
        original = exporter.export_catalog([site(0)], metadata(), self.directory)
        write = exporter._atomic_write

        def fail_index(path, content):
            if path.name == "index.json":
                raise OSError("Simulated disk failure")
            write(path, content)

        with (
            patch.object(exporter, "_atomic_write", side_effect=fail_index),
            self.assertRaises(OSError),
        ):
            exporter.export_catalog([site(1)], metadata(), self.directory)
        self.assertEqual(self.read("manifest.json"), original)
        self.assertTrue((self.directory / original["shards"][0]["key"]).is_file())

    def test_only_current_and_previous_generated_directories_are_retained(self):
        unrelated = self.directory / "manual-assets"
        unrelated.mkdir()
        first = exporter.export_catalog([site(0)], metadata(), self.directory)
        second = exporter.export_catalog([site(1)], metadata(), self.directory)
        third = exporter.export_catalog([site(2)], metadata(), self.directory)
        self.assertFalse((self.directory / first["generation"]).exists())
        self.assertTrue((self.directory / second["generation"]).is_dir())
        self.assertTrue((self.directory / third["generation"]).is_dir())
        self.assertTrue(unrelated.is_dir())

    def test_duplicate_ids_are_rejected_before_manifest_changes(self):
        original = exporter.export_catalog([site(0)], metadata(), self.directory)
        with self.assertRaises(ValueError):
            exporter.export_catalog([site(1), site(1)], metadata(), self.directory)
        self.assertEqual(self.read("manifest.json"), original)

    def test_popularity_is_global_across_shards_with_deterministic_ties(self):
        sites = [site(i, stars=i % 7) for i in range(300)]
        sites.extend(
            [
                site("most-popular", stars=1000, updatedAt="2020-01-01T00:00:00Z"),
                site("unknown", stars=None),
                site("recent-tie", stars=6, updatedAt="2026-11-07T00:00:00Z"),
            ]
        )
        manifest = exporter.export_catalog(sites, metadata(), self.directory)
        self.assertEqual(manifest["sort"], "stars-desc")
        index = self.read(manifest["indexKey"])
        self.assertEqual(index[0]["id"], "most-popular")
        self.assertEqual(index[1]["id"], "recent-tie")
        self.assertEqual(index[-1]["id"], "unknown")
        self.assertEqual(index[-1]["stars"], None)
        self.assertEqual(index[-1]["starsCheckedAt"], None)
        self.assertEqual(index[-2]["stars"], 0)
        details = [
            entry for shard in manifest["shards"] for entry in self.read(shard["key"])
        ]
        self.assertEqual([row["id"] for row in index], [row["id"] for row in details])
        self.assertEqual(
            details, sorted(details, key=exporter.popularity_key, reverse=True)
        )
        self.assertEqual(
            manifest,
            exporter.export_catalog(list(reversed(sites)), metadata(), self.directory),
        )
        check(self.directory)

    def test_star_observations_are_in_index_and_detail_without_invented_freshness(self):
        manifest = exporter.export_catalog(
            [
                site("known", stars=120, starsCheckedAt="2026-11-06T01:00:00Z"),
                site("legacy", stars=10),
                site("unknown", stars=None),
            ],
            metadata(),
            self.directory,
        )
        index = self.read(manifest["indexKey"])
        details = self.read(manifest["shards"][0]["key"])
        for summary, detail in zip(index, details, strict=True):
            self.assertEqual(summary["stars"], detail["stars"])
            self.assertEqual(summary["starsCheckedAt"], detail["starsCheckedAt"])
        self.assertEqual(index[0]["starsCheckedAt"], "2026-11-06T01:00:00Z")
        self.assertIsNone(index[1]["starsCheckedAt"])
        self.assertIsNone(index[2]["stars"])
        check(self.directory)

    def test_export_validation_rejects_inconsistent_index_counts_and_order(self):
        manifest = exporter.export_catalog(
            [site(1, stars=50), site(2, stars=0)], metadata(), self.directory
        )
        index = self.read(manifest["indexKey"])
        index[0]["stars"] = 49
        (self.directory / manifest["indexKey"]).write_text(json.dumps(index))
        with self.assertRaisesRegex(AssertionError, "star count mismatch"):
            check(self.directory)
        index[0]["stars"] = 50
        (self.directory / manifest["indexKey"]).write_text(json.dumps(index))
        shard_path = self.directory / manifest["shards"][0]["key"]
        shard_path.write_text(
            json.dumps(list(reversed(self.read(manifest["shards"][0]["key"]))))
        )
        with self.assertRaisesRegex(AssertionError, "ordering mismatch"):
            check(self.directory)

    def test_legacy_catalog_without_sort_or_index_stars_remains_valid(self):
        values = [site(1, stars=0), site(2, stars=1)]
        values.sort(key=lambda value: (value["updatedAt"], value["id"]), reverse=True)
        legacy = metadata(
            schemaVersion=1,
            complete=False,
            eligibleSites=2,
            shards=[{"key": "legacy.json", "count": 2}],
            indexKey="index.json",
        )
        (self.directory / "manifest.json").write_text(json.dumps(legacy))
        (self.directory / "legacy.json").write_text(json.dumps(values))
        (self.directory / "index.json").write_text(
            json.dumps(
                [
                    {"id": value["id"], "index": position}
                    for position, value in enumerate(values)
                ]
            )
        )
        check(self.directory)


if __name__ == "__main__":
    unittest.main()
