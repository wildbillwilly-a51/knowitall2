/* KnowItAll2 app: plain JavaScript, no build step. Every view reads the live
   database through the local server; nothing here is precomputed. Words on
   screen are for someone who is not a developer, including someone watching
   over the user's shoulder; technical detail, search words and the exact
   wording of memories sit behind "Details". */
'use strict';

// The same page runs on the KnowItAll2 server, under /dashboard/, where it shows the shared memory and every
// connected computer behind the admin's sign-in. Under /dashboard/computers/<id>/ it is
// one computer's own app, exactly as it looks there, with every read answered live by that computer.
const PLACE = document.body.dataset.place || 'local';
const SERVER = PLACE === 'server';
const COMPUTER = PLACE === 'computer' ? document.body.dataset.computer : null;
const BASE = SERVER ? '/dashboard' : COMPUTER ? `/dashboard/computers/${COMPUTER}` : '';
const READ_ONLY_WORDS = 'This is a view of that computer from the server, so it only looks. To change something, use KnowItAll2 on that computer.';

const REFRESH_MS = 5000;
const FEED_MS = 3000;
const SUMMARY_MS = 30000;
const HEARTBEAT_MS = 30000;
const TIMES_MS = 15000;

const state = {
  key: null,
  window: Math.random().toString(36).slice(2) + Date.now().toString(36),
  tz: new Date().getTimezoneOffset(),
  view: null,
  gen: 0,           // which page is showing; an answer meant for an earlier page is dropped
  refresh: null,
  busy: false,
  online: null,
  updated: null,    // when the page's data last came in
  timers: [],       // the page's own timers, stopped when it is left
  traceSkip: 0,
  computer: null,
  homeRefresh: null,
  profile: null,
};

// iPad can pan its visual viewport for the hardware shortcut bar. This page
// scrolls normally, so compensate only the extra pan, never document scrolling.
(function tabletBar() {
  const viewport = window.visualViewport;
  if (!viewport || !(/iPad/.test(navigator.userAgent) ||
      (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1))) return;
  const style = document.documentElement.style;
  let applied = 0;
  function sync() {
    const field = document.activeElement;
    const editing = field && (field.isContentEditable || field.matches('textarea, input:not([type=checkbox]):not([type=radio]):not([type=button])'));
    const shrink = window.innerHeight - viewport.height;
    const pan = editing && viewport.scale === 1 && shrink > 0 && shrink <= 120 ?
      Math.max(0, Math.min(shrink, viewport.pageTop - window.scrollY)) : 0;
    // Leave room for a field at the very bottom of the visible area.
    const bottom = pan ? field.getBoundingClientRect().bottom - applied : 0;
    applied = pan ? Math.min(pan, Math.max(0, viewport.height + pan - bottom)) : 0;
    style.setProperty('--tablet-pan', pan + 'px');
    style.setProperty('--tablet-content', applied + 'px');
  }
  const update = () => requestAnimationFrame(sync);
  for (const event of ['scroll', 'resize']) viewport.addEventListener(event, update);
  for (const event of ['focusin', 'focusout']) document.addEventListener(event, update);
  update();
})();

/* ---------- The key, safely ---------- */

function storageGet(name) {
  try { return window.sessionStorage.getItem(name); } catch (e) { return null; }
}
function storageSet(name, value) {
  try { window.sessionStorage.setItem(name, value); } catch (e) { /* this window only */ }
}

// An address from an older shortcut may still carry a key; the page needs none, so it is dropped.
(function dropKey() {
  if (/[#&]key=/.test(location.hash)) history.replaceState(null, '', location.pathname + '#/home');
})();

/* ---------- HTML that is always escaped ---------- */

class Raw { constructor(text) { this.text = text; } toString() { return this.text; } }
function raw(text) { return new Raw(text); }
function esc(value) {
  return String(value).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function part(value) {
  if (value instanceof Raw) return value.text;
  if (Array.isArray(value)) return value.map(part).join('');
  if (value === null || value === undefined || value === false) return '';
  return esc(value);
}
function html(strings, ...values) {
  let out = strings[0];
  values.forEach((value, index) => { out += part(value) + strings[index + 1]; });
  return raw(out);
}

/* ---------- Talking to the server ---------- */

class AppError extends Error {}
// An answer that arrived after the user moved to another page; it is dropped, not shown.
class Stale extends Error {}

async function api(path, options = {}) {
  if (COMPUTER && options.method && options.method !== 'GET') throw new AppError(READ_ONLY_WORDS);
  const headers = { 'X-KnowItAll2-Window': state.window };
  const init = { method: options.method || 'GET', headers, cache: 'no-store' };
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.body);
  }
  let response;
  try {
    response = await fetch(BASE + path, init);
  } catch (e) {
    setOnline(false);
    throw new AppError(SERVER || COMPUTER ? 'The KnowItAll2 server is not answering. This page comes back when it does.'
      : 'KnowItAll2 is not running. Open it from its shortcut in the Start menu, and this page comes back.');
  }
  setOnline(true);
  let data = {};
  try { data = await response.json(); } catch (e) { data = {}; }
  if (response.status === 401) {
    showLocked();
    throw new AppError('This browser is not signed in (no key).');
  }
  if (!response.ok) throw new AppError(data.error || `KnowItAll2 answered ${response.status}.`);
  return data;
}

// The page's data: dropped when the page was left meanwhile, and marks the page as just updated.
async function load(token, path, options = {}) {
  const data = await api(path, options);
  if (token !== state.gen) throw new Stale();
  if ((!options.method || options.method === 'GET') && options.fresh !== false) markUpdated();
  return data;
}

function withTz(path) {
  return path + (path.includes('?') ? '&' : '?') + 'tz=' + encodeURIComponent(state.tz);
}

function setOnline(online) {
  if (state.online === online) return;
  state.online = online;
  const element = document.getElementById('connection');
  element.className = 'connection ' + (online ? 'online' : 'offline');
  element.querySelector('.label').textContent = online ? 'Connected' : 'Not connected';
  updateStatus();
}

function markUpdated() {
  state.updated = Date.now();
  updateStatus();
}

// "Connected" says the window reaches the app; "updated" says how old the numbers on the page are.
function updateStatus() {
  const element = document.getElementById('page-status');
  if (!element) return;
  const age = state.updated ? Math.round((Date.now() - state.updated) / 1000) : null;
  const ago = age === null ? 'loading' : age < 5 ? 'updated just now' : age < 90 ? `updated ${age} s ago` : `updated ${Math.round(age / 60)} min ago`;
  const stale = state.online === false || (age !== null && age > 90);
  element.className = 'status' + (stale ? ' stale' : '');
  element.querySelector('.word').textContent = state.online === false ? 'Not connected' : 'Connected';
  element.querySelector('.ago').textContent = state.online === false && state.updated ? `showing what it had ${ago.replace('updated ', '')}` : ago;
}

function heartbeat() {
  if (COMPUTER) refreshComputerFrame();
  api('/api/ping').then((data) => {
    document.getElementById('version').textContent = (SERVER ? 'Server version ' : 'Version ') + data.version;
    if (COMPUTER) setOnline(true);
    // The server was updated under this page: load the new version's page.
    if (SERVER && state.version && state.version !== data.version) location.reload();
    state.version = data.version;
  }).catch(() => {});
}

/* ---------- Words: plain labels for what KnowItAll2 stores ---------- */

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

const KIND_WORDS = {
  fact: 'Fact', procedure: 'How-to', decision: 'Decision', lesson: 'Lesson learned', rule: 'Your rule', note: 'Note',
};
const KIND_NOUNS = {
  fact: 'fact', procedure: 'how-to', decision: 'decision', lesson: 'lesson', rule: 'rule', note: 'note',
};
const VERIFICATION_WORDS = { user_stated: 'You said so', observed: 'Seen in action', unverified: 'Not checked yet' };
const VERIFICATION_HELP = {
  user_stated: 'Your own words. It does not fade, and only you can change it.',
  observed: 'An agent saw this in the output of something it ran.',
  unverified: 'An agent concluded this without seeing proof. Agents treat it as a lead to check.',
};
const AGENT_WORDS = {
  'claude-code': 'Claude Code', codex: 'Codex', app: 'You', cli: 'You', KnowItAll2: 'KnowItAll2', learner: 'Learning',
  maintenance: 'Tidy-up', catalog: 'Sorting', update: 'Update', 'tool-rules': 'Tool rules',
};
const OUTCOME_WORDS = {
  shown: 'gave background', empty: 'nothing to give', found: 'found something', nothing: 'found nothing',
  saved: 'saved', updated: 'updated', 'already known': 'already known', 'saved with a question': 'saved, with a question',
  rejected: 'turned down', retired: 'forgotten', restored: 'brought back', confirmed: 'confirmed', asked: 'asked',
  ok: 'done', 'nothing new': 'nothing new', stopped: 'stopped', 'partly failed': 'partly failed',
  'waiting for budget': 'waiting for its daily limit', 'waiting for agent': 'waiting for its agent', 'merged duplicate': 'merged a duplicate',
  'replaced outdated': 'replaced an outdated one', 'retired snapshot': 'removed a temporary note', combined: 'combined notes',
  'learning on': 'learning turned on', 'learning off': 'learning turned off', limits: 'limits changed',
  check: 'asked to check', 'find out': 'asked to find out', 'catch up': 'catching up', shortcut: 'shortcut',
  use_new: 'newer one kept', keep_mine: 'older one kept', keep_both: 'both kept', make_rule: 'made a rule',
  keep_note: 'kept as a note', forget: 'forgotten', keep: 'kept', 'nothing to review': 'nothing to review',
  moved: 'moved to another project',
};
const REASON_WORDS = {
  'evidence not in the session': "the agent couldn't show where it saw this",
  length: 'too short or too long', 'secret': 'it contained a password or key', kind: "unclear what kind of note it was",
  scope: 'unclear where it applies', 'not accepted by memory': "it couldn't be saved",
};
const TONES = {
  ok: ['saved', 'found', 'shown', 'ok', 'restored', 'updated', 'learning on', 'confirmed', 'use_new', 'keep_mine',
    'keep_both', 'make_rule', 'keep', 'moved'],
  accent: ['saved with a question', 'asked', 'merged duplicate', 'replaced outdated', 'retired snapshot', 'combined', 'check',
    'find out', 'catch up'],
  bad: ['rejected', 'stopped', 'failed', 'partly failed'],
  warn: ['retired', 'learning off', 'waiting for budget', 'waiting for agent', 'forget'],
};
const STATUS_TONES = { ready: 'ok', partial: 'warn', mentioned: '', project: 'teal', practice: 'teal', other: '' };

function tone(outcome) {
  for (const [name, outcomes] of Object.entries(TONES)) {
    if (outcomes.includes(outcome)) return name;
  }
  return '';
}
function outcomeChip(outcome) {
  return outcome ? html`<span class="chip ${tone(outcome)}">${OUTCOME_WORDS[outcome] || outcome}</span>` : '';
}
function kindWord(kind) { return KIND_WORDS[kind] || kind; }
function kindNoun(kind) { return KIND_NOUNS[kind] || 'note'; }
function agentWord(agent) { return AGENT_WORDS[agent] || agent || 'KnowItAll2'; }
function verificationChip(verification) {
  const shade = verification === 'user_stated' ? 'ok' : verification === 'observed' ? 'accent' : '';
  return html`<span class="chip ${shade}" title="${VERIFICATION_HELP[verification] || ''}">${VERIFICATION_WORDS[verification] || verification}</span>`;
}
function scopeWord(item) {
  return item.scope === 'project' ? `Only in ${item.project_name || 'one project'}` : 'Everywhere';
}
function reasonWord(reason) { return REASON_WORDS[reason] || reason; }
// A learning run counts outcomes such as "rejected (length)"; say them plainly.
function outcomeWords(name) {
  const rejected = /^rejected \((.*)\)$/.exec(name);
  return rejected ? `turned down, ${reasonWord(rejected[1])}` : (OUTCOME_WORDS[name] || name);
}
function headlineOf(item) { return item.headline || item.text; }

/* ---------- Formatting ---------- */

function clock(date) {
  return date.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
}
function when(iso) {
  if (!iso) return 'never';
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const seconds = (Date.now() - date.getTime()) / 1000;
  if (seconds < 45) return 'just now';
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  const today = new Date();
  const yesterday = new Date(today.getFullYear(), today.getMonth(), today.getDate() - 1);
  if (date.toDateString() === today.toDateString()) return seconds < 6 * 3600 ? `${Math.floor(seconds / 3600)} h ago` : `today ${clock(date)}`;
  if (date.toDateString() === yesterday.toDateString()) return `yesterday ${clock(date)}`;
  const year = date.getFullYear() === today.getFullYear() ? '' : ` ${date.getFullYear()}`;
  return `${MONTHS[date.getMonth()]} ${date.getDate()}${year}`;
}
function fullTime(iso) {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? String(iso) : date.toLocaleString();
}
function timeTag(iso, className = '') {
  return html`<time class="${className}" datetime="${iso}" title="${fullTime(iso)}">${when(iso)}</time>`;
}
function number(value) { return Number(value || 0).toLocaleString(); }
function tokens(value) {
  const count = Number(value || 0);
  if (count >= 1e6) return (count / 1e6).toFixed(1) + ' million';
  if (count >= 1e4) return Math.round(count / 1e3) + ' thousand';
  return count.toLocaleString();
}
function plural(count, one, many) { return `${number(count)} ${count === 1 ? one : (many || one + 's')}`; }
function listWords(items, most = 3) {
  if (!items.length) return '';
  const shown = items.slice(0, most);
  const rest = items.length - shown.length;
  if (rest > 0) return `${shown.join(', ')} and ${plural(rest, 'more', 'more')}`;
  return shown.length > 1 ? `${shown.slice(0, -1).join(', ')} and ${shown[shown.length - 1]}` : shown[0];
}

function toast(message, bad = false) {
  const element = document.getElementById('toast');
  element.textContent = message;
  element.className = 'toast' + (bad ? ' bad' : '');
  element.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { element.hidden = true; }, bad ? 7000 : 3500);
}

/* ---------- Icons (decorative; every one sits beside words) ---------- */

const ICONS = {
  agents: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><rect x="3" y="4" width="18" height="13" rx="2"/><path d="m8 9 2 2-2 2M12 13h4M8 21h8"/></svg>',
  learns: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 3a6 6 0 0 0-3.5 10.9V17h7v-3.1A6 6 0 0 0 12 3zM9.5 20h5"/></svg>',
  remembers: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v6c0 1.7 3.1 3 7 3s7-1.3 7-3V6M5 12v6c0 1.7 3.1 3 7 3s7-1.3 7-3v-6"/></svg>',
  helps: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 12h12M12 6l6 6-6 6"/></svg>',
  problem: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 3 2 20h20zM12 10v4M12 17v.5"/></svg>',
  question: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M9.5 9.5a2.5 2.5 0 1 1 3.5 2.3c-.6.3-1 .9-1 1.6V14M12 17.5v.5"/></svg>',
  you: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/></svg>',
  gap: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M12 8v5M12 16v.5"/></svg>',
  tidy: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 7h16M7 12h10M10 17h4"/></svg>',
  ok: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true"><path d="m5 12 5 5 9-10"/></svg>',
  loop: '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M4 12a8 8 0 0 1 14-5.3M20 12a8 8 0 0 1-14 5.3M18 3v4h-4M6 21v-4h4"/></svg>',
};
function icon(name) { return raw(ICONS[name] || ICONS.agents); }

/* ---------- Views and routing ---------- */

const main = () => document.getElementById('main');

function setMain(content, token) {
  if (token !== undefined && token !== state.gen) throw new Stale();
  main().innerHTML = part(content);
  applyWidths(main());
  updateStatus();
}

// The page's policy forbids inline style attributes; widths are set from script.
function applyWidths(root) {
  root.querySelectorAll('[data-width]').forEach((element) => {
    element.style.width = Math.max(0, Math.min(100, Number(element.dataset.width) || 0)) + '%';
  });
}

// Details on request, with the browser's own disclosure: it works with the keyboard and screen readers.
function details(content, { show = 'Details', open = false, className = '' } = {}) {
  return html`<details class="disclose ${className}" ${open ? raw('open') : ''}><summary>${show}</summary><div class="details-box">${content}</div></details>`;
}

function showLocked() {
  state.profile = null;
  state.refresh = null;
  stopTimers();
  if (SERVER || COMPUTER) {
    main().innerHTML = part(html`
      <div class="locked">
        <img src="icon.svg" alt="" width="56" height="56">
        <h1>Sign in to the server first</h1>
        <p>The dashboard uses the server’s admin sign-in. Sign in on the server’s page, then come back here.</p>
        <p><a class="btn primary" href="/">Go to the sign-in page</a></p>
      </div>`);
    return;
  }
  main().innerHTML = part(html`
    <div class="locked">
      <img src="icon.svg" alt="" width="56" height="56">
      <h1>KnowItAll2 refused this page</h1>
      <p>Open it at <strong>http://127.0.0.1:4190/</strong> in a browser on this computer.</p>
    </div>`);
}

function showError(error) {
  main().innerHTML = part(html`<div class="page"><div class="notice bad" role="alert">${error.message || String(error)}</div>
    ${COMPUTER ? html`<p><a href="/dashboard/#/computers/${COMPUTER}">See what it last reported</a> · <a href="/dashboard/#/computers">All computers</a></p>` : ''}</div>`);
}

const VIEWS = {};
// Old addresses still work.
const ALIASES = { overview: 'home', '': 'home' };

function currentRoute() {
  const [path, query] = location.hash.replace(/^#\/?/, '').split('?');
  const parts = path.split('/').filter(Boolean).map(decodeURIComponent);
  return { name: parts[0] || '', args: parts.slice(1), params: new URLSearchParams(query || '') };
}

// What a page looks like while its data loads: its frame at once, never the page that was there before.
function skeleton(view) {
  const titles = { home: 'Home', inventory: 'Inventory', knowledge: 'What it knows', memories: 'What it knows', questions: 'Questions', learning: 'Learning', conversations: 'Conversation history', 'did-it-help': 'Did it help?', activity: 'Activity', computers: 'Computers' };
  return html`<div class="page" aria-busy="true">
    <header class="page-head"><div><h1>${titles[view] || ''}</h1><p class="muted">Loading…</p></div></header>
    <div class="skeleton" aria-hidden="true"><i></i><i></i><i class="short"></i><i></i><i class="short"></i></div>
  </div>`;
}

function stopTimers() {
  state.timers.forEach((timer) => clearInterval(timer));
  state.timers = [];
}

async function route({ scroll = true, quiet = false } = {}) {
  const { name, args, params } = currentRoute();
  if (name in ALIASES) {
    history.replaceState(null, '', '#/' + ALIASES[name] + location.hash.replace(/^#\/?[^?/]*/, ''));
    return route({ scroll, quiet });
  }
  const view = VIEWS[name] && (!SERVER || SERVER_VIEWS.includes(name)) ? name : 'home';
  const section = { memories: 'knowledge', conversations: 'learning' }[view] || view;
  document.querySelectorAll('.nav a').forEach((link) => {
    if (link.dataset.view === section) link.setAttribute('aria-current', 'page');
    else link.removeAttribute('aria-current');
  });
  const token = ++state.gen;
  const profile = !quiet && view === 'knowledge' && state.profile?.id === args[0] ? state.profile : null;
  state.profile = null;
  state.view = view;
  state.refresh = null;
  state.homeRefresh = null;
  if (!profile) state.updated = null;
  stopTimers();
  if (!quiet && !profile) setMain(skeleton(view));
  if (scroll) window.scrollTo(0, 0);
  try {
    await VIEWS[view](args, params, token, profile);
    if (token === state.gen && !quiet) main().focus({ preventScroll: true });
  } catch (error) {
    if (error instanceof Stale || token !== state.gen) return;
    if (!(error instanceof AppError && /key/.test(error.message))) showError(error);
  }
}

window.addEventListener('hashchange', () => route());

// One of the dashboard's own requests, carrying the signed-in session's form token.
async function askServer(path, body) {
  const session = await fetch('/admin/api/state', { cache: 'no-store' }).then((response) => response.json());
  if (!session.form) throw new AppError('Sign in on the server page first.');
  const response = await fetch(path, {
    method: 'POST', cache: 'no-store', body: JSON.stringify(body),
    headers: { 'Content-Type': 'application/json', 'X-KnowItAll2-Form': session.form },
  });
  const answer = await response.json().catch(() => ({}));
  if (!response.ok) throw new AppError(answer.error || `The server answered ${response.status}.`);
  return answer;
}

// The dashboard's "Update all computers" and "Update this computer": a request each computer acts on at its next
// report. Like the server page's own changes, it carries the signed-in session's form token.
document.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-request-update]');
  if (!button || (!SERVER && !COMPUTER)) return;
  const target = button.dataset.requestUpdate;
  const slot = button.closest('#update-all, #computer-update');
  const hadFocus = document.activeElement === button;
  let queued = false;
  button.disabled = true;
  try {
    await askServer('/dashboard/api/computers/update', target === 'all' ? { all: true } : { computer: target });
    queued = true;
    toast(target === 'all' ? 'Update requested. Computers check when they next report.'
      : 'Update requested. This computer checks when it next reports.');
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    if (queued) {
      if (COMPUTER) await refreshComputerFrame();
      else await tick();
      if (hadFocus && !button.isConnected && slot?.isConnected && document.activeElement === document.body) {
        slot.tabIndex = -1;
        (slot.textContent.trim() ? slot : main()).focus({ preventScroll: true });
      }
    }
  }
});

