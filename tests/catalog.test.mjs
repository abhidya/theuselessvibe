import {forEachSequential} from '../scripts/for-each.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp, mkdir, rm, writeFile, readFile, copyFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import { createCatalog, CatalogError, uniformRandomIndex } from '../site/catalog.js';
import {loadRoomCatalog} from '../site/rooms/catalog.js';
import {build, prepareSearch} from '../scripts/build.mjs';
import {checkBrowserCatalog} from '../scripts/check-browser-catalog.mjs';

const DATE = '2026-11-06T00:00:00Z';
function site(index, extra = {}) {
  return {
    id: String(index), repo: `alice/game-${index}`, name: `Game ${index}`,
    description: `A browser puzzle number ${index}`, url: `https://alice.github.io/game-${index}/`,
    repoUrl: `https://github.com/alice/game-${index}`, stars: 0, starsCheckedAt: DATE,
    license: 'MIT', updatedAt: DATE, createdAt: DATE, checkedAt: DATE,
    agents: [], signals: [], agentEvidence: [],
    attributionStatus: 'checked', attributionCheckedAt: DATE, attributionScope: 'Latest commits and pull requests',
    ...extra,
  };
}
function fixture(sites = Array.from({ length: 260 }, (_, i) => site(i)), generation = 'v1') {
  const files = new Map();
  const shards = [];
  for (let offset = 0; offset < sites.length; offset += 256) {
    const key = `${generation}/${String(shards.length).padStart(4, '0')}.json`;
    const values = sites.slice(offset, offset + 256);
    files.set(key, values);
    shards.push({ key, count: values.length });
  }
  files.set(`${generation}/index.json`, sites.map((value, index) => ({
    index, id: value.id, repo: value.repo, name: value.name, description: value.description.slice(0, 160),
    stars: value.stars, starsCheckedAt: value.starsCheckedAt, metadata: value.metadata,
    agents: value.agents, terms: [...new Set(value.signals.map((signal) => signal.term.toLowerCase()))],
    pageTerms: value.signals.filter((signal) => signal.source === 'page').map((signal) => signal.term.toLowerCase()),
    readmeTerms: value.signals.filter((signal) => signal.source === 'readme').map((signal) => signal.term.toLowerCase()),
  })));
  files.set('manifest.json', {
    schemaVersion: 1, generation, query: 'game "github.io" in:readme stars:<2 license:mit',
    searchUrl: 'https://github.com/search?q=game&type=repositories&s=updated&o=desc',
    generatedAt: DATE, matchedRepositories: 38400, scannedRepositories: 1000,
    eligibleSites: sites.length, complete: false, shardSize: 256,
    indexKey: `${generation}/index.json`, shards, agentCounts: { codex: 0, claude: 0 },
    terms: ['play online', 'arrow keys'], termCounts: {}, pendingAttributionChecks: 3,
    discoveredRepositories: 1500, reportedMatchesByQuery: [{ query: 'game', count: 38400, incomplete: false }],
  });
  const calls = [];
  const fetcher = async (url) => {
    const key = new URL(url).pathname.replace('/project/data/', '');
    calls.push(key);
    return files.has(key)
      ? new Response(JSON.stringify(files.get(key)), { status: 200 })
      : new Response('Missing', { status: 404 });
  };
  return { files, calls, options: { baseUrl: 'https://example.org/project/data/', fetcher } };
}
const rejectCatalog = (promise) => assert.rejects(promise, (error) => error instanceof CatalogError && error.code === 'CATALOG_UNAVAILABLE');

test('existing owners ending in hyphens work across Browse, filters, random and rooms', async () => {
  await forEachSequential(['Kline-', 'a-', 'a'.repeat(38) + '-'], async (owner) => {
    const repo = `${owner}/gamedb`;
    const url = `https://${owner.toLowerCase()}.github.io/gamedb/`;
    const data = fixture([site(0, {
      repo, repoUrl: `https://github.com/${repo}`, url,
      agentEvidence: [{agent: 'codex', kind: 'page', label: 'Public page evidence', url}],
    })]);
    const adapter = createCatalog(data.options);
    assert.equal((await adapter.loadSites()).sites[0].repo, repo);
    assert.equal((await adapter.loadSites({query: owner})).sites[0].url, url);
    assert.equal((await adapter.randomSite()).site.repo, repo);
    assert.equal((await adapter.randomSite({query: owner})).site.repo, repo);
    const room = await loadRoomCatalog({adapter, fetcher: data.options.fetcher, baseUrl: data.options.baseUrl});
    assert.equal((await room.siteFor(room.entries[0])).repo, repo);
  });
});

