"""Creation-date sweep: log every game once, list by commits, refresh by ID."""

import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from collect import PAGE_SIZE, Store, export, load_config
from http_client import CollectorError
from store import utc_iso
from sweep import (
    FIELDS,
    SCHEMA,
    course_copy,
    game_evidence,
    inspect,
    step_refresh,
    step_restore,
    step_search,
)

ROOT = Path(__file__).resolve().parents[1]

RULES = json.loads((ROOT / "config/sweep.json").read_text(encoding="utf-8"))
RULES |= {"start": "2020-01-01", "lagDays": 0, "restoreIds": []}
NOW = 1_577_836_800 + 40 * 86400  # 2020-02-10


def item(identifier, **changes):
    return {
        "id": identifier,
        "node_id": f"N{identifier}",
        "name": f"thing{identifier}",
        "full_name": f"alice/thing{identifier}",
        "owner": {"login": "alice"},
        "fork": False,
        "private": False,
        "has_pages": True,
        "stargazers_count": 1,
        "created_at": "2020-01-02T00:00:00Z",
    } | changes


def node(commits, *files, **changes):
    return {
        "isPrivate": False,
        "stargazerCount": 1,
        "forkCount": 0,
        "defaultBranchRef": {"target": {"history": {"totalCount": commits}}},
        "root": {"entries": [{"name": f, "type": "blob"} for f in files]},
    } | changes


class EvidenceTest(unittest.TestCase):
    def test_game_folders_and_scripts_count_without_any_game_word(self):
        for alias, name, kind in (
            ("src", "game", "tree"),
            ("src", "game.ts", "blob"),
            ("root", "levels", "tree"),
        ):
            with self.subTest(name=name):
                found = node(1, **{alias: {"entries": [{"name": name, "type": kind}]}})
                self.assertTrue(game_evidence({"name": "x"}, found, RULES))
        other = node(1, src={"entries": [{"name": "gamepad.css", "type": "blob"}]})
        self.assertEqual(game_evidence({"name": "asx-breakout"}, other, RULES), [])


class Client:
    def __init__(self, items=(), nodes=None, total=None):
        self.items, self.nodes = list(items), nodes or {}
        self.total = len(self.items) if total is None else total
        self.queries = []

    def search(self, query, page):
        self.queries.append((query, page))
        start = (page - 1) * PAGE_SIZE
        return {
            "total_count": self.total,
            "items": self.items[start : start + PAGE_SIZE],
            "incomplete_results": False,
        }

    def github(self, _path, *, query):
        wanted = json.loads(query[query.index("[") : query.index("]") + 1])
        return {
            "data": {
                "nodes": [
                    self.nodes[n] | {"id": n} if n in self.nodes else None
                    for n in wanted
                ]
            }
        }

    def page(self, url, _repo):
        return None if "thing4" in url else (url, f"<canvas>{url}</canvas>")


class SweepTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.config = load_config(ROOT / "config/search.json") | {"sweep": RULES}
        self.store = Store(Path(self.directory.name) / "s.sqlite")
        self.addCleanup(self.store.db.close)
        self.store.start(self.config)
        self.store.db.executescript(SCHEMA)

    def rows(self, sql):
        return [tuple(r) for r in self.store.db.execute(sql)]

    def test_logs_every_game_and_lists_only_those_with_enough_commits(self):
        client = Client(
            [
                item(1),
                item(2),
                item(3),
                item(4),
                item(5, has_pages=False),
            ],
            {
                "N1": node(1500, "project.godot"),
                "N2": node(20, "phaser.min.js"),
                "N3": node(5000, "index.html"),  # nothing says it is a game
                "N4": node(5000, "game.pck"),  # its page does not load
            },
        )
        self.assertTrue(step_search(self.store, client, self.config, now=NOW))
        self.assertEqual(
            self.rows("SELECT id,commits FROM sweep_games ORDER BY id"),
            [("1", 1500), ("2", 20)],
        )
        self.assertEqual([s["id"] for s in self.store.sites()], ["1"])
        manifest = export(self.store, self.config, Path(self.directory.name) / "out")
        self.assertEqual(manifest["eligibleSites"], 1)

    def test_a_finished_slice_is_never_searched_again(self):
        client = Client()
        while step_search(self.store, client, self.config, now=NOW):
            pass
        ranges = [query.split("created:")[1] for query, _ in client.queries]
        self.assertEqual(len(ranges), len(set(ranges)))
        self.assertEqual(ranges[0].split("..")[0], "2020-01-01T00:00:00Z")
        searched = len(client.queries)
        self.assertFalse(step_search(self.store, client, self.config, now=NOW))
        self.assertEqual(len(client.queries), searched)

    def test_splits_a_slice_over_the_search_limit(self):
        step_search(self.store, Client(total=1001), self.config, now=NOW)
        slices = self.rows("SELECT start_second,end_second,done FROM sweep_slices")
        self.assertEqual(len(slices), 2)
        self.assertEqual(slices[0][1] + 1, slices[1][0])

    def test_reads_every_page_of_a_slice_before_finishing_it(self):
        client = Client(item(i, has_pages=False) for i in range(1, 251))
        step_search(self.store, client, self.config, now=NOW)
        self.assertEqual([page for _, page in client.queries], [1, 2, 3])
        self.assertEqual(self.rows("SELECT done FROM sweep_slices"), [(1,)])

    def test_inconsistent_second_page_discards_first_page_and_splits(self):
        class Changed(Client):
            def search(self, query, page):
                result = super().search(query, page)
                return result | change if page == 2 else result

        items = [item(i, has_pages=i == 1) for i in range(1, 102)]
        for change in (
            {"incomplete_results": True},
            {"items": []},
            {"items": [item(1)]},
            {"total_count": 100, "items": []},
        ):
            with self.subTest(change=change):
                self.store.db.execute("DELETE FROM sweep_slices")
                client = Changed(items, {"N1": node(1500, "project.godot")})
                step_search(self.store, client, self.config, now=NOW)
                self.assertEqual(
                    self.rows("SELECT done FROM sweep_slices"), [(0,), (0,)]
                )
                self.assertFalse(self.rows("SELECT id FROM sweep_games"))
                self.assertFalse(self.store.sites())

    def test_unsplittable_second_waits_for_next_run_without_blocking(self):
        with self.store.db:
            self.store.db.execute(
                "INSERT INTO sweep_slices(start_second,end_second) VALUES(1,1),(2,2)"
            )
        step_search(self.store, Client(total=1001), self.config, now=NOW)
        step_search(self.store, Client(), self.config, now=NOW)
        sql = "SELECT done FROM sweep_slices ORDER BY start_second"
        self.assertEqual(self.rows(sql), [(0,), (1,)])
        resumed = Store(Path(self.directory.name) / "s.sqlite")
        self.addCleanup(resumed.db.close)
        resumed.db.executescript(SCHEMA)
        step_search(resumed, Client(), self.config, now=NOW)
        self.assertEqual(self.rows(sql), [(1,), (1,)])

    def test_incomplete_lookup_leaves_slice_pending_across_reconnect(self):
        class Broken(Client):
            def github(self, path, *, query):
                return {"data": {"nodes": reply}}

        for reply in ([], [{"id": "other"}], [None, None], [{}]):
            with self.subTest(reply=reply), self.assertRaises(CollectorError):
                step_search(self.store, Broken([item(7)]), self.config, now=NOW)
            self.assertEqual(self.rows("SELECT done FROM sweep_slices"), [(0,)])
        self.assertEqual(inspect(Client(), ["N7"], FIELDS), {})
        resumed = Store(Path(self.directory.name) / "s.sqlite")
        self.addCleanup(resumed.db.close)
        resumed.db.executescript(SCHEMA)
        client = Client([item(7)], {"N7": node(1500, "game.pck")})
        step_search(resumed, client, self.config, now=NOW)
        self.assertEqual(self.rows("SELECT done FROM sweep_slices"), [(1,)])
        self.assertEqual([site["id"] for site in resumed.sites()], ["7"])

    def test_a_failing_batch_is_retried_in_halves(self):
        class Limited(Client):
            def github(self, path, *, query):
                wanted = json.loads(query[query.index("[") : query.index("]") + 1])
                if len(wanted) > 5:
                    return {"errors": [{"type": "TIMEOUT"}], "data": None}
                return super().github(path, query=query)

        ids = [f"N{n}" for n in range(12)]
        nodes = {i: node(1) for i in ids}
        self.assertEqual(set(inspect(Limited(nodes=nodes), ids, FIELDS)), set(ids))

    def test_restore_replaces_older_unlisted_observation(self):
        client = Client([item(7)], {"N7": node(3, "game.pck")})
        step_search(self.store, client, self.config, now=NOW)
        with self.store.db:
            self.store.db.execute(
                "UPDATE sweep_games SET found_at=?, refreshed_at=?, url='https://alice.github.io/old/'",
                (utc_iso(0), utc_iso(1)),
            )
        self.check_restore()
        self.assertEqual(self.rows("SELECT found_at FROM sweep_games"), [(utc_iso(0),)])
        site = self.store.sites()[0]
        self.assertEqual(site["url"], "https://alice.github.io/thing7/")
        self.assertNotEqual(site["starsCheckedAt"], utc_iso(1))
        self.assertEqual(site["checkedAt"], site["starsCheckedAt"])

    def test_restores_formerly_listed_games_whatever_their_commit_count(self):
        self.check_restore()

    def check_restore(self):
        class Named(Client):
            def github(self, path, *, query):
                if "repository(owner:" not in query:
                    return super().github(path, query=query)
                return {"data": {"r0": {"id": "N7", "databaseId": 7}}}

        with self.store.db:
            self.store.db.execute(
                "INSERT INTO repositories(id,full_name,payload,updated_at,seen_scan,"
                "outcome) VALUES('7','alice/thing7',?,'',0,'delisted')",
                (json.dumps(item(7)),),
            )
        config = self.config | {"sweep": RULES | {"restoreIds": ["7", "8"]}}
        client = Named(nodes={"N7": node(3, "game.pck", stargazerCount=7)})
        self.assertTrue(step_restore(self.store, client, config))
        site = self.store.sites()[0]
        self.assertEqual(site["stars"], 7)
        refreshed = self.store.db.execute(
            "SELECT refreshed_at FROM sweep_games"
        ).fetchone()
        self.assertEqual(site["starsCheckedAt"], refreshed[0])
        self.assertEqual([s["id"] for s in self.store.sites()], ["7"])
        self.assertFalse(step_restore(self.store, client, config))

    def test_refresh_lists_a_game_once_it_has_enough_commits(self):
        client = Client([item(2)], {"N2": node(20, "phaser.js")})
        step_search(self.store, client, self.config, now=NOW)
        self.assertFalse(step_refresh(self.store, client, self.config))
        with self.store.db:
            self.store.db.execute(
                "UPDATE sweep_games SET refreshed_at=?", (utc_iso(0),)
            )
        client.nodes = {
            "N2": node(1200, stargazerCount=7, forkCount=3),
        }
        self.assertTrue(step_refresh(self.store, client, self.config))
        self.assertEqual(
            self.rows("SELECT commits,stars,forks FROM sweep_games"), [(1200, 7, 3)]
        )
        self.assertEqual(
            [(s["id"], s["stars"]) for s in self.store.sites()], [("2", 7)]
        )

    def test_promotion_publishes_the_rechecked_page_and_respects_exclusions(self):
        base = "https://alice.github.io/thing2/"
        client = Client([item(2, homepage=base + "old/")], {"N2": node(20, "game.pck")})
        step_search(self.store, client, self.config, now=NOW)
        self.assertEqual(self.rows("SELECT url FROM sweep_games"), [(base + "old/",)])
        self.store.db.execute(
            "UPDATE sweep_games SET found_at=?,refreshed_at=?", (utc_iso(0), utc_iso(0))
        )
        client.nodes = {"N2": node(1200)}
        client.page = lambda url, repo: (url, "new") if url == base else None
        excluded = self.config | {"exclusions": {"urls": [base]}}
        step_refresh(self.store, client, excluded)
        self.assertFalse(self.store.sites())
        self.store.db.execute("UPDATE sweep_games SET refreshed_at=?", (utc_iso(0),))
        step_refresh(self.store, client, self.config)
        site = json.loads(self.rows("SELECT site FROM repositories")[0][0])
        self.assertEqual(site["url"], base)
        self.assertEqual(site["pageHash"], hashlib.sha256(b"new").hexdigest())
        self.assertGreater(site["checkedAt"], utc_iso(0))

    def test_evidence_and_course_copies(self):
        package = {"text": '{"dependencies":{"kaplay":"1"}}'}
        for repo, contents, expected in (
            ("x", node(1, package=package), "package"),
            (
                "x",
                node(1, build={"entries": [{"name": "a.loader.js", "type": "blob"}]}),
                "file",
            ),
            ("SnakeGame", node(1), "metadata"),
            ("x", node(1, "three.min.js", "gameplay.md"), None),
        ):
            found = game_evidence({"name": repo}, contents, RULES)
            self.assertEqual(found[0]["source"] if found else None, expected, repo)
        template = {"templateRepository": {"owner": {"login": "Skills"}}}
        self.assertTrue(course_copy(template, RULES))
        self.assertFalse(course_copy({}, RULES))

    def test_course_exercises_leave_the_listed_catalog(self):
        client = Client(
            [item(1), item(2)],
            {"N1": node(1500, "a.pck")} | {"N2": node(1500, "b.pck")},
        )
        step_search(self.store, client, self.config, now=NOW)
        with self.store.db:
            self.store.db.execute(
                "UPDATE repositories SET payload=json_set(payload,'$.name',"
                "'release-based-workflow') WHERE id='1'"
            )
        self.store.apply_exclusions(self.config)
        self.assertEqual([s["id"] for s in self.store.sites()], ["2"])


if __name__ == "__main__":
    unittest.main()