// The server's own update, on the dashboard: look for a version, install it, or go back to the one before.
document.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-server-update]');
  if (!button || !SERVER) return;
  const { serverUpdate: action, version } = button.dataset;
  if (action === 'rollback' && !window.confirm(button.dataset.confirm)) return;
  const token = state.gen;
  button.disabled = true;
  try {
    const answer = await askServer('/dashboard/api/server/update', action === 'check' ? { action } : { action, version });
    const update = answer.server_update;
    toast(action === 'install' ? `Updating this server to ${version}. It restarts by itself; computers reconnect on their own.`
      : action === 'rollback' ? `Going back to ${version}. The server restarts by itself.`
      : update.available ? `Version ${update.available.version} is available.`
      : update.check_failed ? 'Could not check for a new version.' : 'This server is up to date.');
    const slot = document.getElementById('server-update');
    if (token === state.gen && slot) {
      const hadFocus = slot.contains(document.activeElement) || document.activeElement === document.body;
      slot.innerHTML = part(serverUpdate(update));
      slot.dataset.seen = JSON.stringify(update);
      if (hadFocus) { slot.tabIndex = -1; slot.focus({ preventScroll: true }); }
    }
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

// Where the server's own updates come from: an update server or a GitHub repository, and a key if it asks for one.
document.addEventListener('submit', async (event) => {
  const form = event.target.closest('#server-source');
  if (!form) return;
  event.preventDefault();
  const token = state.gen;
  const key = form.elements.forget?.checked ? '' : form.elements.key.value.trim() || null;
  const button = form.querySelector('button[type="submit"]');
  button.disabled = true;
  try {
    const answer = await askServer('/dashboard/api/server/update', { action: 'source', address: form.elements.address.value, key });
    const update = answer.server_update;
    toast(update.check_failed ? `Saved, but no answer that can be used: ${update.check_failed}`
      : update.available ? `Saved. Version ${update.available.version} is available.`
      : update.source.addresses.length ? 'Saved. Updates come from there now.' : 'Saved. No address is set.', Boolean(update.check_failed));
    const slot = document.getElementById('server-update');
    if (token === state.gen && slot) {
      slot.innerHTML = part(serverUpdate(update));
      slot.dataset.seen = JSON.stringify(update);
      slot.tabIndex = -1;
      slot.focus({ preventScroll: true });
    }
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});

// "Update now", and whether new versions go in by themselves, wherever Home shows them (this computer's app only).
document.addEventListener('click', async (event) => {
  const button = event.target.closest('[data-update-now], [data-update-auto]');
  if (!button || SERVER || COMPUTER) return;
  const token = state.gen;
  const hadFocus = document.activeElement === button;
  const body = button.dataset.updateAuto ? { automatic: button.dataset.updateAuto === 'on' } : { now: true };
  button.disabled = true;
  try {
    const result = await api('/api/update', { method: 'POST', body });
    if (body.now) {
      toast(result.started ? 'Updating KnowItAll2. This window reopens by itself when it is done.'
        : result.update.running ? 'KnowItAll2 is already updating.'
        : result.update.requested ? 'Update approved. It starts when KnowItAll2 is ready.'
        : result.update.available ? 'Could not queue the update. Try again.'
        : 'KnowItAll2 is already up to date.');
    } else {
      toast(body.automatic ? 'New versions now go in by themselves.' : 'New versions now wait for you to choose.');
    }
    if (token === state.gen && state.homeRefresh) {
      await state.homeRefresh();
      if (hadFocus && !button.isConnected && token === state.gen && document.activeElement === document.body) {
        (document.querySelector(body.now ? '[data-update-now]' : '[data-update-auto]') || main()).focus({ preventScroll: true });
      }
    }
  } catch (error) {
    if (!(error instanceof Stale)) toast(error.message, true);
  } finally {
    button.disabled = false;
  }
});
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') tick(); });

async function tick() {
  if (!state.refresh || state.busy || document.visibilityState !== 'visible') return;
  state.busy = true;
  try { await state.refresh(); } catch (e) { /* the status says it */ } finally { state.busy = false; }
}

setInterval(tick, REFRESH_MS);
setInterval(heartbeat, HEARTBEAT_MS);
setInterval(() => { refreshTimes(); updateStatus(); }, TIMES_MS);
setInterval(updateStatus, 1000);

function refreshTimes() {
  document.querySelectorAll('time[datetime]').forEach((element) => { element.textContent = when(element.getAttribute('datetime')); });
}

function updateQuestionCount(count) {
  const badge = document.getElementById('question-count');
  badge.hidden = !count;
  badge.textContent = count ? String(count) : '';
  badge.setAttribute('aria-label', count ? `${count} waiting` : '');
}

function statusPill() {
  return html`<span class="status" id="page-status" aria-live="off"><span class="dot"></span><span class="word">Connected</span><span class="ago">loading</span></span>`;
}

function pageHead(title, sentence, { back = null, status = true } = {}) {
  return html`<header class="page-head">
      <div>${back ? html`<p class="back"><a href="${back[0]}">← ${back[1]}</a></p>` : ''}<h1>${title}</h1>${sentence ? html`<p>${sentence}</p>` : ''}</div>
      ${status ? statusPill() : ''}
    </header>`;
}

/* ---------- Plain sentences for what happened ---------- */

// Which of the four stages an event belongs to, so Home can light it up.
function stageOf(event) {
  if (event.kind === 'briefing' || event.kind === 'recall' || event.kind === 'context') {
    return event.outcome === 'empty' || event.outcome === 'nothing' ? 'agents' : 'helps';
  }
  if (event.kind === 'learning' || event.kind === 'candidate') return event.outcome === 'stopped' ? 'problem' : 'learns';
  if (['remember', 'change', 'maintenance', 'catalog', 'forget', 'restore', 'confirm', 'move'].includes(event.kind)) return 'remembers';
  if (['question', 'task'].includes(event.kind)) return 'question';
  if (['answer', 'settle', 'settings'].includes(event.kind)) return 'you';
  return 'agents';
}

const STAGE_WORDS = {
  agents: 'Agent at work', learns: 'Learning', remembers: 'Memory', helps: 'Helped an agent',
  problem: 'Problem', question: 'Question', you: 'Decision',
};

function countIn(summary, pattern) {
  const found = pattern.exec(summary || '');
  return found ? Number(found[1]) : 0;
}

function inProject(event) {
  return event.project_name ? html` in <b>${event.project_name}</b>` : '';
}

function learningSentence(event) {
  const d = event.details || {};
  const outcomes = d.outcomes || {};
  const kept = ['saved', 'updated', 'saved with a question'].reduce((sum, name) => sum + (outcomes[name] || 0), 0);
  const down = Object.entries(outcomes).filter(([name]) => name.startsWith('rejected')).reduce((sum, [, count]) => sum + count, 0);
  const chats = (d.sessions || []).length;
  if (event.outcome === 'stopped') return 'A learning run stopped before it finished.';
  if (event.outcome === 'waiting for agent') {
    const count = Object.values(d.waiting || {}).reduce((sum, chats) => sum + chats, 0);
    return `${plural(count, 'chat')} ${count === 1 ? 'waits' : 'wait'} until the agent that did the work is back.`;
  }
  if (event.outcome === 'waiting for budget' || (!d.calls && d.deferred)) {
    return `Learning held ${chats ? plural(chats, 'chat') : 'its work'} for later (a daily limit, a retry, or the engine not being available).`;
  }
  if (!chats) return 'Learning looked for finished chats and found nothing new to read.';
  const read = `Read ${plural(chats, 'chat')}`;
  if (!kept && !down) return `${read}; nothing new to keep.`;
  return `${read} and kept ${plural(kept, 'new thing')}${down ? `, turning down ${number(down)}` : ''}.`;
}

function changeSentence(event) {
  if (event.outcome === 'merged duplicate') return 'Tidied up: merged two notes that said the same thing.';
  if (event.outcome === 'replaced outdated') return 'Tidied up: replaced an outdated note with a newer one.';
  if (event.outcome === 'retired snapshot') return 'Tidied up: put away a short-lived status note that had expired.';
  if (event.outcome === 'combined') return 'Tidied up: combined related notes into one.';
  return 'Tidied up a note.';
}

// One event as a sentence a visitor can follow, with the technical record in its details.
function plainSentence(event) {
  const who = agentWord(event.agent);
  const d = event.details || {};
  const count = event.record_ids ? event.record_ids.length : 0;
  switch (event.kind) {
    case 'briefing':
      return count ? html`${who} got a briefing${inProject(event)}: ${plural(count, 'thing')} as background.`
        : html`${who} asked for a briefing${inProject(event)}; there was nothing to give it yet.`;
    case 'recall':
      return count ? html`${who} looked something up${inProject(event)} and got ${plural(count, 'match', 'matches')}.`
        : html`${who} looked something up${inProject(event)}; nothing matched.`;
    case 'context':
      return html`${who} was offered ${plural(count, 'related thing')} while working${inProject(event)}.`;
    case 'remember':
      return html`${who} ${event.outcome === 'updated' ? 'updated' : 'saved'} a ${kindNoun(d.kind)}${inProject(event)}.`;
    case 'learning':
      return learningSentence(event);
    case 'change':
      return changeSentence(event);
    case 'maintenance':
      return 'Checked memories for duplicates and outdated notes.';
    case 'catalog': {
      const filed = d.filed || 0;
      const described = d.profiled || 0;
      const waits = d.deferred ? ' Some wait for the daily limit.' : '';
      if (!filed && !described) return `Sorting new memories by system.${waits}`;
      return `Sorted ${plural(filed, 'new thing')} by system${described ? ` and described ${plural(described, 'system')}` : ''}.${waits}`;
    }
    case 'forget':
      return html`${who === 'You' ? 'You' : who} put away a memory${inProject(event)}${event.outcome === 'asked the user' ? ' after asking you' : ''}.`;
    case 'restore':
      return html`${who} brought back a memory.`;
    case 'confirm':
      return html`${who === 'You' ? 'You' : who} confirmed a memory is right.`;
    case 'move':
      return html`${who === 'You' ? 'You' : who} moved a memory${d.to ? html` to <b>${d.to}</b>` : ''}.`;
    case 'question':
      return d.kind === 'conflict' ? 'KnowItAll2 found two notes that may disagree and asked which is right.'
        : 'KnowItAll2 asked a question about a memory.';
    case 'task':
      return event.outcome === 'find out' ? 'Asked agents to find something out.' : 'Asked the next agent to check which note is right.';
    case 'answer':
      return html`${who === 'You' ? 'You' : who} answered a question: ${OUTCOME_WORDS[event.outcome] || event.outcome || 'done'}.`;
    case 'settle':
      return html`${who} settled a question: ${OUTCOME_WORDS[event.outcome] || event.outcome || 'done'}.`;
    case 'settings':
      return event.summary;
    default:
      return event.summary;
  }
}

function searchWords(event) {
  const found = /^Recall "(.*)"(?: for project [^:]*)?: /.exec(event.summary || '');
  return found ? found[1] : '';
}

function eventDetails(event) {
  const d = event.details || {};
  const rows = [];
  const add = (label, value) => { if (value !== undefined && value !== null && value !== '' && !(Array.isArray(value) && !value.length)) rows.push(html`<dt>${label}</dt><dd>${value}</dd>`); };
  add('When', fullTime(event.at));
  if (event.agent) add('By', agentWord(event.agent));
  if (event.project_name) add('Project', event.project_name);
  if (event.kind === 'recall') add('Search words', searchWords(event));
  if (event.kind === 'learning') {
    add('Chats read', (d.sessions || []).length ? plural((d.sessions || []).length, 'chat') : 'none');
    add('Ideas', Object.entries(d.outcomes || {}).map(([name, count]) => `${outcomeWords(name)}: ${count}`).join(', '));
    add('Took', d.seconds !== undefined ? `${Math.round(d.seconds)} seconds` : '');
    add('Model calls', d.calls);
    if (d.maintenance && d.maintenance.calls) add('Tidy-up', `${plural(d.maintenance.calls, 'call')}${Object.keys(d.maintenance.changes || {}).length ? ': ' + Object.entries(d.maintenance.changes).map(([name, count]) => `${OUTCOME_WORDS[name] || name} ${count}`).join(', ') : ''}`);
    if (d.catalog && d.catalog.calls) add('Sorting', `${plural(d.catalog.filed || 0, 'thing')} sorted, ${plural(d.catalog.profiled || 0, 'system')} described`);
    if (event.run_id && !SERVER) add('Every idea', html`<a href="#/activity?run=${event.run_id}">See every idea in this run</a>`);
  } else if (event.kind === 'candidate') {
    add('Kind', kindWord(d.kind));
    add('Why', d.reason ? reasonWord(d.reason) : (OUTCOME_WORDS[d.result] || d.result));
    if (d.evidence) add('What the agent quoted', html`<span class="quote">${d.evidence}</span>`);
  } else if (event.kind === 'change' || event.kind === 'forget') {
    add('Why', d.reason);
    add('Kept', d.kept);
  }
  add('Recorded as', event.summary);
  if (event.record_ids && event.record_ids.length) {
    add('Memories', raw(event.record_ids.slice(0, 12).map((id) => part(html`<a class="mono" href="#/memories/${id}">${id}</a>`)).join(' ')));
  }
  return html`<dl class="kv">${rows}</dl>`;
}

function eventRow(event, { isNew = false } = {}) {
  const stage = stageOf(event);
  return html`<li class="ev ${isNew ? 'new' : ''}" data-stage="${stage}" data-seq="${event.seq}">
    <span class="icon">${icon(event.kind === 'change' ? 'tidy' : stage)}</span>
    <div class="s">
      <div class="sentence">${plainSentence(event)}</div>
      <div class="meta"><span class="chip">${STAGE_WORDS[stage]}</span>${event.kind === 'candidate' ? outcomeChip(event.outcome) : ''}${details(eventDetails(event))}</div>
    </div>
    ${timeTag(event.at)}
  </li>`;
}

// How serious one kind of problem is, in the person's words: most are hiccups KnowItAll2 handles itself.
const SEVERITY = {
  normal: { stage: 'handled', icon: 'ok', chip: 'ok', words: 'Normal · handled on its own' },
  unexpected: { stage: 'question', icon: 'problem', chip: 'warn', words: 'Unexpected · it carried on' },
  needs_you: { stage: 'problem', icon: 'problem', chip: 'bad', words: 'Needs a person' },
};

function problemStatus(group) {
  // Whether it is still going on is told by time: a hiccup not seen for a day has stopped for now.
  return group.recent ? html`<span class="chip warn">Happened in the last day</span>`
    : html`<span class="chip ok">Not seen since ${timeTag(group.last_at)}</span>`;
}

function problemRow(problem) {
  if (!problem.title) {
    // A report from a computer older than the grouped problems: one raw entry.
    return html`<li class="ev" data-stage="question">
      <span class="icon">${icon('problem')}</span>
      <div class="s"><div class="sentence">Recorded by ${problem.source}.</div>
        ${details(html`<p class="exact">${problem.message}</p>`)}</div>
      ${timeTag(problem.at)}
    </li>`;
  }
  const severity = SEVERITY[problem.severity] || SEVERITY.unexpected;
  const times = problem.count === 1 ? 'Once' : `${number(problem.count)} times`;
  const examples = problem.examples || [];
  const shown = problem.count > examples.length ? ` (the latest ${examples.length})` : '';
  return html`<li class="ev problem-group" data-stage="${severity.stage}">
    <span class="icon">${icon(severity.icon)}</span>
    <div class="s">
      <div class="sentence">${problem.title}</div>
      <p class="small">${problem.meaning}</p>
      <div class="meta"><span class="chip ${severity.chip}">${severity.words}</span>${problemStatus(problem)}
        <span class="muted small">${times}${problem.count > 1 ? html`, first ${timeTag(problem.first_at)}` : ''}</span>
        ${examples.length ? details(html`<p class="small muted">What was recorded${shown}, for whoever troubleshoots it:</p>
          <ul class="plain">${examples.map((item) => html`<li><span class="muted small">${timeTag(item.at)} · ${item.source}</span><p class="exact">${item.message}</p></li>`)}</ul>`, { show: 'Technical details' }) : ''}
      </div>
    </div>
    ${timeTag(problem.last_at)}
  </li>`;
}

/* ---------- Home ---------- */

VIEWS.home = async (args, params, token) => {
  const data = await load(token, withTz('/api/overview'));
  updateQuestionCount(data.questions);
  setMain(homePage(data), token);
  bindHome(token);
  state.latest = data.latest;
  state.home = data;
  let lastSummary = Date.now();
  let summaryDue = false;
  const summaries = async () => {
    const fresh = await load(token, withTz('/api/overview'));
    lastSummary = Date.now();
    summaryDue = false;
    state.home = fresh;
    updateQuestionCount(fresh.questions);
    updateHome(fresh);
  };
  state.homeRefresh = summaries;
  // Home keeps its own pace: the cheap feed every few seconds, the summaries after news or every half minute.
  const poll = async () => {
    if (document.visibilityState !== 'visible' || state.busy) return;
    state.busy = true;
    try {
      // The feed does not make the numbers on the page fresh; only the summaries do.
      const fresh = await load(token, '/api/feed?after=' + encodeURIComponent(state.latest || 0), { fresh: false });
      updateLearningLive(fresh);
      state.latest = fresh.latest;
      if (fresh.events.length) {
        addToFeed(fresh.events);
        summaryDue = true;
      }
      if ((summaryDue && Date.now() - lastSummary > 8000) || Date.now() - lastSummary > SUMMARY_MS) await summaries();
    } catch (e) { /* the status says it */ } finally { state.busy = false; }
  };
  state.timers.push(setInterval(poll, FEED_MS));
  loadTrace(token);
};

function greeting() {
  const hour = new Date().getHours();
  return hour < 12 ? 'Good morning' : hour < 18 ? 'Good afternoon' : 'Good evening';
}

function homePage(data) {
  return html`<div class="page">
    ${pageHead(greeting(), 'KnowItAll2 remembers useful things from your coding agents’ work and gives them back when an agent needs them. This page shows it happening.')}
    ${COMPUTER ? html`<div id="computer-update">${computerUpdate(state.computer)}</div>` : ''}
    <div id="needs-you">${needsYou(data)}</div>
    <section class="card flow-card" aria-labelledby="flow-title">
      <div class="card-head"><h2 id="flow-title">How it works, today</h2><span class="sub">Each box lights up when something happens there</span></div>
      <div class="flow" id="flow">${stages(data)}</div>
      <p class="loopback">${icon('loop')}It is a loop: what agents learn today is handed back to them tomorrow.</p>
    </section>
    <div class="two">
      <section class="card" aria-labelledby="feed-title">
        <div class="card-head"><h2 id="feed-title">Happening now</h2><a href="#/activity">All activity</a></div>
        ${data.recent.length ? html`<ul class="feed" id="feed" aria-live="polite">${data.recent.map((event) => eventRow(event))}</ul>`
          : html`<ul class="feed" id="feed" aria-live="polite"></ul><p class="muted" id="feed-empty">Activity appears here as your agents use KnowItAll2.</p>`}
      </section>
      <div class="stack">
        ${traceCard()}
        <section class="card" aria-labelledby="connections-title">
          <div class="card-head"><h2 id="connections-title">Connections</h2><button type="button" class="btn small" data-action="doctor">Check everything</button></div>
          <div id="connections">${connections(data)}</div>
          <div id="doctor-result"></div>
        </section>
      </div>
    </div>
    <section class="card" aria-labelledby="trend-title">
      <div class="card-head"><h2 id="trend-title">The last 14 days</h2><span class="sub">What it took in, and how often an agent got something back</span></div>
      <div id="chart">${chart(data.daily)}</div>
    </section>
  </div>`;
}

function needsYou(data) {
  const items = data.health.items.filter((item) => !(COMPUTER || SERVER) || item.source !== 'update');
  if (!items.length) {
    return html`<section class="all-clear" aria-label="Needs you">
      <span class="ok-icon">${icon('ok')}</span>
      <div><strong>Nothing needs you right now.</strong>
        <span class="muted">Checked: your agents’ connection settings, learning, ${data.sharing ? 'sharing, ' : ''}and questions for you.</span></div>
    </section>`;
  }
  return html`<section class="attention" aria-labelledby="attn-title">
    <h2 id="attn-title">Needs you</h2>
    ${items.map((item) => html`<div class="attn-item ${item.level === 'problem' ? 'bad' : ''}">
      <span class="stripe"></span>
      <div><div class="t">${item.text}</div>${item.detail || (item.action && item.action.hint) ? details(html`
        ${item.detail ? html`<p class="exact">${item.detail}</p>` : ''}${item.action && item.action.hint ? html`<p class="small">What to do: ${item.action.hint}</p>` : ''}`) : ''}</div>
      <div class="attn-actions">${item.action && item.action.route ? html`<a class="btn ${item.level === 'problem' ? '' : 'primary'}" href="${item.action.route}">${item.action.label}</a>` : ''}${item.action && item.action.update === 'now' && !SERVER && !COMPUTER ? html`<button type="button" class="btn primary" data-update-now>${item.action.label}</button>` : ''}</div>
    </div>`)}
  </section>`;
}

function learningState(learning, waiting) {
  if (!learning.enabled) return html`<span class="chip warn">Off</span><span class="muted">it only keeps what agents save on purpose</span>`;
  if (!learning.engine_found) return html`<span class="chip bad">${learning.engine} not found</span>`;
  if (learning.now) return html`<span class="chip learns">Learning now</span><span class="muted">${learning.now.folder ? `a chat in ${learning.now.folder}` : learning.now.doing}</span>`;
  if (learning.running) return html`<span class="chip learns">Learning now</span>`;
  const last = learning.last_run;
  if (last && last.outcome === 'stopped') return html`<span class="chip bad">Last run stopped</span>`;
  const waits = waiting && !waiting.error && waiting.ready ? html`<span class="muted">about ${plural(waiting.ready, 'chat')} waiting</span>` : '';
  if (last && (last.outcome || '').startsWith('waiting for ')) return html`<span class="chip warn">Waiting to continue</span>${waits}`;
  return html`<span class="chip">Idle</span>${waits}`;
}

function stages(data) {
  const s = data.stages;
  const working = s.agents.working_now;
  const helped = s.helps.briefing_hits + s.helps.search_hits;
  return html`
    <div class="stage" data-stage="agents">
      <div class="label"><span class="icon">${icon('agents')}</span>Your agents work</div>
      <div class="big" data-count="projects">${number(s.agents.projects.length)}</div>
      <div class="what">${s.agents.projects.length === 1 ? 'project' : 'projects'} your agents worked in today${s.agents.projects.length ? html`: ${listWords(s.agents.projects)}` : ''}</div>
      <div class="state">${working.length ? html`<span class="chip agents">Active in the last 30 min</span><span class="muted">${listWords(working, 2)}</span>` : html`<span class="chip">None in the last 30 min</span>`}</div>
    </div>
    <div class="stage" data-stage="learns">
      <div class="label"><span class="icon">${icon('learns')}</span>It learns</div>
      <div class="big" data-count="chats">${number(s.learns.chats)}</div>
      <div class="what">${s.learns.chats === 1 ? 'chat' : 'chats'} read today, looking for things worth keeping</div>
      <div class="state" id="learn-state">${learningState(data.learning, s.waiting)}</div>
    </div>
    <div class="stage" data-stage="remembers">
      <div class="label"><span class="icon">${icon('remembers')}</span>It remembers</div>
      <div class="big" data-count="added">${number(s.remembers.added)}</div>
      <div class="what">new things today, out of ${number(data.memories.active)} it knows</div>
      <div class="state">${s.remembers.tidied ? html`<span class="chip">${plural(s.remembers.tidied, 'note')} tidied up</span>` : html`<span class="chip">Nothing tidied today</span>`}</div>
    </div>
    <div class="stage" data-stage="helps">
      <div class="label"><span class="icon">${icon('helps')}</span>Agents look it up</div>
      <div class="big" data-count="helped">${number(helped)}</div>
      <div class="what">times today an agent got something back</div>
      <div class="state"><span class="chip helps">${number(s.helps.briefing_hits)} at the start of work</span><span class="chip helps">${number(s.helps.search_hits)} of ${number(s.helps.searches)} look-ups found something</span></div>
    </div>`;
}

function connections(data, { checkable = true } = {}) {
  const agents = data.agents;
  const learning = data.learning;
  const sharing = data.sharing;
  return html`<ul class="conn">
    ${agents.map((agent) => html`<li>
      <span>${agent.name}</span>
      ${!agent.installed ? html`<span class="chip">not installed</span>`
        : agent.ok === null ? html`<span class="chip">checked after you reopen this window</span>`
        : agent.setup === 'skipped' ? html`<span class="chip">skipped by choice</span>`
        : agent.setup === 'pending' ? html`<span class="chip warn">setup pending</span>`
        : agent.ok ? html`<span class="chip ok">settings connected</span>` : html`<span class="chip bad">needs attention</span>`}
    </li>`)}
    <li><span>Learning</span>${learning.enabled ? html`<span class="chip ok">on</span>` : html`<span class="chip warn">off</span>`}</li>
    ${learning.enabled ? (learning.engines || []).filter((engine) => engine.found || engine.primary).map((engine) => html`<li>
      <span>${engine.name} <span class="muted small">${engineRole(engine)}</span></span>
      <span>${engineChip(engine)} <span class="muted small">today: ${engineCount(engine.today, engine)}</span></span>
    </li>`) : ''}
    <li><span>Model calls today</span><span class="muted">${number(learning.calls_today)} of ${number(learning.calls_per_day)} allowed for background learning</span></li>
    ${sharing ? html`<li><span>Sharing with your other computers</span>${sharing.problem ? html`<span class="chip warn">last try failed</span>` : html`<span class="muted">last synced ${timeTag(sharing.last_success)}</span>`}</li>` : ''}
    ${!SERVER && !COMPUTER ? updateRow(data.update) : ''}
  </ul>
  ${checkable ? html`<p class="faint small">The agent checks look at each agent’s settings; “Check everything” also starts KnowItAll2 the way an agent does.</p>` : ''}`;
}

// Whether this computer is up to date, and whether new versions go in by themselves (on the server's dashboard,
// what a computer last reported, without the buttons).
function updateRow(update) {
  if (!update?.installed) return '';
  const chip = update.running ? html`<span class="chip learns">updating now</span>`
    : update.available ? html`<span class="chip warn">version ${update.available} is available</span>`
    : update.last && !update.last.ok ? html`<span class="chip bad">the last update did not work</span>`
    : update.checked_at ? html`<span class="chip ok">up to date</span>`
    : html`<span class="muted">not checked yet</span>`;
  const how = update.automatic ? 'new versions go in by themselves' : 'new versions wait for you';
  return html`<li><span>Updates <span class="muted small">${how}</span></span><span>${chip} <button type="button" class="btn small" data-update-auto="${update.automatic ? 'off' : 'on'}">${update.automatic ? 'Ask me first' : 'Update by itself'}</button></span></li>`;
}

function bindHome(token) {
  const doctor = main().querySelector('[data-action="doctor"]');
  if (doctor) doctor.addEventListener('click', runDoctor);
  bindTrace(token);
}

// Follow one memory: on Home, and on a computer's page on the server's dashboard (built there from the shared memory).
function traceCard() {
  return html`<section class="card" aria-labelledby="trace-title">
    <div class="card-head"><h2 id="trace-title">Follow one memory</h2><button type="button" class="link-button" id="another" hidden>Show another</button></div>
    <p class="muted small">A real example of the loop, from a chat to the moment an agent was given what was learned.</p>
    <div id="trace"><div class="skeleton" aria-hidden="true"><i></i><i class="short"></i><i></i></div></div>
  </section>`;
}

function bindTrace(token, path) {
  document.getElementById('another').addEventListener('click', () => { state.traceSkip += 1; loadTrace(token, path); });
}

// Refresh Home's numbers in place, so opened details and the feed stay as they are.
function updateHome(data) {
  const flow = document.getElementById('flow');
  if (!flow) return;
  const flashes = [];
  const old = {};
  flow.querySelectorAll('[data-count]').forEach((element) => { old[element.dataset.count] = element.textContent; });
  flow.innerHTML = part(stages(data));
  flow.querySelectorAll('[data-count]').forEach((element) => {
    if (old[element.dataset.count] !== undefined && old[element.dataset.count] !== element.textContent) flashes.push(element.closest('.stage'));
  });
  flashes.forEach((element) => flash(element));
  const needs = document.getElementById('needs-you');
  const fresh = part(needsYou(data));
  if (needs.innerHTML !== fresh) needs.innerHTML = fresh;
  document.getElementById('chart').innerHTML = part(chart(data.daily));
  document.getElementById('connections').innerHTML = part(connections(data));
}

function updateLearningLive(feed) {
  if (!state.home) return;
  const learning = { ...state.home.learning, running: feed.running, now: feed.now };
  const target = document.getElementById('learn-state');
  if (target) target.innerHTML = part(learningState(learning, state.home.stages.waiting));
}

const NEXT_STAGE = { helps: 'agents', learns: 'agents', remembers: 'learns' };

function addToFeed(events) {
  const list = document.getElementById('feed');
  if (!list) return;
  const empty = document.getElementById('feed-empty');
  if (empty) empty.remove();
  // Oldest first, so the newest ends on top; at most a few animations at once.
  const shown = new Set([...list.querySelectorAll('li[data-seq]')].map((row) => row.dataset.seq));
  const ordered = events.slice().reverse().filter((event) => !shown.has(String(event.seq)));
  ordered.forEach((event) => {
    list.insertAdjacentHTML('afterbegin', part(eventRow(event, { isNew: true })));
  });
  while (list.children.length > 10) list.lastElementChild.remove();
  ordered.slice(-4).forEach((event, index) => {
    const stage = stageOf(event);
    setTimeout(() => {
      if (NEXT_STAGE[stage]) travel(NEXT_STAGE[stage], stage);
      setTimeout(() => flash(document.querySelector(`.stage[data-stage="${stage}"]`)), NEXT_STAGE[stage] ? 600 : 0);
    }, index * 900);
  });
}

function reducedMotion() {
  return window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function flash(element) {
  if (!element) return;
  element.classList.remove('flash');
  void element.offsetWidth;   // restart the highlight
  element.classList.add('flash');
  setTimeout(() => element.classList.remove('flash'), 1400);
}

// A dot travels from one stage to the next, so a visitor sees the loop move.
function travel(from, to) {
  const flow = document.getElementById('flow');
  if (!flow || reducedMotion() || window.innerWidth <= 1080 || !flow.animate) return;
  const a = flow.querySelector(`.stage[data-stage="${from}"]`);
  const b = flow.querySelector(`.stage[data-stage="${to}"]`);
  if (!a || !b) return;
  const box = flow.getBoundingClientRect();
  const start = a.getBoundingClientRect();
  const end = b.getBoundingClientRect();
  const dot = document.createElement('span');
  dot.className = 'packet ' + to;
  dot.style.left = (start.right - box.left - 5) + 'px';
  flow.appendChild(dot);
  const distance = end.left - start.right;
  dot.animate([
    { opacity: 0, transform: 'translateX(0)' }, { opacity: 1, offset: 0.2 }, { opacity: 1, offset: 0.8 },
    { opacity: 0, transform: `translateX(${distance}px)` },
  ], { duration: 800, easing: 'ease-in-out' }).onfinish = () => dot.remove();
}

async function loadTrace(token, path = '/api/trace') {
  const target = document.getElementById('trace');
  const another = document.getElementById('another');
  try {
    const data = await api(path + '?skip=' + state.traceSkip);
    if (token !== state.gen) return;
    target.innerHTML = part(traceView(data));
    another.hidden = !data.count || data.count < 2;
  } catch (error) {
    if (token === state.gen) target.innerHTML = part(html`<p class="muted">${error.message}</p>`);
  }
}

function traceView(data) {
  const example = data.example;
  if (!example) {
    return html`<p class="muted">${data.empty || 'No memory has been learned from a chat in the last month yet. When one is, this shows its path from the chat to an agent that was given it.'}</p>`;
  }
  const { chat, learned, memory, uses } = example;
  const agent = agentWord(chat.agent);
  const kept = learned.outcome === 'updated' ? `updated a ${kindNoun(learned.kind)}` : `kept a new ${kindNoun(learned.kind)}`;
  return html`<ol class="trace">
    <li data-stage="agents"><span class="icon">${icon('agents')}</span><div>
      <div class="when">${timeTag(chat.at)}</div>
      <div class="what">${agent === 'KnowItAll2' ? 'A chat' : html`${agent} was working in a chat`}${chat.project_name ? html` in <b>${chat.project_name}</b>` : ''}${chat.computer ? html` on <b>${chat.computer}</b>` : ''}</div></div></li>
    <li data-stage="learns"><span class="icon">${icon('learns')}</span><div>
      <div class="when">${timeTag(learned.at)}</div>
      <div class="what">KnowItAll2 read the chat and ${kept}${memory.system_name ? html` about <b>${memory.system_name}</b>` : ''}</div>
      ${details(html`${memory.headline ? html`<p><b>${memory.headline}</b></p>` : ''}<p class="exact">${memory.text}</p><p class="small"><a href="#/memories/${memory.id}">Open this memory</a></p>`, { show: 'What it kept' })}</div></li>
    <li data-stage="remembers"><span class="icon">${icon('remembers')}</span><div>
      <div class="what">${memory.status === 'active' ? 'It is in memory' : memory.status === 'superseded' ? 'It was later replaced by a newer version' : 'It was put away later'}
        ${memory.verification ? verificationChip(memory.verification) : ''}</div>
      ${memory.current_id ? html`<p class="small"><a href="#/memories/${memory.current_id}">See the newer version</a></p>` : ''}</div></li>
    ${uses.length ? uses.map((use) => html`<li data-stage="helps"><span class="icon">${icon('helps')}</span><div>
      <div class="when">${timeTag(use.at)}</div>
      <div class="what">${use.operation === 'briefing'
        ? html`${agentWord(use.agent)} got a briefing${use.project_name ? html` in <b>${use.project_name}</b>` : ''} that included it`
        : html`${agentWord(use.agent)} looked something up${use.project_name ? html` in <b>${use.project_name}</b>` : ''} and got it back${use.position ? ` as match ${use.position} of ${use.results}` : ''}`}</div>
      ${use.query ? details(html`<p>Search words: ${use.query}</p>`) : ''}</div></li>`)
      : html`<li class="gap"><span class="icon">${icon('gap')}</span><div><div class="what muted">No later use recorded</div></div></li>`}
    <li class="gap"><span class="icon">${icon('gap')}</span><div><div class="what muted">Whether the agent acted on it is not recorded</div></div></li>
  </ol>`;
}

// The last two weeks: what KnowItAll2 took in, and how often an agent got something back.
function chart(days) {
  const width = 640; const height = 200; const left = 34; const bottom = 24; const top = 10;
  const added = days.map((day) => day.learner + day.agent + day.user);
  const helped = days.map((day) => (day.briefing_hits || 0) + day.recall_hits);
  const max = Math.max(1, ...added, ...helped);
  const slot = (width - left - 6) / days.length;
  const y = (value) => top + (height - top - bottom) * (1 - value / max);
  const out = [];
  [0, 0.5, 1].forEach((share) => {
    const value = Math.round(max * share);
    out.push(`<line class="grid" x1="${left}" x2="${width - 4}" y1="${y(value).toFixed(1)}" y2="${y(value).toFixed(1)}"></line><text x="${left - 6}" y="${(y(value) + 4).toFixed(1)}" text-anchor="end">${value}</text>`);
  });
  days.forEach((day, index) => {
    const x = left + index * slot + slot * 0.14;
    const bar = slot * 0.34;
    const label = new Date(day.day + 'T12:00:00');
    const name = `${MONTHS[label.getMonth()]} ${label.getDate()}`;
    out.push(`<rect class="added" x="${x.toFixed(1)}" y="${y(added[index]).toFixed(1)}" width="${bar.toFixed(1)}" height="${(y(0) - y(added[index])).toFixed(1)}" rx="2"><title>${esc(name)}: ${added[index]} new things</title></rect>`);
    out.push(`<rect class="helped" x="${(x + bar + 2).toFixed(1)}" y="${y(helped[index]).toFixed(1)}" width="${bar.toFixed(1)}" height="${(y(0) - y(helped[index])).toFixed(1)}" rx="2"><title>${esc(name)}: an agent got something back ${helped[index]} times</title></rect>`);
    if (index % 2 === (days.length - 1) % 2) out.push(`<text x="${(x + bar).toFixed(1)}" y="${height - 6}" text-anchor="middle">${index === days.length - 1 ? 'Today' : esc(name)}</text>`);
  });
  const imported = days.reduce((sum, day) => sum + day.import, 0);
  return html`
    <svg class="chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="Last 14 days: new things it took in, and times an agent got something back, per day">${raw(out.join(''))}</svg>
    <div class="legend"><span class="added">New things it took in (learned, saved by agents, or from you)</span>
      <span class="helped">Times an agent got something back: background with something in it, or a look-up that found something</span></div>
    ${imported ? html`<p class="faint small">Not shown: ${plural(imported, 'thing')} brought in from another system.</p>` : ''}`;
}

async function runDoctor(event) {
  const button = event.currentTarget;
  const target = document.getElementById('doctor-result');
  button.disabled = true;
  button.textContent = 'Checking…';
  try {
    const result = await api('/api/doctor', { method: 'POST', body: {} });
    target.innerHTML = part(html`
      <p class="mt-10"><strong>${!result.ok ? 'Some checks failed.'
        : result.checks.some((check) => check.fix) ? 'Checks passed with notes.' : 'Everything checks out.'}</strong></p>
      <ul class="checks">${result.checks.map((check) => html`
        <li><span class="${!check.ok ? 'bad' : check.fix ? 'warn' : 'ok'}" aria-hidden="true">${!check.ok ? '✗' : check.fix ? '!' : '✓'}</span><span><span class="sr-only">${!check.ok ? 'Failed: ' : check.fix ? 'Warning: ' : 'Passed: '}</span>${check.name}: ${check.detail}${check.fix ? html`<br><span class="faint">${check.fix}</span>` : ''}</span></li>`)}</ul>`);
  } catch (error) {
    target.innerHTML = part(html`<p class="notice bad mt-10">${error.message}</p>`);
  } finally {
    button.disabled = false;
    button.textContent = 'Check everything';
  }
}

/* ---------- What it knows: systems, and every memory in one search ---------- */

const MEMORY_FILTERS = ['q', 'system', 'kind', 'verification', 'origin', 'status', 'sort', 'project'];
const ORIGINS = { user: 'you', learner: 'learning', agent: 'agents', import: 'another system' };
const SORTS = { recent: 'Recently confirmed', changed: 'Recently changed', used: 'Most used', unused: 'Never used', oldest: 'Oldest first' };
const LIBRARY_SHELVES = { systems: 'Systems', projects: 'Projects', practices: 'Practices' };
const LIBRARY_KINDS = { service: 'Service', server: 'Server', device: 'Device', software: 'Software', project: 'Project', practice: 'Practice', other: 'Other' };
const LIBRARY_ORDERS = { az: 'Name A–Z', za: 'Name Z–A', recent: 'Newest memory', memories: 'Most memories' };
const INVENTORY_ORDERS = { az: 'Name A–Z', za: 'Name Z–A', address: 'IP address', observed: 'Most recently observed' };

function libraryTiles(params) {
  return params.get('layout') === 'cards';
}

function layoutToggle(params) {
  return html`<div class="tabs" role="group" aria-label="View">
    <button type="button" data-knowledge-layout="list" aria-pressed="${!libraryTiles(params)}">List</button>
    <button type="button" data-knowledge-layout="cards" aria-pressed="${libraryTiles(params)}">Tile</button>
  </div>`;
}

function collectionClass(params) {
  return libraryTiles(params) ? 'list library-tiles' : 'list library-list';
}

document.addEventListener('click', (event) => {
  const button = event.target.closest('[data-knowledge-layout]');
  if (!button || button.getAttribute('aria-pressed') === 'true') return;
  const { params } = currentRoute();
  params.set('layout', button.dataset.knowledgeLayout);
  location.hash = location.hash.split('?')[0] + (params.size ? '?' + params : '');
});

function libraryHref(params = new URLSearchParams()) {
  const query = params.toString();
  return '#/knowledge' + (query ? '?' + query : '');
}

function memoryHref(id, back) {
  return '#/memories/' + id + '?' + new URLSearchParams({ back });
}

function guideHref(id, params, section = '', view = {}) {
  const query = new URLSearchParams(view);
  if (!query.has('layout') && params && libraryTiles(params)) query.set('layout', 'cards');
  if (section) query.set('section', section);
  if (params?.toString()) query.set('back', params.toString());
  return '#/knowledge/' + encodeURIComponent(id) + (query.toString() ? '?' + query : '');
}

function entryShelf(entry) {
  return entry.kind === 'project' ? 'projects' : entry.kind === 'practice' ? 'practices' : 'systems';
}

VIEWS.knowledge = async (args, params, token, profile) => {
  if (args[0]) {
    const facet = document.getElementById('tell-facet');
    const text = document.getElementById('tell-text');
    const keep = profile && facet && text ? { facet: facet.value, text: text.value } : null;
    await systemProfile(args[0], token, { data: profile?.data, keep });
    return;
  }
  const data = await load(token, '/api/knowledge');
  const filters = Object.fromEntries(MEMORY_FILTERS.map((name) => [name, params.get(name) || '']));
  const listing = params.get('list') === '1' || MEMORY_FILTERS.some((name) => filters[name]);
  const searching = (params.get('search') || '').trim();
  if (listing || (searching && !data.library)) {
    if (!listing) filters.q = searching;
    setMain(memoriesPage(data, filters, params), token);
    bindMemories(filters, token);
    return;
  }
  setMain(libraryPage(data, params, searching), token);
  bindLibrary(data, params, searching, token);
};

// Old addresses: a memory opens on its own page; a list of memories is What it knows in list mode.
VIEWS.memories = async (args, params, token) => {
  if (args[0]) {
    await memoryDetail(args[0], token);
    return;
  }
  const query = new URLSearchParams(params);
  query.set('list', '1');
  history.replaceState(null, '', '#/knowledge?' + query);
  await VIEWS.knowledge([], query, token);
};

function memoriesPage(data, filters, params) {
  return html`<div class="page knowledge-compact">
    ${pageHead('Memories', '', { status: false, back: ['#/knowledge', 'What it knows'] })}
    <div class="toolbar knowledge-toolbar">
      <button class="btn" type="button" data-library-open="library-browse" aria-haspopup="dialog">Browse</button>
      <label class="sr-only" for="know-search">Search memories</label>
      <input class="input knowledge-search" type="search" id="know-search" placeholder="Search memories" value="${filters.q}" autocomplete="off">
      <button class="btn" type="button" data-library-open="memory-filters" aria-haspopup="dialog">Filter and sort</button>
      ${layoutToggle(params)}
    </div>
    ${browseTargets(data, params)}
    ${memoriesShell(filters, data.areas.flatMap((area) => area.systems), params)}
  </div>`;
}

function entryBadge(entry) {
  return html`<span class="chip">${LIBRARY_KINDS[entry.kind] || entry.status.label}</span>`;
}

function entryMeta(entry) {
  return html`${plural(entry.memories, 'memory', 'memories')}${entry.latest ? html` · Latest save ${timeTag(entry.latest)}` : ''}`;
}

function libraryChoices(key, label, choices, params) {
  const chosen = Object.hasOwn(choices, params.get(key)) ? params.get(key) : Object.keys(choices)[0];
  return html`<fieldset class="library-choices"><legend>${label}</legend>
    ${Object.entries(choices).map(([value, name]) => html`<label>
      <input type="radio" name="${key}" value="${value}" ${value === chosen ? raw('checked') : ''}>${name}</label>`)}
  </fieldset>`;
}

function libraryDialog(id, title, contents) {
  return html`<dialog class="library-dialog" id="${id}" aria-labelledby="${id}-title">
    <section class="card stack">
      <div class="card-head"><h2 id="${id}-title">${title}</h2>
        <button class="btn" type="button" data-library-close>Close</button></div>
      ${contents}
    </section>
  </dialog>`;
}

function bindLibraryDialogs(page) {
  page.querySelectorAll('[data-library-open]').forEach((button) => {
    const dialog = page.querySelector('#' + button.dataset.libraryOpen);
    let pressedOutside = false;
    button.addEventListener('click', () => {
      dialog.querySelector('form')?.reset();
      dialog.showModal();
    });
    dialog.addEventListener('pointerdown', (event) => { pressedOutside = event.target === dialog; });
    dialog.addEventListener('click', (event) => {
      if (event.target.closest('[data-library-close]') || pressedOutside && event.target === dialog) dialog.close();
    });
  });
}

function bindLibraryFilter(form, apply) {
  form?.addEventListener('submit', (event) => {
    event.preventDefault();
    const values = new FormData(form);
    form.querySelectorAll('input[type=radio]').forEach((radio) => { radio.defaultChecked = values.get(radio.name) === radio.value; });
    form.querySelectorAll('input[type=date]').forEach((input) => { input.defaultValue = input.value; });
    form.querySelectorAll('select').forEach((select) => {
      for (const option of select.options) option.defaultSelected = values.get(select.name) === option.value;
    });
    form.closest('dialog').close();
    apply(values);
  });
}

function browseTargets(data, params, shelf, area) {
  const layout = libraryTiles(params) ? { layout: 'cards' } : {};
  const link = (label, query = {}, current = false) => html`<a class="btn"
    href="${libraryHref(new URLSearchParams({ ...layout, ...query }))}" ${current ? raw('aria-current="page"') : ''}>${label}</a>`;
  return libraryDialog('library-browse', 'Browse What it knows', html`
    <nav class="toolbar library-nav" aria-label="Library sections">
      ${link('Systems by area', {}, shelf === 'systems' && !area && params.get('view') !== 'all')}
      ${link('All systems', { view: 'all' }, shelf === 'systems' && !area && params.get('view') === 'all')}
      ${link('Projects', { shelf: 'projects' }, shelf === 'projects')}
      ${link('Practices', { shelf: 'practices' }, shelf === 'practices')}
      ${link('Memories', { list: '1' })}
    </nav>
    <nav class="library-area-links library-nav" aria-label="System areas">
      ${data.areas.filter((group) => group.systems.some((entry) => entryShelf(entry) === 'systems'))
        .map((group) => link(group.area, { area: group.area }, group.area === area?.area))}
    </nav>`);
}

function libraryEntries(data, params) {
  const entries = data.areas.flatMap((area) => area.systems);
  const shelf = Object.hasOwn(LIBRARY_SHELVES, params.get('shelf')) ? params.get('shelf') : 'systems';
  const area = shelf === 'systems' ? data.areas.find((item) => item.area === params.get('area')) : null;
  const directory = (area?.systems || entries).filter((entry) => entryShelf(entry) === shelf);
  return { entries, shelf, area, directory, inventory: Boolean(area && data.server_inventory === area.area) };
}

function libraryPage(data, params, searching) {
  const { shelf, area, directory, inventory } = libraryEntries(data, params);
  const byArea = shelf === 'systems' && !area && params.get('view') !== 'all';
  const browsingAreas = !searching && byArea;
  const browseParams = new URLSearchParams(params);
  ['search', 'scope', 'match', 'resultOrder'].forEach((key) => browseParams.delete(key));
  const other = new URLSearchParams({ list: '1' });
  if (libraryTiles(params)) other.set('layout', 'cards');
  const types = Object.fromEntries(Object.entries(LIBRARY_KINDS).filter(([kind]) => directory.some((entry) => entry.kind === kind)));
  const scoped = !searching && !byArea;
  const title = searching ? 'Search results' : byArea ? 'What it knows' : area?.area || (shelf === 'systems' ? 'All systems' : LIBRARY_SHELVES[shelf]);
  const searchLabel = scoped ? (inventory ? 'Find a server or service' : 'Find an entry') : 'Search What it knows';
  const rootParams = new URLSearchParams(libraryTiles(params) ? { layout: 'cards' } : {});
  return html`<div class="page library knowledge-compact">
    ${pageHead(title, '', { status: false, back: searching ? [libraryHref(browseParams), 'Back to browsing']
      : scoped ? [libraryHref(rootParams), 'What it knows'] : null })}
    <div class="toolbar knowledge-toolbar">
      <button class="btn" type="button" data-library-open="library-browse" aria-haspopup="dialog">Browse</button>
      <form id="library-search" class="toolbar knowledge-search">
        <label class="sr-only" for="library-query">${searchLabel}</label>
        <input class="input" id="library-query" type="search" maxlength="200" autocomplete="off"
          placeholder="${scoped ? (inventory ? 'Name, IP or service' : 'Name or alias') : 'Search What it knows'}"
          value="${scoped ? params.get('find') || '' : searching}">
        <button class="btn" type="submit">${scoped ? 'Search all' : 'Search'}</button>
      </form>
      ${browsingAreas ? html`<a class="btn" href="${libraryHref(other)}">Memories</a>`
        : html`<button class="btn" type="button" data-library-open="library-filters" aria-haspopup="dialog">Filter and sort</button>`}
      ${layoutToggle(params)}
    </div>
    ${browseTargets(data, params, shelf, area)}
    ${browsingAreas ? libraryAreas(data, params) : libraryDialog('library-filters', 'Filter and sort', html`
      <form class="stack" id="knowledge-filter-form">
        ${searching ? html`
          ${libraryChoices('scope', 'Search in', { '': 'Whole library', ...LIBRARY_SHELVES }, params)}
          ${libraryChoices('match', 'Match', { all: 'Everything', names: 'Names and aliases', sections: 'Guide sections', sources: 'Sources' }, params)}
          ${libraryChoices('resultOrder', 'Sort by', { relevance: 'Best match', ...LIBRARY_ORDERS }, params)}` : html`
          ${Object.keys(types).length > 1 ? libraryChoices('type', 'Type', { '': 'All types', ...types }, params) : ''}
          ${inventory ? libraryChoices('address', 'Address', { '': 'Any', known: 'Recorded', unknown: 'Not recorded' }, params)
            : data.library ? libraryChoices('coverage', 'Coverage', { '': 'Any', guide: 'With a guide', summary: 'Catalog summary' }, params) : ''}
          ${inventory && directory.some((entry) => entry.inventory?.services.length)
            ? libraryChoices('hosting', 'Hosted services', { '': 'Any', known: 'Recorded', unknown: 'Not recorded' }, params) : ''}
          ${libraryChoices('order', 'Sort by', inventory ? INVENTORY_ORDERS : LIBRARY_ORDERS, params)}`}
        <div><button class="btn primary" type="submit">Apply</button></div>
      </form>`)}
    ${searching ? html`<div class="stack" id="library-results" aria-busy="true"><p class="muted" role="status">Searching…</p></div>`
      : scoped ? html`<div id="library-directory" aria-label="${title}">${libraryDirectory(directory, params, inventory)}</div>` : ''}
    ${browsingAreas && data.unfiled ? html`<p class="muted small">${plural(data.unfiled, 'new memory is', 'new memories are')} still being sorted.</p>` : ''}
    ${browsingAreas && data.general ? html`<p class="muted small"><a href="${libraryHref(new URLSearchParams({ list: '1', system: 'none', layout: libraryTiles(params) ? 'cards' : 'list' }))}">${plural(data.general, 'memory', 'memories')} without a system or project</a></p>` : ''}
  </div>`;
}

function libraryAreas(data, params) {
  const areas = data.areas.map(({ area, systems }) => ({ area, systems: systems.filter((entry) => entryShelf(entry) === 'systems') }))
    .filter((item) => item.systems.length).sort((a, b) => b.systems.length - a.systems.length || a.area.localeCompare(b.area));
  if (!areas.length) return html`<section class="card"><div class="empty">No systems have been filed yet.</div></section>`;
  return html`<section class="area">
    <h2 class="card-title">Systems by area</h2>
    <div class="${libraryTiles(params) ? 'system-grid library-areas' : 'card library-area-list'}">${areas.map(({ area, systems }) => html`
      <a class="${libraryTiles(params) ? 'system-card' : 'library-area-row'}"
        href="${libraryHref(new URLSearchParams(libraryTiles(params) ? { area, layout: 'cards' } : { area }))}">
        <span class="system-top"><strong>${area}</strong><span class="muted small">${number(systems.length)}</span></span>
        ${libraryTiles(params) ? html`<span class="muted small">${systems.slice(0, 2).map((item) => item.name).join(' · ')}</span>` : ''}
      </a>`)}</div>
  </section>`;
}

function orderEntries(a, b, order) {
  const name = a.name.localeCompare(b.name);
  if (order === 'za') return -name;
  if (order === 'recent') return (b.latest || '').localeCompare(a.latest || '') || name;
  if (order === 'memories') return b.memories - a.memories || name;
  return name;
}

function readDate(day) {
  return html`<time datetime="${day}">${new Intl.DateTimeFormat(undefined, {
    year: 'numeric', month: 'short', day: 'numeric', timeZone: 'UTC',
  }).format(new Date(day + 'T00:00:00Z'))}</time>`;
}

function inventoryAddress(known) {
  if (known?.address?.uncertain) return html`<span class="muted">Sources disagree</span>`;
  if (known?.address) return html`<code>${known.address.value}</code>`;
  return known?.addresses.length ? html`<span class="muted">${plural(known.addresses.length, 'recorded address', 'recorded addresses')}</span>` : '';
}

function inventoryTable(entries, params) {
  return html`<div class="card inventory-table-wrap"><table class="inventory-table" aria-label="Servers and virtual machines">
    <thead><tr><th scope="col">System</th><th scope="col">IP address</th><th scope="col">Platform</th></tr></thead>
    <tbody>${entries.map((entry) => {
      const known = entry.inventory;
      return html`<tr><th scope="row"><div class="inventory-name">
        <a href="${guideHref(entry.id, params)}">${entry.name}</a>
        ${entry.summary ? html`<span class="muted">${entry.summary}</span>` : ''}</div></th>
        <td>${inventoryAddress(known) || html`<span class="faint" aria-label="Address not recorded">—</span>`}</td>
        <td>${known?.platform?.uncertain ? html`<span class="muted">Sources disagree</span>`
          : known?.platform?.value || html`<span class="faint" aria-label="Platform not recorded">—</span>`}</td></tr>`;
    })}</tbody></table></div>`;
}

function inventoryTiles(entries, params) {
  return html`<div class="system-grid">${entries.map((entry) => {
    const known = entry.inventory;
    const roles = [...(known?.roles || []).map((role) => role.label), ...(known?.services || []).map((service) => service.name)];
    return html`<a class="system-card" href="${guideHref(entry.id, params)}">
      <span class="system-top"><strong>${entry.name}</strong>${entryBadge(entry)}</span>
      ${known?.addresses.length || known?.platform?.value ? html`<span class="toolbar small">
        ${inventoryAddress(known)} ${known.platform?.uncertain ? 'Platform sources disagree' : known.platform?.value || ''}</span>` : ''}
      ${entry.summary ? html`<span class="muted">${entry.summary}</span>` : ''}
      ${roles.length ? html`<span class="muted small">${listWords(roles)}</span>` : ''}
    </a>`;
  })}</div>`;
}

function libraryDirectory(directory, params, inventory) {
  const find = (params.get('find') || '').trim().toLocaleLowerCase();
  const type = params.get('type');
  const coverage = inventory ? '' : params.get('coverage');
  const address = inventory ? params.get('address') : '';
  const hosting = inventory ? params.get('hosting') : '';
  const order = params.get('order');
  const shown = directory.filter((entry) => {
    if (type && entry.kind !== type || coverage && (coverage === 'guide') !== Boolean(entry.sections?.length)) return false;
    const known = entry.inventory;
    if (address && (address === 'known') !== Boolean(known?.addresses.length)) return false;
    if (hosting && (hosting === 'known') !== Boolean(known?.services.length)) return false;
    const names = [entry.name, ...(entry.aliases || [])];
    if (!inventory) return !find || names.some((name) => name.toLocaleLowerCase().includes(find));
    const haystack = [entry.summary, ...names, ...(known?.addresses || []).map((ip) => ip.value),
      known?.platform?.value, ...(known?.roles || []).map((role) => role.label),
      ...(known?.services || []).map((service) => service.name)]
      .join(' ').toLocaleLowerCase();
    return !find || find.split(/\s+/).every((term) => haystack.includes(term));
  }).sort((a, b) => {
    if (inventory && order === 'address') {
      const key = ({ inventory: item }) => item?.address?.uncertain ? '~' : item?.address?.sort || item?.addresses[0]?.sort || '~';
      return key(a).localeCompare(key(b)) || orderEntries(a, b, 'az');
    }
    if (inventory && order === 'observed') return (b.inventory?.observed_on || '').localeCompare(a.inventory?.observed_on || '') || orderEntries(a, b, 'az');
    return orderEntries(a, b, inventory && !Object.hasOwn(INVENTORY_ORDERS, order) ? 'az' : order);
  });
  return html`
    <div class="toolbar library-result-count">
      <p class="muted small" role="status">${number(shown.length)} of ${plural(directory.length, 'entry', 'entries')}</p>
      ${find || type || coverage || address || hosting ? html`<button type="button" class="link-button" id="library-clear">Clear filters</button>` : ''}
    </div>
    ${!shown.length ? html`<section class="card"><div class="empty">No entries match.</div></section>`
      : inventory ? (libraryTiles(params) ? inventoryTiles(shown, params) : inventoryTable(shown, params))
      : libraryTiles(params) ? html`<div class="system-grid">${shown.map((entry) => html`
        <a class="system-card" href="${guideHref(entry.id, params)}">
          <span class="system-top"><strong>${entry.name}</strong>${entryBadge(entry)}</span>
          ${entry.summary ? html`<span class="muted">${entry.summary}</span>` : ''}
          <span class="faint small">${entryMeta(entry)}</span>
        </a>`)}</div>`
      : html`<section class="card compact-entries"><ul class="list">${shown.map((entry) => html`
        <li class="library-entry-line">
          <a href="${guideHref(entry.id, params)}">${entry.name}</a>
          <span class="muted">${entry.summary || ''}</span>
          <span class="muted small">${entryMeta(entry)}</span>
        </li>`)}</ul></section>`}
  `;
}

function memoriesShell(filters, systems, params) {
  const option = (value, label, current) => html`<option value="${value}" ${value === current ? raw('selected') : ''}>${label}</option>`;
  const sorted = systems.slice().sort((a, b) => a.name.localeCompare(b.name));
  return html`
    ${libraryDialog('memory-filters', 'Filter and sort memories', html`<form class="stack" id="memory-filter-form">
      <label class="library-option">System<select class="input" name="system">
        ${option('', 'Every system', filters.system)}
        ${sorted.map((system) => option(system.id, system.name, filters.system))}
        ${option('none', 'Not about any one system', filters.system)}
      </select></label>
      ${libraryChoices('kind', 'Kind', { '': 'Any', ...KIND_WORDS }, params)}
      ${libraryChoices('verification', 'How sure', { '': 'Any', ...VERIFICATION_WORDS }, params)}
      ${libraryChoices('origin', 'Source', { '': 'Any', ...ORIGINS }, params)}
      ${libraryChoices('status', 'Status', { '': 'Current', inactive: 'Forgotten or replaced' }, params)}
      ${libraryChoices('sort', 'Sort by', Object.fromEntries(Object.entries(SORTS).map(([key, label]) => [key === 'recent' ? '' : key, label])), params)}
      <div><button class="btn primary" type="submit">Apply</button></div>
    </form>`)}
    <section class="card">
      <p class="muted small" id="memory-summary" role="status">Loading…</p>
      <ul class="${collectionClass(params)}" id="memory-list"></ul>
      <div class="more" id="memory-more" hidden><button type="button" class="btn">Show more</button></div>
    </section>`;
}

function memoryRow(item, back) {
  return html`
    <li class="memory-row">
      <a class="text" href="${memoryHref(item.id, back)}">${headlineOf(item)}</a>
      <span class="meta">
        ${item.system_name ? html`<a class="chip teal" href="#/knowledge/${item.system_id}">${item.system_name}</a>` : ''}
        <span class="chip">${kindWord(item.kind)}</span>${verificationChip(item.verification)}
        ${item.status !== 'active' ? html`<span class="chip warn">${item.status === 'superseded' ? 'replaced' : 'forgotten'}</span>` : ''}
        <span>${item.recall_count ? `given to agents ${plural(item.recall_count, 'time')}` : 'not given to an agent yet'}</span>
      </span>
    </li>`;
}

function bindMemories(filters, token) {
  const input = document.getElementById('know-search');
  const list = document.getElementById('memory-list');
  const summary = document.getElementById('memory-summary');
  const more = document.getElementById('memory-more');
  const button = more.querySelector('button');
  const params = currentRoute().params;
  const page = main().querySelector('.knowledge-compact');
  bindLibraryDialogs(page);
  let timer, offset = 0, generation = 0;

  const refresh = async (append = false) => {
    const mine = ++generation;
    const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value));
    const view = new URLSearchParams(query);
    view.set('list', '1');
    if (params.has('layout')) view.set('layout', params.get('layout'));
    history.replaceState(null, '', libraryHref(view));
    if (append) query.set('offset', String(offset));
    button.disabled = true;
    try {
      const result = await load(token, '/api/memories?' + query);
      if (mine !== generation) return;
      offset = result.offset + result.items.length;
      const rows = part(result.items.map((item) => memoryRow(item, libraryHref(view))));
      if (append) list.insertAdjacentHTML('beforeend', rows);
      else list.innerHTML = rows || part(html`<li><div class="empty">Nothing matches.</div></li>`);
      summary.textContent = plural(result.total, 'memory', 'memories') + (filters.q ? ' match' : '');
      more.hidden = offset >= result.total;
    } catch (error) {
      if (!(error instanceof Stale) && mine === generation) toast(error.message, true);
    } finally {
      if (mine === generation) button.disabled = false;
    }
  };

  input.addEventListener('input', () => {
    clearTimeout(timer);
    timer = setTimeout(() => {
      if (token !== state.gen) return;
      filters.q = input.value.trim();
      refresh();
    }, 250);
  });
  bindLibraryFilter(page.querySelector('#memory-filter-form'), (values) => {
    clearTimeout(timer);
    filters.q = input.value.trim();
    for (const [key, value] of values) filters[key] = value;
    refresh();
  });
  button.addEventListener('click', () => refresh(true));
  refresh();
}

function libraryResults(result, params, entries) {
  const order = params.get('resultOrder');
  const book = new Map(entries.map((entry) => [entry.id, entry]));
  const catalogEntries = result.entries.slice();
  const sections = result.sections.slice();
  const sources = result.sources.slice();
  if (order && order !== 'relevance') {
    catalogEntries.sort((a, b) => orderEntries(a, b, order));
    sections.sort((a, b) => orderEntries(a.entry, b.entry, order) || a.title.localeCompare(b.title));
    const sourceEntry = (item) => ({ name: item.system_name || headlineOf(item), latest: item.created_at,
      memories: book.get(item.system_id)?.memories || 0 });
    sources.sort((a, b) => orderEntries(sourceEntry(a), sourceEntry(b), order));
  }
  const total = catalogEntries.length + sections.length + sources.length;
  const namesFirst = catalogEntries.some((entry) => entry.exact);
  const named = catalogEntries.length ? html`<section class="card"><h2 class="card-title">Catalog entries</h2><ul class="${collectionClass(params)}">
    ${catalogEntries.map((entry) => html`<li class="memory-row">
      <a class="text" href="${guideHref(entry.id, params)}">${entry.name}</a>
      ${entry.summary ? html`<p class="muted">${entry.summary}</p>` : ''}
    </li>`)}</ul></section>` : '';
  return html`
    <p class="muted small" role="status">${plural(total, 'result')} for “${params.get('search')}”</p>
    ${!total ? html`<section class="card"><div class="empty">No results match these options.</div></section>` : ''}
    ${namesFirst ? named : ''}
    ${sections.length ? html`<section class="card"><h2 class="card-title">Guide sections</h2><ul class="${collectionClass(params)}">
      ${sections.map(({ entry, id, title, text, questioned, verification }) => html`<li class="memory-row">
        <p class="muted small">${entry.name}</p><a class="text" href="${guideHref(entry.id, params, id)}">${title}</a>
        ${text ? html`<p class="muted">${text}
          ${questioned ? html`<span class="chip warn">Open question</span>`
            : verification === 'unverified' ? verificationChip(verification) : ''}</p>` : ''}
      </li>`)}</ul></section>` : ''}
    ${namesFirst ? '' : named}
    ${sources.length ? html`<section class="card"><h2 class="card-title">Matching memories</h2><ul class="${collectionClass(params)}">
      ${sources.map((item) => html`<li class="memory-row">
        <a class="text" href="${memoryHref(item.id, libraryHref(params))}">${headlineOf(item)}</a>
        <span class="meta">${item.system_name || ''} ${verificationChip(item.verification)}
          ${item.questioned ? html`<span class="chip warn">Open question</span>` : ''} ${timeTag(item.created_at)}</span>
      </li>`)}</ul>
      ${result.more_sources ? html`<p class="muted small">Showing the first ${number(sources.length)} matching memories.</p>` : ''}
    </section>` : ''}`;
}

function bindLibrary(data, params, searching, token) {
  const page = main().querySelector('.library');
  const { directory, entries, inventory } = libraryEntries(data, params);
  const results = page.querySelector('#library-results');
  const list = page.querySelector('#library-directory');
  const input = page.querySelector('#library-query');
  let generation = 0;

  const showSearch = async () => {
    const mine = ++generation;
    const query = new URLSearchParams({ search: searching, shelf: params.get('scope') || '', match: params.get('match') || 'all' });
    results.setAttribute('aria-busy', 'true');
    try {
      const result = await load(token, '/api/knowledge?' + query);
      if (mine === generation) results.innerHTML = part(libraryResults(result, params, entries));
    } catch (error) {
      if (!(error instanceof Stale) && mine === generation) results.innerHTML = part(html`<p class="notice bad" role="alert">${error.message}</p>`);
    } finally {
      if (mine === generation) results.removeAttribute('aria-busy');
    }
  };

  const change = (key, value) => {
    if (value) params.set(key, value);
    else params.delete(key);
    history.replaceState(null, '', libraryHref(params));
  };
  const refreshDirectory = () => { list.innerHTML = part(libraryDirectory(directory, params, inventory)); };
  bindLibraryDialogs(page);

  page.querySelector('#library-search').addEventListener('submit', (event) => {
    event.preventDefault();
    const value = input.value.trim();
    if (!value) return;
    const query = new URLSearchParams(params);
    query.set('search', value);
    const address = libraryHref(query);
    if (location.hash === address && results) showSearch();
    else location.hash = address;
  });
  bindLibraryFilter(page.querySelector('#knowledge-filter-form'), (values) => {
    for (const [key, value] of values) change(key, value);
    if (searching) showSearch();
    else refreshDirectory();
  });
  if (list) {
    input.addEventListener('input', () => {
      change('find', input.value.trim());
      refreshDirectory();
    });
    page.addEventListener('click', (event) => {
      const button = event.target.closest('button');
      if (button?.id === 'library-clear') {
        const filters = ['find', 'type', 'coverage', 'address', 'hosting'];
        filters.forEach((key) => change(key, ''));
        input.value = '';
        page.querySelectorAll('#knowledge-filter-form input[type=radio]').forEach((radio) => {
          if (filters.includes(radio.name)) radio.defaultChecked = radio.value === '';
        });
        refreshDirectory();
        input.focus();
      }
    });
  }
  if (searching) showSearch();
}

function legacyGuide(data, params) {
  const sections = data.elsewhere.length ? [...data.facets, { label: 'Also mentioned in', memories: data.elsewhere }] : data.facets;
  return html`<div class="${libraryTiles(params) ? 'system-grid' : 'stack compact-guide'}">
    ${sections.map((section) => html`<section class="card guide-passage">
      <h2 class="card-title">${section.label}</h2>
      <ul class="plain-list">${section.memories.map((item) => html`
        <li>${headlineOf(item)} ${details(memoryDetails(item))}</li>`)}</ul>
    </section>`)}
  </div>`;
}

function guideBody(data, back, selected, params) {
  const { sections, related } = data.guide;
  const connections = new Map();
  related.forEach((item) => {
    const label = item.label || 'Mentioned together';
    if (!connections.has(label)) connections.set(label, []);
    connections.get(label).push(item);
  });
  return html`<div class="library-guide">
    <div class="${libraryTiles(params) && !selected ? 'system-grid' : 'stack compact-guide'}">
      ${(selected ? [selected] : sections).map((section) => html`
        <section class="card guide-passage">
          ${selected ? '' : html`<h2 class="card-title">${section.title}</h2>`}
          ${section.passages.map(({ text, source, questioned }) => html`<p>${text}
            ${questioned ? html`<span class="chip warn">Open question</span>`
              : source.verification === 'unverified' ? verificationChip(source.verification) : ''}
            ${['backup', 'build', 'status', 'troubleshooting'].includes(section.id)
              ? html`<span class="faint small"> · ${timeTag(source.confirmed_at || source.created_at)}</span>` : ''}
          </p>`)}
          <div class="btn-row guide-source-actions">
            <button type="button" class="btn small" data-guide-source="${section.id}">View sources (${number(section.passages.length)})</button>
          </div>
        </section>`)}
      ${!sections.length ? html`<section class="card"><p class="muted">Browse the memories for more about this entry.</p></section>` : ''}
    </div>
    ${sections.length || related.length ? html`<aside class="card guide-aside" aria-label="Guide navigation">
      ${sections.length ? html`<nav aria-label="Guide sections">
        <h2 class="card-title">In this guide</h2>
        <ul class="plain-list">
          ${selected ? html`<li><a href="${guideHref(data.id, back)}">All sections</a></li>` : ''}
          ${back.get('search') ? html`<li><a href="${libraryHref(back)}">Search results</a></li>` : ''}
          ${sections.map((section) => html`<li>${selected?.id === section.id
            ? html`<span aria-current="page">${section.title}</span>`
            : html`<a href="${guideHref(data.id, back, section.id)}">${section.title}</a>`}</li>`)}
        </ul>
      </nav>` : ''}
      ${Array.from(connections, ([label, entries]) => html`<section>
        <h2 class="card-title">${label}</h2>
        <ul class="plain-list">${entries.map((item) => html`<li class="toolbar">
          <a href="${guideHref(item.id, back)}">${item.name}</a>
          <a class="faint small" href="#/memories/${item.source}" aria-label="Source connecting ${item.name}">Source</a>
        </li>`)}</ul>
      </section>`)}
    </aside>` : ''}
  </div>
  <dialog id="guide-sources" aria-labelledby="guide-sources-title">
    <div class="guide-source-gutter" aria-hidden="true"></div>
    <div class="card guide-source-content">
      <div class="card-head">
        <div><p class="muted small" id="guide-source-topic"></p><h2 id="guide-sources-title">Sources</h2></div>
        <button type="button" class="btn" id="guide-source-close">Close</button>
      </div>
      <ul class="list" id="guide-source-list"></ul>
    </div>
  </dialog>`;
}

function bindGuideSources(guide) {
  const dialog = document.getElementById('guide-sources');
  const close = dialog.querySelector('#guide-source-close');
  const list = dialog.querySelector('#guide-source-list');
  main().querySelectorAll('[data-guide-source]').forEach((button) => button.addEventListener('click', () => {
    const section = guide.sections.find((section) => section.id === button.dataset.guideSource);
    dialog.querySelector('#guide-source-topic').textContent = section.title;
    list.innerHTML = part(section.passages.map(({ source, questioned }) => html`<li class="memory-row">
      <strong>${headlineOf(source)}</strong>
      ${questioned ? html`<p class="muted small">A question is open about this memory.</p>` : ''}
      ${memoryDetails(source)}
      ${source.confirmed_at ? html`<p class="muted small">Confirmed ${timeTag(source.confirmed_at)}</p>` : ''}
    </li>`));
    dialog.showModal();
    close.focus();
  }));
  close.addEventListener('click', () => dialog.close());
  dialog.addEventListener('click', (event) => {
    if (!event.target.closest('.guide-source-content')) dialog.close();
  });
}

const INVENTORY_TABS = { overview: 'Overview', work: 'Work log', sources: 'Sources' };
const INVENTORY_SPECS = { cpu: 'CPU', memory: 'Memory', swap: 'Swap', storage: 'Storage' };
const SOURCE_PAGE_SIZE = 30;

function inventorySource(id, back, label = 'Source') {
  return html`<a href="${memoryHref(id, back)}">${label}</a>`;
}

function inventoryFact(field, back) {
  const options = field.uncertain ? [field, ...field.alternatives] : field.alternatives;
  return html`${field.uncertain ? '' : field.value}
    ${field.source && !field.uncertain ? html`<div class="muted small">${field.date ? html`Observed ${readDate(field.date)} · ` : ''}
      ${inventorySource(field.source, back)}</div>` : ''}
    ${options.length ? html`<details class="muted small"><summary>${field.uncertain ? 'Sources disagree' : 'Earlier observations'}</summary>
      <ul class="plain-list">${options.map((item) => html`<li>${item.value} ·
        ${item.date ? readDate(item.date) : 'Date not recorded'} · ${inventorySource(item.source, back)}</li>`)}</ul>
      </details>` : ''}`;
}

function serverOverview(inventory, back, profile, params) {
  const { hostname, facts, services, roles } = inventory;
  const specs = Object.entries(INVENTORY_SPECS).filter(([key]) => facts[key]);
  const tiles = libraryTiles(params);
  return html`
    <div class="${tiles ? 'two even inventory-facts' : 'card inventory-facts inventory-facts-list'}">
      <section class="${tiles ? 'card' : ''}">
        <h2 class="card-title">Platform</h2>
        <dl class="kv">
          <dt>Operating system</dt><dd>${facts.platform ? inventoryFact(facts.platform, profile) : 'Not recorded'}</dd>
          ${hostname ? html`<dt>Hostname</dt><dd><code>${hostname}</code></dd>` : ''}
        </dl>
      </section>
      <section class="${tiles ? 'card' : ''}">
        <h2 class="card-title">Technical specs</h2>
        ${specs.length ? html`<dl class="kv">${specs.map(([key, label]) =>
          html`<dt>${label}</dt><dd>${inventoryFact(facts[key], profile)}</dd>`)}</dl>`
          : html`<p class="muted">No technical specs recorded.</p>`}
      </section>
    </div>
    <section class="card">
      <h2 class="card-title">Roles and hosted services</h2>
      ${roles.length || services.length ? html`<ul class="${collectionClass(params)}">${roles.map((role) => html`<li class="row-item">
        <span>${role.label}</span><span class="muted small">${inventorySource(role.source, profile)}</span></li>`)}
        ${services.map((service) => html`<li class="row-item">
          <div><a href="${guideHref(service.id, back)}">${service.name}</a><span class="muted small"> · Hosted service</span></div>
          <span class="muted small">${inventorySource(service.source, profile)}</span></li>`)}
      </ul>` : html`<p class="muted">No roles or hosted services confirmed in the available sources.</p>`}
    </section>`;
}

function inventoryCollection(inventory, tab, params, profile, limit = SOURCE_PAGE_SIZE) {
  const work = tab === 'work';
  const rows = work ? inventory.work : inventory.sources;
  const query = (params.get('find') || '').trim().toLocaleLowerCase();
  const type = params.get('topic');
  const from = work && params.get('since');
  const order = params.get('order') === 'oldest' ? 1 : -1;
  const time = (item) => work ? item.date : item.saved_at;
  const shown = rows.filter((item) => {
    const category = work ? item.type : item.topic;
    return (!type || category === type) && (!from || item.date >= from)
      && (!query || (item.title + ' ' + category).toLocaleLowerCase().includes(query));
  }).sort((a, b) => order * time(a).localeCompare(time(b)) || a.title.localeCompare(b.title));
  return html`
    <p class="muted small" role="status">${number(shown.length)} of ${plural(rows.length, work ? 'event' : 'source')}</p>
    ${shown.length ? html`<ul class="${collectionClass(params)}">${shown.slice(0, limit).map((item) => html`<li class="row-item">
      <div>
        ${inventorySource(work ? item.source : item.id, profile, item.title)}
        <div class="muted small">${work ? item.type : INVENTORY_TOPICS[item.topic]}
          ${work ? '' : html` · ${verificationChip(item.verification)}`}</div>
      </div>
      ${work ? readDate(item.date) : timeTag(item.saved_at)}
    </li>`)}</ul>` : html`<p class="empty">${rows.length ? 'Nothing matches these filters.'
      : work ? 'No dated work recorded for this system.' : 'No sources filed under this system.'}</p>`}
    ${shown.length > limit ? html`<div class="more"><button type="button" class="btn" id="inventory-more">Show more</button></div>` : ''}`;
}

function collectionControls(inventory, tab, params) {
  const work = tab === 'work';
  const keys = new Set((work ? inventory.work : inventory.sources).map((item) => work ? item.type : item.topic));
  const choices = Object.fromEntries(Array.from(keys).sort().map((key) => [key, work ? key : INVENTORY_TOPICS[key]]));
  const label = work ? 'Find work' : 'Find by source title';
  return html`<div class="toolbar knowledge-toolbar">
    <label class="sr-only" for="inventory-find">${label}</label>
    <input class="input knowledge-search" id="inventory-find" type="search" maxlength="100" placeholder="${label}" value="${params.get('find') || ''}">
    <button type="button" class="btn" data-library-open="inventory-filters" aria-haspopup="dialog">Filter and sort</button>
  </div>
  ${libraryDialog('inventory-filters', 'Filter and sort', html`<form class="stack" id="inventory-filter-form">
    ${keys.size ? libraryChoices('topic', work ? 'Event type' : 'Topic', { '': 'Any', ...choices }, params) : ''}
    ${work ? html`<label class="library-option">From date
      <input class="input" name="since" type="date" value="${params.get('since') || ''}"></label>` : ''}
    ${libraryChoices('order', 'Sort by', { newest: work ? 'Newest first' : 'Recently saved', oldest: 'Oldest first' }, params)}
    <div><button type="submit" class="btn primary">Apply</button></div>
  </form>`)}`;
}

const INVENTORY_TOPICS = {
  about: 'What it does', where: 'Where it runs', access: 'Access', signin: 'Sign-in', can_do: 'What you can do',
  howto: 'How-tos', backup: 'Backups and recovery', build: 'Builds and deployments',
  troubleshooting: 'Troubleshooting', rule: 'Rules', decision: 'Decisions', lesson: 'Lessons learned',
  status: 'Current state', other: 'Other notes',
};

function profileUrl(id, back, tab, params) {
  const view = new URLSearchParams();
  if (tab !== 'overview') view.set('tab', tab);
  ['find', 'topic', 'since', 'order', 'layout'].forEach((key) => {
    if (params.get(key)) view.set(key, params.get(key));
  });
  return guideHref(id, back, '', view);
}

function inventoryProfile(data, back, tab, params) {
  const inventory = data.inventory;
  const address = inventory.address;
  const selected = address && !address.uncertain ? address : null;
  const other = inventory.addresses.filter((item) => item.value !== selected?.value);
  const profile = profileUrl(data.id, back, tab, params);
  const evidence = new Map((address ? [address, ...address.alternatives] : []).map((item) => [item.value, item]));
  return html`
    <div class="toolbar inventory-address">
      <span class="muted small">${selected ? 'IP address' : 'IP addresses'}</span>
      ${selected ? html`<code>${selected.value}</code>
        <button type="button" class="btn small" id="inventory-copy">Copy IP</button>
        ${selected.source ? html`<span class="small">${inventorySource(selected.source, profile)}</span>`
          : html`<span class="muted small">Catalog address</span>`}`
        : address?.uncertain ? html`<span>Sources disagree</span>`
          : other.length ? '' : html`<span>Not recorded</span>`}
    </div>
    ${other.length ? html`<details class="muted small address-details" ${selected ? '' : raw('open')}>
      <summary>${selected ? 'Other recorded addresses' : 'Recorded addresses'}</summary>
      <ul class="plain-list">${other.map((item) => {
        const claim = evidence.get(item.value);
        return html`<li><code>${item.value}</code>
          ${claim?.date ? html` · ${readDate(claim.date)}` : ''}
          ${claim?.source ? html` · ${inventorySource(claim.source, profile)}` : ''}</li>`;
      })}</ul>
    </details>` : ''}
    <div class="toolbar knowledge-view-row">
      <nav class="tabs" aria-label="System views">
        ${Object.entries(INVENTORY_TABS).map(([key, label]) => html`<a
          href="${profileUrl(data.id, back, key, new URLSearchParams({ layout: libraryTiles(params) ? 'cards' : 'list' }))}"
          ${key === tab ? raw('aria-current="page"') : ''}>${label}</a>`)}
      </nav>
      ${layoutToggle(params)}
    </div>
    ${tab === 'overview' ? serverOverview(inventory, back, profile, params) : html`<section class="card inventory-collection" aria-label="${INVENTORY_TABS[tab]}">
      ${collectionControls(inventory, tab, params)}
      <div id="inventory-results">${inventoryCollection(inventory, tab, params, profile)}</div>
    </section>`}`;
}

function bindInventory(data, back, tab, params) {
  const copy = document.getElementById('inventory-copy');
  copy?.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(data.inventory.address.value);
      toast('IP address copied.');
    } catch {
      const range = document.createRange();
      range.selectNodeContents(copy.previousElementSibling);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      toast('IP address selected for copying.');
    }
  });
  const results = document.getElementById('inventory-results');
  if (!results) return;
  const panel = results.closest('.inventory-collection');
  bindLibraryDialogs(panel);
  let limit = SOURCE_PAGE_SIZE;
  const render = () => {
    const url = profileUrl(data.id, back, tab, params);
    history.replaceState(null, '', url);
    results.innerHTML = part(inventoryCollection(data.inventory, tab, params, url, limit));
  };
  const refresh = (values) => {
    for (const [key, value] of values) {
      if (value.trim()) params.set(key, value.trim());
      else params.delete(key);
    }
    limit = SOURCE_PAGE_SIZE;
    render();
  };
  panel.querySelector('#inventory-find').addEventListener('input', (event) => refresh([['find', event.target.value]]));
  bindLibraryFilter(panel.querySelector('#inventory-filter-form'), refresh);
  results.addEventListener('click', (event) => {
    if (event.target.id !== 'inventory-more') return;
    const first = limit;
    limit += SOURCE_PAGE_SIZE;
    render();
    results.querySelectorAll('li a')[first]?.focus();
  });
}