test('owner validation still rejects malformed repository identifiers in index and details', async () => {
  await forEachSequential(['', '-alice', 'alice_name', 'alice.name', 'alice/name', 'alice@other', 'alice ', 'a'.repeat(40)], async (owner) => {
    await forEachSequential(['v1/index.json', 'v1/0000.json'], async (key) => {
      const data = fixture([site(0)]);
      data.files.get(key)[0].repo = `${owner}/gamedb`;
      await rejectCatalog(createCatalog(data.options).loadSites());
    });
  });
});

test('trailing-hyphen owners retain exact Pages origin and source repository checks', async () => {
  const repo = 'Kline-/gamedb';
  const valid = {repo, repoUrl: `https://github.com/${repo}`, url: 'https://kline-.github.io/gamedb/'};
  await forEachSequential([
    ...['https://kline.github.io/gamedb/', 'https://kline-.github.io.example/gamedb/',
      'https://kline-.github.io:443/gamedb/', 'https://user@kline-.github.io/gamedb/',
      'http://kline-.github.io/gamedb/'].map(url => ({url})),
    {repoUrl: 'https://github.com/Kline/gamedb'},
    {agentEvidence: [{agent: 'codex', kind: 'page', label: 'Invalid origin', url: 'https://kline-.github.io.example/gamedb/'}]},
  ], async (change) => {
    const data = fixture([site(0, {...valid, ...change})]);
    await rejectCatalog(createCatalog(data.options).loadSites());
  });
});

test('Browse loads the full compact index and stats expose coverage without shard internals', async () => {
  const data = fixture();
  const api = createCatalog(data.options);
  const stats = await api.loadStats();
  const page = await api.loadSites();
  assert.equal(stats.matchedRepositories, 38400);
  assert.equal(stats.eligibleSites, 260);
  assert.equal(stats.pendingAttributionChecks, 3);
  assert.equal(stats.discoveredRepositories, 1500);
  assert.deepEqual(stats.reportedMatchesByQuery, [{ query: 'game', count: 38400, incomplete: false }]);
  assert.equal('shards' in stats, false);
  assert.deepEqual(page.sites.map((value) => value.id), Array.from({ length: 12 }, (_, i) => String(i)));
  assert.equal(page.nextOffset, 12);
  assert.deepEqual(data.calls, ['manifest.json', 'v1/index.json', 'v1/0000.json']);
});

test('popularity is global before pagination and preserves each detail shard position', async () => {
  const sites = Array.from({length: 260}, (_, i) => site(i));
  sites[258].stars = 100;
  sites[3].stars = 75;
  sites[256].stars = 75;
  sites[1].stars = 2;
  const data = fixture(sites);
  const api = createCatalog(data.options);
  const first = await api.loadSites({limit: 2});
  assert.deepEqual(first.sites.map(value => [value.id, value.stars]), [['258', 100], ['3', 75]]);
  assert.equal(first.nextOffset, 2);
  const second = await api.loadSites({offset: first.nextOffset, limit: 3});
  assert.deepEqual(second.sites.map(value => value.id), ['256', '1', '0']);
  assert.equal(second.total, 260);
  assert.equal(second.nextOffset, 5);
  const last = await api.loadSites({offset: 259});
  assert.deepEqual(last.sites.map(value => value.id), ['259']);
  assert.equal(last.nextOffset, null);
  assert.equal(first.sites[0].starsCheckedAt, DATE);
  assert.deepEqual(data.calls, ['manifest.json', 'v1/index.json', 'v1/0001.json', 'v1/0000.json']);
});

test('filters preserve descending popularity before paginating the matching set', async () => {
  const common = {agents: ['codex'], signals: [{term: 'play online', source: 'page'}],
    metadata: {schemaVersion: 1, genres: ['puzzle']}};
  const data = fixture([
    site(0, {...common, stars: 1}),
    site(1, {...common, stars: 100, agents: ['claude']}),
    site(2, {...common, stars: 8}),
    site(3, {...common, stars: 50, metadata: {schemaVersion: 1, genres: ['racing']}}),
    site(4, {...common, stars: 20}),
    site(5, {...common, stars: 8}),
  ]);
  const api = createCatalog(data.options);
  const options = {agent: 'codex', source: 'page', terms: ['play online'], query: 'browser', genre: 'puzzle', limit: 2};
  const first = await api.loadSites(options);
  const second = await api.loadSites({...options, offset: first.nextOffset});
  assert.deepEqual(first.sites.map(value => value.id), ['4', '2']);
  assert.deepEqual(second.sites.map(value => value.id), ['5', '0']);
  assert.equal(first.total, 4);
  assert.equal(second.nextOffset, null);
  // Ranked Browse must not mutate the original index used for random selection.
  const random = createCatalog({...data.options, fillRandomValues: values => {values[0] = 1;}});
  await random.loadSites(options);
  assert.equal((await random.randomSite(options)).site.id, '2');
});

