import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from collect import (
    Budget,
    HttpClient,
    HttpError,
    Store,
    step_check,
    step_collection,
    step_partition,
    step_repository_refresh,
    unpack,
)
from test_collector import CONFIG, FakeClient, repository, result


def node(identifier=1, **changes):
    """One repository as GitHub's GraphQL API words it."""
    return {
        "databaseId": identifier,
        "name": "game",
        "nameWithOwner": f"alice{identifier}/game",
        "owner": {"login": f"alice{identifier}"},
        "description": "A small game",
        "homepageUrl": f"https://alice{identifier}.github.io/game/",
        "stargazerCount": 42,
        "isFork": False,
        "isPrivate": False,
        "createdAt": "2020-01-01T00:00:00Z",
        "updatedAt": "2026-01-01T00:00:00Z",
        "pushedAt": "2026-01-01T00:00:00Z",
        "licenseInfo": {"id": "L1", "key": "mit", "name": "MIT", "spdxId": "MIT"},
        "primaryLanguage": None,
        "defaultBranchRef": {"name": "main"},
        "repositoryTopics": {
            "nodes": [{"topic": {"name": "puzzle"}}, {"topic": {"name": "game"}}]
        },
        **changes,
    }


def blob(text, **changes):
    return {"text": text, "isTruncated": False, "byteSize": len(text), **changes}


class GraphClient(HttpClient):
    """The real client with GitHub's answers replaced."""

    def __init__(self, nodes):
        super().__init__(Budget(600), "token")
        self.addresses = []
        self.nodes = nodes
        self.pages = []

    def github(self, path, params=None, *, raw=False, query=None):
        self.addresses.append(path)
        if query is None:
            if raw:
                return "Play online"
            return repository(int(path.rsplit("/", 1)[1]), stargazers_count=7)
        # Answer for each repository the query names, in the order it names them.
        asked = [name for name in self.nodes if f'owner:"{name}"' in query]
        return {"data": {f"r{i}": self.nodes[name] for i, name in enumerate(asked)}}

    def _page(self, url, repo):
        self.pages.append(url)
        # Each page differs: identical pages are listed once, as copies.
        return url, f"<canvas></canvas> Play online using arrow keys at {url}"


