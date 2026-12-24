import {createCatalog, parseHome} from './catalog.js';
import {FILTER_FIELDS, metadataFilters, hasMetadataFilters} from './metadata.js';
import { createTrail, safeEntry } from './trail.js';

const $ = id => document.getElementById(id);
const PROJECT = 'https://github.com/abhidya/theuselessvibe';
const state = {
  minCommits: '1000', starBand: 'low',
  adapter: null, stats: null, query: '', tags: metadataFilters(), loading: false, busy: false,
  request: 0, selectionRequest: 0, nextOffset: null, generation: null,
  total: 0, shown: 0, seen: new Set(), site: null,
};
let storage = null;
try { storage = window.localStorage; } catch { /* Storage is optional. */ }
const trail = createTrail(storage);
const count = new Intl.NumberFormat();
const hasFilters = () => Boolean(state.query) || hasMetadataFilters(state.tags);
const activityEnabled = () => state.stats?.defaultCount !== undefined;
const defaultView = () => state.minCommits === '1000' && state.starBand === 'low';
const filters = () => ({
  query: state.query, ...state.tags,
  ...(activityEnabled() ? {minCommits: state.minCommits, starBand: state.starBand} : {}),
});
let searchTimer;

function sourceURL(site) {
  if (!site || typeof site.repo !== 'string' || !/^[a-z0-9-]+\/[a-z0-9._-]+$/i.test(site.repo)) return null;
  return `https://github.com/${site.repo}`;
}
function validSite(site) {
  try {
    const url = new URL(site.url);
    return typeof site.id === 'string' && sourceURL(site) && url.protocol === 'https:' &&
      !url.username && !url.password && !url.port &&
      url.hostname === `${site.repo.split('/')[0].toLowerCase()}.github.io`;
  } catch { return false; }
}
function reportURL(site, notGame) {
  const url = new URL(`${PROJECT}/issues/new`);
  url.search = new URLSearchParams({ template: notGame ? 'not-a-game.yml' : 'report-site.yml',
    title: `[${notGame ? 'Not a game' : 'Site report'}] ${site.repo}`,
    'site-url': site.url, 'source-repository': sourceURL(site) });
  return url.href;
}
function external(label, href, className) {
  const link = document.createElement('a');
  link.textContent = label; link.href = href; link.className = className;
  link.target = '_blank'; link.rel = 'noopener noreferrer';
  return link;
}
function siteCard(site) {
  const column = document.createElement('div'); column.className = 'col';
  const card = document.createElement('article'); card.className = 'card site-card h-100';
  const body = document.createElement('div'); body.className = 'card-body d-flex flex-column';
  const title = document.createElement('h3'); title.className = 'card-title h5';
  const visit = external(site.name, site.url, 'card-site-link link-dark text-decoration-none');
  visit.setAttribute('aria-label', `Play ${site.name} here`);
  visit.addEventListener('click', event => {
    if (event.button === 0 && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey) {
      event.preventDefault(); navigateToGame(site);
    }
  });
  title.append(visit);
  const author = document.createElement('p'); author.className = 'card-repo small text-body-secondary';
  author.textContent = site.repo;
  const stars = document.createElement('p'); stars.className = 'card-stars small text-body-secondary';
  stars.textContent = site.stars === null ? 'GitHub stars: unknown' :
    `${count.format(site.stars)} GitHub ${site.stars === 1 ? 'star' : 'stars'} (last collected)`;
  if (site.starsCheckedAt) stars.title = `Star count collected ${new Date(site.starsCheckedAt).toISOString()}`;
  if (activityEnabled()) {
    const commits = site.commits === null ? 'Unknown commits' : count.format(site.commits) + (site.commits === 1 ? ' commit' : ' commits');
    stars.textContent = commits + ' · ' + stars.textContent;
  }
  const description = document.createElement('p'); description.className = 'card-text small text-body-secondary';
  description.textContent = site.description || 'An overlooked project. Open it and explore.';
  const actions = document.createElement('div'); actions.className = 'mt-auto pt-2 d-flex flex-wrap gap-3 small';
  const play = document.createElement('button'); play.type = 'button'; play.className = 'btn btn-outline-danger btn-sm';
  play.textContent = 'Play →'; play.addEventListener('click', () => navigateToGame(site));
  actions.append(play, external('Source ↗', sourceURL(site), 'link-secondary align-self-center'));
  const tags = document.createElement('div'); tags.className = 'd-flex flex-wrap gap-1 mb-2';
  for (const value of [...(site.metadata?.genres || []), ...(site.metadata?.modes || [])].slice(0, 2)) {
    const badge = document.createElement('span'); badge.className = 'badge text-bg-light border';
    badge.textContent = value.replaceAll('-', ' '); badge.title = 'Declared metadata, not gameplay verification'; tags.append(badge);
  }
  body.append(title, author, stars, tags, description, metadataDetails(site), actions); card.append(body); column.append(card); return column;
}
function metadataDetails(site) {
  const details = document.createElement('details'); details.className = 'small mb-3';
  const summary = document.createElement('summary'); summary.textContent = 'Game details & evidence'; details.append(summary);
  const metadata = site.metadata;
  const explanation = document.createElement('p'); explanation.className = 'text-body-secondary mt-2';
  explanation.textContent = metadata?.evidence?.length ? 'Declared = author statement. Detected = source signature. Neither proves gameplay works.' : 'Metadata has not been established for this game yet.';
  details.append(explanation);
  for (const [label, field] of [['Genre','genres'],['Mode','modes'],['Programming language','languages'],['Page language','contentLanguages'],['Engine','engines'],['Controls','controls']]) {
    const line = document.createElement('p'); line.className = 'mb-1';
    line.textContent = `${label}: ${metadata?.[field]?.join(', ') || 'Unknown'}`; details.append(line);
  }
  if (metadata?.playerCount) {
    const players = document.createElement('p'); players.textContent = `Players (declared): ${metadata.playerCount.min}–${metadata.playerCount.max}`; details.append(players);
  }
  for (const e of metadata?.evidence || []) {
    const p = document.createElement('p'); p.className = 'mb-2';
    // catalog.js validates evidence origins; textContent prevents README markup injection.
    const source = external(`${e.strength}: ${e.rule} ↗`, e.url, 'link-secondary');
    p.append(source, document.createTextNode(` — ${e.excerpt}`)); details.append(p);
  }
  const dates = document.createElement('p'); dates.className = 'text-body-secondary mt-2';
  const format = value => value && Number.isFinite(Date.parse(value)) ? new Date(value).toISOString().slice(0,10) : 'Unknown';
  dates.textContent = `Repo created: ${format(site.createdAt)} · Updated: ${format(site.updatedAt)} · Link checked: ${format(site.checkedAt)}. Mobile, embedding and gameplay compatibility: unverified.`;
  details.append(dates);
  if (site.starsCheckedAt) {
    const observation = document.createElement('p'); observation.className = 'text-body-secondary';
    observation.textContent = `Star count collected: ${new Date(site.starsCheckedAt).toISOString()}. Counts are not live.`;
    details.append(observation);
  }
  return details;
}
async function loadMetadataFilters() {
  if (!state.adapter?.loadFacets) return;
  $('metadata-filter-status').textContent = 'Loading available game details…';
  try {
    const result = await state.adapter.loadFacets();
    for (const [filter, field] of Object.entries(FILTER_FIELDS)) {
      const select = $(`filter-${filter}`);
      if (!select) continue;
      const saved = select.value;
      select.replaceChildren(new Option('Any', ''));
      const entries = Object.entries(result.facets[field] || {}).sort(([a],[b]) => a < b ? -1 : a > b ? 1 : 0);
      for (const [value, count] of entries) select.append(new Option(`${value === 'unknown' ? 'Unknown' : value.replaceAll('-', ' ')} (${count})`, value.toLowerCase()));
      // Preserve a chosen filter across a new catalog, even if it now has zero results.
      if (saved && ![...select.options].some(o => o.value === saved)) select.append(new Option(`${saved} (0)`, saved));
      select.value = saved;
    }
    $('metadata-filter-status').textContent = 'Filters apply to Browse and Play random. Counts describe this catalog snapshot.';
  } catch { $('metadata-filter-status').textContent = 'Could not load tag options. Close and reopen Filters to retry.'; }
}
function playerVisible() { return $('game-player').open; }
function selectionCount() {
  if (hasFilters() || state.generation) return state.total;
  if (activityEnabled() && defaultView()) return state.stats.defaultCount;
  if (activityEnabled() && (state.minCommits || state.starBand)) return 0;
  return state.stats?.eligibleSites ?? 0;
}
function updateControls() {
  const available = selectionCount();
  $('random-button').disabled = !state.adapter || !available || state.busy;
  $('random-button').setAttribute('aria-busy', String(state.busy));
  $('random-button-label').textContent = state.busy ? 'Choosing a game…' : state.loading && !available ? 'Loading the collection…' :
    available ? `${count.format(available)} ${hasFilters() ? 'matching ' : ''}links to explore.` : 'No matching games in this snapshot.';
  if (activityEnabled() && defaultView() && !hasFilters() && !state.busy && !state.loading) {
    $('random-button-label').textContent = count.format(available) + ' games with 1,000+ commits and 0–1 stars.';
  }
  $('resume-button').hidden = !trail.current;
  $('player-previous').disabled = !trail.canPrevious;
  $('player-next').disabled = state.busy || (!trail.canForward && (!state.adapter || !available));
  $('player-history').disabled = !trail.entries.length;
  $('activity-filters').hidden = !activityEnabled();
  $('default-games').hidden = defaultView() && !hasFilters();
  $('all-games').hidden = !state.minCommits && !state.starBand && !hasFilters();
  $('clear-filters').hidden = !hasFilters();
  const active = Object.values(state.tags).filter(v => v !== '').length;
  $('active-filter-count').textContent = active ? `(${active})` : '';
  $('load-more').disabled = state.loading;
  $('site-grid').setAttribute('aria-busy', String(state.loading));
}
function directoryMessage(title, message, retry = false) {
  $('directory-state-title').textContent = title; $('directory-state-description').textContent = message;
  $('directory-state').hidden = false; $('retry-button').hidden = !retry;
}
function renderStats(stats) {
  state.stats = stats;
  $('eligible-count').textContent = count.format(stats.eligibleSites);
  $('catalog-notice').hidden = stats.complete || !stats.eligibleSites;
  $('catalog-notice').textContent = 'Collection is still in progress. Counts show checked links, not every matching repository.';
  const ranking = activityEnabled()
    ? 'Sorted by commits, then stars, highest first. Unknown counts come last.'
    : 'Most-starred games appear first, using the latest collected counts.';
  $('updated-at').textContent = `Catalog updated ${new Date(stats.generatedAt).toLocaleDateString()}. ${ranking}`;
  const search = new URL(stats.searchUrl);
  if (search.protocol === 'https:' && search.hostname === 'github.com' && search.pathname === '/search') $('search-link').href = search.href;
}
async function loadPage(reset = false, initialPage = null) {
  if (!state.adapter) return;
  const request = ++state.request;
  const offset = reset ? 0 : state.nextOffset;
  if (offset === null) return;
  state.loading = true;
  if (reset) {
    state.shown = 0; state.total = 0; state.seen.clear(); state.generation = null;
    $('site-grid').replaceChildren(); $('load-more').hidden = true; $('directory-count').textContent = '';
    directoryMessage('Loading games…', 'Getting your selection ready.');
  }
  $('load-status').textContent = ''; updateControls();
  try {
    const result = initialPage ?? await state.adapter.loadSites({ ...filters(), offset, limit: 12 });
    if (request !== state.request) return;
    if (state.generation && result.generation !== state.generation) { await loadPage(true); return; }
    if (state.stats && state.stats.generation !== result.generation) {
      const stats = await state.adapter.loadStats();
      if (request !== state.request) return;
      if (stats.generation !== result.generation) { await loadPage(true); return; }
      renderStats(stats);
      if ($('metadata-filters').open) void loadMetadataFilters();
    }
    state.generation = result.generation; state.total = result.total; state.nextOffset = result.nextOffset;
    for (const site of result.sites) {
      if (!validSite(site) || state.seen.has(site.id)) continue;
      state.seen.add(site.id); state.shown++; $('site-grid').append(siteCard(site));
    }
    $('directory-state').hidden = state.shown > 0;
    if (!state.shown) directoryMessage('No games found.', activityEnabled() ? 'Try All games to see the full collection.' : hasFilters() ? 'Try fewer filters or clear your search.' : 'The collector has not published any matching links yet.');
    $('directory-count').textContent = state.shown ? `Showing ${count.format(state.shown)} of ${count.format(state.total)}` : '';
    $('load-more').hidden = state.nextOffset === null;
  } catch {
    if (request !== state.request) return;
    if (reset) directoryMessage('The collection could not load.', 'Try again. Your play history is still available.', true);
    else $('load-status').textContent = 'Could not load more games. Try again.';
  } finally { if (request === state.request) { state.loading = false; updateControls(); } }
}
function openDialog(id) { if (!$(id).open) $(id).showModal(); }
function closeDialog(id) { if ($(id).open) $(id).close(); }
function renderHistory() {
  const list = $('player-history-list'); list.replaceChildren();
  trail.entries.map((site, index) => ({site, index})).reverse().forEach(({site, index}) => {
    const button = document.createElement('button'); button.type = 'button';
    button.className = 'list-group-item list-group-item-action';
    button.setAttribute('aria-current', String(index === trail.cursor));
    const name = document.createElement('strong'); name.textContent = site.name;
    const repo = document.createElement('small'); repo.textContent = site.repo;
    button.append(name, repo); button.addEventListener('click', () => navigateHistory(index)); list.append(button);
  });
  $('player-history-empty').hidden = trail.entries.length > 0;
}
function openPlayer(site) {
  state.site = site;
  closeDialog('player-history-drawer'); closeDialog('player-more-dialog');
  $('player-name').textContent = site.name; $('player-repo').textContent = site.repo;
  $('player-direct').href = site.url; $('player-star').href = sourceURL(site); $('player-report').href = reportURL(site);
  $('player-not-game').href = reportURL(site, true);
  $('player-loading').textContent = 'Loading game…'; $('player-loading').hidden = false;
  // Replace the browsing context, not just src: previous games cannot add
  // navigations to this player's trail, keep audio running or retain focus.
  const frame = document.createElement('iframe'); frame.id = 'player-frame'; frame.title = `Game: ${site.name}`;
  frame.referrerPolicy = 'no-referrer'; frame.allow = 'autoplay; fullscreen; gamepad'; frame.allowFullscreen = true;
  const crossOrigin = new URL(site.url).origin !== location.origin;
  frame.setAttribute('sandbox', `allow-scripts allow-forms allow-pointer-lock${crossOrigin ? ' allow-same-origin' : ''}`);
  frame.addEventListener('load', () => {
    if ($('player-frame') === frame) $('player-loading').hidden = true;
    // load cannot prove a cross-origin game works; More always offers direct-open.
  });
  frame.src = site.url; $('solo-frame-host').replaceChildren(frame);
  document.body.classList.add('player-active'); openDialog('game-player');
  updateControls(); $('player-next').focus({preventScroll: true});
}
function locationFor(site) {
  const url = new URL(location.href); url.searchParams.delete('play');
  if (site) url.searchParams.set('play', site.id);
  return url.pathname + url.search + url.hash;
}
function navigateToGame(site) {
  if (!validSite(site)) return;
  const entry = trail.visit(site); if (!entry) return;
  state.selectionRequest++; state.busy = false;
  history.pushState({uselessVibe: 1, id: entry.id, cursor: trail.cursor, site: entry}, '', locationFor(entry)); openPlayer(entry);
}
function navigateHistory(index) {
  const site = trail.goto(index); if (!site) return;
  state.selectionRequest++; state.busy = false;
  history.pushState({uselessVibe: 1, id: site.id, cursor: trail.cursor, site: safeEntry(site)}, '', locationFor(site)); openPlayer(site);
}
function showHome() {
  state.selectionRequest++; state.busy = false; state.site = null;
  closeDialog('player-history-drawer'); closeDialog('player-more-dialog'); closeDialog('game-player');
  $('solo-frame-host').replaceChildren(); document.body.classList.remove('player-active'); updateControls();
}
function closePlayer() { history.pushState({uselessVibe: 1, id: null}, '', locationFor(null)); showHome(); }
function restoreNavigation(event) {
  const stored = event?.state;
  const ownState = stored?.uselessVibe === 1;
  const id = ownState ? stored.id : new URL(location.href).searchParams.get('play');
  let site = null;
  if (typeof id === 'string') {
    const cursor = ownState && Number.isInteger(stored.cursor) ? stored.cursor : -1;
    const entry = trail.entries[cursor];
    site = entry?.id === id ? trail.goto(cursor) : trail.byId(id);
    // Browser entries outlive branches and the bounded local trail. Keep their
    // own validated snapshot so Back/Forward and refresh can still reopen them.
    if (!site && ownState) {
      const snapshot = safeEntry(stored.site);
      if (snapshot?.id === id) site = trail.visit(snapshot);
    }
  }
  state.selectionRequest++; state.busy = false;
  if (site && validSite(site)) openPlayer(site); else showHome();
}
async function takeDetour() {
  if (!state.adapter || state.busy || !selectionCount()) return;
  state.busy = true; const request = ++state.selectionRequest; updateControls();
  $('random-status').textContent = '';
  try {
    async function choose(remaining) {
      const result = await state.adapter.randomSite(filters());
      if (request !== state.selectionRequest || !remaining || selectionCount() === 1 ||
          !trail.recentIds.has(result.site.id)) return result;
      return choose(remaining - 1);
    }
    const result = await choose(5);
    if (request !== state.selectionRequest) return;
    if (!validSite(result?.site)) throw new Error('Invalid game');
    navigateToGame(result.site);
  } catch {
    if (request !== state.selectionRequest) return;
    const message = 'Could not choose a game. Try again or change your search.';
    $('random-status').textContent = message;
    if (playerVisible()) { $('player-loading').textContent = message; $('player-loading').hidden = false; }
  } finally { if (request === state.selectionRequest) state.busy = false; updateControls(); }
}
function applySearch() {
  if (!$('filter-form').reportValidity()) return;
  if (activityEnabled()) {
    state.minCommits = $('commit-filter').value;
    state.starBand = $('star-filter').value;
  }
  clearTimeout(searchTimer); state.query = $('catalog-query').value.trim();
  state.tags = metadataFilters(Object.fromEntries([...document.querySelectorAll('[data-metadata-filter]')].map(el => [el.dataset.metadataFilter, el.type === 'number' && el.value !== '' ? Number(el.value) : el.value])));
  state.selectionRequest++; state.busy = false; void loadPage(true);
}
$('random-button').addEventListener('click', takeDetour);
$('resume-button').addEventListener('click', () => navigateHistory(trail.cursor));
$('player-next').addEventListener('click', () => {
  if (trail.canForward) navigateHistory(trail.cursor + 1); else void takeDetour();
});
$('player-previous').addEventListener('click', () => { if (trail.canPrevious) navigateHistory(trail.cursor - 1); });
$('player-history').addEventListener('click', () => {
  renderHistory(); $('player-history').setAttribute('aria-expanded', 'true'); openDialog('player-history-drawer');
});
$('player-history-close').addEventListener('click', () => closeDialog('player-history-drawer'));
$('player-history-drawer').addEventListener('close', () => $('player-history').setAttribute('aria-expanded', 'false'));
$('player-more').addEventListener('click', () => openDialog('player-more-dialog'));
$('player-more-close').addEventListener('click', () => closeDialog('player-more-dialog'));
$('player-close').addEventListener('click', closePlayer);
$('game-player').addEventListener('cancel', event => { event.preventDefault(); closePlayer(); });
window.addEventListener('popstate', restoreNavigation);
$('filter-form').addEventListener('submit', event => { event.preventDefault(); applySearch(); });
$('catalog-query').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(applySearch, 220); });
function clearSearch() {
  $('catalog-query').value = '';
  document.querySelectorAll('[data-metadata-filter]').forEach(el => { el.value = ''; });
  applySearch();
}
$('clear-filters').addEventListener('click', clearSearch);
$('all-games').addEventListener('click', () => {
  $('commit-filter').value = ''; $('star-filter').value = ''; clearSearch();
});
$('default-games').addEventListener('click', () => {
  $('commit-filter').value = '1000'; $('star-filter').value = 'low'; clearSearch();
});
$('commit-filter').addEventListener('change', applySearch);
$('star-filter').addEventListener('change', applySearch);
$('metadata-filters').addEventListener('toggle', () => { if ($('metadata-filters').open) void loadMetadataFilters(); });
document.querySelectorAll('[data-metadata-filter]').forEach(el => el.addEventListener('change', () => { if ($('filter-form').reportValidity()) applySearch(); }));
$('load-more').addEventListener('click', () => void loadPage());
$('retry-button').addEventListener('click', () => void initialize());
async function initialize() {
  state.loading = true; updateControls();
  try {
    let initialPage;
    const data = $('catalog-data');
    if (data?.textContent && !state.adapter) {
      try { initialPage = parseHome(JSON.parse(data.textContent)); } catch { /* Fetch a clean manifest instead. */ }
      data.remove();
    }
    state.adapter = createCatalog();
    renderStats(initialPage?.stats ?? await state.adapter.loadStats());
    updateControls();
    await loadPage(true, hasFilters() || !defaultView() ? null : initialPage);
  } catch { directoryMessage('The collection could not load.', 'Try again when a catalog is available.', true); }
  finally { state.loading = false; updateControls(); }
}
updateControls();
restoreNavigation({state: history.state});
void initialize();