test('legacy missing star counts stay unknown and sort after known zeroes', async () => {
  const data = fixture([
    site(0, {stars: undefined, starsCheckedAt: undefined}),
    site(1, {stars: 0, starsCheckedAt: undefined}),
    site(2, {stars: null, starsCheckedAt: null}),
    site(3, {stars: 2}),
  ]);
  const page = await createCatalog(data.options).loadSites();
  assert.deepEqual(page.sites.map(value => [value.id, value.stars]), [['3', 2], ['1', 0], ['0', null], ['2', null]]);
  assert.equal(page.sites[1].starsCheckedAt, null);
  // Existing snapshots had detail counts but no star fields in the index.
  const legacy = fixture([site(0, {stars: 0}), site(1, {stars: 1})]);
  for (const entry of legacy.files.get('v1/index.json')) {
    delete entry.stars;
    delete entry.starsCheckedAt;
  }
  assert.deepEqual((await createCatalog(legacy.options).loadSites()).sites.map(value => value.id), ['0', '1']);
});

test('malformed star counts and collection timestamps fail in both index and details', async () => {
  await forEachSequential([
    ...[-1, 1.5, '2', true, Number.MAX_SAFE_INTEGER + 1].map(stars => ({stars})),
    {starsCheckedAt: 'not a date'}, {starsCheckedAt: '2026-11-06'}, {starsCheckedAt: 42},
  ], async (change) => {
    await forEachSequential(['v1/index.json', 'v1/0000.json'], async (key) => {
      const data = fixture([site(0)]);
      Object.assign(data.files.get(key)[0], change);
      await rejectCatalog(createCatalog(data.options).loadSites());
    });
  });
});

test('room detail lookups use stable index positions regardless of Browse popularity', async () => {
  const data = fixture([site(0, {stars: 1}), site(1, {stars: 100}), site(2, {stars: 2})]);
  const adapter = createCatalog(data.options);
  assert.deepEqual((await adapter.loadSites()).sites.map(value => value.id), ['1', '2', '0']);
  const room = await loadRoomCatalog({adapter, fetcher: data.options.fetcher, baseUrl: data.options.baseUrl});
  await Array.fromAsync(room.entries, async (entry) => assert.equal((await room.siteFor(entry)).id, entry.id));
  assert.deepEqual(room.entries.map(entry => entry.index), [0, 1, 2]);
});

test('pagination spans shard boundaries and handles partial, empty and out-of-range pages', async () => {
  const data = fixture();
  const api = createCatalog(data.options);
  const page = await api.loadSites({ offset: 254, limit: 5 });
  assert.deepEqual(page.sites.map((value) => value.id), ['254', '255', '256', '257', '258']);
  assert.equal(page.nextOffset, 259);
  const last = await api.loadSites({ offset: 259, limit: 12 });
  assert.deepEqual(last.sites.map((value) => value.id), ['259']);
  assert.equal(last.nextOffset, null);
  const beyond = await api.loadSites({ offset: 10000 });
  assert.deepEqual(beyond.sites, []);
  assert.equal(beyond.total, 260);
  assert.equal(beyond.nextOffset, null);
});

test('selected terms use OR, while agent, source and query filters intersect', async () => {
  const data = fixture([
    site(0, { agents: ['codex'], signals: [{ term: 'play online', source: 'page' }] }),
    site(1, { agents: ['claude'], signals: [{ term: 'arrow keys', source: 'page' }] }),
    site(2, { agents: ['codex'], signals: [{ term: 'arrow keys', source: 'readme' }] }),
    site(3, { agents: ['codex'], signals: [{ term: 'start game', source: 'page' }] }),
  ]);
  const api = createCatalog(data.options);
  const options = { agent: 'CODEX', terms: ['play online', 'arrow keys'], query: 'browser puzzle' };
  const page = await api.loadSites(options);
  assert.deepEqual(page.sites.map((value) => value.id), ['0', '2']);
  assert.equal(page.total, 2);
  assert.deepEqual((await api.loadSites({ ...options, source: 'page' })).sites.map((value) => value.id), ['0']);
  assert.deepEqual((await api.loadSites({ terms: options.terms, source: 'page' })).sites.map((value) => value.id), ['0', '1']);
  assert.deepEqual((await api.loadSites({ source: 'readme' })).sites.map((value) => value.id), ['2']);
  assert.deepEqual((await api.loadSites({ agent: 'codex', source: 'page' })).sites.map((value) => value.id), ['0', '3']);
  assert.equal((await api.loadSites({ query: 'unrelated' })).total, 0);
  assert.equal(data.calls.filter((key) => key.endsWith('/index.json')).length, 1);
});