class BatchingTest(unittest.TestCase):
    def setUp(self):
        self.store = Store(":memory:")
        self.addCleanup(self.store.db.close)
        self.store.start(CONFIG, now=1000)

    def add(self, *identifiers, admitted=False):
        with self.store.db:
            for identifier in identifiers:
                self.store.add_repository(repository(identifier), 0)
            self.store.db.execute("UPDATE partitions SET status='done'")
            if admitted:
                self.store.db.execute("UPDATE repositories SET admitted_at='2026'")

    def test_answer_is_worded_like_the_rest_api(self):
        client = GraphClient(
            {
                "alice1": node(1, f1=blob("Play online")),
                "alice2": node(9),  # Another repository now has this name.
                "alice3": None,  # Removed, private or blocked.
                "alice4": node(4, f1=blob("cut short", isTruncated=True)),
            }
        )
        old = [repository(n) for n in (1, 2, 3, 4)]
        self.assertEqual(
            client.repositories(old, readme=True), {"1": {"readme": "Play online"}}
        )
        found = client.repositories(old)
        self.assertEqual(sorted(found), ["1", "4"])
        self.assertEqual(
            found["1"],
            dict(
                repository(1, stargazers_count=42),
                topics=["game", "puzzle"],
                language=None,
                default_branch="main",
            ),
        )

    def test_one_request_refreshes_every_due_repository_it_answers(self):
        self.add(1, 2, 3, admitted=True)
        client = GraphClient({"alice1": node(1), "alice2": None, "alice3": node(3)})
        while step_repository_refresh(self.store, client, CONFIG):
            pass
        # The repository the batch left out is asked for by its ID, once.
        self.assertEqual(client.addresses, ["/graphql", "/repositories/2"])
        stars = {
            row["id"]: json.loads(row["payload"])["stargazers_count"]
            for row in self.store.db.execute("SELECT * FROM repositories")
        }
        self.assertEqual(stars, {"1": 42, "2": 7, "3": 42})

    def test_checks_share_a_readme_request_and_load_pages_ahead(self):
        self.add(1, 2, 3)
        client = GraphClient(
            {f"alice{n}": node(n, f1=blob("Play online")) for n in (1, 2)}
            | {"alice3": node(3)}  # No README where one usually is.
        )
        while step_check(self.store, client, CONFIG):
            pass
        self.assertEqual(client.addresses, ["/graphql", "/repos/alice3/game/readme"])
        self.assertEqual(len(client.pages), 3)
        self.assertEqual(len(self.store.sites()), 3)
        self.assertEqual(client.ahead, {})  # Every page loaded ahead was used.

    def test_failed_batch_falls_back_to_single_requests(self):
        self.add(1, 2)
        client = GraphClient({})
        answer = client.github

        def github(path, params=None, *, raw=False, query=None):
            if query:
                client.addresses.append(path)
                raise HttpError(502)
            return answer(path, params, raw=raw)

        client.github = github
        while step_check(self.store, client, CONFIG):
            pass
        self.assertEqual(client.addresses.count("/graphql"), 1)
        self.assertEqual(len(self.store.sites()), 2)

    def test_rest_heavy_work_stands_down_near_the_hourly_allowance(self):
        self.add(1)
        client = FakeClient()
        step_check(self.store, client, CONFIG)
        client.rest_to_spare = lambda: False
        self.assertFalse(step_collection(self.store, client, CONFIG))
        client.rest_to_spare = lambda: True
        client.github = lambda *args, **options: {}
        self.assertTrue(step_collection(self.store, client, CONFIG))

    def test_scan_after_a_full_one_asks_only_for_pushed_repositories(self):
        self.add(1, 2)
        client = FakeClient([result([repository(2, pushed_at="2026-02-02T00:00:00Z")])])
        while step_check(self.store, client, CONFIG):
            pass
        self.store.finish_if_complete()
        # A search result seen in the same second as a direct check loses to it.
        self.store.db.execute("UPDATE repositories SET repository_checked_at='2026'")
        self.store.start(CONFIG, now=90000)
        # From an hour before the last scan began, at second 1000.
        self.assertEqual(self.store.get("pushedSince"), "1969-12-31T23:16:40Z")
        step_partition(self.store, client, CONFIG)
        self.assertIn(" pushed:>=1969-12-31T23:16:40Z", client.requests[0][0])
        # Only the pushed repository is checked again; the other keeps its site.
        counts = self.store.counts()
        self.assertEqual(counts["discoveredRepositories"], 2)
        self.assertEqual(counts["pendingRepositoryChecks"], 1)
        self.assertEqual(self.store.next_check()["id"], "2")
        self.assertEqual(counts["eligibleSites"], 2)
        with self.store.db:
            self.store.put("finishedAt", "2026")
        # A week after the last full scan, everything is asked for again.
        self.store.start(CONFIG, now=1000 + 7 * 86400)
        self.assertIsNone(self.store.get("pushedSince"))
        self.assertEqual(self.store.counts()["discoveredRepositories"], 0)

    def test_older_checkpoint_is_deflated_and_still_read(self):
        text = json.dumps({"files": {"index.html": "<canvas>" * 500}})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.sqlite"
            old = Store(path)
            with old.db:
                old.db.execute(
                    "INSERT INTO game_metadata(repo_id,inputs,snapshot,status) "
                    "VALUES('1','{}',?,'pending')",
                    (text,),
                )
            old.db.close()
            store = Store(path)
            self.addCleanup(store.db.close)
            stored = store.db.execute("SELECT snapshot FROM game_metadata").fetchone()
        self.assertLess(len(stored[0]), len(text) // 10)
        self.assertEqual(unpack(stored[0]), json.loads(text))


if __name__ == "__main__":
    unittest.main()
