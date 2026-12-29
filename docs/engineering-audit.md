# Collector and catalog audit

Baseline `63f5f25`. One scheduled writer stores GitHub search slices and page evidence in SQLite. Readers consume static browser bundles while later scans run. The highest risk is certifying incomplete work or exporting inconsistent observations. Update the corresponding row in the same change as each fix. Keep older snapshots intact unless a backfill is approved.

| Priority | File | Failure and effect | Change and evidence |
| --- | --- | --- | --- |
| High · V2 | `scripts/sweep.py` | A short second page, changing total or repeated ID could silently end a slice and permanently skip games. A failed primary URL could replace a working fallback. | [#28](https://github.com/abhidya/theuselessvibe/pull/28) verifies complete unique results and retains the page actually checked. |
| High · V2 | `tests/test_sweep.py` | A retry loop at a single second could starve later slices. | Replay covers changed counts, repeated IDs, page truncation, reconnect, the minimum interval and fallback success. |
| Medium · V3 | `scripts/sweep.py` | A stored search result could have 1 star while the observation used to restore it had 7. Restoring a delisted row also retained an old check time. The default view could include the wrong game. | Write the observed count into the payload when logging and update the observation time on conflict. Applies when processing a game. |
| Medium · V3 | `scripts/store.py` | The public listing reads payload stars ahead of the site field, exposing the disagreement. | Keep that precedence so later refreshes still work. Verify through the public listing. |
| Medium · V3 | `tests/test_sweep.py` | A test that checked only the restored ID missed stale metadata. | Reproduced 1 versus 7 before the patch. The restored listing now exposes 7 and the observation timestamp. All 143 Python and 85 Node tests passed. |
| Medium · V2 | `tests/test_metadata.py` | A rename during evidence collection can leave links pointing at the old repository. | [#29](https://github.com/abhidya/theuselessvibe/pull/29) covers both rename windows. |
| Low · V1 | `.github/workflows/ui.yml` | Repeated downloads cost time. A browser cache hit still needs OS libraries. | Chromium and WebKit dependency commands verified locally with stubbed Python for hit, miss and absent output. [Run 52479044154](https://github.com/abhidya/theuselessvibe/actions/runs/52479044154) restored the cache. The key includes OS, architecture, Ubuntu release and Playwright version. The workflow now reads ID and VERSION_ID from the runner. Simulated Ubuntu 24.04 and 26.04 emitted different keys. [Cold](https://github.com/abhidya/theuselessvibe/actions/runs/52485394215) and [warm](https://github.com/abhidya/theuselessvibe/actions/runs/52479044154) runs each passed eight layouts. |

## Deferred work verification

| Priority | File | Failure | Verification |
| --- | --- | --- | --- |
| High · V2 | `scripts/sweep.py` | An incomplete GraphQL reply could finish a slice without inspecting its candidates. | Require one matching ID or explicit null per position. Incomplete responses take the existing retry path. |
| High · V3 | `scripts/sweep.py` | A previous unlisted observation could replace the evidence collected during restoration. | Refresh the evidence, counts, URL and check time together on restore. Preserve discovery time. Normal discovery still skips existing rows. |
| High · V2 and V3 | `tests/test_sweep.py` | The original tests started without a prior sweep row and assumed complete replies. | Reproduced a completed empty slice and 1 star instead of 7. Tested reconnect, missing and mismatched IDs, valid null, restored URL and timestamps. All 145 Python tests passed. |

## Architecture

Keep the observation in the sweep writer. Search metadata and GraphQL counts used to reach the listing separately. Now the writer projects the authoritative count before publication, and readers keep their existing interface. Moving the correction to each exporter would duplicate the precedence rule. Test the SQLite transaction through the public listing after a retry. The next useful simplification is to share that projection if another writer appears.

Coverage includes discovery, retry, refresh, restore, evidence URLs and browser catalog contracts. It excludes a live API sweep, historical recount, every bundled game and a new multi-platform browser benchmark.
