# Development and collection

A static GitHub Pages directory for overlooked browser games. **Play random → Previous / History / Next** is the main flow. Search the directory or join a shared room with friends. A room code gives everyone the same order; auto-rotation is optional and **off by default**.

## Interface

The solo collection and room player use the same pinned **Bootstrap 5.3.8** stylesheet and player geometry. Games fill the space between a compact header and a three-button bottom navigation bar. **Star on GitHub** stays visible in the header and opens the repository in a new tab, where visitors sign in if needed and click GitHub’s Star button. Report and Open directly live in the **More** dialog; help text does not cover the game. Search matches project names, descriptions and collected signals. Development-agent attribution is not presented as a game category.

Solo history stays on the device (up to 100 visits) and survives refresh. Previous and Next revisit the trail; Next discovers a game when at its end. Browsing back reloads third-party games: their internal progress cannot be saved here. Some games prohibit iframe embedding or need controls your device does not support; More always offers a direct link.

See [room behavior and catalog editions](ROOMS.md). Rooms are not multiplayer networking: they share the ordering, not gameplay or other people's button presses.

## Discovery and collection

`config/search.json` keeps the original seven phrase queries and adds independent searches for game topics, the broad `game "github.io" in:readme` query, and alternate play-link wording. Every new source includes **0–1 stars, no forks**, reinforced by metadata checks. Only the broad `game` query keeps `license:mit`: without it the query matches about 280,000 repositories. Copies that GitHub does not classify as forks may still appear.

The resumable Python collector uses SQLite to:

1. Partition every search by creation time to avoid GitHub's 1,000-result search window, then deduplicate by repository ID.
2. Find owned HTTPS GitHub Pages links in homepage/README metadata. Game evidence can also justify probing the conventional owner/project Pages URL; a constructed URL is only a candidate until it returns HTML.
3. Record exact phrases and other game evidence (topics, descriptive terms, alternative play prompts). A short README no longer has to contain one of the original seven phrases.
4. Check optional recent commit/PR attribution **after** discovery and website checks, then export a compact JSON index and detail shards for the browser.

Unicode URL paths and query strings are percent-encoded before requests, including redirects. Repository-specific README failures (including legal restrictions and oversized responses) are skipped for the current scan and reconsidered in later scans after the unsuccessful-check cache expires (at most one day). Previously verified sites retain their original link-check timestamp until they can be rechecked. Authentication and rate-limit failures still pause collection. Invalid page candidates fail individually; redirects still must remain inside the repository's allowed Pages origin/path. Exclusions apply to encoded and Unicode equivalents.

Adding only new discovery queries to an unfinished scan appends partitions without discarding its progress or good sites. Previously rejected rows are rechecked under the broader rules. Other search configuration changes, explicit `--refresh`, or the next completed-scan cycle start a replacement scan; prior accepted sites remain available during it.

A scan that follows a finished one asks GitHub only for repositories pushed since that one began (`pushed:>=`), and every other repository keeps the verdict it has. Once a week the scan is a full one, which also finds what changes without a push: a topic added, or Pages switched on. `--refresh` starts a full scan at once.

Most requests are shared. READMEs for queued page checks arrive twenty to a GraphQL request and their candidate pages load eight at a time; star counts arrive forty to a request. A repository such a request leaves out (renamed, removed, blocked, or with an unusual README name) is asked for singly through the REST API. Source tags and attribution need several REST requests each, so they stop for the run when fewer than 150 of the workflow's 1,000 hourly REST requests are left, and the rest of the work carries on. Cached READMEs and source files are stored deflated.

**Reachable HTML plus game evidence is not proof of playability.** Counts report the collected snapshot, not an invented 30,000-game inventory. Repository license metadata does not automatically license every image, soundtrack or name.

## Creation-date sweep

With `enabled` set in `config/sweep.json`, the collector replaces keyword discovery and README page checks with `scripts/sweep.py`:

1. Search `stars:<2 fork:false template:false` one creation-date slice at a time, oldest first, staying `lagDays` behind today. The collector splits a slice if GitHub reports over 1,000 results, returns incomplete pages, changes the total, or supplies missing or repeated IDs. If a single second still fails, the next run retries it while this run continues with later dates. A finished slice is never searched again.
2. Keep repositories with Pages. In one GraphQL request per 40, read folder names and `package.json`; count commits, stars and forks only for those that look like games. No README is read.
3. A repository is a game if a file, package, topic or name/description word in `config/sweep.json` matches. Course copies are skipped.
4. Its page must load. Every such game is logged; those with `minCommits` or more are listed.
5. Every `refreshDays`, commit, star and fork counts of logged games are refreshed by ID, and games that reached the minimum are listed after another page check. The listing uses the URL, content hash and time of the successful check, including when only the default Pages address loads.

Before searching, the sweep re-checks once each repository named in `config/restore.json` (listed on 2026-12-24, then delisted by the README rule) and lists those that pass, with no commit minimum.

Existing listings stay, but their pages are no longer rechecked while the sweep is on. On the 251 hand-labeled games and non-games in `tests/validation` (file names fetched 2026-12-27), the check matched 103 of 119 games and 20 of 132 non-games.

Smoke test a copy of the database first; it must not be the live checkpoint:

