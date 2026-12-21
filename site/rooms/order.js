/** Shared ordering is deterministic; time is used only by opt-in rotation. */
export const ROTATION_MS = 60_000;
export const MAX_HISTORY = 100;
const encoder = new TextEncoder();

export function normalizeCode(value) {
  const code = String(value ?? '').trim().toUpperCase();
  if (!/^[A-Z0-9][A-Z0-9-]{0,23}$/.test(code)) {
    throw new Error('Use 1–24 letters, numbers, or hyphens for the room code.');
  }
  return code;
}

export function modulo(position, length) {
  if (!Number.isSafeInteger(position) || !Number.isSafeInteger(length) || length < 1) {
    throw new RangeError('A room needs a valid position and at least one game.');
  }
  return ((position % length) + length) % length;
}

export function clockPosition(now, length) {
  if (!Number.isFinite(now) || now < 0) throw new RangeError('Invalid device time.');
  return modulo(Math.floor(now / ROTATION_MS), length);
}

function readCachedOrder(storage, key, length) {
  if (!storage || !key) return null;
  try {
    const raw = storage.getItem(key);
    if (!raw) return null;
    const indices = JSON.parse(raw);
    if (!Array.isArray(indices) || indices.length !== length) return null;
    const seen = new Set();
    for (const idx of indices) {
      if (!Number.isSafeInteger(idx) || idx < 0 || idx >= length || seen.has(idx)) return null;
      seen.add(idx);
    }
    return indices;
  } catch {
    return null;
  }
}

function writeCachedOrder(storage, key, indices) {
  if (!storage || !key) return;
  try {
    storage.setItem(key, JSON.stringify(indices));
  } catch { /* Storage is optional. */ }
}

/** SHA-256 ranking is a seeded permutation, independent of server/index order or locale. */
export async function roomOrder(code, entries, subtle = globalThis.crypto.subtle, { edition = null, storage = undefined } = {}) {
  code = normalizeCode(code);
  if (!entries.length) throw new Error('No games are available in this catalog yet.');
  const ids = new Set();
  for (const entry of entries) {
    if (typeof entry.id !== 'string' || !entry.id || ids.has(entry.id)) {
      throw new Error('The room catalog contains invalid or duplicate game IDs.');
    }
    ids.add(entry.id);
  }
  let cache = storage;
  if (cache === undefined) {
    try { cache = globalThis.sessionStorage ?? null; } catch { cache = null; }
  }
  const cacheKey = edition ? `room-order-v1:${code}:${edition}` : null;
  const cached = readCachedOrder(cache, cacheKey, entries.length);
  if (cached) return cached.map(idx => entries[idx]);
  const ranked = [];
  // Bounded batches avoid queuing thousands of crypto operations at once.
  async function rankBatch(start) {
    const batch = entries.slice(start, start + 128);
    ranked.push(...await Promise.all(batch.map(async (entry, offset) => {
      const bytes = await subtle.digest('SHA-256', encoder.encode(JSON.stringify(['room-v1', code, entry.id])));
      const rank = Array.from(new Uint8Array(bytes), byte => byte.toString(16).padStart(2, '0')).join('');
      return { entry, idx: start + offset, key: `${rank}:${entry.id}` };
    })));
    if (start + 128 < entries.length) await rankBatch(start + 128);
  }
  await rankBatch(0);
  ranked.sort((a, b) => a.key < b.key ? -1 : a.key > b.key ? 1 : 0);
  writeCachedOrder(cache, cacheKey, ranked.map(item => item.idx));
  return ranked.map(item => item.entry);
}