async function systemProfile(id, token, { data = null, keep = null } = {}) {
  const params = currentRoute().params;
  const back = new URLSearchParams(params.get('back') || '');
  data ??= await load(token, '/api/knowledge/' + encodeURIComponent(id) + '?view=guide');
  const selected = data.guide?.sections.find((section) => section.id === params.get('section'));
  const inventory = data.inventory && !selected;
  const tab = Object.hasOwn(INVENTORY_TABS, params.get('tab')) ? params.get('tab') : 'overview';
  const actions = !inventory || tab === 'sources';
  const backLink = selected ? [guideHref(id, back), data.name]
    : [libraryHref(back), back.get('search') ? 'Search results' : back.get('area') || 'What it knows'];
  setMain(html`<div class="page knowledge-compact">
    ${pageHead(selected?.title || data.name, selected ? '' : data.summary || '', { status: false, back: backLink })}
    ${inventory ? inventoryProfile(data, back, tab, params) : html`<div class="profile-top muted small">
      <span class="chip ${STATUS_TONES[data.status.key] || ''}">${data.status.label}</span>
      <span>${plural(data.memories, 'memory', 'memories')}</span>
      ${data.aliases.length ? html`<span class="guide-aliases">Also called ${data.aliases.join(', ')}</span>` : ''}
      ${data.last_seen_working ? html`<span>Last seen working ${timeTag(data.last_seen_working)}</span>` : ''}
      ${INVENTORY_KINDS.includes(data.kind) ? html`<a href="${inventoryUrl(data.id)}">${data.kind === 'project' ? 'Project record' : 'Inventory record'}</a>` : ''}
      ${layoutToggle(params)}
    </div>
    ${data.guide ? guideBody(data, back, selected, params) : legacyGuide(data, params)}`}
    ${actions && (data.missing.length || data.gaps.length || data.finding) ? html`
      <section class="card" id="missing-card">${missingCard(data)}</section>` : ''}
    ${SERVER || !actions ? '' : html`<section class="card">
      <h2 class="card-title">Tell KnowItAll2 something about ${data.name}</h2>
      <div class="form-grid">
        <label for="tell-facet">Which part</label>
        <select class="input" id="tell-facet">${Object.entries(data.facet_labels).map(([key, label]) => html`<option value="${key}">${label}</option>`)}</select>
        <label for="tell-text">What to remember</label>
        <textarea class="input" id="tell-text" maxlength="2000" placeholder="For example: the sign-in is in the password manager, in the item named after the server. Never type the password itself."></textarea>
      </div>
      <div class="btn-row mt-8"><button type="button" class="btn primary" id="tell-save">Save</button><span class="faint small">Saved as your own words.</span></div>
    </section>`}
    ${actions ? html`<p><a href="#/knowledge?list=1&system=${data.id}">Browse all memories filed under ${data.name}</a></p>` : ''}
  </div>`, token);
  if (inventory) bindInventory(data, back, tab, params);
  else if (data.guide) bindGuideSources(data.guide);
  if (keep && actions) {
    // A refresh after a search finished: keep what the user was typing.
    document.getElementById('tell-facet').value = keep.facet;
    document.getElementById('tell-text').value = keep.text;
  }
  if (!SERVER && actions) bindSystemActions(data, token);
  const looking = actions && data.finding && data.finding.status === 'looking';
  state.refresh = looking ? () => refreshFinding(id, token) : null;
  state.profile = { id, data };
}