test('random selection gives the short final shard its correct global positions', async () => {
  const data = fixture();
  const api = createCatalog({ ...data.options, fillRandomValues: (values) => { values[0] = 259; } });
  const selected = await api.randomSite();
  assert.equal(selected.site.id, '259');
  assert.deepEqual(data.calls, ['manifest.json', 'v1/0001.json']);
});

test('filtered random selection operates on matching indices rather than all sites', async () => {
  const data = fixture([site(0), site(1, { agents: ['codex'] }), site(2), site(3, { agents: ['codex'] })]);
  const api = createCatalog({ ...data.options, fillRandomValues: (values) => { values[0] = 1; } });
  assert.equal((await api.randomSite({ agent: 'codex' })).site.id, '3');
  await assert.rejects(api.randomSite({ agent: 'claude' }), (error) => error.code === 'EMPTY_CATALOG');
});

test('random rejection sampling removes modulo bias and supports boundary sizes', () => {
  const samples = [0xffff_ffff, 19];
  let attempts = 0;
  assert.equal(uniformRandomIndex(10, (values) => { values[0] = samples[attempts++]; }), 9);
  assert.equal(attempts, 2);
  assert.equal(uniformRandomIndex(1, (values) => { values[0] = 0xffff_ffff; }), 0);
  assert.equal(uniformRandomIndex(2 ** 32, (values) => { values[0] = 0xffff_ffff; }), 0xffff_ffff);
  assert.throws(() => uniformRandomIndex(0), RangeError);
  assert.throws(() => uniformRandomIndex(2 ** 32 + 1), RangeError);
  // Every catalog position is reachable once in this complete input interval.
  const counts = Array(259).fill(0);
  for (let sample = 0; sample < 259; sample++) counts[uniformRandomIndex(259, (values) => { values[0] = sample; })]++;
  assert.ok(counts.every((count) => count === 1));
});

test('an empty catalog reports zero honestly and random rejects without fetching a shard', async () => {
  const data = fixture([]);
  const api = createCatalog(data.options);
  assert.deepEqual((await api.loadSites()).sites, []);
  assert.equal((await api.loadStats()).eligibleSites, 0);
  await assert.rejects(api.randomSite(), (error) => error.code === 'EMPTY_CATALOG');
  assert.deepEqual(data.calls, ['manifest.json', 'v1/index.json']);
});

test('invalid pagination and filter choices fail explicitly', async () => {
  const data = fixture();
  const api = createCatalog(data.options);
  await forEachSequential([{ offset: -1 }, { offset: 1.5 }, { limit: 0 }, { limit: 51 }, { offset: '0' }], async (options) => {
    await assert.rejects(api.loadSites(options), (error) => error.code === 'INVALID_PAGINATION');
  });
  await assert.rejects(api.loadSites({ source: 'unknown' }), (error) => error.code === 'INVALID_FILTER');
  await assert.rejects(api.loadSites({ order: 'random' }), (error) => error.code === 'INVALID_ORDER');
});

test('missing or malformed manifests fail without fabricating results', async () => {
  const missing = fixture();
  missing.files.delete('manifest.json');
  await rejectCatalog(createCatalog(missing.options).loadStats());
  await forEachSequential([
    { eligibleSites: 999 }, { indexKey: 'https://attacker.example/index.json' },
    { shards: [{ key: '../private.json', count: 260 }] }, { searchUrl: 'https://%' },
  ], async (change) => {
    const data = fixture();
    Object.assign(data.files.get('manifest.json'), change);
    await rejectCatalog(createCatalog(data.options).loadStats());
  });
});

