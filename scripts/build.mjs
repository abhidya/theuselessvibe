import {execFileSync} from 'node:child_process';
import {tmpdir} from 'node:os';
import {cp, mkdtemp, readFile, writeFile} from 'node:fs/promises';
import {join, resolve} from 'node:path';
import {pathToFileURL} from 'node:url';
import {parseHome} from '../site/catalog.js';
import {facetCounts, parseMetadata, TAG_FIELDS} from '../site/metadata.js';

export function prepareSearch(entries) {
  const masks = new Map();
  const words = Math.ceil(entries.length / 32);
  const dates = [];
  const search = [];
  function mark(field, tag, index) {
    const key = JSON.stringify([field, tag.toLowerCase()]);
    if (!masks.has(key)) masks.set(key, Buffer.alloc(words * 4));
    masks.get(key)[index >>> 3] |= 1 << (index & 7);
  }
  const rows = entries.map((entry, index) => {
    if (entry.commits == null) mark('minCommits', 'unknown', index);
    if (entry.commits >= 100) mark('minCommits', '100', index);
    if (entry.commits >= 1000) mark('minCommits', '1000', index);
    const band = entry.stars == null ? 'unknown' : entry.stars >= 2 ? 'higher' : String(entry.stars);
    mark('starBand', band, index);
    if (band === '0' || band === '1') mark('starBand', 'low', index);
    const metadata = parseMetadata(entry.metadata, entry.repo);
    for (const field of TAG_FIELDS) {
      const tags = metadata[field];
      if (!tags.length) mark(field, 'unknown', index);
      for (const tag of tags) {
        if (tag.toLowerCase() !== 'unknown') mark(field, tag, index);
        if (field === 'modes' && tag.includes('multiplayer')) mark(field, 'multiplayer', index);
      }
    }
    const players = metadata.playerCount;
    if (players) {
      for (let n = players.min; n <= players.max; n++) mark('players', String(n), index);
    }
    for (const field of ['agents', 'terms', 'pageTerms', 'readmeTerms']) {
      for (const term of entry[field]) mark(field, term, index);
      if (entry[field].length) mark('present', field, index);
    }
    dates.push([entry.createdAt, entry.updatedAt, entry.checkedAt].map(value => Date.parse(value)));
    const terms = [...new Set(entry.terms.map(term => term.toLowerCase()))];
    search.push([entry.repo, entry.name, entry.description, ...terms].join(' ').normalize('NFKC').toLowerCase());
    return {metadata};
  });
  const filters = Object.fromEntries(Array.from(masks, ([key, mask]) => [key, mask.toString('base64')]));
  return {facets: facetCounts(rows), filters, search, dates};
}

export async function build(source, destination) {
  if (resolve(source) === resolve(destination)) throw Error('Build output must be separate from source');
  const input = resolve(source, 'data');
  // The ranked export contains every source ID. Avoid publishing a second,
  // unranked copy of the entire catalog alongside it.
  await cp(source, destination, {recursive: true, filter: file => resolve(file) !== input});
  const root = join(destination, 'data');
  const read = async key => JSON.parse(await readFile(join(root, key), 'utf8'));
  // Repack the staged copy only. The original export and checkpoint stay intact.
  execFileSync('python3', ['scripts/activity.py', input, root], {stdio: 'inherit'});
  const manifest = await read('manifest.json');
  const {generation, eligibleSites, generatedAt, complete, searchUrl, defaultIndices} = manifest;
  if (!/^[a-f0-9]{20}$/.test(generation) || manifest.sort !== 'commits-desc') throw Error('Expected ranked export');
  const index = await read(generation + '/index.json');
  const first = defaultIndices.slice(0, 12);
  const sites = [];
  let start = 0;
  for (const shard of manifest.shards) {
    const end = start + shard.count;
    const offsets = first.filter(i => i >= start && i < end).map(i => i - start);
    if (offsets.length) {
      sites.push(read(shard.key).then(records => offsets.map(i => records[i])));
    }
    start = end;
    if (!first.length || end > first.at(-1)) break;
  }
  const cards = (await Promise.all(sites)).flat();
  const assets = prepareSearch(index);
  // Queries scoped to the default list should never need the full text index.
  assets.featured = prepareSearch(defaultIndices.map(i => index[i]));
  assets.home = {stats: {generation, eligibleSites, generatedAt, complete, searchUrl, defaultCount: defaultIndices.length}, sites: cards};
  parseHome(assets.home);
  if (index.length !== eligibleSites || cards.some((site, i) => site.id !== index[first[i]].id)) throw Error('Inconsistent home page');
  assets.rooms = index.map(({id, index, repo, name}) => ({id, index, repo, name}));
  const dir = join(destination, 'data', generation);
  await Promise.all(Object.entries(assets).map(([key, value]) =>
    writeFile(join(dir, key + '.json'), JSON.stringify(value))));
  manifest.assetsVersion = 1;
  await writeFile(join(destination, 'data/manifest.json'), JSON.stringify(manifest));
  const bootstrap = 'bootstrap.min.css';
  await cp('node_modules/bootstrap/dist/css/' + bootstrap, join(destination, bootstrap));
  const payload = JSON.stringify(assets.home).replaceAll('<', '\\u003c');
  await Promise.all(['index.html', 'room.html'].map(async name => {
    let html = await readFile(join(source, name), 'utf8');
    html = html.replace('https://cdn.jsdelivr.net/npm/bootstrap@5.3.8/dist/css/bootstrap.min.css', bootstrap);
    if (name === 'index.html') {
      html = html.replace('id="catalog-data">', () => 'id="catalog-data">' + payload);
    }
    await writeFile(join(destination, name), html);
  }));
}

if (process.argv[1] && import.meta.url === pathToFileURL(resolve(process.argv[1])).href) {
  const output = process.argv[3] || await mkdtemp(join(tmpdir(), 'vibe-pages-'));
  await build(process.argv[2] || 'site', output);
  console.log('Built Pages bundle in', output);
}