// While an agent looks, only the status line updates; when it is done, the whole profile does.
async function refreshFinding(id, token) {
  const data = await load(token, '/api/knowledge/' + encodeURIComponent(id) + '?view=guide');
  if (data.finding && data.finding.status === 'looking') {
    const line = document.getElementById('finding-status');
    if (line) line.innerHTML = part(findingResult(data.finding));
    return;
  }
  const keep = { facet: document.getElementById('tell-facet').value, text: document.getElementById('tell-text').value };
  await systemProfile(id, token, { keep });
  toast(data.finding && data.finding.status === 'done' ? 'The agent finished looking.' : 'The search stopped.');
}

function missingCard(data) {
  const labels = [...data.missing.map((item) => item.label), ...data.gaps];
  const openRequests = data.requests.filter((item) => item.status === 'open');
  const finding = data.finding;
  const looking = finding && finding.status === 'looking';
  return html`
    <h2 class="card-title">What’s missing</h2>
    ${labels.length ? html`<ul class="gap-list">${labels.map((label) => html`<li><span>${label}</span></li>`)}</ul>`
      : html`<p class="muted">Nothing is missing now.</p>`}
    ${labels.length && !SERVER ? html`<div class="btn-row mt-12">
      <button type="button" class="btn primary" id="find-out" ${looking ? raw('disabled') : ''}>Ask an agent to find these out</button>
      <span class="faint small">${data.search.folder
        ? `One agent reads the files in ${data.search.folder}, using your ${data.search.engine} sign-in, and changes nothing. It saves only what it can show in a file.`
        : `No project folder for ${data.name} is known on this computer, so agents that work with it will be asked instead.`}</span>
    </div>` : ''}
    <div id="finding-status">${findingResult(finding)}</div>
    ${openRequests.length && !looking ? html`<p class="muted small mt-8">Agents working with ${data.name} have been asked to find out: ${openRequests.map((item) => item.prompt.replace(/^KnowItAll2 does not know (.*?)\. If.*$/, '$1')).join('; ')}.</p>` : ''}
    ${labels.length ? html`<p class="faint small mt-8">${SERVER ? 'If you know one of these, tell KnowItAll2 in a computer’s app.' : 'If you know one of these, tell KnowItAll2 below.'}</p>` : ''}`;
}

function findingResult(finding) {
  if (!finding) return '';
  if (finding.status === 'looking') {
    return html`<p class="now-line mt-8"><span class="chip accent">Looking now</span>
      An agent started looking ${timeTag(finding.started_at)}. This page shows what it finds when it is done.</p>`;
  }
  if (finding.status === 'failed') return html`<div class="notice mt-12">${finding.message || 'The search stopped.'}</div>`;
  const found = finding.found || [];
  const notFound = finding.not_found || [];
  const turnedDown = finding.turned_down || [];
  return html`
    <div class="mt-12">
      <p><strong>Last search</strong> ${timeTag(finding.finished_at)}${finding.folder ? ` in ${finding.folder}` : ''}:
        ${found.length ? `found ${plural(found.length, 'thing')}.` : 'found nothing new.'} ${finding.message || ''}</p>
      ${found.length ? html`<ul class="plain-list mt-6">${found.map((item) => html`
        <li><strong>${item.label}:</strong> ${item.id ? html`<a href="#/memories/${item.id}">${item.text}</a>` : item.text}
          <span class="faint small">(from ${item.file})</span></li>`)}</ul>` : ''}
      ${turnedDown.length ? html`<p class="faint small mt-6">${plural(turnedDown.length, 'answer was', 'answers were')} not kept: ${turnedDown.map((item) => item.reason).join('; ')}.</p>` : ''}
      ${notFound.length && finding.folder ? html`<p class="faint small mt-6">Not in the files: ${notFound.join('; ')}. Agents that work with it will be asked.</p>` : ''}
    </div>`;
}