```bash
cp .cache/catalog.sqlite /tmp/sweep-test.sqlite
sed -i 's/"2008-01-01"/"2026-09-01"/' config/sweep.json
GITHUB_TOKEN="$(gh auth token)" python3 scripts/collect.py --state /tmp/sweep-test.sqlite --output /tmp/sweep-out --max-seconds 600
sqlite3 /tmp/sweep-test.sqlite 'select url, commits, evidence from sweep_games limit 40'
git checkout config/sweep.json
```

## Popularity and admitted games

The 0–1 star filter applies when a game first enters the collection. Games can stay after they gain stars. Independent, checkpointed GitHub repository checks refresh their current star counts and repository eligibility, even when they no longer appear in low-star search results. Exclusions and current eligibility checks still apply.

The Pages build sorts by commit count descending, then stars descending, with unknown counts last and deterministic ties. The default view uses precomputed positions for repositories with at least 1,000 default-branch commits and 0 or 1 star. All games clears these limits, including games without activity counts. These filters never change admission or scan progress.

`config/activity.json` stores public repository IDs mapped to [stars, commits] or null. Scheduled and manual runs refresh up to 480 observations in batches of 40 using GitHub GraphQL, prioritizing new games. The Actions cache holds these incremental observations separately from the scan checkpoint. A failed lookup retains the previous counts. The export uses the newer star observation and verifies that the entire set of collected IDs survives ranking.

## Local development

Use Python 3.12+ and Node.js 22.22.2 or 24.15+ LTS. The build and checks use development dependencies. The published site runs entirely in the browser.

```bash
npm ci
python3 -m pip install -r requirements-dev.txt
npm run lint
```

The pull request and publishing workflows run ESLint with the recommended JavaScript rules, async checks and html-eslint markup checks, Stylelint with its recommended CSS rules, and Ruff with import, bugbear and performance checks. These apply to the application, scripts and tests. Inline suppressions do not silence the checks.

## Preview without running a scan

```bash
output=$(mktemp -d)
npm run build -- site "$output"
node scripts/check-browser-catalog.mjs "$output/data"
python3 -m http.server 8000 --directory "$output"
```

The build stages a copy of the static export. For the bundled preview it upgrades the old JSON inside that copy. It never opens the collector database. The default view’s first 12 full records and basic statistics are escaped and embedded in the HTML. No index, shard map or detail file is required for the first render. The manifest and validated detail shards load on demand. Shard boundaries can vary with record sizes. A page fetches at most four distinct shards concurrently.

The build writes facet counts, filter bitsets, normalized substring search text, timestamps and a compact room list alongside the existing index. The search worker loads only the files needed for each query. Text searches within the default view use a separate subset index. Bit positions use the export’s commit order, with the least significant bit first in each byte. Filtering keeps this order. A legacy export without a declared ordering retains the original ranking path. The original index remains available to older clients and the export validator.

## Tests and collection

```bash
python3 -m unittest discover -s tests -p 'test_*.py'
node --test tests/*.test.mjs

# Uses the token in your environment; never commit or publish it.
GITHUB_TOKEN="$(gh auth token)" python3 scripts/collect.py \
  --config config/search.json --state .cache/catalog.sqlite \
  --output site/data --max-seconds 600
python3 scripts/check_export.py site/data
python3 -m http.server 8000 --directory site
```

SQLite is the resumable collection state, not a browser dependency. Static JSON is deployed with the site. No R2, hosted database, account system, or client-side GitHub token is required.

## Deployment and removals

Use **Settings → Pages → GitHub Actions** for `Collect and deploy`. The workflow restores the latest SQLite checkpoint, collects and saves a bounded batch on scheduled and manual runs, validates the export and publishes the staged Pages bundle. Main pushes only re-export the checkpoint. Scheduled runs are requested every hour and collect for up to 45 minutes. Collection is incremental across runs; completeness is explicitly recorded. Do not also use branch-based Pages publishing to replace the generated catalog with the old committed snapshot.

The public repository's checkpoint artifacts contain public metadata, not secrets. They expire after 7 days; download a backup when longer retention matters. Generated JSON and SQLite are otherwise ignored by Git.

Reports open a prefilled issue in this repository; they do not automatically delete a site. Add reviewed removals to `config/exclusions.json` and deploy. This affects the directory, not the source project. See [operations](OPERATIONS.md).

## UI verification

`UI browser checks` runs the actual Bootstrap styles and JavaScript in **Chromium and WebKit**, with 320px, 390px, landscape and desktop viewports. The test uses synthetic fixture games, never production catalog entries. It checks button visibility/hit targets, iframe boundaries, native dialogs, history/refresh/Back/Forward, search, disabled storage and independent shared-room navigation. It uploads screenshots and a JSON report. A passing fixture test does not guarantee that every external game embeds or works on physical iOS hardware.

```bash
python3 -m pip install playwright==1.65.0
python3 -m playwright install --with-deps chromium webkit
python3 tests/e2e/test_ui_smoke.py
```

## References

- [Bootstrap documentation](https://getbootstrap.com/docs/5.3/getting-started/introduction/)
- [GitHub repository search](https://docs.github.com/en/search-github/searching-on-github/searching-for-repositories)
- [Python URL quoting](https://docs.python.org/3/library/urllib.parse.html#url-quoting)
- [Playwright CI](https://playwright.dev/python/docs/ci)

The directory is [MIT licensed](../LICENSE), inspired by [The Useless Web](https://theuselessweb.com/). Projects belong to their respective creators.
