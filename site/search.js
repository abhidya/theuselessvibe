import {FILTER_FIELDS} from './metadata.js';

// Each bit is a physical catalog position, already ranked by the exporter.
export async function findPositions(total, filter, extra, read) {
  if (filter.featuredCount !== undefined) {
    const subset = await read('featured');
    total = filter.featuredCount;
    read = name => subset[name];
  }
  const groups = [];
  if (filter.minCommits) groups.push([['minCommits', filter.minCommits]]);
  if (filter.starBand) groups.push([['starBand', filter.starBand]]);
  for (const [key, field] of Object.entries({...FILTER_FIELDS, players: 'players'})) {
    if (extra[key] !== '') groups.push([[field, String(extra[key])]]);
  }
  if (filter.agent !== 'all') groups.push([['agents', filter.agent]]);
  const source = filter.source === 'any' ? 'terms' : filter.source + 'Terms';
  if (filter.terms.length) groups.push(filter.terms.map(term => [source, term]));
  else if (source !== 'terms') groups.push([['present', source.toLowerCase()]]);
  const dates = [extra.createdAfter, extra.updatedAfter, extra.checkedAfter].map(value => value ? Date.parse(value) : null);
  const [masks, text, times] = await Promise.all([
    groups.length && read('filters'), filter.words.length && read('search'), dates.some(v => v !== null) && read('dates'),
  ]);
  if ((text && text.length !== total) || (times && times.length !== total)) throw Error('Incomplete search data');
  const result = new Uint32Array(Math.ceil(total / 32)).fill(0xffffffff);
  for (const group of groups) {
    const union = new Uint32Array(result.length);
    for (const key of group) {
      const encoded = masks[JSON.stringify(key)];
      if (!encoded) continue;
      const bytes = atob(encoded);
      if (bytes.length !== union.byteLength) throw Error('Invalid filter length');
      for (let i = 0; i < bytes.length; i++) union[i >>> 2] |= bytes.charCodeAt(i) << (8 * (i & 3));
    }
    for (let i = 0; i < result.length; i++) result[i] &= union[i];
  }
  const positions = [];
  for (let i = 0; i < result.length; i++) {
    for (let bits = result[i]; bits; bits &= bits - 1) {
      const index = i * 32 + 31 - Math.clz32(bits & -bits);
      if (index >= total) break;
      if (text && !filter.words.every(word => text[index].includes(word))) continue;
      if (times && dates.some((min, n) => min !== null && (times[index][n] === null || times[index][n] < min))) continue;
      positions.push(index);
    }
  }
  return positions;
}