function bindSystemActions(data, token) {
  const facet = document.getElementById('tell-facet');
  const text = document.getElementById('tell-text');
  const find = document.getElementById('find-out');
  if (find) {
    find.addEventListener('click', async () => {
      find.disabled = true;
      try {
        const result = await api(`/api/knowledge/${data.id}/find-out`, { method: 'POST', body: {} });
        toast(result.message);
        await systemProfile(data.id, token, { keep: { facet: facet.value, text: text.value } });
      } catch (error) {
        if (error instanceof Stale) return;
        toast(error.message, true);
        find.disabled = false;
      }
    });
  }
  document.getElementById('tell-save').addEventListener('click', async (click) => {
    const button = click.currentTarget;
    button.disabled = true;
    try {
      const result = await api(`/api/knowledge/${data.id}/tell`, { method: 'POST', body: { facet: facet.value, text: text.value } });
      toast(result.message);
      route({ scroll: false, quiet: true });
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  });
}

function memoryDetails(item) {
  return html`
    <p class="exact">${item.text}</p>
    <p class="meta">${kindWord(item.kind)} · ${verificationChip(item.verification)} · ${scopeWord(item)}
      · learned ${when(item.created_at)}${item.source_agent ? ` via ${agentWord(item.source_agent)}` : ''}
      · <a href="#/memories/${item.id}">open</a></p>`;
}

async function memoryDetail(id, token) {
  const data = await load(token, '/api/memories/' + encodeURIComponent(id));
  const item = data.memory;
  const uses = item.uses || {};
  const active = item.status === 'active';
  const params = currentRoute().params;
  const previous = params.get('back') || '';
  const libraryBack = /^#\/knowledge(?:\?|$)/.test(previous);
  const back = /^#\/knowledge\/sys-[0-9a-f]{12}(?:\?|$)/.test(previous)
    ? [previous, 'System profile'] : [libraryBack ? previous : '#/knowledge', 'What it knows'];
  setMain(html`<div class="page knowledge-compact">
    ${pageHead(headlineOf(item), '', { status: false, back })}
    ${layoutToggle(params)}
    <section class="card">
      <p class="muted small">Exact wording</p>
      <div class="memory-text">${item.text}</div>
      ${SERVER ? html`<p class="faint small">To change or forget it, open KnowItAll2 on one of your computers.</p>` : ''}
      <div class="btn-row" id="memory-actions" ${SERVER ? raw('hidden') : ''}>
        ${active && item.verification !== 'user_stated' ? html`<button type="button" class="btn" data-act="confirm" title="It becomes your own words: it will not fade, and only you can change it">This is right</button>` : ''}
        ${active ? html`<button type="button" class="btn" data-act="correct">Correct it…</button>` : ''}
        ${active ? html`<button type="button" class="btn danger" data-act="forget">Forget it…</button>` : ''}
        ${!active ? html`<button type="button" class="btn primary" data-act="restore">Bring it back</button>` : ''}
      </div>
      <div id="memory-form"></div>
    </section>
    ${data.questions.length && !SERVER ? html`<div class="notice info">There is an open question about this. <a href="#/questions">See it</a></div>` : ''}
    <div class="${libraryTiles(params) ? 'two even' : 'stack'}">
      <section class="card">
        <h2 class="card-title">About it</h2>
        <dl class="kv">
          <dt>Kind</dt><dd>${kindWord(item.kind)}</dd>
          ${item.system_name ? html`<dt>About</dt><dd><a href="#/knowledge/${item.system_id}">${item.system_name}</a>${item.facet_label ? ` (${item.facet_label.toLowerCase()})` : ''}</dd>` : ''}
          <dt>Applies</dt><dd>${scopeWord(item)}</dd>
          <dt>How sure</dt><dd>${verificationChip(item.verification)} <span class="muted small">${VERIFICATION_HELP[item.verification] || ''}</span></dd>
          <dt>Status</dt><dd>${active ? 'Current' : item.status === 'superseded' ? 'Replaced by a newer version' : 'Forgotten'}${item.retired_reason ? html`<br><span class="muted">${item.retired_reason}</span>` : ''}</dd>
          ${data.replaced_by ? html`<dt>Replaced by</dt><dd><a href="#/memories/${data.replaced_by.id}">${data.replaced_by.text}</a></dd>` : ''}
          ${item.replaced.length ? html`<dt>It replaced</dt><dd>${item.replaced.map((old) => html`<a href="#/memories/${old.id}">${old.text}</a><br>`)}</dd>` : ''}
        </dl>
      </section>
      <section class="card">
        <h2 class="card-title">Where it came from, and its use</h2>
        <dl class="kv">
          <dt>Learned</dt><dd>${fullTime(item.created_at)}${item.source_agent ? ` via ${agentWord(item.source_agent)}` : ''}${item.source_kind === 'user' ? ' (your words)' : ''}</dd>
          ${item.confirmed_at && item.confirmed_at !== item.created_at ? html`<dt>Last confirmed</dt><dd>${fullTime(item.confirmed_at)}</dd>` : ''}
          <dt>Given to agents</dt><dd>${item.recall_count ? `${plural(item.recall_count, 'time')}: ${plural(uses.briefing || 0, 'time')} at the start of work, ${plural(uses.recall || 0, 'look-up')}` : 'not given to an agent yet'}</dd>
          ${item.last_used_at ? html`<dt>Last given</dt><dd>${fullTime(item.last_used_at)}</dd>` : ''}
        </dl>
        ${details(html`<dl class="kv"><dt>Id</dt><dd class="mono">${item.id}</dd>
          ${item.source_session ? html`<dt>Chat</dt><dd class="mono">${item.source_session}</dd>` : ''}
          ${item.subjects.length ? html`<dt>Labels</dt><dd>${item.subjects.join(', ')}</dd>` : ''}</dl>`, { show: 'Technical details' })}
        <div id="memory-sources"></div>
      </section>
    </div>
    <section class="card">
      <h2 class="card-title">History</h2>
      ${data.events.length ? html`<ul class="feed ${collectionClass(params)}">${data.events.map((event) => eventRow(event))}</ul>`
        : html`<div class="empty">Nothing has happened to it yet.</div>`}
    </section>
  </div>`, token);
  bindMemoryActions(item);
  await loadMemorySources(item.id, token);
}

function bindMemoryActions(item) {
  const form = document.getElementById('memory-form');
  const act = async (action, body = {}) => {
    const result = await api(`/api/memories/${encodeURIComponent(item.id)}/${action}`, { method: 'POST', body });
    toast(result.message);
    if (result.id && result.id !== item.id) location.hash = '#/memories/' + result.id;
    else route({ scroll: false, quiet: true });
  };
  document.querySelectorAll('#memory-actions [data-act]').forEach((button) => {
    button.addEventListener('click', async () => {
      const action = button.dataset.act;
      if (action === 'confirm' || action === 'restore') {
        button.disabled = true;
        try { await act(action); } catch (error) { toast(error.message, true); button.disabled = false; }
        return;
      }
      if (action === 'correct') {
        form.innerHTML = part(html`
          <div class="mt-12"><label class="muted small" for="correction">Your wording replaces this and counts as your own words.</label>
          <textarea class="input mt-6" id="correction" maxlength="2000">${item.text}</textarea>
          <div class="btn-row mt-8"><button type="button" class="btn primary" data-go>Save</button><button type="button" class="btn" data-cancel>Cancel</button></div></div>`);
      } else {
        form.innerHTML = part(html`
          <div class="mt-12"><label class="muted small" for="reason">Agents will stop seeing it. You can bring it back later.</label>
          <input class="input mt-6 wide" id="reason" placeholder="Why (optional)" maxlength="200">
          <div class="btn-row mt-8"><button type="button" class="btn danger" data-go>Forget it</button><button type="button" class="btn" data-cancel>Cancel</button></div></div>`);
      }
      const field = form.querySelector('textarea, input');
      field.focus();
      form.querySelector('[data-cancel]').addEventListener('click', () => { form.innerHTML = ''; button.focus(); });
      form.querySelector('[data-go]').addEventListener('click', async (click) => {
        click.currentTarget.disabled = true;
        try {
          await act(action, action === 'correct' ? { text: field.value } : { reason: field.value });
        } catch (error) {
          toast(error.message, true);
          click.currentTarget.disabled = false;
        }
      });
    });
  });
}

/* ---------- Questions ---------- */

VIEWS.questions = async (args, params, token) => {
  let last = '';
  let tab = params.get('tab') || '';
  const render = async () => {
    const data = await load(token, '/api/questions');
    updateQuestionCount(data.for_you.length);
    if (!tab) tab = data.for_you.length ? 'you' : data.in_progress.length ? 'looking' : 'you';
    const signature = JSON.stringify(data) + tab;
    if (signature === last) { refreshTimes(); return; }
    last = signature;
    setMain(questionsPage(data, tab), token);
    main().querySelectorAll('[data-tab]').forEach((button) => {
      button.addEventListener('click', () => {
        tab = button.dataset.tab;
        last = '';
        render().catch(() => {});
      });
    });
    bindQuestions();
  };
  await render();
  state.refresh = render;
};

function questionsPage(data, tab) {
  const tabButton = (key, label, count) => html`<button type="button" role="tab" data-tab="${key}" aria-selected="${tab === key ? 'true' : 'false'}">${label}<span class="n">${number(count)}</span></button>`;
  return html`<div class="page">
    ${pageHead('Questions', 'When KnowItAll2 is unsure, it asks. It settles what it can and asks an agent to check; you only see what is still unclear or yours to decide.')}
    <div class="tabs" role="tablist" aria-label="Which questions">
      ${tabButton('you', 'Need your answer', data.for_you.length)}${tabButton('looking', 'Being looked into', data.in_progress.length)}${tabButton('settled', 'Recently settled', data.answered.length)}
    </div>
    ${tab === 'you' ? (data.for_you.length ? html`<div class="stack">${data.for_you.map(questionCard)}</div>`
      : html`<section class="card"><div class="empty"><h3>Nothing needs your answer</h3>${data.in_progress.length ? 'Some questions are being looked into; see the next tab.' : 'When something is unclear and only you can settle it, it shows up here and on Home.'}</div></section>`)
    : tab === 'looking' ? html`<section class="card">${data.in_progress.length ? html`<ul class="list">${data.in_progress.map((item) => html`
          <li class="row-item"><div><div>${item.plain}</div>
            <div class="meta"><span class="chip accent">${stageWords(item)}</span>${item.stage === 'unresolved' ? html`<span class="faint small">Nothing shows yet which is right, so both are kept and marked as disputed.</span>` : ''}</div></div>
            ${timeTag(item.created_at)}</li>`)}</ul>` : html`<div class="empty">Nothing is being looked into.</div>`}</section>`
    : html`<section class="card">${data.answered.length ? html`<ul class="list">${data.answered.map((item) => html`
          <li class="row-item"><div><div>${item.prompt}</div>
            <div class="meta"><span class="chip ok">${item.answer_label}</span><span class="faint small">settled by ${item.settled_by}</span></div></div>
            ${timeTag(item.answered_at)}</li>`)}</ul>` : html`<div class="empty">Nothing settled recently.</div>`}</section>`}
  </div>`;
}

function stageWords(item) {
  if (item.stage === 'checking') return 'Waiting for an agent to check it';
  if (item.stage === 'unresolved') return 'Not settled yet';
  return 'KnowItAll2 will look at it in its next background run';
}

const QUESTION_TITLES = {
  conflict: 'Two notes disagree',
  confirm_rule: 'Is this one of your rules?',
  still_true: 'Is this still true?',
};

function questionCard(question) {
  const choices = question.labels;
  return html`
    <section class="card question" data-question="${question.id}">
      <div class="line"><h2 class="kind">${QUESTION_TITLES[question.kind] || 'Question'}</h2> <span class="faint small">asked ${when(question.created_at)}</span></div>
      <p class="prompt">${question.plain}</p>
      ${question.context ? html`<p class="faint small">${question.context}</p>` : ''}
      ${question.reason ? html`<p class="muted small">${question.reason}</p>` : ''}
      <div class="options">
        ${choices.map((option) => html`<button type="button" class="btn" data-choice="${option.key}">${option.label}</button>`)}
        <button type="button" class="btn quiet" data-choice="not_sure">Not sure: leave things as they are</button>
      </div>
      ${details(html`
        <div class="${question.memories.length > 1 ? 'two even' : ''}">
          ${question.memories.map((memory, index) => html`
            <div class="card inner">
              ${question.kind === 'conflict' ? html`<p class="muted small">${index === 0 ? 'The older note' : 'The newer note'}</p>` : ''}
              <p>${headlineOf(memory)}</p>
              <p class="exact">${memory.text}</p>
              <div class="meta">${verificationChip(memory.verification)}
                <span class="faint small">learned ${when(memory.created_at)}${memory.source_agent ? ` via ${agentWord(memory.source_agent)}` : ''}</span>
                <a class="small" href="#/memories/${memory.id}">open</a></div>
            </div>`)}
        </div>
        ${question.findings.length ? html`<p class="muted small mt-8">What was found so far:</p><ul class="plain-list small">${question.findings.map((finding) => html`<li>${finding}</li>`)}</ul>` : ''}`, { show: 'Show the notes' })}
    </section>`;
}

function bindQuestions() {
  main().querySelectorAll('[data-question]').forEach((card) => {
    card.querySelectorAll('[data-choice]').forEach((button) => {
      button.addEventListener('click', async () => {
        card.querySelectorAll('button').forEach((other) => { other.disabled = true; });
        try {
          const result = await api(`/api/questions/${encodeURIComponent(card.dataset.question)}/answer`, {
            method: 'POST', body: { choice: button.dataset.choice },
          });
          toast('Thanks. ' + (button.dataset.choice === 'not_sure' ? 'Left as it is.' : 'Done.'));
          updateQuestionCount(result.remaining);
          route({ scroll: false, quiet: true });
        } catch (error) {
          toast(error.message, true);
          card.querySelectorAll('button').forEach((other) => { other.disabled = false; });
        }
      });
    });
  });
}

/* ---------- Learning ---------- */

VIEWS.learning = async (args, params, token) => {
  let last = '';
  const render = async () => {
    const data = await load(token, '/api/learning');
    const signature = JSON.stringify([data.runs, data.running, data.waiting, data.calls_today, data.week, data.now, data.news, data.maintenance, data.routing, data.api_learning]);
    if (signature === last) { refreshTimes(); return; }
    const first = !last;
    last = signature;
    if (first) {
      setMain(learningPage(data), token);
      bindLearningSettings(data);
      document.getElementById('catch-up-start').addEventListener('click', () => loadCatchUp(token));
    } else {
      document.getElementById('learning-now').innerHTML = part(learningNow(data));
      document.getElementById('learning-limit').innerHTML = part(learningLimit(data));
      document.getElementById('learning-engines').innerHTML = part(learningEngines(data));
      refreshHelpers(data.api_learning);
      const intro = document.querySelector('.page-head p');
      if (intro) intro.textContent = learningIntro(data);
      applyWidths(document.getElementById('learning-limit'));
      const news = document.getElementById('learning-news');
      const open = new Set([...news.querySelectorAll('details[open]')].map((element) => element.dataset.id));
      news.innerHTML = part(learningNews(data));
      news.querySelectorAll('details[data-id]').forEach((element) => { if (open.has(element.dataset.id)) element.open = true; });
      document.getElementById('learning-week').innerHTML = part(learningWeek(data.week));
      document.getElementById('learning-share').innerHTML = part(learningShare(data.waiting));
      applyWidths(document.getElementById('learning-share'));
      applyWidths(document.getElementById('learning-week'));
      document.getElementById('learning-runs').innerHTML = part(learningRuns(data.runs));
    }
    bindLearningLive(token);
  };
  await render();
  state.refresh = render;
};

/* The two learning engines: which chats each one learns, and what it did. */
const OWN_CHATS = { 'claude-cli': 'Claude Code chats', 'codex-cli': 'Codex chats' };

function engineRole(engine) {
  const parts = [engine.learns === 'own' ? `learns your ${OWN_CHATS[engine.key] || 'chats'}`
    : engine.learns === 'all' ? 'learns every chat' : 'learns no chats now'];
  if (engine.upkeep ?? engine.primary) parts.push('does the daily tidy-up');
  return parts.join(', and ');
}

function engineChip(engine) {
  if (!engine.found) return html`<span class="chip">not on this computer</span>`;
  if (engine.paused_until) return html`<span class="chip warn">paused until ${fullTime(engine.paused_until)}</span>`;
  return html`<span class="chip ok">ready</span>`;
}

function engineCount(row, engine) {
  if (!row || !row.calls) return 'nothing yet';
  const other = engine.key === 'codex-cli' ? 'Claude Code' : 'Codex';
  const parts = [];
  if (row.chats) parts.push(`${plural(row.chats, 'chat')}${row.took_over ? ` (${number(row.took_over)} covering for ${other})` : ''}`);
  if (row.upkeep) parts.push(plural(row.upkeep, 'filing or tidy-up call'));
  return parts.join(', ');
}

// The sign-ins learning uses: both engines' when chats go to their own agent's engine.
function signIns(data) {
  const routing = data.routing || [];
  const names = routing.filter((engine) => engine.found && (engine.primary || data.settings.route_by_source || data.api_learning?.active)).map((engine) => engine.name);
  if (!names.length) return `${(data.engines[data.settings.backend] || { name: data.settings.backend }).name} sign-in`;
  return names.length > 1 ? `${names.join(' and ')} sign-ins` : `${names[0]} sign-in`;
}

function learningEngines(data) {
  const routing = data.routing || [];
  const assisted = data.api_learning?.active;
  return html`
    <div class="card-head"><h2>Who does the learning</h2><span class="sub">${assisted
      ? 'Each chat waits for its original agent to do the final review' : data.settings.route_by_source
      ? 'Each chat is learned by the engine of the agent that did the work' : 'Every chat is learned by the main engine'}</span></div>
    <div class="table-wrap"><table class="table">
      <thead><tr><th scope="col">Engine</th><th scope="col">What it does</th><th scope="col">Model</th><th scope="col">Today</th><th scope="col">Last 7 days</th><th scope="col">State</th></tr></thead>
      <tbody>${routing.map((engine) => html`<tr>
        <td class="nowrap">${engine.name}${engine.primary ? html` <span class="chip">main</span>` : ''}</td>
        <td>${engineRole(engine)}</td>
        <td>${engine.model || 'its default'}${engine.effort ? html` <span class="faint small">(${engine.effort} effort)</span>` : ''}</td>
        <td>${engineCount(engine.today, engine)}</td>
        <td>${engineCount(engine.week, engine)}</td>
        <td>${engineChip(engine)}</td></tr>`)}</tbody>
    </table></div>
    ${assisted ? html`<p class="faint small mt-6">Quick learning uses ${data.settings.api_quick_model || 'the original agent'}. Catalog filing uses ${data.settings.api_filing_model || 'the agent'}. Final review waits if the original agent is paused.</p>`
      : html`${routing.map((engine) => waitingChats(engine, routing))}
        <p class="faint small mt-6">When one engine is paused (a usage limit, say), its chats wait until it is back and nothing is lost. The other engine learns them only if you say so. The main engine is the one chosen in the settings below.</p>`}`;
}

// A paused engine's chats wait for it. Only the user lets the other engine learn them, and only until it is back.
function waitingChats(engine, routing) {
  const other = routing.find((item) => item.key !== engine.key);
  if (!engine.paused_until || !other || !other.found || other.paused_until || !(engine.waiting || engine.covered)) return '';
  const company = other.key === 'codex-cli' ? 'OpenAI' : 'Anthropic';
  if (engine.covered) {
    return html`<p class="notice info mt-12">${other.name} learns ${engine.name}’s waiting chats until ${engine.name} is back, as you chose.
      ${COMPUTER ? '' : html`<button class="btn small" type="button" data-waiting="${engine.key}" data-answer="wait">Let them wait instead</button>`}</p>`;
  }
  return html`<p class="notice info mt-12">${plural(engine.waiting, 'chat')} ${engine.waiting === 1 ? 'waits' : 'wait'} until ${engine.name} is back.
    ${other.name} can learn ${engine.waiting === 1 ? 'it' : 'them'} meanwhile: that uses your ${other.name} allowance and sends the text to ${company}.
    ${COMPUTER ? '' : html`<button class="btn small" type="button" data-waiting="${engine.key}" data-answer="catch_up">Catch up with ${other.name}</button>`}</p>`;
}

function learningIntro(data) {
  const helpers = data.api_learning?.active ? ' and the OpenAI API for the steps you chose' : '';
  return `When a chat with an agent ends (or you commit, or ask it to), KnowItAll2 reads it and keeps what will be useful later. It uses your own ${signIns(data)}${helpers}.`;
}

function learningPage(data) {
  return html`<div class="page">
    ${pageHead('Learning', learningIntro(data))}
    <div class="two even">
      <section class="card" id="learning-now">${learningNow(data)}</section>
      <section class="card" id="learning-limit">${learningLimit(data)}</section>
    </div>
    <section class="card" id="learning-share">${learningShare(data.waiting)}</section>
    <section class="card" id="learning-engines">${learningEngines(data)}</section>
    <section class="card">
      <div class="card-head"><h2>Recent reviews</h2><span class="sub">What it kept and turned down, with reasons</span></div>
      <div id="learning-news">${learningNews(data)}</div>
    </section>
    <section class="card" id="learning-week">${learningWeek(data.week)}</section>
    <section class="card">
      <div class="card-head"><h2>Every learning run</h2><span class="sub">Open one to see every idea it considered</span></div>
      <div id="learning-runs">${learningRuns(data.runs)}</div>
    </section>
    <section class="card" id="catch-up">
      <h2 class="card-title">Past chats not learned yet</h2>
      <p class="muted">Chats from before KnowItAll2 was set up, or skipped because an older system was thought to have learned them. Learning from them costs model calls, so you choose. Looking for them reads every chat file, which can take a while.</p>
      <div class="btn-row mt-8"><button type="button" class="btn" id="catch-up-start">Look for past chats</button></div>
    </section>
    <section class="card">
      <h2 class="card-title">Conversation history</h2>
      <p class="muted">A record on this computer of what was said in your chats, which your agents can search. It is apart from learning, and off unless you turn it on.</p>
      <div class="btn-row mt-8"><a class="btn" href="#/conversations">Open conversation history</a></div>
    </section>
    <section class="card">${learningSettings(data)}</section>
    ${apiLearningSettings(data.api_learning)}
  </div>`;
}

/* ---------- Conversation history: off until the user turns it on; its chats are read only by the page on this computer ---------- */

VIEWS.conversations = async (args, params, token) => {
  const data = await load(token, '/api/conversations');
  const kept = data.kept;
  const holds = Boolean(kept && kept.chats);
  setMain(html`<div class="page">
    ${pageHead('Conversation history', 'What was said in your Claude Code and Codex chats, kept on this computer.', { back: ['#/learning', 'Learning'], status: false })}
    <section class="card">
      <div class="card-head"><h2>Right now</h2>${data.on ? html`<span class="chip ok">On</span>` : html`<span class="chip">Off</span>`}</div>
      ${data.problem ? html`<p class="notice">${data.problem}</p>` : ''}
      <p>${data.on ? html`On since ${fullTime(data.since)}.` : 'It is off: nothing is being kept, and agents cannot search it.'}
        ${kept ? `It holds ${plural(kept.chats, 'chat')} and uses ${megabytes(kept.bytes)}.` : ''}</p>
      ${data.on && kept && kept.waiting ? html`<p class="muted small">${plural(kept.waiting, 'chat log')} still to read, in the background.</p>` : ''}
      ${kept && kept.pending_deletions ? html`<p class="muted small">${plural(kept.pending_deletions, 'deleted memory', 'deleted memories')} will be deleted on your KnowItAll2 server at the next sync.</p>` : ''}
    </section>
    <section class="card">
      <h2 class="card-title">${data.on ? 'What you agreed to' : 'Before you turn it on'}</h2>
      ${data.consent.map((text) => { const lead = text.match(/^[A-Z][a-z ]{3,20}:/); return html`<p>${lead ? html`<strong>${lead[0]}</strong>` : ''}${lead ? text.slice(lead[0].length) : text}</p>`; })}
      ${COMPUTER ? '' : html`<div class="btn-row mt-12">${data.on
        ? html`<button type="button" class="btn" data-history='{"on":false}'>Turn it off</button>`
        : html`<button type="button" class="btn primary" data-history='{"on":true}'>Turn it on</button>`}</div>`}
    </section>
    ${data.on ? html`<section class="card">
      <h2 class="card-title">Older chats</h2>
      <p>${data.consent_old}</p>
      ${COMPUTER ? '' : html`<div class="btn-row mt-12">${data.old_chats
        ? html`<button type="button" class="btn" data-history='{"old_chats":false}'>Stop adding older chats</button>`
        : html`<button type="button" class="btn" data-history='{"old_chats":true}'>Add older chats too</button>`}</div>`}
    </section>` : ''}
    ${COMPUTER ? '' : html`<section class="card">${details(html`
      <div class="form-grid">
        <label for="history-days">Keep a chat for (days after it goes quiet)</label>
        <input class="input" id="history-days" type="number" min="7" max="3650" value="${data.keep_days}">
        <label for="history-size">Use at most (MB)</label>
        <input class="input" id="history-size" type="number" min="50" max="20000" value="${data.max_megabytes}">
      </div>
      <div class="btn-row mt-12"><button type="button" class="btn" id="history-limits">Save limits</button></div>`, { show: 'How long and how much' })}</section>`}
    ${holds && !COMPUTER ? html`<section class="card">
      <div class="card-head"><h2>Chats it holds</h2><span class="sub">Latest first</span></div>
      <div id="history-chats"><p class="muted">Loading…</p></div>
    </section>` : ''}
  </div>`, token);
  const change = async (button, body) => {
    button.disabled = true;
    try {
      const result = await api('/api/conversations/settings', { method: 'POST', body });
      toast(result.message);
      route({ scroll: false, quiet: true });
    } catch (error) { toast(error.message, true); button.disabled = false; }
  };
  document.querySelectorAll('[data-history]').forEach((button) => {
    button.addEventListener('click', () => change(button, JSON.parse(button.dataset.history)));
  });
  document.getElementById('history-limits')?.addEventListener('click', (event) => change(event.currentTarget, {
    keep_days: Number.parseInt(document.getElementById('history-days').value, 10),
    max_megabytes: Number.parseInt(document.getElementById('history-size').value, 10),
  }));
  if (holds && !COMPUTER) await loadHistoryChats(token);
};

function megabytes(size) {
  const amount = size / (1024 * 1024);
  return amount >= 1000 ? `${(amount / 1024).toFixed(1)} GB` : `${Math.max(1, Math.round(amount))} MB`;
}

async function loadHistoryChats(token) {
  const { chats } = await api('/api/conversations/list', { method: 'POST', body: {} });
  const place = document.getElementById('history-chats');
  if (token !== state.gen || !place) return;
  place.innerHTML = part(chats.length ? html`<ul class="plain-list">${chats.map((chat) => html`
    <li class="history-chat" data-session="${chat.session}">
      <p class="exact">${chat.begins || 'No words of yours are kept from it.'}</p>
      <p class="meta">${agentWord(chat.agent)} · ${chat.last_at ? fullTime(chat.last_at) : 'time unknown'} · ${plural(chat.passages, 'passage')}${chat.folder ? ` · ${chat.folder}` : ''}${chat.partial ? ' · only part of it' : ''}</p>
      <div class="btn-row mt-6"><button type="button" class="btn danger" data-delete>Delete…</button></div>
      <div data-plan></div>
    </li>`)}</ul>` : html`<p class="muted">None.</p>`);
  place.querySelectorAll('[data-delete]').forEach((button) => {
    button.addEventListener('click', () => askHistoryDeletion(button));
  });
}

async function askHistoryDeletion(button) {
  const row = button.closest('[data-session]');
  const place = row.querySelector('[data-plan]');
  const session = row.dataset.session;
  button.disabled = true;
  let plan;
  try { plan = await api('/api/conversations/plan', { method: 'POST', body: { session } }); } catch (error) {
    toast(error.message, true);
    button.disabled = false;
    return;
  }
  const memories = (items) => html`<ul class="plain-list">${items.map((item) => html`<li><p class="exact">${item.text}</p>${item.reason ? html`<p class="meta">${item.reason}</p>` : ''}</li>`)}</ul>`;
  place.innerHTML = part(html`<div class="notice info mt-12">
    <p>Deleting takes this chat out of the history for good; it is not added again even if the chat goes on. The log that Claude Code or Codex keeps of it is not touched.${plan.branches ? ` It shares passages with ${plural(plan.branches, 'other chat')}, and those go from there too.` : ''}</p>
    ${plan.erase.length ? html`<p>${plural(plan.erase.length, 'memory', 'memories')} came only from this chat. You can keep or delete what it taught:</p>
      ${details(memories(plan.erase), { show: 'Memories that would be deleted' })}
      ${plan.restore.length ? details(memories(plan.restore), { show: 'Earlier wordings that would be current again' }) : ''}
      <p class="muted small">Deleted memories also go from your KnowItAll2 server and other computers as each one syncs. Backups keep their copies until they are replaced. If a chat on another computer taught the same thing, this computer may not know it, so look through the list first.</p>` : ''}
    ${plan.keep.length ? details(memories(plan.keep), { show: plan.erase.length ? 'Memories that stay either way' : 'Memories linked to this chat that stay' }) : ''}
    <div class="btn-row mt-8">
      <button type="button" class="btn danger" data-with="false">${plan.erase.length ? 'Delete the chat, keep the memories' : 'Delete the chat'}</button>
      ${plan.erase.length ? html`<button type="button" class="btn danger" data-with="true">Delete the chat and those memories</button>` : ''}
      <button type="button" class="btn" data-cancel>Cancel</button>
    </div></div>`);
  place.querySelector('[data-cancel]').focus();
  place.querySelector('[data-cancel]').addEventListener('click', () => { place.innerHTML = ''; button.disabled = false; button.focus(); });
  place.querySelectorAll('[data-with]').forEach((choice) => choice.addEventListener('click', async () => {
    place.querySelectorAll('button').forEach((one) => { one.disabled = true; });
    try {
      await api('/api/conversations/delete', { method: 'POST', body: { session, with_knowledge: choice.dataset.with === 'true' } });
      toast('The chat was deleted from conversation history.');
      route({ scroll: false, quiet: true });
    } catch (error) {
      toast(error.message, true);
      place.querySelectorAll('button').forEach((one) => { one.disabled = false; });
    }
  }));
}

// The passages a memory came from, where this computer keeps conversation history.
async function loadMemorySources(id, token) {
  const place = document.getElementById('memory-sources');
  if (!place || SERVER || COMPUTER) return;
  let found;
  try { found = await api('/api/conversations/sources', { method: 'POST', body: { id } }); } catch (error) { return; }
  if (token !== state.gen || !(found.sources.length || found.notes.length)) return;
  place.innerHTML = part(html`<h3>In your past conversations</h3>
    ${found.sources.length ? html`<ul class="plain-list">${found.sources.map((source) => html`<li>
      ${source.quote ? html`<p class="exact">“${source.quote}”</p>` : ''}
      <p class="meta">${agentWord(source.agent)}${source.at ? html` · ${fullTime(source.at)}` : ''}${source.note ? ` · ${source.note}` : ''}</p></li>`)}</ul>` : ''}
    ${found.notes.map((note) => html`<p class="muted small">${note}</p>`)}`);
}

const STEPS = [['reading', 'Reading the chat'], ['checking', 'Checking each idea'], ['saving', 'Saving the good ones']];

function learningNow(data) {
  const settings = data.settings;
  const engine = data.engines[settings.backend] || { name: settings.backend, found: false };
  const lastRun = data.runs[0];
  const now = data.now;
  let chip = html`<span class="chip">Idle</span>`;
  if (!settings.enabled) chip = html`<span class="chip warn">Off</span>`;
  else if (!engine.found) chip = html`<span class="chip bad">${engine.name} not found on this computer</span>`;
  else if (now || data.running) chip = html`<span class="chip learns">Learning now</span>`;
  else if (lastRun && lastRun.outcome === 'stopped') chip = html`<span class="chip bad">Last run stopped</span>`;
  else if (lastRun && (lastRun.outcome || '').startsWith('waiting for ')) chip = html`<span class="chip warn">Waiting to continue</span>`;
  return html`
    <div class="card-head"><h2>Right now</h2>${chip}</div>
    ${now ? html`<p>${now.doing}${now.folder ? ` in ${now.folder}` : ''}${now.why ? ` (${now.why})` : ''}. <span class="faint small">Started ${timeTag(now.since)}.</span></p>`
      : !settings.enabled ? html`<p>Learning is off, so KnowItAll2 only keeps what agents save on purpose. Turn it on in the settings below.</p>`
      : lastRun ? html`<p>Last run ${timeTag(lastRun.at)}: ${learningSentence(lastRun)}</p>`
      : html`<p class="muted">It has not run yet. It learns when you commit, when a chat ends, or when you ask your agent to.</p>`}
    <div class="btn-row mt-12">
      <button type="button" class="btn primary" data-learning="run" ${!settings.enabled || data.running ? raw('disabled') : ''}>Learn now</button>
      <span class="faint small">${settings.enabled ? 'It runs in the background; this page updates as it goes.' : 'Turn learning on below first.'}</span>
    </div>`;
}

function waitingLine(waiting) {
  if (!waiting || (!waiting.as_of && waiting.refreshing)) return html`<span class="muted">counting… (it reads every chat file, so it takes a moment)</span>`;
  if (waiting.error && waiting.ready === undefined) return html`<span class="faint">Could not count: ${waiting.error}</span>`;
  const note = waiting.refreshing ? '; counting again now'
    : waiting.failed_at ? '; counting again failed, and it tries again in a few minutes'
    : waiting.stale ? '; this count is old' : '';
  return html`About ${plural(waiting.ready || 0, 'chat')} <span class="muted">(an estimate, counted ${timeTag(waiting.as_of)}${note})</span>
    ${waiting.failed_at && waiting.error ? details(html`<p class="exact">${waiting.error}</p>`) : ''}`;
}

function learningLimit(data) {
  const settings = data.settings;
  const used = Math.round((data.calls_today * 100) / Math.max(1, settings.max_calls_per_day));
  const progress = data.review_progress || {};
  const waiting = data.waiting || {};
  return html`
    <div class="card-head"><h2>Today’s limit</h2><span class="sub">${number(data.calls_today)} of ${number(settings.max_calls_per_day)} calls used</span></div>
    <div class="bar ${used >= 90 ? 'warn' : ''}" role="img" aria-label="${number(data.calls_today)} of ${number(settings.max_calls_per_day)} calls used"><span data-width="${Math.min(100, used)}"></span></div>
    <p class="faint small mt-6">The limit covers background learning. Learning from your own work (a commit, a chat’s end, or when you ask) is never held back.</p>
    <dl class="kv mt-12">
      <dt>Waiting to be read</dt><dd>${waitingLine(waiting)}</dd>
      <dt>Still going</dt><dd>${waiting.active !== undefined ? plural(waiting.active, 'chat') : '—'}</dd>
      ${progress.final_pending ? html`<dt>Final reviews to retry</dt><dd>${number(progress.final_pending)}</dd>` : ''}
      ${progress.source_pending ? html`<dt>Memories awaiting a source check</dt><dd>${number(progress.source_pending)}</dd>` : ''}
      ${progress.history_holds ? html`<dt>History repairs in progress</dt><dd>${number(progress.history_holds)}</dd>` : ''}
      ${tidyUpLine(data.maintenance)}
      <dt>What is sent</dt><dd>${data.api_learning?.active
        ? 'The original agent reviews the chat. ' + (settings.api_quick_model ? 'The API reads cleaned-up excerpts for quick learning. ' : '')
          + (settings.api_filing_model ? 'The API receives memories and system names for filing.' : '')
        : `A cleaned-up excerpt of each chat (passwords and keys removed), to your own ${signIns(data).replace(/ sign-ins?$/, '')} account only`}</dd>
    </dl>
    ${tidyUpNotice(data.maintenance)}`;
}

// Tidy-up (merging duplicates, retiring outdated memories) has its own daily calls. Falling behind is a status of
// that allowance, shown here with its remedy, not a problem: it is measured on the computer that runs tidy-up.
function tidyUpLine(upkeep) {
  if (!upkeep) return '';
  const status = upkeep.status;
  const state = !status ? 'measured on the computer that runs it'
    : status.blocked_since ? 'its recent review runs could not finish'
    : status.behind_since ? html`falling behind since ${timeTag(status.behind_since)}`
    : 'keeping up';
  const waiting = status && status.ready ? `; ${plural(status.ready, 'saved memory', 'saved memories')} ready for review` : '';
  return html`<dt>Tidy-up</dt><dd>${plural(upkeep.calls_per_day, 'call')} a day of its own; ${state}${waiting}</dd>`;
}

function tidyUpNotice(upkeep) {
  const status = upkeep && upkeep.status;
  if (!status || status.blocked_since || !status.behind_since) return '';
  const cause = status.growing_at_cap
    ? `Its ${plural(upkeep.calls_per_day, 'call')} a day were used up while the queue kept growing.`
    : 'Some ready work has waited more than three days.';
  return html`<p class="notice info mt-12">Tidy-up is falling behind. ${cause} This is about the daily allowance, not a failure: raise “Most tidy-up calls a day” under Advanced settings to let it catch up.</p>`;
}

const NEWS_OUTCOMES = { limit: 'waiting for budget', waiting: 'waiting', stopped: 'stopped' };

function newsSentence(item) {
  const where = item.folders.length ? ` in ${item.folders.join(', ')}` : '';
  const what = item.reason === 'catch-up'
    ? `${plural(Math.max(1, item.sessions), 'earlier chat')} that ended without being learned` : `a chat${where}`;
  const because = item.why ? ` (${item.why})` : '';
  if (item.status === 'limit') {
    return `Not learned yet from ${what}${because}: today’s limit${item.limit ? ` of ${number(item.limit)} calls` : ''} is used up.`;
  }
  if (item.status === 'waiting') return `Will learn from ${what}${because} later: ${item.problem || 'its agent cannot run now'}.`;
  if (item.status === 'stopped') return `Could not learn from ${what}${because}: ${item.problem || 'the model was not available'}.`;
  const count = item.saved.length + item.updated.length;
  if (!count) return `Read ${what}${because}: nothing new to remember.`;
  return `Kept ${plural(count, 'thing')} from ${what}${because}.`;
}

function newsItem(item) {
  const learned = [...item.saved, ...item.updated];
  const extras = [];
  if (item.already_known) extras.push(`${number(item.already_known)} already known`);
  if (item.turned_down.length) extras.push(`${number(item.turned_down.length)} turned down`);
  if (item.questions) extras.push(`${plural(item.questions, 'question')} for you`);
  const inside = html`
    ${learned.length ? html`<ul class="kept-list">${learned.map((memory) => html`
      <li><span class="clamp">${memory.text}</span>${memory.id ? html` <a class="small" href="#/memories/${memory.id}">open</a>` : ''}</li>`)}</ul>` : ''}
    ${item.turned_down.length ? html`<p class="muted small mt-8">Turned down:</p><ul class="kept-list">${item.turned_down.map((idea) => html`
      <li><span class="clamp">${idea.text || 'An idea that held a secret; nothing of it was kept.'}</span> <span class="faint small">(${reasonWord(idea.reason)})</span></li>`)}</ul>` : ''}
    ${item.partial ? html`<p class="faint small mt-6">${item.reason === 'catch-up' ? 'The rest of that chat waits for today’s limit.'
      : 'The rest of that chat is learned at its next commit or end.'}</p>` : ''}`;
  const hasInside = learned.length || item.turned_down.length || item.partial;
  return html`<li class="news-item">
    <div class="news-line"><div><b>${newsSentence(item)}</b>${extras.length ? html` <span class="muted small">${extras.join(', ')}.</span>` : ''}</div>${timeTag(item.at)}</div>
    ${outcomeChip(NEWS_OUTCOMES[item.status] || '')}
    ${hasInside ? html`<details class="disclose" data-id="${item.id}"><summary>${learned.length ? 'What it kept' : 'Details'}</summary><div class="details-box">${inside}</div></details>` : ''}
    ${item.can_learn_anyway ? html`<div class="btn-row mt-8">
      <button type="button" class="btn small" data-anyway="${item.id}">Learn anyway</button>
      <span class="faint small">${item.status === 'limit' ? 'Learns this chat now, even though today’s limit is used up.'
        : 'Learns the rest of this chat now.'}</span></div>` : ''}
  </li>`;
}

function learningNews(data) {
  return data.news.length ? html`<ul class="news-list">${data.news.map(newsItem)}</ul>`
    : html`<p class="muted">Nothing yet. What KnowItAll2 learns shows here, and in the chat itself when a turn ends.</p>`;
}

function percent(value) { return value > 0 && value < 1 ? 'under 1%' : `${Math.round(value || 0)}%`; }

// Of all the Claude work on this computer, how much was KnowItAll2's own (learning/share.py).
function learningShare(waiting) {
  const { week, before } = (waiting && waiting.share) || {};
  const head = html`<h2 class="card-title">KnowItAll2’s share of your Claude use</h2>`;
  if (!week) {
    return html`${head}<p class="muted">${waiting && waiting.refreshing ? 'Working it out… (the first time takes a minute or so)'
      : waiting && waiting.share ? 'No Claude chats on this computer in the last 7 days to compare with.' : 'Not known yet.'}</p>`;
  }
  const rows = [['Your chats and their agents', week.chats], ['Learning from your chats', week.learning]];
  if (week.other) rows.push(['Tests of KnowItAll2 and one-off runs', week.other]);
  return html`${head}
    <p>In the last 7 days, <b>${percent(week.learning)}</b> of the Claude work on this computer was KnowItAll2 learning.
      ${before ? html`<span class="muted">The 7 days before: ${percent(before.learning)}.</span>` : ''}</p>
    <div class="kinds mt-12">${rows.map(([label, value]) => html`
      <div class="row reason"><span>${label}</span><div class="bar"><span data-width="${Math.round(value)}"></span></div><span class="n">${percent(value)}</span></div>`)}</div>
    <p class="faint small mt-6">An estimate, worked out ${timeTag(waiting.as_of)} from what each answer would cost at list price. It does not count Codex,
      the Claude app and website, other computers, or the notes your agents read.</p>`;
}

function learningWeek(week) {
  const kept = ['saved', 'updated', 'saved with a question'].reduce((sum, name) => sum + (week.candidates[name] || 0), 0);
  const rejected = week.candidates.rejected || 0;
  const known = week.candidates['already known'] || 0;
  const reasons = Object.entries(week.reasons);
  const top = Math.max(1, ...reasons.map(([, count]) => count));
  const t = week.tokens;
  return html`
    <h2 class="card-title">The last 7 days</h2>
    <div class="funnel">
      <div class="step"><div class="value">${number(week.sessions)}</div><div class="label">chats read</div></div>
      <div class="step"><div class="value">${number(kept + rejected + known)}</div><div class="label">ideas considered</div></div>
      <div class="step"><div class="value">${number(kept)}</div><div class="label">kept</div></div>
      <div class="step"><div class="value">${number(known)}</div><div class="label">already known</div></div>
      <div class="step"><div class="value">${number(rejected)}</div><div class="label">turned down</div></div>
    </div>
    ${reasons.length ? html`
      <p class="muted small label-gap">Why ideas were turned down</p>
      <div class="kinds">${reasons.map(([reason, count]) => html`
        <div class="row reason"><span>${reasonWord(reason)}</span><div class="bar warn"><span data-width="${Math.round((count * 100) / top)}"></span></div><span class="n">${number(count)}</span></div>`)}</div>` : ''}
    ${details(html`<p class="muted small">${plural(week.runs, 'run')}, ${plural(week.calls, 'learning call')}${week.review_calls ? `, ${plural(week.review_calls, 'tidy-up call')}` : ''}.
      Tokens: ${t.total_tokens ? `${tokens(t.total_tokens)} (Codex)` : ''}${t.total_tokens && t.input_tokens ? ', ' : ''}${t.input_tokens ? `${tokens(t.input_tokens)} sent and ${tokens(t.output_tokens)} received` : ''}${!t.total_tokens && !t.input_tokens ? 'none recorded yet' : ''}${t.cost_usd ? `, about $${t.cost_usd.toFixed(2)} at API prices (a subscription is not billed per call)` : ''}.</p>`, { show: 'Usage details' })}`;
}

function learningRuns(runs) {
  if (!runs.length) return html`<div class="empty">No learning run yet.</div>`;
  return html`<ul class="runs">${runs.map((run) => {
    const d = run.details || {};
    const outcomes = d.outcomes || {};
    const kept = ['saved', 'updated', 'saved with a question'].reduce((sum, name) => sum + (outcomes[name] || 0), 0);
    const rejected = Object.entries(outcomes).filter(([name]) => name.startsWith('rejected')).reduce((sum, [, count]) => sum + count, 0);
    return html`<li><details class="run" data-run="${run.run_id || ''}">
      <summary><span class="when">${timeTag(run.at)}</span><span class="what">${learningSentence(run)}</span>
        <span class="n">${number(kept)} kept</span><span class="n">${number(rejected)} turned down</span></summary>
      <div class="run-detail" id="run-${run.run_id || run.seq}">${run.run_id ? html`<p class="muted small">Loading…</p>` : html`<p class="muted small">This run has no ideas to show.</p>`}</div>
    </details></li>`;
  })}</ul>`;
}

function bindLearningLive(token) {
  const run = main().querySelector('[data-learning="run"]');
  if (run && !run.dataset.bound) {
    run.dataset.bound = '1';
    run.addEventListener('click', async () => {
      run.disabled = true;
      try {
        const result = await api('/api/learning/run', { method: 'POST', body: {} });
        toast(result.message);
      } catch (error) {
        toast(error.message, true);
        run.disabled = false;
      }
    });
  }
  main().querySelectorAll('[data-waiting]:not([data-bound])').forEach((button) => {
    button.dataset.bound = '1';
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        const result = await api('/api/learning/waiting', {
          method: 'POST', body: { engine: button.dataset.waiting, answer: button.dataset.answer },
        });
        toast(result.message);
        if (state.refresh) state.refresh();
      } catch (error) {
        toast(error.message, true);
        button.disabled = false;
      }
    });
  });
  main().querySelectorAll('[data-anyway]:not([data-bound])').forEach((button) => {
    button.dataset.bound = '1';
    button.addEventListener('click', async () => {
      button.disabled = true;
      try {
        const result = await api(`/api/learning/news/${button.dataset.anyway}/anyway`, { method: 'POST', body: {} });
        toast(result.message);
        if (state.refresh) state.refresh();
      } catch (error) {
        toast(error.message, true);
        button.disabled = false;
      }
    });
  });
  main().querySelectorAll('details.run[data-run]:not([data-bound])').forEach((element) => {
    element.dataset.bound = '1';
    element.addEventListener('toggle', () => {
      if (element.open && element.dataset.run && !element.dataset.loaded) showRun(element, token);
    });
  });
}