test('outgoing game URLs reject lookalikes, credentials, explicit ports, HTTP and unrelated owners', async () => {
  await forEachSequential([
    'https://alice.github.io.evil.example/game/', 'https://alice.github.io:443/game/',
    'https://password@alice.github.io/game/', 'http://alice.github.io/game/',
    'https://bob.github.io/game/', 'https://alice.github.io\\@evil.example/',
  ], async (url) => {
    const data = fixture([site(0, { url })]);
    await rejectCatalog(createCatalog(data.options).loadSites());
  });
});

test('index IDs are cross-checked against detail shards before returning Browse results', async () => {
  await forEachSequential([{}, {agent: 'codex'}], async (options) => {
    const data = fixture([site(0, {agents: ['codex']})]);
    data.files.get('v1/index.json')[0].id = 'different';
    await rejectCatalog(createCatalog(data.options).loadSites(options));
  });
});

test('failed shard reads recover, and returned nested arrays cannot poison cached data', async () => {
  const data = fixture([site(0, { agents: ['codex'], unknownSecret: 'do not expose' })]);
  const original = data.files.get('v1/0000.json');
  data.files.delete('v1/0000.json');
  const api = createCatalog(data.options);
  await rejectCatalog(api.loadSites());
  data.files.set('v1/0000.json', original);
  const first = await api.loadSites();
  assert.equal('unknownSecret' in first.sites[0], false);
  first.sites[0].agents.push('incorrect');
  assert.deepEqual((await api.loadSites()).sites[0].agents, ['codex']);
});

test('manifest refresh after thirty seconds switches to a new generation', async () => {
  const data = fixture([site(0)]);
  let now = 0;
  const api = createCatalog({ ...data.options, now: () => now });
  assert.equal((await api.loadSites()).sites[0].id, '0');
  const next = fixture([site(9)], 'v2');
  for (const [key, value] of next.files) data.files.set(key, value);
  now = 29_999;
  assert.equal((await api.loadSites()).sites[0].id, '0');
  now = 30_000;
  assert.equal((await api.loadSites()).sites[0].id, '9');
  assert.equal(data.calls.filter((key) => key === 'manifest.json').length, 2);
});

test('newly collected counts replace the cached ranking with the next generation', async () => {
  const data = fixture([site(0, {stars: 1}), site(1, {stars: 20})]);
  let now = 0;
  const api = createCatalog({...data.options, now: () => now});
  const first = await api.loadSites({limit: 1});
  assert.equal(first.sites[0].id, '1');
  const next = fixture([site(0, {stars: 30}), site(1, {stars: 20})], 'v2');
  for (const [key, value] of next.files) data.files.set(key, value);
  now = 30_000;
  const refreshed = await api.loadSites({limit: 1});
  assert.equal(refreshed.generation, 'v2');
  assert.equal(refreshed.sites[0].id, '0');
  assert.equal(refreshed.sites[0].stars, 30);
  assert.equal(first.sites[0].stars, 20);
});

test('a deployment removing an old shard refreshes the manifest and restarts the entire page', async () => {
  const data = fixture();
  const api = createCatalog({ ...data.options, now: () => 0 });
  await api.loadSites({ limit: 1 }); // Cache v1's manifest and first shard.
  const next = fixture(Array.from({ length: 260 }, (_, i) => site(i + 1000)), 'v2');
  data.files.clear(); // A fresh Pages artifact has no previous generation.
  for (const [key, value] of next.files) data.files.set(key, value);
  const page = await api.loadSites({ offset: 254, limit: 5 });
  assert.equal(page.generation, 'v2');
  assert.deepEqual(page.sites.map((value) => value.id), ['1254', '1255', '1256', '1257', '1258']);
  assert.equal(data.calls.filter((key) => key === 'manifest.json').length, 2);
  assert.equal(data.calls.filter((key) => key === 'v1/0001.json').length, 1);
});

test('a missing old search index refreshes filters against the new deployment', async () => {
  const data = fixture([site(0)]);
  const api = createCatalog({ ...data.options, now: () => 0 });
  await api.loadStats();
  const next = fixture([
    site(10, { agents: ['claude'], signals: [{ term: 'play online', source: 'page' }] }),
    site(11, { agents: ['codex'], signals: [{ term: 'play online', source: 'page' }] }),
  ], 'v2');
  data.files.clear();
  for (const [key, value] of next.files) data.files.set(key, value);
  const page = await api.loadSites({ agent: 'codex', source: 'page', terms: ['play online'] });
  assert.equal(page.generation, 'v2');
  assert.equal(page.total, 1);
  assert.deepEqual(page.sites.map((value) => value.id), ['11']);
  assert.deepEqual(data.calls, ['manifest.json', 'v1/index.json', 'manifest.json', 'v2/index.json', 'v2/0000.json']);
});