async function showRun(element, token) {
  const target = element.querySelector('.run-detail');
  try {
    const data = await api('/api/activity?limit=200&run=' + encodeURIComponent(element.dataset.run));
    if (token !== state.gen) return;
    element.dataset.loaded = '1';
    const ideas = data.events.filter((event) => event.kind === 'candidate');
    const changes = data.events.filter((event) => event.kind === 'change');
    target.innerHTML = part(html`
      ${ideas.length ? html`<ul class="ideas">${ideas.map((event) => html`<li>
        ${outcomeChip(event.outcome)} <span class="clamp">${event.summary}</span>
        ${event.details && event.details.reason ? html`<span class="faint small">(${reasonWord(event.details.reason)})</span>` : ''}
        ${event.record_ids && event.record_ids[0] ? html` <a class="small" href="#/memories/${event.record_ids[0]}">open</a>` : ''}</li>`)}</ul>`
        : html`<p class="muted small">This run had no ideas to consider.</p>`}
      ${changes.length ? html`<p class="muted small label-gap">Tidied up</p><ul class="ideas">${changes.map((event) => html`<li>${changeSentence(event)}</li>`)}</ul>` : ''}`);
  } catch (error) {
    target.innerHTML = part(html`<p class="notice bad">${error.message}</p>`);
  }
}

async function loadCatchUp(token) {
  const target = document.getElementById('catch-up');
  const button = document.getElementById('catch-up-start');
  if (button) { button.disabled = true; button.textContent = 'Looking…'; }
  try {
    const data = await api('/api/learning/catch-up');
    if (token !== state.gen) return;
    const groups = data.groups.filter((group) => group.folder !== '(unknown folder)');
    target.innerHTML = part(html`
      <h2 class="card-title">Past chats not learned yet</h2>
      <p class="muted">Chats from before KnowItAll2 was set up, or skipped because an older system was thought to have learned them. Learning from them costs model calls, so you choose.</p>
      ${groups.length ? html`<div class="table-wrap"><table class="table">
        <thead><tr><th scope="col">Project folder</th><th scope="col" class="n">Chats</th><th scope="col">Last used</th><th scope="col"><span class="sr-only">Actions</span></th></tr></thead>
        <tbody>${groups.slice(0, 25).map((group) => html`<tr>
          <td>${shortFolder(group.folder)}</td><td class="n">${number(group.sessions)}</td><td class="nowrap">${when(group.last_active)}</td>
          <td class="nowrap"><span class="btn-row"><button type="button" class="btn small" data-estimate="${group.folder}">How many calls?</button>
            <button type="button" class="btn small" data-catch-up="${group.folder}">Learn these</button></span></td></tr>`)}</tbody></table></div>`
        : html`<p class="muted">Nothing is waiting.</p>`}`);
    target.querySelectorAll('[data-estimate]').forEach((estimate) => {
      estimate.addEventListener('click', async () => {
        estimate.disabled = true;
        estimate.textContent = 'Counting…';
        try {
          const result = await api('/api/learning/catch-up/estimate', { method: 'POST', body: { folder: estimate.dataset.estimate } });
          estimate.textContent = `About ${number(result.calls)} calls`;
        } catch (error) {
          toast(error.message, true);
          estimate.disabled = false;
          estimate.textContent = 'How many calls?';
        }
      });
    });
    target.querySelectorAll('[data-catch-up]').forEach((start) => {
      start.addEventListener('click', async () => {
        if (start.dataset.sure !== '1') {
          start.dataset.sure = '1';
          start.textContent = 'Sure? Click again';
          return;
        }
        start.disabled = true;
        try {
          const result = await api('/api/learning/catch-up', { method: 'POST', body: { folder: start.dataset.catchUp } });
          toast(result.message);
          loadCatchUp(token);
        } catch (error) {
          toast(error.message, true);
          start.disabled = false;
        }
      });
    });
  } catch (error) {
    if (token === state.gen) target.innerHTML = part(html`<h2 class="card-title">Past chats not learned yet</h2><p class="notice bad">${error.message}</p>`);
  }
}

function shortFolder(folder) {
  const parts = folder.split(/[\\/]/).filter(Boolean);
  return parts.length > 2 ? `…${folder.includes('\\') ? '\\' : '/'}${parts.slice(-2).join(folder.includes('\\') ? '\\' : '/')}` : folder;
}

function apiMeter(info) {
  const sources = { environment: 'Environment variable', file: 'Mounted key file', windows: 'Windows user', none: 'No key' };
  const key = info.key_available ? 'Key detected' : info.key_source === 'none' ? 'Connect a key to use OpenAI' : 'Key unavailable. Reconnect';
  const usd = (amount) => amount.toLocaleString('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 6 });
  const usage = info.used_usd === null ? 'Usage unavailable' :
    `Estimated usage this month is ${usd(info.used_usd)}, leaving ${usd(info.remaining_usd)}. ` +
    (info.used_usd ? `That includes ${usd(info.developer_usd)} billed to the API account, ${usd(info.unknown_usd)} with an unknown payer and ${usd(info.reserved_usd)} reserved. ` : '') +
    `Complimentary usage (${usd(info.complimentary_usd)}) is excluded. Resets ${info.resets_at.slice(0, 10)} at 00:00 UTC`;
  const running = info.active ? 'Helpers enabled' : info.preferences.enabled ? 'Waiting for learning to be turned on' : 'Helpers off';
  return `${running}. ${sources[info.key_source]}. ${key}. ${usage}.`;
}

function helperUsage(info) {
  const stageName = (stage) => stage === 'quick' ? 'Quick learning' : 'Catalog filing';
  const pauses = Object.entries(info.pauses).map(([stage, pause]) =>
    html`<p>${stageName(stage)} paused until ${new Date(pause.until).toLocaleString()} (${pause.category}).</p>`);
  const rows = info.recent.map((row) => {
    const agent = { 'codex-cli': 'Codex', 'claude-cli': 'Claude Code', unknown: 'agent' }[row.agent];
    if (row.fallbacks) return html`<p>${stageName(row.stage)} · ${number(row.fallbacks)} fallback attempts with ${agent}, ${number(row.fallback_failed)} failed or unconfirmed.</p>`;
    const estimate = row.estimated_native_tokens === null ? 'Too few comparable native receipts to estimate tokens.'
      : `About ${number(row.estimated_native_tokens)} native tokens, based on the median of ${row.baseline.samples} calls as of ${row.baseline.date}.`;
    return html`<p><strong>${stageName(row.stage)} · ${row.model} ${row.effort}</strong><br>
      ${number(row.tokens)} API tokens · $${(row.gross_usd || 0).toFixed(5)} estimated gross.
      Calls by payer — ${number(row.openai)} complimentary, ${number(row.developer)} developer, ${number(row.unknown)} unknown.<br>
      ${number(row.failed)} failed (including ${number(row.incomplete)} incomplete), ${number(row.unconfirmed)} unconfirmed, ${number(row.paused)} deferred.<br>
      Estimated ${agent} calls avoided — ${number(row.avoided_calls)}. ${estimate}</p>`;
  });
  return html`${pauses}${rows.length ? rows : 'No helper activity recorded in the last seven days.'}`;
}

function refreshHelpers(info) {
  const meter = document.getElementById('learning-api-meter');
  if (!meter || !info?.preferences) return;
  meter.textContent = apiMeter(info);
  document.getElementById('helper-usage').innerHTML = part(helperUsage(info));
  document.getElementById('helper-remove').hidden = !info.saved_key;
  document.getElementById('helper-connect').textContent = info.saved_key ? 'Replace key' : 'Save key';
}

function apiLearningSettings(info) {
  if (COMPUTER || SERVER || !info) return '';
  if (!info.preferences) return html`<p class="muted">${info.error}</p>`;
  const c = info.preferences;
  const option = (value, selected) =>
    html`<option value="${value}" ${value === selected ? raw('selected') : ''}>${value || 'Use the agent'}</option>`;
  const stage = (key, title) => html`
    <label for="learning-${key}">${title}</label>
    <div class="helper-route">
      <select class="input" id="learning-${key}">${['', ...info.models].map((m) => option(m, c[key + '_model']))}</select>
      <select class="input" id="learning-${key}-effort" aria-label="${title} reasoning effort">${info.efforts.map((e) => option(e, c[key + '_effort']))}</select>
    </div>`;
  return html`<section class="card" id="helper-card">
    <h2 class="card-title">AI helpers</h2>
    <p class="muted">These settings apply to this client. When helpers are on, each chat waits for its original agent for final review.</p>
    <div class="form-grid mt-12">
      <label for="helper-enabled">Use API helpers</label>
      <span class="switch"><input type="checkbox" role="switch" id="helper-enabled" ${c.enabled ? raw('checked') : ''}><span id="helper-label" aria-hidden="true"></span></span>
      ${stage('quick', 'Quick learning')}
      ${stage('filing', 'Catalog filing')}
      <label for="learning-api-limit">Monthly API limit (USD)</label>
      <input class="input" id="learning-api-limit" type="number" min="0" max="${info.max_usd}" value="${c.limit_usd}" aria-describedby="learning-api-help">
      <span></span><div class="faint small" id="learning-api-help">Choose $1 to $${info.max_usd} to enable helpers. Both steps share this monthly limit on this client. Each call needs room for its estimated maximum cost.</div>
      <label for="learning-fallback">If the API can’t start</label>
      <select class="input" id="learning-fallback"><option value="wait">Wait</option>
        <option value="agent" ${c.fallback ? raw('selected') : ''}>Use the agent instead</option></select>
    </div>
    <div class="btn-row mt-12"><button class="btn primary" type="button" id="helper-save">Save helpers</button></div>
    <p class="muted mt-12" id="learning-api-meter">${apiMeter(info)}</p>
    <div class="form-grid mt-12" ${info.can_save ? '' : raw('hidden')}>
      <label for="helper-key">OpenAI API key</label>
      <input type="password" class="input" id="helper-key" autocomplete="off" maxlength="4096" placeholder="Save for this Windows user">
    </div>
    <div class="btn-row mt-12">
      <button class="btn" type="button" id="helper-connect" ${info.can_save ? '' : raw('hidden')}>${info.saved_key ? 'Replace key' : 'Save key'}</button>
      <button class="btn" type="button" id="helper-test">Test connection</button>
      <button class="btn" type="button" id="helper-remove" ${info.saved_key ? '' : raw('hidden')}>Remove saved key</button>
    </div>
    <p class="muted small" id="helper-message" role="status"></p>
    ${details(html`<div id="helper-usage" class="muted small">${helperUsage(info)}</div>`, { show: 'Helper usage over seven days' })}
  </section>`;
}

function bindHelpers(info) {
  const card = document.getElementById('helper-card');
  if (!card) return;
  const get = (id) => card.querySelector('#' + id);
  const enabled = get('helper-enabled');
  const key = get('helper-key');
  const message = get('helper-message');
  function update() {
    get('helper-label').textContent = enabled.checked ? 'On' : 'Off';
    for (const stage of ['quick', 'filing']) {
      get('learning-' + stage + '-effort').disabled = !get('learning-' + stage).value;
    }
  }
  update();
  card.addEventListener('change', update);
  const models = () => ['quick', 'filing'].map((stage) => get('learning-' + stage).value);
  async function act(action, values, success) {
    const buttons = card.querySelectorAll('button');
    buttons.forEach((b) => { b.disabled = true; });
    message.textContent = action === 'test' ? 'Testing…' : '';
    try {
      const result = await api('/api/learning/helpers', { method: 'POST', body: { action, values, expected: action === 'configure' ? info.preferences : undefined } });
      if (!card.isConnected) return;
      if (action === 'connect' || action === 'remove') key.value = '';
      if (action === 'configure') info.preferences = result.preferences;
      refreshHelpers(result);
      message.textContent = result.message || success;
    } catch (error) {
      message.textContent = error.message;
    } finally {
      buttons.forEach((b) => { b.disabled = false; });
    }
  }
  get('helper-save').onclick = () => {
    const [quick_model, filing_model] = models();
    const choices = { enabled: enabled.checked, quick_model, filing_model,
      quick_effort: get('learning-quick-effort').value, filing_effort: get('learning-filing-effort').value,
      limit_usd: get('learning-api-limit').valueAsNumber, fallback: get('learning-fallback').value === 'agent' };
    act('configure', choices, 'Helper settings saved.');
  };
  get('helper-connect').onclick = () => act('connect', { key: key.value.trim() }, 'Key saved for this Windows user.');
  get('helper-remove').onclick = () => act('remove', {}, 'Saved Windows key removed.');
  get('helper-test').onclick = () => {
    if (key.value) message.textContent = 'Save the key first to test it.';
    else act('test', { models: models().filter(Boolean) });
  };
}

function learningSettings(data) {
  const s = data.settings;
  const engineOption = (key) => {
    const engine = data.engines[key];
    return html`<option value="${key}" ${s.backend === key ? raw('selected') : ''}>${engine.name}${engine.found ? '' : ' (not found on this computer)'}</option>`;
  };
  return html`
    <h2 class="card-title">Settings</h2>
    <div class="form-grid" id="learning-form">
      <label for="learning-enabled">Learning</label>
      <span class="switch"><input type="checkbox" role="switch" id="learning-enabled" ${s.enabled ? raw('checked') : ''}><span id="learning-enabled-label" aria-hidden="true">${s.enabled ? 'On' : 'Off'}</span></span>
      <label for="learning-backend">Main engine</label>
      <select class="input" id="learning-backend">${engineOption('claude-cli')}${engineOption('codex-cli')}</select>
      <span></span><span class="faint small">${s.route_by_source || data.api_learning?.active
        ? 'Tidy-up follows your recent chats. After 90 quiet minutes it uses the main engine.'
        : 'The main engine does the daily tidy-up.'}</span>
    </div>
    ${details(html`
      <div class="form-grid">
        <label for="learning-model">Model</label>
        <input class="input" id="learning-model" value="${s.model}" placeholder="the default" maxlength="80">
        <label for="learning-run">Most calls in one run</label>
        <input class="input" id="learning-run" type="number" min="1" max="50" value="${s.max_calls_per_run}">
        <label for="learning-day">Most calls per day for background learning</label>
        <input class="input" id="learning-day" type="number" min="1" max="500" value="${s.max_calls_per_day}" aria-describedby="learning-day-help">
        <span></span><span class="faint small" id="learning-day-help">Learning from your own work (a commit, a chat’s end, or when you ask) is never held back by this limit.</span>
        <label for="learning-idle">Wait after a chat goes quiet, before the final pass (minutes)</label>
        <input class="input" id="learning-idle" type="number" min="15" max="480" value="${s.settle_minutes}">
        <label for="learning-tidy">Most tidy-up calls a day</label>
        <input class="input" id="learning-tidy" type="number" min="0" max="100" value="${s.maintenance_calls_per_day}" aria-describedby="learning-tidy-help">
        <span></span><span class="faint small" id="learning-tidy-help">Tidy-up merges duplicate memories and retires outdated ones, with calls of its own apart from the limit above. 0 turns it off on this computer.</span>
      </div>`, { show: 'Advanced settings' })}
    <p class="notice info mt-12" id="learning-consent" hidden>Turning learning on lets KnowItAll2 use the engines and models you selected.</p>
    <div class="btn-row mt-12"><button type="button" class="btn primary" id="learning-save">Save</button></div>`;
}

function bindLearningSettings(data) {
  bindHelpers(data.api_learning);
  const enabled = document.getElementById('learning-enabled');
  const backend = document.getElementById('learning-backend');
  const model = document.getElementById('learning-model');
  enabled.addEventListener('change', () => {
    document.getElementById('learning-enabled-label').textContent = enabled.checked ? 'On' : 'Off';
    document.getElementById('learning-consent').hidden = !enabled.checked || data.settings.enabled;
  });
  backend.addEventListener('change', () => {
    // Another engine has its own models; start from its default.
    model.value = backend.value === data.settings.backend ? data.settings.model : '';
  });
  document.getElementById('learning-save').addEventListener('click', async (click) => {
    const button = click.currentTarget;
    button.disabled = true;
    const whole = (id) => Number.parseInt(document.getElementById(id).value, 10);
    try {
      const result = await api('/api/learning/settings', {
        method: 'POST',
        body: {
          enabled: enabled.checked, backend: backend.value, model: model.value.trim(),
          max_calls_per_run: whole('learning-run'), max_calls_per_day: whole('learning-day'), settle_minutes: whole('learning-idle'),
          maintenance_calls_per_day: whole('learning-tidy'),
        },
      });
      toast(result.message);
      route({ scroll: false, quiet: true });
    } catch (error) {
      toast(error.message, true);
      button.disabled = false;
    }
  });
}

/* ---------- Did it help? What reading samples of real chats found, never how often it was used ---------- */

// Fewer chats than this say little about an agent by themselves.
const FEW_CHATS = 10;

// Each share is of the needs: the moments an agent needed something worth remembering.
const HELP_SHARES = [
  ['offered', 'Got the right information', 'KnowItAll2 showed the agent what it needed, and it was right.'],
  ['acted_on', 'Used it', 'The agent also went on to use it.'],
  ['in_time', 'Used it, and in time', 'It came before the agent had started looking for it another way.'],
  ['held_missed', 'Missed, though all or part of it was in memory', 'KnowItAll2 held the answer, or part of it, and the agent did not get it.'],
];

VIEWS['did-it-help'] = async (args, params, token) => {
  let last = '';
  const render = async () => {
    const data = await load(token, '/api/did-it-help');
    const signature = JSON.stringify(data);
    if (signature === last) return;
    const open = last && main().querySelector('#help-method details')?.open;
    last = signature;
    setMain(helpPage(data), token);
    const method = main().querySelector('#help-method details');
    if (open && method) method.open = true;
  };
  await render();
  state.refresh = render;
};

function helpPage(data) {
  const [latest] = data.samples;
  return html`<div class="page">
    ${pageHead('Did it help?', 'Whether KnowItAll2 saves you from repeating yourself. Counting how often it is used cannot answer that, so a sample of real chats is read from start to end and judged.')}
    ${data.unreadable.length ? html`<div class="notice" role="alert">${data.unreadable.map((item) => html`<p>The results file ${item.file} is not shown: ${item.problem}.</p>`)}</div>` : ''}
    ${latest ? html`
      <div class="notice info"><strong>What was seen in these chats, not proof of cause.</strong> The work and the mix of agents change from one sample to the next, so a difference can have other reasons. The two agents did different work: this does not rank them. A model did the judging, and it can be wrong.</div>
      ${helpLatest(latest)}
      ${helpHistory(data.samples)}
      ${helpMethod()}` : html`<section class="card"><div class="empty"><h3>${data.unreadable.length ? 'No results to show' : 'No sample has been read yet'}</h3>
        <p>When a sample of your chats has been read and judged, its results appear here. Until then, KnowItAll2 cannot say whether it helped.</p></div></section>`}
    ${helpSpeed(data.speed)}
  </div>`;
}

function dayWords(day, year = true) {
  const [y, m, d] = day.split('-').map(Number);
  return `${MONTHS[m - 1]} ${d}${year ? `, ${y}` : ''}`;
}

function sampleDates(sample) {
  return `${dayWords(sample.from, sample.from.slice(0, 4) !== sample.to.slice(0, 4))} to ${dayWords(sample.to)}`;
}

function sharePercent(count, whole) { return whole ? Math.round((count * 100) / whole) : 0; }

function helpAgents(sample) {
  return Object.entries(sample.agents).sort(([a], [b]) => agentWord(a).localeCompare(agentWord(b)));
}

function helpLatest(sample) {
  const agents = helpAgents(sample);
  const total = (name) => agents.reduce((sum, [, counts]) => sum + counts[name], 0);
  return html`<section class="card" aria-labelledby="help-latest-title">
    <div class="card-head"><h2 id="help-latest-title">Latest sample: ${sampleDates(sample)}</h2>
      <span class="sub">${plural(total('chats'), 'chat')} read${sample.chats_available ? ` of the ${number(sample.chats_available)} in those days` : ''}</span></div>
    <div class="help-agents">${agents.map(([agent, counts]) => helpAgent(agent, counts))}</div>
    ${sample.notes.length ? html`<ul class="help-notes">${sample.notes.map((note) => html`<li>${note}</li>`)}</ul>` : ''}
  </section>`;
}

function helpAgent(agent, counts) {
  return html`<div class="help-agent">
    <h3>${agentWord(agent)} ${counts.chats < FEW_CHATS ? html`<span class="chip warn">only ${plural(counts.chats, 'chat')}</span>` : ''}</h3>
    <p class="muted small">${plural(counts.chats, 'chat')}, with ${plural(counts.needs, 'moment')} when it needed something worth remembering</p>
    <div class="help-facts">
      <div><strong>${number(counts.questions)}</strong><span>${counts.questions === 1 ? 'time' : 'times'} it asked you something you should not have had to answer</span></div>
      <div><strong>${number(counts.wrong)}</strong><span>${counts.wrong === 1 ? 'time' : 'times'} it was shown wrong or out-of-date advice; it acted on ${number(counts.wrong_acted)}</span></div>
    </div>
    ${counts.needs ? html`<ul class="help-shares">${HELP_SHARES.map(([name, label, meaning]) => html`<li>
      <div class="top"><span title="${meaning}">${label}</span><span><strong>${sharePercent(counts[name], counts.needs)}%</strong> <span class="faint small">${number(counts[name])} of ${number(counts.needs)}</span></span></div>
      <div class="bar ${name === 'held_missed' ? 'missed' : ''}" aria-hidden="true"><span data-width="${sharePercent(counts[name], counts.needs)}"></span></div></li>`)}</ul>` : ''}
  </div>`;
}

function helpHistory(samples) {
  const latest = samples[0];
  const share = (counts, name) => (counts.needs ? `${sharePercent(counts[name], counts.needs)}%` : '–');
  return html`<section class="card" aria-labelledby="help-history-title">
    <div class="card-head"><h2 id="help-history-title">Every sample</h2><span class="sub">Newest first; the shares are of the moments an agent needed something</span></div>
    <div class="table-wrap"><table class="table">
      <thead><tr><th scope="col">Sample</th><th scope="col">Agent</th><th scope="col" class="n">Chats</th><th scope="col" class="n">Moments</th>
        <th scope="col" class="n">Got the right information</th><th scope="col" class="n">Used it</th><th scope="col" class="n">Used, in time</th><th scope="col" class="n">Missed</th>
        <th scope="col" class="n">Needless questions per chat</th><th scope="col" class="n">Wrong advice</th><th scope="col" class="n">Acted on it</th></tr></thead>
      <tbody>${samples.map((sample) => helpAgents(sample).map(([agent, c], index, all) => html`<tr>
        ${index ? '' : html`<th scope="rowgroup" rowspan="${all.length}">${sampleDates(sample)}${sample.method !== latest.method ? html`<br><span class="chip warn">judged differently</span>` : ''}</th>`}
        <td class="nowrap">${agentWord(agent)}</td><td class="n">${number(c.chats)}</td><td class="n">${number(c.needs)}</td>
        <td class="n">${share(c, 'offered')}</td><td class="n">${share(c, 'acted_on')}</td><td class="n">${share(c, 'in_time')}</td><td class="n">${share(c, 'held_missed')}</td>
        <td class="n">${(c.questions / c.chats).toFixed(2)} <span class="faint">(${number(c.questions)})</span></td><td class="n">${number(c.wrong)}</td><td class="n">${number(c.wrong_acted)}</td></tr>`))}</tbody>
    </table></div>
    ${samples.some((sample) => sample.method !== latest.method) ? html`<p class="faint small mt-6">A sample marked “judged differently” was read by another model or by other rules, so do not compare it with the latest one.</p>` : ''}
  </section>`;
}

function helpMethod() {
  return html`<section class="card" id="help-method">${details(html`
    <p>Chats are picked by a rule fixed beforehand, so nobody chooses the good ones. A model then reads each one and lists every moment the agent needed something reusable: how to reach a machine, a decision you made, a tool’s quirk. For each it looks up what KnowItAll2 held at that moment, and whether the agent got it.</p>
    <p>“Got”, “Used” and “Used, in time” each hold the next one, so do not add them up. Whether something came in time was judged only for what the agent used. What is left over was already in front of the agent (the project’s own files, or your message), or was not in memory.</p>
    <p>The judge is a model and can be wrong; another judge draws the line for a need elsewhere. One question to you can count for two moments. Few chats, or only a few questions, make a number jump by chance.</p>`,
    { show: 'How this is measured, and its limits' })}</section>`;
}

function helpSpeed(speed) {
  const seconds = (ms) => `${(ms / 1000).toFixed(1)} s`;
  const rows = [['Starting a chat (briefing)', speed.briefings], ['Looking something up (search)', speed.searches]];
  return html`<section class="card" aria-labelledby="help-speed-title">
    <div class="card-head"><h2 id="help-speed-title">How quick it is</h2><span class="sub">The last ${speed.days} days on this computer. This is about waiting, not about helping</span></div>
    ${rows.some(([, row]) => row) ? html`<div class="table-wrap"><table class="table">
      <thead><tr><th scope="col">What an agent waits for</th><th scope="col" class="n">Half took at most</th><th scope="col" class="n">Nine in ten took at most</th><th scope="col" class="n">Slowest</th><th scope="col" class="n">Timed</th></tr></thead>
      <tbody>${rows.map(([name, row]) => html`<tr><td>${name}</td>${row ? html`<td class="n">${seconds(row.half)}</td><td class="n">${seconds(row.nine_in_ten)}</td><td class="n">${seconds(row.slowest)}</td><td class="n">${number(row.timed)}</td>` : html`<td class="muted" colspan="4">none timed yet</td>`}</tr>`)}</tbody>
    </table></div>` : html`<p class="muted">Nothing timed yet. Times are kept from version 0.26.2 on and appear here as your agents work.</p>`}
  </section>`;
}

/* ---------- Activity ---------- */

const GROUPS = [
  ['all', 'Everything'], ['use', 'Look-ups'], ['learning', 'Learning'], ['changes', 'Memory changes'], ['problems', 'Hiccups'],
];

VIEWS.activity = async (args, params, token) => {
  const group = params.get('group') || 'all';
  const run = params.get('run');
  const memory = params.get('memory');
  if (group === 'problems' && !run && !memory) {
    const all = params.get('all') === '1';
    const path = '/api/problems' + (all ? '?all=1' : '');
    const data = await load(token, path);
    const counts = { normal: 0, unexpected: 0, needs_you: 0 };
    // An old one that needed a person is history: if it were still true, Home would say so.
    data.groups.forEach((item) => { const key = item.severity === 'needs_you' && !item.recent ? 'unexpected' : item.severity; counts[key] = (counts[key] || 0) + 1; });
    const summary = !data.groups.length ? ''
      : counts.needs_you ? 'One of these may need a person. If it is still true, Home shows it under Needs you with what to do.'
      : counts.unexpected ? 'Nothing here needs you. Some were unexpected; KnowItAll2 carried on, and the technical details help an agent look into them if they keep happening.'
      : 'Nothing here needs you: KnowItAll2 handled all of these on its own.';
    const toggle = all ? html`<a href="#/activity?group=problems">Hide the cleared ones</a>`
      : data.hidden ? html`<a href="#/activity?group=problems&all=1">Show the ${plural(data.hidden, 'cleared one')}</a>` : '';
    const cleared = data.cleared_at ? html`<p class="muted small">List cleared ${timeTag(data.cleared_at)}. ${toggle}</p>` : '';
    const clearable = data.groups.length && !all && !COMPUTER;
    setMain(html`<div class="page">
      ${activityHead(group)}
      <section class="card">
        <div class="card-head"><h2>Hiccups</h2>${clearable ? html`<button type="button" class="btn small" id="clear-problems">Clear the list</button>` : ''}</div>
        <p class="muted">When something does not go as planned, KnowItAll2 notes it here for troubleshooting; this shows the last 30 days. Most sort themselves out. Anything wrong right now that needs you shows on Home under Needs you, not here.</p>
        ${summary ? html`<p><strong>${summary}</strong></p>` : ''}
        ${cleared}
        ${data.groups.length ? html`<ul class="feed">${data.groups.map(problemRow)}</ul>`
          : html`<div class="empty"><h3>Nothing to show</h3>${data.cleared_at && !all ? 'Nothing has gone wrong since the list was cleared.' : 'Nothing has gone wrong lately.'}</div>`}
      </section>
    </div>`, token);
    const button = document.getElementById('clear-problems');
    if (button) {
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          const result = await api('/api/problems/clear', { method: 'POST', body: {} });
          toast(result.message);
          route({ scroll: false, quiet: true });
        } catch (error) {
          toast(error.message, true);
          button.disabled = false;
        }
      });
    }
    state.refresh = async () => {
      const fresh = await load(token, path);
      if (fresh.total !== data.total) route({ scroll: false, quiet: true });
    };
    return;
  }
  const query = new URLSearchParams({ group });
  if (run) query.set('run', run);
  if (memory) query.set('memory', memory);
  const data = await load(token, '/api/activity?' + query);
  const events = data.events;
  let next = data.next;
  setMain(html`<div class="page">
    ${activityHead(group, run, memory)}
    <section class="card">
      ${events.length ? html`<ul class="feed" id="events">${events.map((event) => eventRow(event))}</ul>`
        : html`<ul class="feed" id="events"></ul><div class="empty" id="events-empty"><h3>Nothing here yet</h3>KnowItAll2 keeps 90 days of what it did.</div>`}
      <div class="more" id="more" ${next ? '' : raw('hidden')}><button type="button" class="btn">Show older</button></div>
    </section>
  </div>`, token);
  const more = document.getElementById('more');
  more.querySelector('button').addEventListener('click', async () => {
    try {
      const older = await load(token, '/api/activity?' + query + '&before=' + next);
      next = older.next;
      document.getElementById('events').insertAdjacentHTML('beforeend', part(older.events.map((event) => eventRow(event))));
      more.hidden = !next;
    } catch (error) {
      if (!(error instanceof Stale)) toast(error.message, true);
    }
  });
  state.refresh = async () => {
    const fresh = await load(token, '/api/activity?' + query + '&limit=30');
    const newest = events.length ? events[0].seq : 0;
    const added = fresh.events.filter((event) => event.seq > newest);
    if (!added.length) { refreshTimes(); return; }
    events.unshift(...added);
    const empty = document.getElementById('events-empty');
    if (empty) empty.remove();
    document.getElementById('events').insertAdjacentHTML('afterbegin', part(added.map((event) => eventRow(event, { isNew: true }))));
  };
};

function activityHead(group, run, memory) {
  if (run) return pageHead('One learning run', 'Every idea it considered, and what was tidied up.', { back: ['#/learning', 'Learning'] });
  if (memory) return pageHead('History of one memory', '', { back: [`#/memories/${memory}`, 'The memory'] });
  return html`
    ${pageHead('Activity', 'Everything KnowItAll2 did, newest first, in plain words. It keeps 90 days.')}
    <nav class="tabs" aria-label="Show">
      ${GROUPS.map(([key, label]) => html`<a href="#/activity?group=${key}" ${key === group ? raw('aria-current="page"') : ''}>${label}</a>`)}
    </nav>`;
}

/* ---------- Inventory: an asset record for each device, server, service and product ---------- */

// The owner's decision (2026-12-12): the source of truth for the homelab, shown like an RMM or monitoring
// tool's device view: fixed fields in panels and tables, each value dated and backed by the memories it came
// from. What it knows still shows the memories themselves.

const INVENTORY_COLUMNS = [
  ['status', 'Status'], ['name', 'Name'], ['type', 'Type'], ['ip', 'IP address'], ['os', 'OS or version'], ['runs_on', 'Runs on'], ['filled_at', 'Updated'],
];

// What has a record in the Inventory (learning/assets.py KINDS and PROJECT_KINDS); practices do not.
const INVENTORY_KINDS = ['service', 'server', 'device', 'software', 'project'];

function inventoryUrl(id, back) {
  return '#/inventory/' + encodeURIComponent(id) + (back ? '?' + new URLSearchParams({ back }) : '');
}

function shortDay(day) {
  if (!day) return '';
  const date = new Date(day.length === 10 ? day + 'T00:00:00Z' : day);
  if (Number.isNaN(date.getTime())) return day;
  const year = date.getUTCFullYear() === new Date().getFullYear() ? '' : ` ${date.getUTCFullYear()}`;
  return `${MONTHS[date.getUTCMonth()]} ${date.getUTCDate()}${year}`;
}

function ipSortKey(value) {
  const found = /^(\d+)\.(\d+)\.(\d+)\.(\d+)/.exec(value || '');
  return found ? found.slice(1).map((part) => part.padStart(3, '0')).join('.') : '~' + (value || '');
}

function sortRows(rows, key, descending) {
  const value = (row) => key === 'ip' ? ipSortKey(row.ip) : String(row[key] || (key === 'filled_at' ? '' : '~')).toLowerCase();
  const sorted = [...rows].sort((a, b) => value(a) < value(b) ? -1 : value(a) > value(b) ? 1 : a.name.localeCompare(b.name));
  return descending ? sorted.reverse() : sorted;
}

// Names of other assets, as links: longest first, and never inside a path or a longer name.
function linkAssets(text, links) {
  if (!links || !links.length || !text) return text;
  const ordered = [...links].sort((a, b) => b.text.length - a.text.length);
  const escaped = ordered.map((item) => item.text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'));
  const pattern = new RegExp(String.raw`(?<![\w./\\-])(` + escaped.join('|') + String.raw`)(?![\w-]|[./\\]\w)`, 'gi');
  const byName = new Map(ordered.map((item) => [item.text.toLowerCase(), item]));
  const pieces = [];
  let last = 0;
  for (const found of text.matchAll(pattern)) {
    const target = byName.get(found[0].toLowerCase());
    if (!target) continue;
    pieces.push(text.slice(last, found.index), html`<a href="${inventoryUrl(target.id)}">${found[0]}</a>`);
    last = found.index + found[0].length;
  }
  pieces.push(text.slice(last));
  return pieces;
}

function sourceMarks(numbers) {
  if (!numbers || !numbers.length) return '';
  return html`<sup class="source-mark">${numbers.map((n, i) => html`${i ? ',' : ''}<a href="#source-${n}" data-source="${n}" aria-label="Source ${n}">${n}</a>`)}</sup>`;
}

function inventoryTable(rows, params, back, { matched = false } = {}) {
  // A Site column once a linked source reports sites (a work network has many).
  const sites = rows.some((row) => row.site);
  const columns = sites ? [...INVENTORY_COLUMNS.slice(0, 2), ['site', 'Site'], ...INVENTORY_COLUMNS.slice(2)] : INVENTORY_COLUMNS;
  const sort = params.get('sort') || 'name';
  const descending = params.get('dir') === 'desc';
  const sorted = matched && !params.get('sort') ? rows : sortRows(rows, sort, descending);
  const header = ([key, label]) => {
    const next = new URLSearchParams(params);
    next.set('sort', key);
    if (sort === key && !descending) next.set('dir', 'desc'); else next.delete('dir');
    const mark = sort === key ? (descending ? ' ↓' : ' ↑') : '';
    return html`<th scope="col" aria-sort="${sort === key ? (descending ? 'descending' : 'ascending') : 'none'}"><a href="#/inventory?${next}">${label}${mark}</a></th>`;
  };
  return html`<div class="table-wrap"><table class="asset-table">
    <thead><tr>${columns.map(header)}${matched ? html`<th scope="col">Matched</th>` : ''}</tr></thead>
    <tbody>${sorted.map((row) => html`<tr>
      <td class="nowrap">${statusDot(row.status, row)}</td>
      <td><a href="${inventoryUrl(row.id, back)}">${row.name}</a>${row.summary ? html`<div class="faint small clamp">${row.summary}</div>` : ''}</td>
      ${sites ? html`<td class="small">${row.site}</td>` : ''}
      <td>${row.type || html`<span class="faint">${row.kind}</span>`}</td>
      <td class="mono">${row.ip}</td>
      <td>${row.os}</td>
      <td>${row.runs_on}</td>
      <td class="small nowrap">${row.filled_at ? shortDay(row.filled_at) : html`<span class="faint">not filled yet</span>`}</td>
      ${matched ? html`<td class="small">${row.matched ? html`<span class="faint">${row.matched.label}:</span> ${row.matched.value}` : html`<span class="faint">Name</span>`}</td>` : ''}
    </tr>`)}</tbody>
  </table></div>`;
}

async function inventoryList(params, token) {
  const search = params.get('search');
  const data = search ? await load(token, '/api/inventory?' + new URLSearchParams({ search }))
    : await load(token, '/api/inventory');
  const tab = params.get('tab') || 'all';
  const site = params.get('site') || '';
  const inSite = (row) => !site || row.site === site;
  const rows = search ? data.rows : data.rows.filter((row) => (tab === 'all' || row.shelf === tab) && inSite(row));
  const back = '#/inventory' + (params.toString() ? '?' + params : '');
  const tabLink = (key, title, count) => {
    const next = new URLSearchParams();
    if (key !== 'all') next.set('tab', key);
    if (site) next.set('site', site);
    return html`<a class="tab" href="#/inventory${next.toString() ? '?' + next : ''}" ${!search && tab === key ? raw('aria-current="page"') : ''}>${title} <span class="faint">${number(count)}</span></a>`;
  };
  const siteCount = (key) => data.rows.filter((row) => (key === 'all' || row.shelf === key) && inSite(row)).length;
  const sitePicker = !search && data.sites && data.sites.length ? html`<label class="inventory-site small">Site
      <select id="inventory-site"><option value="">All sites</option>${data.sites.map((item) => html`<option value="${item.name}" ${item.name === site ? raw('selected') : ''}>${item.name} (${number(item.count)})</option>`)}</select></label>` : '';
  setMain(html`<div class="page inventory">
    ${pageHead('Inventory', 'Every device, server, service, product and project your agents have worked with, and what is known about each one.', { status: false })}
    <form class="search-row" id="inventory-search" role="search">
      <label class="sr-only" for="inventory-query">Search the Inventory</label>
      <input class="search" id="inventory-query" type="search" autocomplete="off" value="${search || ''}"
        placeholder="Search by name, IP, OS, software, serial…">
      <button class="btn primary" type="submit">Search</button>
      ${search ? html`<a class="btn" href="#/inventory">Clear</a>` : ''}
    </form>
    ${search ? html`<p class="muted">${plural(rows.length, 'asset')} match “${search}”.</p>`
      : html`<nav class="tabs inventory-tabs" aria-label="Kinds of assets">${tabLink('all', 'All', siteCount('all'))}${data.shelves.map((shelf) => tabLink(shelf.id, shelf.title, site ? siteCount(shelf.id) : shelf.count))}</nav>${sitePicker}`}
    ${rows.length ? inventoryTable(rows, params, back, { matched: Boolean(search) })
      : html`<p class="muted">${search ? 'Nothing matches. Try fewer words, or part of a name or address.' : 'Nothing here yet.'}</p>`}
    ${search ? '' : html`<p class="faint small">${number(data.filled)} of ${plural(data.rows.length, 'record')} filled in. KnowItAll2 fills a few more each day as agents work, and refreshes a record when what it knows about it changes. The memories themselves are in <a href="#/knowledge">What it knows</a>.</p>`}
  </div>`, token);
  const picker = document.getElementById('inventory-site');
  if (picker) {
    picker.addEventListener('change', () => {
      const next = new URLSearchParams();
      if (tab !== 'all') next.set('tab', tab);
      if (picker.value) next.set('site', picker.value);
      location.hash = '#/inventory' + (next.toString() ? '?' + next : '');
    });
  }
  document.getElementById('inventory-search').addEventListener('submit', (event) => {
    event.preventDefault();
    const text = document.getElementById('inventory-query').value.trim();
    location.hash = text ? '#/inventory?' + new URLSearchParams({ search: text }) : '#/inventory';
  });
}

// Up or down, as a linked source last polled it; nothing when no source monitors it. A status the source did not
// give, or one that is neither up nor down (Unknown, Suspended…), is shown as it is, never as Down.
// With the row, its age: since when it has been so, or, when its source has not completed a poll for twice its
// interval, Unknown with when that source last finished one.
function statusDot(status, row = {}) {
  if (!status) return html`<span class="faint" aria-label="Not monitored">–</span>`;
  const state = /^(up|powered on|connected)\b/i.test(status) ? 'up'
    : /^(down|powered off|disconnected|not responding)\b/i.test(status) ? 'down' : 'unknown';
  const word = /^up\b/i.test(status) ? 'Up' : /^down\b/i.test(status) ? 'Down' : status;
  const title = row.status_stale_since ? `Unknown: its source has not finished a poll since ${shortDay(row.status_stale_since)}`
    : row.status_since ? `${status} since ${shortDay(row.status_since)}${row.status_source ? `, by ${row.status_source}` : ''}` : status;
  return html`<span class="status-dot ${state}" title="${title}"></span><span class="small">${word}</span>`;
}

// How the records on this page came to be one machine, and records that may be the same machine but are kept
// apart. Agents are asked to check those; the buttons are there for when you want them, and nothing waits on them.
function identitySection(data) {
  const identity = data.identity;
  const checks = data.checks || [];
  const records = identity ? identity.records : [];
  const several = records.length > 1;
  const byName = Boolean(identity && (identity.attached === 'name' || identity.attached === 'address'));
  if (!several && !byName && !checks.length) return '';
  const writable = !SERVER && !COMPUTER;
  const how = !identity ? '' : identity.how === 'proven' ? 'Proven one machine'
    : identity.how === 'confirmed' ? 'Confirmed one machine' : 'Matched by name, not proven';
  return html`<section class="card asset-section identity" aria-labelledby="identity-head">
    <div class="card-head"><h2 id="identity-head">Which machine this is</h2></div>
    ${several ? html`<p>${how}: ${listWords(records.map((record) => record.name), 6)}.
      ${identity.because.length ? html`<span class="faint small">${identity.because.join('; ')}</span>` : ''}</p>
      ${identity.verifying ? html`<p class="faint small">An agent is asked to confirm this when it can look at the machine; nothing waits on you.</p>` : ''}` : ''}
    ${byName ? html`<p>Matched to what agents know about ${data.name} by ${identity.attached}: ${listWords(identity.attach_because, 6)}.</p>` : ''}
    ${writable && (several || byName) ? html`<div class="btn-row">${records.map((record) => html`<button type="button" class="btn small"
        data-identity="apart_all" data-first="${record.id}" data-others="${[...(several ? record.others : []), ...(byName ? [data.id] : [])].join(' ')}">Not this machine: ${record.name}</button>`)}</div>` : ''}
    ${checks.length ? html`<h3 class="monitored-title">May be the same machine</h3>
      <ul class="plain-list">${checks.map((check) => html`<li><a href="${inventoryUrl(check.link)}">${check.name}</a>
        <span class="faint small">${check.about} · ${check.why}</span>
        ${writable ? html`<span class="btn-row"><button type="button" class="btn small" data-identity="same" data-first="${check.first}" data-second="${check.second}">Same machine</button>
          <button type="button" class="btn small" data-identity="apart" data-first="${check.first}" data-second="${check.second}">Not the same</button></span>` : ''}</li>`)}</ul>
      <p class="faint small">Agents are asked to check these when they can look at the machine. Until then they stay separate rows; nothing waits on you.</p>` : ''}
  </section>`;
}

function fieldValue(row, links) {
  if (row.polled) return html`${linkAssets(row.value, links)}<div class="faint small">polled by ${row.polled}</div>`;
  return html`${linkAssets(row.value, links)}${sourceMarks(row.sources)}
    ${row.as_of || row.older ? html`<div class="faint small">${row.as_of ? `as of ${shortDay(row.as_of)}` : ''}${row.as_of && row.older ? ' · ' : ''}${row.older ? `was ${row.older}` : ''}</div>` : ''}`;
}

// What one linked source reports about the asset: its fields, details, tables (ports, neighbors…) and history.
function monitoredSection(item, links) {
  const facts = [...item.fields, ...item.details];
  return html`<section class="card asset-section monitored" aria-labelledby="mon-${item.id}">
    <div class="card-head"><h2 id="mon-${item.id}">Reported by ${item.source}</h2>
      <span class="sub">${item.site ? `${item.site} · ` : ''}${item.origin && item.origin !== item.source ? `${item.origin} · ` : ''}${item.gone_at ? `no longer reported since ${shortDay(item.gone_at)}`
        : html`polled ${item.seen_at ? timeTag(item.seen_at) : 'never'}, last change ${shortDay(item.changed_at)}`}</span></div>
    ${facts.length ? html`<dl class="monitored-facts">${facts.map((row) => html`<div><dt>${row.label}</dt><dd>${linkAssets(row.value, links)}</dd></div>`)}</dl>` : ''}
    ${item.tables.map((table) => html`<h3 class="monitored-title">${table.title} <span class="faint small">${number(table.rows.length)}${table.truncated ? '+' : ''}</span></h3>
      <div class="table-wrap"><table class="asset-table compact">
        <thead><tr>${table.columns.map((label) => html`<th scope="col">${label}</th>`)}</tr></thead>
        <tbody>${table.rows.map((line) => html`<tr>${line.map((cell) => html`<td>${linkAssets(String(cell), links)}</td>`)}</tr>`)}</tbody>
      </table></div>`)}
    ${item.history.length ? html`<h3 class="monitored-title">What changed</h3><ul class="asset-notes">${item.history.map((line) => html`<li><span class="faint small">${shortDay(line.date)}</span> ${line.text}</li>`)}</ul>` : ''}
  </section>`;
}

function assetPanel(panel, links) {
  return html`<section class="card inner asset-panel" aria-labelledby="panel-${panel.id}">
    <h2 id="panel-${panel.id}">${panel.title}</h2>
    <dl>${panel.rows.map((row) => html`<div><dt>${row.label}</dt><dd>${fieldValue(row, links)}</dd></div>`)}</dl>
  </section>`;
}

function assetTable(title, id, head, rows, cells) {
  if (!rows.length) return '';
  return html`<section class="card asset-section" aria-labelledby="table-${id}">
    <div class="card-head"><h2 id="table-${id}">${title}</h2><span class="sub">${number(rows.length)}</span></div>
    <div class="table-wrap"><table class="asset-table compact">
      <thead><tr>${head.map((label) => html`<th scope="col">${label}</th>`)}</tr></thead>
      <tbody>${rows.map((row) => html`<tr>${cells(row)}</tr>`)}</tbody>
    </table></div>
  </section>`;
}

// A project record's table (decisions, rules, systems it uses, how-tos, gotchas): its sources after the last cell.
function projectTable(table, links) {
  const classes = { why: 'small', applies_to: 'small', used_for: 'small' };
  return html`<section class="card asset-section" aria-labelledby="table-${table.id}">
    <div class="card-head"><h2 id="table-${table.id}">${table.title}</h2><span class="sub">${number(table.rows.length)}</span></div>
    <div class="table-wrap"><table class="asset-table compact">
      <thead><tr>${table.columns.map((label) => html`<th scope="col">${label}</th>`)}</tr></thead>
      <tbody>${table.rows.map((row) => html`<tr>${row.cells.map((cell, i) => {
        const key = table.keys[i];
        if (key === 'date') return html`<td class="small nowrap">${cell ? shortDay(cell) : ''}</td>`;
        const last = i === row.cells.length - 1;
        return html`<td class="${classes[key] || ''}">${linkAssets(cell, links)}${last ? sourceMarks(row.sources) : ''}</td>`;
      })}</tr>`)}</tbody>
    </table></div>
  </section>`;
}

function assetRelations(title, items) {
  if (!items.length) return '';
  return html`<section class="card inner"><h2>${title}</h2><ul class="plain-list">${items.map((item) => html`<li><a href="${inventoryUrl(item.id)}">${item.name}</a>${item.summary ? html` <span class="faint small">${item.summary}</span>` : ''}</li>`)}</ul></section>`;
}

async function inventoryRecord(id, params, token) {
  const data = await load(token, '/api/inventory/' + encodeURIComponent(id));
  const back = params.get('back');
  const backLink = back && back.startsWith('#/inventory') ? [back, 'Back to the list'] : ['#/inventory', 'Inventory'];
  const field = (key) => data.panels.flatMap((panel) => panel.rows).find((row) => row.key === key);
  const polledIp = (data.monitored || []).flatMap((item) => item.fields).find((row) => row.key === 'ip');
  const ip = field('ip') || polledIp;
  const admin = field('admin_access');
  const ssh = data.access.find((row) => /ssh/i.test(row.method) && /\bssh\b/i.test(row.detail))
    || (admin && admin.command ? { detail: admin.command } : null);
  const web = field('admin_url') || field('web_address');
  const webUrl = web && /^https?:\/\/\S+$/.test(web.value) ? web.value : null;
  setMain(html`<div class="page inventory asset-page">
    <header class="page-head"><div>
      <p class="back"><a href="${backLink[0]}">← ${backLink[1]}</a></p>
      <h1>${data.name} <span class="chip">${data.project ? 'Project' : field('type')?.value || data.shelf_title}</span>${data.site ? html` <span class="chip">${data.site}</span>` : ''}</h1>
      ${data.summary ? html`<p class="lede">${data.summary}</p>` : ''}
      ${data.aliases.length ? html`<p class="faint small">Also called ${listWords(data.aliases, 8)}</p>` : ''}
    </div>
    <div class="btn-row asset-actions">
      ${ip ? html`<button type="button" class="btn small" data-copy="${ip.value.split(/[\s,(]/)[0]}">Copy IP</button>` : ''}
      ${ssh ? html`<button type="button" class="btn small" data-copy="${ssh.detail}">${/^ssh\b/.test(ssh.detail) ? 'Copy SSH' : 'Copy command'}</button>` : ''}
      ${webUrl ? html`<a class="btn small" href="${webUrl}" target="_blank" rel="noopener noreferrer">Open web page</a>` : ''}
    </div></header>
    ${data.only_monitored ? html`<div class="notice info">Only ${data.source || 'a linked source'} ${(data.source || '').includes(' and ') ? 'know' : 'knows'} this ${data.kind === 'device' || data.kind === 'server' ? `${data.kind} so far. When agents work with it, its record fills in, and it is matched by name or address.` : 'so far; KnowItAll2 polls it, and agents find it when they search.'}</div>`
      : data.filled ? '' : data.unsupported ? html`<div class="notice">The memories this record was filled from were replaced or forgotten, so its values are not shown. It is filled in again in the background.</div>`
      : html`<div class="notice">This record has not been filled in yet. It shows what KnowItAll2 can already tell from its names and memories; the rest is filled in the background.</div>`}
    ${data.panels.length ? html`<div class="asset-panels">${data.panels.map((panel) => assetPanel(panel, data.links))}</div>` : ''}
    ${identitySection(data)}
    ${(data.monitored || []).map((item) => monitoredSection(item, data.links))}
    ${(data.tables || []).map((table) => projectTable(table, data.links))}
    ${assetTable('Installed software and services', 'software', ['Name', 'Version', 'Ports', 'Notes'], data.software, (row) => html`
      <td>${linkAssets(row.name, data.links)}${sourceMarks(row.sources)}</td><td>${row.version}</td><td class="mono">${row.port}</td><td class="small">${row.notes}</td>`)}
    ${assetTable('Access', 'access', ['Method', 'How', 'Notes'], data.access, (row) => html`
      <td>${row.method}</td><td><div class="asset-command"><code>${row.detail}</code><button type="button" class="btn small" data-copy="${row.detail}">Copy</button></div></td>
      <td class="small">${row.notes}${sourceMarks(row.sources)}</td>`)}
    <div class="asset-relations">
      ${assetRelations('Runs on (checked)', data.placed_on || [])}
      ${assetRelations('Runs here (checked)', data.placed_here || [])}
      ${assetRelations("Runs here, from agents' notes (not checked)", data.hosts)}
      ${assetRelations('Installed on', data.installed_on)}
    </div>
    ${assetTable('Recent changes', 'changes', ['Date', 'Change'], data.changes, (row) => html`
      <td class="small nowrap">${shortDay(row.date)}</td><td>${linkAssets(row.text, data.links)}${sourceMarks(row.sources)}</td>`)}
    ${data.facts.length ? html`<section class="card asset-section"><div class="card-head"><h2>Good to know</h2></div>
      <ul class="asset-notes">${data.facts.map((row) => html`<li>${linkAssets(row.text, data.links)}${sourceMarks(row.sources)}</li>`)}</ul></section>` : ''}
    ${data.sources.length ? html`<details class="asset-sources" id="asset-sources">
      <summary>Sources (${plural(data.sources.length, 'memory', 'memories')})</summary>
      <ol>${data.sources.map((note) => html`<li id="source-${note.n}" value="${note.n}">
        <a href="#/memories/${note.id}">${note.text || note.id}</a>
        <span class="faint small"> · ${note.date ? readDate(note.date) : ''}${note.verification === 'unverified' ? ' · not checked' : ''}${note.questioned ? ' · in question' : ''}${note.gone ? ' · since replaced' : ''}</span>
      </li>`)}</ol></details>` : ''}
    <p class="faint small">${data.filled_at ? `Filled in ${shortDay(data.filled_at)} from ${plural(data.memories, 'memory', 'memories')}.` : `${plural(data.memories, 'memory', 'memories')} so far.`}
      <a href="#/knowledge/${encodeURIComponent(data.id)}">See them in What it knows</a></p>
  </div>`, token);
  wireAssetPage();
}

function wireAssetPage() {
  main().querySelectorAll('[data-identity]').forEach((button) => button.addEventListener('click', async () => {
    const body = { action: button.dataset.identity, first: button.dataset.first };
    if (button.dataset.second) body.second = button.dataset.second;
    if (button.dataset.others) body.others = button.dataset.others.split(' ').filter(Boolean);
    button.disabled = true;
    try {
      const result = await api('/api/inventory/assert', { method: 'POST', body });
      toast(result.message || 'Recorded.');
      route({ scroll: false });
    } catch (e) {
      button.disabled = false;
      toast(e.message, true);
    }
  }));
  main().querySelectorAll('[data-copy]').forEach((button) => button.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(button.dataset.copy);
      toast('Copied.');
    } catch {
      toast('Copying is not allowed here; select the text instead.', true);
    }
  }));
  // Sources are on the same page: scrolled to here, so the address (and the router) stay as they are.
  main().querySelectorAll('[data-source]').forEach((link) => link.addEventListener('click', (event) => {
    event.preventDefault();
    document.getElementById('asset-sources')?.setAttribute('open', '');
    const target = document.getElementById('source-' + link.dataset.source);
    if (!target) return;
    target.scrollIntoView({ behavior: 'smooth', block: 'center' });
    target.classList.add('flash');
    setTimeout(() => target.classList.remove('flash'), 1600);
  }));
}