test('random retries against the new catalog size after an old detail file disappears', async () => {
  const data = fixture();
  const api = createCatalog({ ...data.options, now: () => 0, fillRandomValues: (values) => { values[0] = 258; } });
  await api.loadStats();
  const next = fixture([site(40), site(41), site(42)], 'v2');
  data.files.clear();
  for (const [key, value] of next.files) data.files.set(key, value);
  assert.equal((await api.randomSite()).site.id, '40');
  assert.deepEqual(data.calls, ['manifest.json', 'v1/0001.json', 'manifest.json', 'v2/0000.json']);
});

test('a missing file in the unchanged generation fails without a retry loop', async () => {
  const data = fixture([site(0)]);
  data.files.delete('v1/0000.json');
  await rejectCatalog(createCatalog(data.options).loadSites());
  assert.deepEqual(data.calls, ['manifest.json', 'v1/index.json', 'v1/0000.json', 'manifest.json']);
});

test('the shard LRU retains at most eight detail files', async () => {
  const data = fixture(Array.from({ length: 256 * 9 }, (_, i) => site(i)));
  const api = createCatalog(data.options);
  await Array.fromAsync({length: 9}, (_, index) => api.loadSites({offset: index * 256, limit: 1}));
  await api.loadSites({ offset: 0, limit: 1 });
  assert.equal(data.calls.filter((key) => key === 'v1/0000.json').length, 2);
  assert.equal(data.calls.filter((key) => key === 'manifest.json').length, 1);
});

test('pre-publish check verifies globally ranked pages and index/detail star agreement', async () => {
  const data = fixture(Array.from({length: 260}, (_, i) => site(i, {
    stars: i % 17 === 0 ? null : i % 43,
    starsCheckedAt: i % 17 === 0 ? null : DATE,
    ...(i === 258 ? {repo: 'Kline-/gamedb', repoUrl: 'https://github.com/Kline-/gamedb',
      url: 'https://kline-.github.io/gamedb/'} : {}),
  })));
  const directory = await mkdtemp(path.join(tmpdir(), 'vibe-stars-'));
  try {
    await forEachSequential(data.files, async ([key, value]) => {
      const filename = path.join(directory, key);
      await mkdir(path.dirname(filename), {recursive: true});
      await writeFile(filename, JSON.stringify(value));
    });
    assert.equal((await checkBrowserCatalog(directory)).sites, 260);
    const index = data.files.get('v1/index.json');
    index[258].stars += 1;
    await writeFile(path.join(directory, 'v1/index.json'), JSON.stringify(index));
    await assert.rejects(checkBrowserCatalog(directory), /Star-count mismatch for 258/);
    index[258].stars -= 1;
    index[258].starsCheckedAt = '2026-11-07T00:00:00Z';
    await writeFile(path.join(directory, 'v1/index.json'), JSON.stringify(index));
    await assert.rejects(checkBrowserCatalog(directory), /Star-check timestamp mismatch for 258/);
  } finally { await rm(directory, {recursive: true, force: true}); }
});

test('ranked exports browse directly across shard boundaries without the search index', async () => {
  const data = fixture();
  data.files.get('manifest.json').sort = 'stars-desc';
  data.files.delete('v1/index.json');
  const api = createCatalog(data.options);
  assert.deepEqual((await api.loadSites()).sites.map(s => s.id), Array.from({length: 12}, (_, i) => String(i)));
  assert.deepEqual(data.calls, ['manifest.json', 'v1/0000.json']);
  assert.deepEqual((await api.loadSites({offset: 255})).sites.map(s => s.id), ['255', '256', '257', '258', '259']);
  assert.deepEqual(data.calls, ['manifest.json', 'v1/0000.json', 'v1/0001.json']);
});

test('distinct detail shards load concurrently with a four-request maximum, preserving order', async () => {
  const data = fixture(Array.from({length: 8}, (_, i) => site(i)));
  const manifest = data.files.get('manifest.json');
  manifest.sort = 'stars-desc';
  manifest.shards = Array.from({length: 8}, (_, i) => {
    const key = 'v1/' + String(i).padStart(4, '0') + '.json';
    data.files.set(key, [site(i)]);
    return {key, count: 1};
  });
  let active = 0;
  let peak = 0;
  const api = createCatalog({...data.options, fetcher: async url => {
    active++;
    peak = Math.max(active, peak);
    await new Promise(resolve => { setImmediate(resolve); });
    active--;
    return data.options.fetcher(url);
  }});
  assert.deepEqual((await api.loadSites()).sites.map(s => s.id), ['0','1','2','3','4','5','6','7']);
  assert.equal(peak, 4);
});

test('precomputed facets, text, tag bitsets and dates match the legacy adapter across word boundaries', async () => {
  const data = fixture(Array.from({length: 67}, (_, i) => site(i, {
    name: i === 31 ? 'ＦＯＯ🎮' : 'Game ' + i,
    agents: i % 2 ? ['codex'] : [],
    metadata: {schemaVersion: 1, genres: i % 2 ? ['puzzle'] : [], languages: ['JavaScript'],
      modes: ['online-multiplayer'], playerCount: {min: 2, max: 4}},
    signals: [{term: 'Play Online', source: i % 3 ? 'page' : 'readme'}],
  })));
  const rows = data.files.get('v1/index.json');
  for (const row of rows) row.updatedAt = DATE;
  const original = createCatalog(data.options);
  const originalFacets = await original.loadFacets();
  const queries = [{genre: 'unknown'}, {mode: 'multiplayer', language: 'javascript', players: 4},
    {genre: 'puzzle', players: 1}, {agent: 'codex', source: 'page'}, {source: 'readme', terms: ['no', 'PLAY ONLINE']},
    {source: 'page', terms: ['no']}, {query: 'Foo🎮'}, {query: 'play GAME', offset: 30},
    {updatedAfter: '2026-11-06'}, {updatedAfter: '2026-11-07'}, {genre: 'puzzle', offset: 15}];
  const expected = await Promise.all(queries.map(options => original.loadSites(options)));
  Object.assign(data.files.get('manifest.json'), {sort: 'stars-desc', assetsVersion: 1});
  for (const [name, value] of Object.entries(prepareSearch(rows))) data.files.set('v1/' + name + '.json', value);
  data.files.delete('v1/index.json');
  data.calls.length = 0;
  const api = createCatalog(data.options);
  assert.equal(JSON.stringify(await api.loadFacets()), JSON.stringify(originalFacets));
  assert.deepEqual(data.calls, ['manifest.json', 'v1/facets.json']);
  assert.deepEqual(await Promise.all(queries.map(options => api.loadSites(options))), expected);
  assert.equal((await api.randomSite({query: 'foo🎮'})).site.id, '31');
  assert(!data.calls.includes('v1/index.json'));
});

test('build embeds safe JSON, preserves generation boundaries and serves Bootstrap locally', async t => {
  const root = await mkdtemp(path.join(tmpdir(), 'vibe-pages-'));
  t.after(() => rm(root, {recursive: true, force: true}));
  const input = path.join(root, 'source');
  const output = path.join(root, 'bundle');
  const generation = '1234567890abcdef1234';
  const description = '</script><script>alert(1)</script> $& 🎮';
  const data = fixture([site(0, {description, commits: 1100}), site(1, {commits: 1000})], generation);
  const manifest = data.files.get('manifest.json');
  manifest.sort = 'stars-desc';
  const key = generation + '/0001.json';
  data.files.set(key, data.files.get(manifest.shards[0].key).splice(1));
  manifest.shards[0].count = 1;
  manifest.shards.push({key, count: 1});
  await mkdir(path.join(input, 'data', generation), {recursive: true});
  await Promise.all(Array.from(data.files, ([key, value]) =>
    writeFile(path.join(input, 'data', key), JSON.stringify(value))));
  await Promise.all(['index.html', 'room.html'].map(file =>
    copyFile(new URL('../site/' + file, import.meta.url), path.join(input, file))));
  await build(input, output);
  const html = await readFile(path.join(output, 'index.html'), 'utf8');
  assert(!html.includes('<script>alert(1)</script>'));
  assert(html.includes('href="bootstrap.min.css"'));
  const embedded = JSON.parse(html.match(/id="catalog-data">([\s\S]*?)<\/script>/)[1]);
  assert.equal(embedded.sites[0].description, description);
  assert.deepEqual(embedded.sites.map(site => site.id), ['0','1']);
  const published = JSON.parse(await readFile(path.join(output, 'data/manifest.json')));
  assert.notEqual(published.generation, generation);
  await assert.rejects(readFile(path.join(output, 'data', published.generation, 'home.json')), {code: 'ENOENT'});
  assert.equal(embedded.stats.generation, published.generation);
  assert.equal(embedded.stats.eligibleSites, 2);
  assert.equal(embedded.stats.defaultCount, 2);
  assert(!Object.hasOwn(embedded.stats, 'shards'));
  assert.deepEqual(JSON.parse(await readFile(path.join(input, 'data', 'manifest.json'))), manifest);
  assert.equal((await checkBrowserCatalog(path.join(output, 'data'))).sites, 2);
});