VIEWS.inventory = async (args, params, token) => (args[0] ? inventoryRecord(args[0], params, token) : inventoryList(params, token));

/* ---------- The server: every computer, and the shared memory ---------- */

const SERVER_VIEWS = ['home', 'computers', 'inventory', 'knowledge', 'memories'];

function serverNav() {
  const list = document.querySelector('.nav');
  const svg = (path) => raw(`<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true">${path}</svg>`);
  list.innerHTML = part(html`
    <li><a href="#/home" data-view="home">${svg('<path d="M3 11 12 4l9 7v9H3z"/>')}Home</a></li>
    <li><a href="#/computers" data-view="computers">${svg('<rect x="3" y="4" width="18" height="12" rx="2"/><path d="M8 20h8M12 16v4"/>')}Computers</a></li>
    <li><a href="#/inventory" data-view="inventory">${svg('<rect x="3" y="4" width="18" height="6" rx="1"/><rect x="3" y="14" width="18" height="6" rx="1"/><path d="M7 7h.01M7 17h.01"/>')}Inventory</a></li>
    <li><a href="#/knowledge" data-view="knowledge">${svg('<path d="M4 5h7v14H4zM13 5h7v14h-7z"/>')}What it knows</a></li>
    <li><a href="/">${svg('<circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3M4.9 4.9l2.1 2.1M17 17l2.1 2.1M4.9 19.1 7 17M17 7l2.1-2.1"/>')}Server settings</a></li>`);
  document.querySelector('.brand span').textContent = 'KnowItAll2 server';
  document.title = 'KnowItAll2 server';
}

// What a computer is doing, in one line: learning now, idle, off, or not heard from.
function computerState(item) {
  if (!item.learning) return html`<span class="chip">No report yet</span>`;
  return learningState(item.learning, item.waiting);
}

function seenWords(item) {
  if (!item.last_seen_at) return html`<span class="chip">never checked in</span>`;
  return item.active ? html`<span class="chip ok">active</span><span class="muted small">checked in ${timeTag(item.last_seen_at)}</span>`
    : html`<span class="chip">quiet</span><span class="muted small">last checked in ${timeTag(item.last_seen_at)}</span>`;
}

// Whether a computer is up to date, as it last reported (the dashboard).
function updateWords(update) {
  if (update.running) return html`<span class="chip learns">updating now</span>`;
  if (update.request) {
    const status = update.confirm_locally && update.behind
      ? 'waiting for approval on the computer' : 'checks at its next report';
    return html`<span class="chip warn">update requested</span><span class="muted small">${status}</span>`;
  }
  if (!update.reported) return html`<span class="muted small">version ${update.version} · first update is manual</span>`;
  if (!update.installed) return html`<span class="muted small">version ${update.version} · manual updates only</span>`;
  if (update.last && update.last.ok === false && update.behind) return html`<span class="chip bad">its last update did not work</span><span class="muted small">${update.last.detail || ''}</span>`;
  if (update.behind) return html`<span class="chip warn">version ${update.available} available</span><span class="muted small">on ${update.version}</span>`;
  if (update.check_failed) return html`<span class="muted small">could not check for updates</span>`;
  if (!update.checked_at) return html`<span class="muted small">updates not checked yet</span>`;
  return html`<span class="chip ok">up to date</span><span class="muted small">version ${update.version}</span>`;
}

function computerUpdate(item) {
  const update = item?.update;
  if (!update?.version) return '';
  return html`<p class="computer-line">${updateWords(update)}
    ${update.installed && !update.running && !update.request ? html`<button type="button" class="btn small" data-request-update="${item.id}">Update this computer</button>` : ''}
  </p>`;
}

// The server itself, on the dashboard: only a server that has its updater beside it says anything here.
function serverUpdate(update) {
  if (!update) return '';
  const { available, back, last } = update;
  const busy = update.working || update.requested;
  const button = (action, version, label, confirm) => html`<button type="button" class="btn small" data-server-update="${action}" data-version="${version}" data-confirm="${confirm}">${label}</button>`;
  let words;
  if (update.working) words = html`<span class="chip learns">updating now</span><span class="muted small">${update.working.message}</span>`;
  else if (!update.updater) words = html`<span class="chip bad">updater not running</span><span class="muted small">version ${update.version}; it cannot be updated from here until its updater runs again</span>`;
  else if (update.requested) words = html`<span class="chip warn">update requested</span><span class="muted small">it starts within a few seconds</span>`;
  else if (available) words = html`<span class="chip warn">version ${available.version} available</span><span class="muted small">on ${update.version}</span>`;
  else if (update.check_failed) words = html`<span class="muted small">version ${update.version} · could not check for a new version (${update.check_failed})</span>`;
  else if (!update.source.addresses.length) words = html`<span class="chip warn">no update address</span><span class="muted small">version ${update.version}; say below where updates come from</span>`;
  else if (!update.checked_at) words = html`<span class="muted small">version ${update.version} · not checked yet</span>`;
  else words = html`<span class="chip ok">up to date</span><span class="muted small">version ${update.version}, checked ${timeTag(update.checked_at)}</span>`;
  const failed = last && (last.state === 'failed' || last.state === 'rolled_back' || last.state === 'interrupted');
  return html`<div class="card-head"><h2 id="server-update-title">This server</h2><span class="btn-row">
      ${!busy && update.updater && available ? button('install', available.version, 'Update this server') : ''}
      ${!busy && update.source.addresses.length ? button('check', '', 'Check now') : ''}</span></div>
    <p class="computer-line">${words}</p>
    ${last && !busy ? html`<p class="computer-line">${failed ? html`<span class="chip bad">the last update did not work</span>` : ''}<span class="muted small">${last.state === 'interrupted' ? 'It was cut off part-way. You can try again.'
      : last.message || (last.state === 'reverted' ? `Went back to ${last.version}.` : `Updated to ${last.version}.`)}${last.at ? html` · ${timeTag(last.at)}` : ''}</span></p>` : ''}
    ${available && available.notes && !busy ? html`<details class="disclose"><summary>What is new in ${available.version}</summary><div class="details-box server-notes">${available.notes}</div></details>` : ''}
    ${back && !busy && update.updater ? html`<p class="computer-line">${button('rollback', back.version, `Go back to ${back.version}`, back.restores_data
      ? `Go back to version ${back.version}? The shared memory also goes back to how it was just before the update. Computers send again what they still have.`
      : `Go back to version ${back.version}? Everything saved since the update stays.`)}</p>` : ''}
    ${busy ? '' : serverSource(update.source)}`;
}

function serverSource(source) {
  const shown = source.addresses.map((address) => address.replace('https://', ''));
  return html`<details class="disclose" id="server-source-box"><summary>${shown.length ? `Updates come from ${listWords(shown)}` : 'Choose where updates come from'}</summary>
    <form class="details-box" id="server-source">
      <label for="source-address">Address</label>
      <input class="input mt-6 wide" id="source-address" name="address" autocomplete="off" spellcheck="false" maxlength="2000"
        placeholder="${source.own.length ? 'leave empty for the built-in address' : 'https://…'}" value="${source.chosen ? source.addresses.join(', ') : ''}">
      <p class="faint small">An update server, like https://updates.example.com, or a GitHub repository, like https://github.com/owner/repository. More than one: put a comma between them; they are asked in that order.</p>
      <div class="mt-12"><label for="source-key">Key, if the update server asks for one</label>
      <input class="input mt-6 wide" id="source-key" name="key" type="password" autocomplete="off" maxlength="2048"
        placeholder="${source.key ? 'a key is saved; leave empty to keep it' : 'no key'}">
      <p class="faint small">A key stays on this server and is never sent to GitHub. Changing the address forgets the old key.</p>
      ${source.key ? html`<label><input type="checkbox" name="forget"> Forget the saved key</label>` : ''}</div>
      <div class="mt-12"><button type="submit" class="btn small">Save and check</button></div>
    </form></details>`;
}

function updateAllButton(updates) {
  return updates?.requestable ? html`<button type="button" class="btn small" data-request-update="all">Update all computers</button>` : '';
}

function refreshUpdateControls(id, content) {
  const slot = document.getElementById(id);
  const markup = part(content);
  if (slot && !slot.querySelector('button:disabled') && slot.innerHTML !== markup) slot.innerHTML = markup;
}

// The card keeps its open "What is new" and a focused button while nothing about the update changed.
function refreshServerUpdate(update) {
  const slot = document.getElementById('server-update');
  if (!slot || !update || slot.querySelector('button:disabled')) return;
  // An address being typed stays, unless an update starts: the form goes away then.
  if (slot.querySelector('#server-source-box')?.open && !update.working && !update.requested) return;
  const seen = JSON.stringify(update);
  if (slot.dataset.seen === seen) return;
  slot.dataset.seen = seen;
  const notes = () => slot.querySelector('.server-notes')?.closest('details');
  const open = notes()?.open;
  const focused = document.activeElement?.dataset?.serverUpdate;
  slot.innerHTML = part(serverUpdate(update));
  if (open && notes()) notes().open = true;
  if (focused) slot.querySelector(`[data-server-update="${focused}"]`)?.focus({ preventScroll: true });
}

function computerCard(item) {
  const today = item.today;
  // A computer whose app answers opens as its own app; one that does not shows what it last reported.
  const href = item.live ? `/dashboard/computers/${item.id}/` : `#/computers/${item.id}`;
  return html`<a class="card computer-card" href="${href}">
    <div class="card-head"><h2>${item.name}</h2>${item.live ? html`<span class="chip ok">live</span>` : ''}${item.problem ? html`<span class="chip bad">needs attention</span>` : item.needs_you.length ? html`<span class="chip warn">needs you</span>` : ''}</div>
    <p class="computer-line">${seenWords(item)}</p>
    <p class="computer-line">${computerState(item)}</p>
    ${item.update && item.update.version ? html`<p class="computer-line">${updateWords(item.update)}</p>` : ''}
    ${today ? html`<p class="muted small">Today: ${plural(today.chats_read, 'chat')} read, ${plural(today.added, 'new thing')}, ${plural(today.looked_up, 'look-up')} that found something${today.projects.length ? html`; worked in ${listWords(today.projects)}` : ''}.</p>` : ''}
    ${item.latest ? html`<p class="faint small">Latest: ${item.latest.summary} · ${timeTag(item.latest.at)}</p>` : ''}
    <p class="faint small">${listWords(item.agents.map((agent) => agentWord(agent.agent) || agent.name), 4)}${item.versions.length ? ` · version ${item.versions.join(', ')}` : ''}${item.system ? ` · ${item.system}` : ''}</p>
  </a>`;
}

function computersList(computers) {
  if (!computers.length) return html`<p class="muted">No computers are connected yet. Add one on the <a href="/">server settings</a> page.</p>`;
  return html`<div class="computer-grid">${computers.map(computerCard)}</div>`;
}

VIEWS.home = ((localHome) => async (args, params, token) => {
  if (!SERVER) return localHome(args, params, token);
  const data = await load(token, '/api/overview');
  const m = data.memories;
  const active = data.computers.filter((item) => item.active).length;
  const learning = data.computers.filter((item) => item.learning && (item.learning.running || item.learning.now)).length;
  setMain(html`<div class="page">
    ${pageHead(greeting(), 'This is your KnowItAll2 server. Every computer connected to it shares one memory; here you see that memory and what each computer is doing.')}
    <div class="tiles">
      <div class="tile"><div class="big">${number(data.computers.length)}</div><div class="what">${data.computers.length === 1 ? 'computer' : 'computers'} connected, ${number(active)} active in the last 15 minutes</div></div>
      <div class="tile"><div class="big">${number(learning)}</div><div class="what">learning right now</div></div>
      <div class="tile"><div class="big">${number(m.active)}</div><div class="what">things known, in ${plural(m.projects, 'project')} and ${plural(m.systems, 'system')}</div></div>
      <div class="tile"><div class="big">${data.server.last_backup ? timeTag(data.server.last_backup) : 'none yet'}</div><div class="what">last backup of the shared memory</div></div>
    </div>
    ${data.server_update ? html`<section class="card" aria-labelledby="server-update-title" id="server-update">${serverUpdate(data.server_update)}</section>` : ''}
    <section class="card" aria-labelledby="computers-title">
      <div class="card-head"><h2 id="computers-title">Computers</h2><span class="btn-row"><span id="update-all">${updateAllButton(data.updates)}</span><a href="#/computers">All computers</a></span></div>
      <div id="computers">${computersList(data.computers)}</div>
    </section>
  </div>`, token);
  state.refresh = async () => {
    const fresh = await load(token, '/api/overview');
    document.getElementById('computers').innerHTML = part(computersList(fresh.computers));
    refreshUpdateControls('update-all', updateAllButton(fresh.updates));
    refreshServerUpdate(fresh.server_update);
  };
})(VIEWS.home);

VIEWS.computers = async (args, params, token) => {
  if (args[0]) return computerPage(args[0], token);
  const data = await load(token, '/api/computers');
  setMain(html`<div class="page">
    ${pageHead('Computers', 'Each computer connected to this server, and what it last said it was doing. A computer reports every few minutes while it syncs or its app runs.')}
    <p id="update-all">${updateAllButton(data.updates)}</p>
    <div id="computers">${computersList(data.computers)}</div>
  </div>`, token);
  state.refresh = async () => {
    const fresh = await load(token, '/api/computers');
    document.getElementById('computers').innerHTML = part(computersList(fresh.computers));
    refreshUpdateControls('update-all', updateAllButton(fresh.updates));
  };
};

function computerBody(item) {
  const report = item.report;
  const agents = html`<section class="card" aria-labelledby="agents-title">
      <div class="card-head"><h2 id="agents-title">Agents on this computer</h2></div>
      <ul class="conn">${item.agents.map((agent) => html`<li>
        <span>${agent.name}${agent.agent ? html` <span class="muted small">${agentWord(agent.agent)}</span>` : ''}</span>
        <span class="muted small">${agent.version ? `version ${agent.version} · ` : ''}${agent.last_seen_at ? html`checked in ${timeTag(agent.last_seen_at)}` : 'never checked in'}</span>
      </li>`)}</ul>
    </section>`;
  if (!report) {
    return html`${agents}<div class="notice">This computer has not sent a report yet. It sends one with KnowItAll2 0.14.0 or later, during a sync or while its app is open.</div>`;
  }
  // Its "needs you" items lead to pages on that computer, so they are shown without their buttons.
  const health = { ...report.health, items: (report.health.items || []).map((entry) => ({ ...entry, action: entry.action && entry.action.hint ? { hint: entry.action.hint } : null })) };
  return html`
    <p class="muted small">Reported ${timeTag(item.reported_at)}${report.system ? ` · ${report.system}` : ''}${report.version ? ` · KnowItAll2 ${report.version}` : ''}</p>
    <div id="needs-you">${needsYou({ ...report, health })}</div>
    <section class="card flow-card" aria-labelledby="flow-title">
      <div class="card-head"><h2 id="flow-title">Today on ${item.name}</h2><span class="sub">In that computer’s own time zone</span></div>
      <div class="flow">${stages(report)}</div>
    </section>
    <div class="two">
      <section class="card" aria-labelledby="feed-title">
        <div class="card-head"><h2 id="feed-title">What it did lately</h2></div>
        ${report.recent.length ? html`<ul class="feed">${report.recent.map((event) => eventRow(event))}</ul>` : html`<p class="muted">Nothing yet.</p>`}
      </section>
      <div class="stack">
        <section class="card" aria-labelledby="connections-title">
          <div class="card-head"><h2 id="connections-title">Its connections</h2></div>
          ${connections(report, { checkable: false })}
        </section>
        ${agents}
        ${report.problems.length ? html`<section class="card" aria-labelledby="problems-title">
          <div class="card-head"><h2 id="problems-title">Hiccups this week</h2><span class="sub">For troubleshooting; anything that needs a person shows above</span></div>
          <ul class="feed">${report.problems.map(problemRow)}</ul>
        </section>` : ''}
      </div>
    </div>
    <section class="card" aria-labelledby="trend-title">
      <div class="card-head"><h2 id="trend-title">The last 14 days on ${item.name}</h2></div>
      ${chart(report.daily)}
    </section>`;
}

async function computerPage(id, token) {
  const data = await load(token, '/api/computers/' + encodeURIComponent(id));
  const item = data.computer;
  const trace = '/api/computers/' + encodeURIComponent(id) + '/trace';
  setMain(html`<div class="page">
    ${pageHead(item.name, html`${seenWords(item)}`, { back: ['#/computers', 'Computers'] })}
    ${item.live ? html`<p><a class="btn primary" href="/dashboard/computers/${item.id}/">Open its app, live</a></p>` : html`<p class="muted small">Its app is not answering now, so this is what it last reported. When it runs, this computer opens as its own app.</p>`}
    <div id="computer-update">${computerUpdate(item)}</div>
    <div id="computer" class="stack">${computerBody(item)}</div>
    ${traceCard()}
  </div>`, token);
  state.traceSkip = 0;
  bindTrace(token, trace);
  loadTrace(token, trace);
  state.refresh = async () => {
    const fresh = await load(token, '/api/computers/' + encodeURIComponent(id));
    refreshUpdateControls('computer-update', computerUpdate(fresh.computer));
    if (fresh.computer.reported_at !== item.reported_at || fresh.computer.last_seen_at !== item.last_seen_at) {
      Object.assign(item, fresh.computer);
      document.getElementById('computer').innerHTML = part(computerBody(item));
    }
  };
}

/* ---------- Start ---------- */

document.querySelector('.skip').addEventListener('click', (event) => {
  event.preventDefault();
  main().focus();
});

if (SERVER) serverNav();

// One computer's app, seen from the server: the same page, plus its name and the way back to all computers.
async function refreshComputerFrame() {
  try {
    const response = await fetch('/dashboard/api/computers/' + COMPUTER, { cache: 'no-store', headers: { 'X-KnowItAll2-Window': state.window } });
    const data = await response.json();
    if (data.computer) {
      state.computer = data.computer;
      refreshUpdateControls('computer-update', computerUpdate(state.computer));
      document.querySelector('.brand span').textContent = data.computer.name;
      document.title = `${data.computer.name} · KnowItAll2`;
    }
  } catch (e) { /* the page still works */ }
}
if (COMPUTER) document.querySelector('.nav').insertAdjacentHTML('beforebegin', part(html`<p class="computer-back"><a href="/dashboard/#/computers">← All computers</a></p>`));

heartbeat();
route();