test('activity defaults, filters, pagination and random preserve the entire ranked catalog', async () => {
  const observations = [[3000, 2], [2000, 0], [1000, 1], [1000, 0], [999, 1], [0, 0], [null, 0]];
  const data = fixture(observations.map(([commits, stars], i) => site(i, {commits, stars})));
  const manifest = data.files.get('manifest.json');
  Object.assign(manifest, {sort: 'commits-desc', assetsVersion: 1, defaultIndices: [1, 2, 3]});
  const index = data.files.get(manifest.indexKey);
  index.forEach((entry, i) => { entry.commits = observations[i][0]; });
  for (const [name, value] of Object.entries(prepareSearch(index))) data.files.set('v1/' + name + '.json', value);
  data.files.set('v1/featured.json', prepareSearch(manifest.defaultIndices.map(i => index[i])));
  data.files.delete(manifest.indexKey);
  const api = createCatalog({...data.options, fillRandomValues: a => { a[0] = 2; return a; }});
  const defaults = {minCommits: '1000', starBand: 'low'};
  const ids = async options => (await api.loadSites(options)).sites.map(site => site.id);
  assert.deepEqual(await ids(defaults), ['1','2','3']);
  assert.deepEqual(await ids({...defaults, offset: 1, limit: 1}), ['2']);
  assert.equal((await api.randomSite(defaults)).site.id, '3');
  assert.deepEqual(data.calls, ['manifest.json', 'v1/0000.json']);
  assert.deepEqual(await ids({...defaults, query: 'Game'}), ['1','2','3']);
  assert.equal(data.calls.at(-1), 'v1/featured.json');
  assert.deepEqual(await ids({...defaults, query: 'Game', offset: 1}), ['2','3']);
  assert.equal(data.calls.filter(key => key === 'v1/featured.json').length, 1);
  assert.deepEqual(await ids({...defaults, starBand: '0'}), ['1','3']);
  assert.deepEqual(await ids({minCommits: '100', starBand: '1'}), ['2','4']);
  assert.deepEqual(await ids({minCommits: 'unknown'}), ['6']);
  assert.deepEqual(await ids({starBand: 'higher'}), ['0']);
  assert.deepEqual(await ids({}), ['0','1','2','3','4','5','6']);
  assert.deepEqual(await ids({order: 'index', offset: 6}), ['6']);
  assert(!data.calls.includes(manifest.indexKey));
});

test('search worker resets cache key on onerror and retries catalog generation on 404', async t => {
  const {searchClient} = await import('../site/search-client.js');
  const previousWorker = globalThis.Worker;
  const events = [];
  t.after(() => {
    for (const worker of events) {
      if (!worker.terminated) worker.onerror?.();
    }
    globalThis.Worker = previousWorker;
  });
  globalThis.Worker = class MockWorker {
    constructor() {
      this.id = events.length;
      this.terminated = false;
      events.push(this);
    }
    postMessage({id, base}) {
      queueMicrotask(() => {
        if (this.id === 0) {
          this.onerror?.();
        } else if (base.endsWith('/v1/')) {
          this.onmessage?.({data: {id, error: '404'}});
        } else {
          this.onmessage?.({data: {id, positions: [0]}});
        }
      });
    }
    terminate() { this.terminated = true; }
  };

  const client = searchClient('https://example.org/project/data/v2/', 1, async () => ({}));
  await assert.rejects(client({query: 'puzzle'}, {}), /Search worker failed/);
  assert.equal(events[0].terminated, true);
  assert.deepEqual(await client({query: 'puzzle'}, {}), [0]);
  assert.equal(events.length, 2);

  const v1 = fixture([site(0)], 'v1');
  v1.files.get('manifest.json').assetsVersion = 1;
  const v2 = fixture([site(42)], 'v2');
  v2.files.get('manifest.json').assetsVersion = 1;
  const api = createCatalog({...v1.options, now: () => 0});
  await api.loadStats();
  v1.files.clear();
  for (const [key, value] of v2.files) v1.files.set(key, value);
  const page = await api.loadSites({query: 'Game'});
  assert.equal(page.generation, 'v2');
  assert.deepEqual(page.sites.map(s => s.id), ['42']);
  assert.equal(v1.calls.filter(key => key === 'manifest.json').length, 2);
});
