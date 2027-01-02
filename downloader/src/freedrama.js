'use strict';
const { markBrowserProfileActive, markBrowserProfileInactive } = require('./profile-pool');

/**
 * FreeDrama (freedrama.ai) acquisition: BlinkDrama and Melolo titles.
 *
 * Only used for a title whose own source URL is a freedrama.ai show page. The Dramafren
 * providers (ReelShort, DramaBox, GoodShort, NetShort, ReelyGo, ...) never come through here.
 *
 * Site facts this relies on (see also catalogue/app/sources/freedrama.py):
 *   - Show pages are `/{lang}/show/{slug}-{id8}[/{n}]`; `id8` is the first eight hex digits of
 *     the series UUID, which is the real identity.
 *   - Each page embeds its state as SolidStart/seroval `$R[...]` assignments: JavaScript
 *     literals, not JSON. They are read by a small literal parser here, never evaluated.
 *   - `<script type="application/json" id="ssr-state">` says whether the profile is signed in.
 *   - The player streams HLS from BunnyCDN with a signed path token that expires within
 *     minutes, so every episode is downloaded straight after its link is captured.
 *   - A locked episode does not fail loudly: the player may fall back to ANOTHER episode's
 *     stream. So a captured stream is only accepted when it names this exact series UUID and
 *     this exact zero-padded ordinal; anything else stops the run rather than saving the wrong
 *     episode under this episode's name.
 *
 * The browser profile is separate from Dramafren's (CHROME_USER_DATA_DIR, which carries its
 * cf_clearance cookie) and is where a one-time Google sign-in lives. See README.md.
 */

const fs = require('fs');
const path = require('path');

const { parseFreedramaUrl } = require('./discovery');

const FREEDRAMA_ORIGIN = 'https://freedrama.ai';
const DEFAULT_PROFILE_DIR = '/app/.chrome-profile-freedrama';
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const DETAIL_KEYS = ['episodeSeries[', 'series['];

class FreedramaError extends Error {
  /**
   * @param {'login_required'|'locked'|'unavailable'|'challenge'} code
   * @param {string} message - never carries a signed URL
   * @param {object} [extra] - e.g. { episode }
   */
  constructor(code, message, extra = {}) {
    super(message);
    this.name = 'FreedramaError';
    this.code = code;
    this.extra = extra;
  }
}

/**
 * The FreeDrama profile directory. Never Dramafren's: that one holds the cf_clearance cookie,
 * and the two sites must not share (or clobber) each other's browser state.
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {string|undefined}
 */
function freedramaProfileDir(env = process.env) {
  const dramafren = env.CHROME_USER_DATA_DIR ? path.resolve(env.CHROME_USER_DATA_DIR) : null;
  const explicit = env.FREEDRAMA_CHROME_USER_DATA_DIR;
  const chosen = explicit || (dramafren ? DEFAULT_PROFILE_DIR : undefined);
  if (chosen && dramafren && path.resolve(chosen) === dramafren) {
    throw new Error('FREEDRAMA_CHROME_USER_DATA_DIR must not be the Dramafren profile (CHROME_USER_DATA_DIR).');
  }
  return chosen;
}

// --- seroval -------------------------------------------------------------------------------
//
// A port of `parse_seroval` / `hydrated` in catalogue/app/sources/freedrama.py. Reads the
// literal grammar (objects with bare or quoted keys, arrays, strings, numbers, !0/!1, null,
// void 0, `$R[n]=<value>` and `$R[n]` references). Code around it is skipped, never run.

class SerovalError extends Error {}
class Ref { constructor(index) { this.index = index; } }

const R_SLOT = /\$R\[(\d+)\]/y;
const IDENT = /[A-Za-z_$][A-Za-z0-9_$]*/y;
const NUMBER = /-?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?/y;
const SIMPLE_ESCAPES = { n: '\n', t: '\t', r: '\r', b: '\b', f: '\f', v: '\v', 0: '\0', '\n': '' };

function sticky(re, text, pos) {
  re.lastIndex = pos;
  return re.exec(text);
}

class Reader {
  constructor(text, table) { this.text = text; this.table = table; }

  ws(pos) {
    while (pos < this.text.length && /\s/.test(this.text[pos])) pos++;
    return pos;
  }

  value(pos) {
    const text = this.text;
    pos = this.ws(pos);
    if (pos >= text.length) throw new SerovalError('end of input');
    const ch = text[pos];
    if (ch === '{') return this.obj(pos);
    if (ch === '[') return this.arr(pos);
    if (ch === '"' || ch === "'") return this.string(pos);
    if (ch === '$') {
      const slot = sticky(R_SLOT, text, pos);
      if (!slot) throw new SerovalError('unexpected $');
      const index = Number(slot[1]);
      const end = pos + slot[0].length;
      const after = this.ws(end);
      if (text[after] === '=' && text[after + 1] !== '=') {
        const [value, next] = this.value(after + 1);
        this.table.set(index, value);
        return [value, next];
      }
      if (text[after] === '(' || text[after] === '.') throw new SerovalError('code, not data');
      return [new Ref(index), end];
    }
    if (text.startsWith('!0', pos)) return [true, pos + 2];
    if (text.startsWith('!1', pos)) return [false, pos + 2];
    for (const [word, literal] of [['null', null], ['void 0', null], ['undefined', null], ['true', true], ['false', false]]) {
      if (text.startsWith(word, pos) && !/[A-Za-z0-9_$]/.test(text[pos + word.length] || '')) return [literal, pos + word.length];
    }
    if (text.startsWith('new Date(', pos)) {
      const [inner, end] = this.string(this.ws(pos + 9));
      const close = this.ws(end);
      if (text[close] !== ')') throw new SerovalError('unterminated new Date(');
      return [inner, close + 1];
    }
    const number = sticky(NUMBER, text, pos);
    if (number && number[0]) return [Number(number[0]), pos + number[0].length];
    throw new SerovalError('unexpected token');
  }

  obj(pos) {
    const text = this.text;
    const out = {};
    pos = this.ws(pos + 1);
    if (text[pos] === '}') return [out, pos + 1];
    for (;;) {
      pos = this.ws(pos);
      let key;
      if (text[pos] === '"' || text[pos] === "'") {
        [key, pos] = this.string(pos);
      } else {
        const ident = sticky(IDENT, text, pos) || sticky(NUMBER, text, pos);
        if (!ident || !ident[0]) throw new SerovalError('bad key');
        key = ident[0];
        pos += ident[0].length;
      }
      pos = this.ws(pos);
      if (text[pos] !== ':') throw new SerovalError('expected :');
      let value;
      [value, pos] = this.value(pos + 1);
      // Never let page data reach the prototype chain.
      if (key !== '__proto__') out[key] = value;
      pos = this.ws(pos);
      if (text[pos] === ',') { pos++; continue; }
      if (text[pos] === '}') return [out, pos + 1];
      throw new SerovalError('expected , or }');
    }
  }

  arr(pos) {
    const text = this.text;
    const out = [];
    pos = this.ws(pos + 1);
    if (text[pos] === ']') return [out, pos + 1];
    for (;;) {
      pos = this.ws(pos);
      if (text[pos] === ',') { out.push(null); pos++; continue; }
      if (text[pos] === ']') return [out, pos + 1];
      let item;
      [item, pos] = this.value(pos);
      out.push(item);
      pos = this.ws(pos);
      if (text[pos] === ',') {
        pos++;
        const next = this.ws(pos);
        if (text[next] === ']') return [out, next + 1];
        continue;
      }
      if (text[pos] === ']') return [out, pos + 1];
      throw new SerovalError('expected , or ]');
    }
  }

  string(pos) {
    const text = this.text;
    const quote = text[pos];
    let out = '';
    let i = pos + 1;
    while (i < text.length) {
      const ch = text[i];
      if (ch === quote) return [out, i + 1];
      if (ch !== '\\') { out += ch; i++; continue; }
      i++;
      if (i >= text.length) break;
      const esc = text[i];
      if (esc === 'x') {
        out += String.fromCharCode(hex(text, i + 1, 2));
        i += 3;
      } else if (esc === 'u') {
        if (text[i + 1] === '{') {
          const close = text.indexOf('}', i + 2);
          if (close < 0) throw new SerovalError('unterminated \\u{');
          out += String.fromCodePoint(hex(text, i + 2, close - i - 2));
          i = close + 1;
        } else {
          // UTF-16 code units; a surrogate pair recombines on its own.
          out += String.fromCharCode(hex(text, i + 1, 4));
          i += 5;
        }
      } else {
        out += Object.prototype.hasOwnProperty.call(SIMPLE_ESCAPES, esc) ? SIMPLE_ESCAPES[esc] : esc;
        i++;
      }
    }
    throw new SerovalError('unterminated string');
  }
}

function hex(text, start, length) {
  const digits = text.slice(start, start + length);
  if (!length || digits.length !== length || !/^[0-9a-fA-F]+$/.test(digits)) throw new SerovalError('bad escape');
  return parseInt(digits, 16);
}

function skipString(text, pos) {
  const quote = text[pos];
  let i = pos + 1;
  while (i < text.length) {
    if (text[i] === '\\') { i += 2; continue; }
    if (text[i] === quote) return i + 1;
    i++;
  }
  return text.length;
}

/** Replaces every Ref with the object it names, in place, so shared objects stay shared. */
function resolveRefs(table) {
  const target = ref => {
    const seen = new Set();
    let value = ref;
    while (value instanceof Ref) {
      if (seen.has(value.index)) return null;
      seen.add(value.index);
      value = table.has(value.index) ? table.get(value.index) : null;
    }
    return value;
  };
  for (const [index, value] of table) if (value instanceof Ref) table.set(index, target(value));
  const stack = [...table.values()].filter(v => v && typeof v === 'object');
  const visited = new Set();
  while (stack.length) {
    const node = stack.pop();
    if (visited.has(node)) continue;
    visited.add(node);
    for (const key of Object.keys(node)) {
      let value = node[key];
      if (value instanceof Ref) { value = target(value); node[key] = value; }
      if (value && typeof value === 'object' && !visited.has(value)) stack.push(value);
    }
  }
}

/**
 * The `$R` table a seroval script builds, references resolved.
 * @param {string} script
 * @returns {Map<number, unknown>}
 */
function parseSeroval(script) {
  const table = new Map();
  const reader = new Reader(script, table);
  let pos = 0;
  while (pos < script.length) {
    const ch = script[pos];
    if (ch === '"' || ch === "'" || ch === '`') { pos = skipString(script, pos); continue; }
    if (ch === '$' && script.startsWith('$R[', pos)) {
      const slot = sticky(R_SLOT, script, pos);
      if (slot) {
        const after = reader.ws(pos + slot[0].length);
        if (script[after] === '=' && script[after + 1] !== '=') {
          try {
            const [value, next] = reader.value(after + 1);
            table.set(Number(slot[1]), value);
            pos = next;
          } catch {
            pos = after + 1;
          }
          continue;
        }
        pos += slot[0].length;
        continue;
      }
    }
    pos++;
  }
  resolveRefs(table);
  return table;
}

const HYDRATION = /_\$HY\.r\[("(?:[^"\\]|\\.)*")\]\s*=\s*\$R\[\d+\]\s*=\s*\(\s*\$R\[(\d+)\]\s*=/g;
const RESOLVE_CALL = /\(\s*\$R\[(\d+)\]\s*,\s*\$R\[(\d+)\]/g;

/**
 * Extract inline `<script>` blocks without relying on an HTML tag regex,
 * handling end tags with trailing whitespace such as `</script >`.
 * @param {string} html
 * @returns {Array<{attrs: string, body: string}>}
 */
function asciiEqualAt(text, pos, lowerTarget) {
  if (pos + lowerTarget.length > text.length) return false;
  for (let i = 0; i < lowerTarget.length; i++) {
    let code = text.charCodeAt(pos + i);
    if (code >= 65 && code <= 90) code += 32;
    if (code !== lowerTarget.charCodeAt(i)) return false;
  }
  return true;
}

function extractScripts(html) {
  const text = String(html || '');
  const blocks = [];
  let cursor = 0;
  while (cursor < text.length) {
    const start = text.indexOf('<', cursor);
    if (start === -1) break;
    if (!asciiEqualAt(text, start + 1, 'script')) {
      cursor = start + 1;
      continue;
    }
    const afterTag = text[start + 7];
    if (afterTag !== undefined && !/[\s>/]/.test(afterTag)) {
      cursor = start + 7;
      continue;
    }
    const openEnd = text.indexOf('>', start + 7);
    if (openEnd === -1) break;
    let searchFrom = openEnd + 1;
    let closeStart = -1;
    let closeEnd = -1;
    while (searchFrom < text.length) {
      const idx = text.indexOf('</', searchFrom);
      if (idx === -1) break;
      if (!asciiEqualAt(text, idx + 2, 'script')) {
        searchFrom = idx + 2;
        continue;
      }
      let k = idx + 8;
      while (k < text.length && (text[k] === ' ' || text[k] === '\t' || text[k] === '\r' || text[k] === '\n' || text[k] === '\f')) k++;
      if (text[k] === '>') {
        closeStart = idx;
        closeEnd = k + 1;
        break;
      }
      searchFrom = idx + 8;
    }
    if (closeStart === -1) break;
    blocks.push({
      attrs: text.slice(start + 7, openEnd),
      body: text.slice(openEnd + 1, closeStart)
    });
    cursor = closeEnd;
  }
  return blocks;
}
/**
 * Each SolidStart query on the page, by key, with its resolved result.
 * @param {string} html
 * @returns {Map<string, unknown>}
 */
function hydratedQueries(html) {
  const script = extractScripts(html).map(s => s.body).filter(s => s.includes('$R[')).join('\n;');
  const out = new Map();
  if (!script) return out;
  const table = parseSeroval(script);
  const deferreds = new Map();
  for (const match of script.matchAll(HYDRATION)) {
    try { deferreds.set(Number(match[2]), JSON.parse(match[1])); } catch { /* not a key */ }
  }
  for (const match of script.matchAll(RESOLVE_CALL)) {
    const key = deferreds.get(Number(match[1]));
    const slot = Number(match[2]);
    if (key !== undefined && !out.has(key) && table.has(slot)) out.set(key, table.get(slot));
  }
  return out;
}

// --- page data -----------------------------------------------------------------------------

/**
 * Signed-in state from `<script type="application/json" id="ssr-state">`. Only the facts the
 * acquisition needs are returned; the account's name and avatar are never read out.
 * @param {string} html
 * @returns {{signedIn: boolean, providers: string[]}|null}
 */
function parseSsrState(html) {
  for (const block of extractScripts(html)) {
    const attrs = block.attrs;
    if (!/\bid\s*=\s*["']ssr-state["']/i.test(attrs)) continue;
    if (!/\btype\s*=\s*["']application\/json["']/i.test(attrs)) continue;
    let state;
    try { state = JSON.parse(block.body); } catch { return null; }
    const identity = state && state.session && state.session.identity;
    if (!identity || typeof identity !== 'object') return null;
    return {
      signedIn: identity.signedIn === true,
      providers: Array.isArray(identity.providers) ? identity.providers.filter(p => typeof p === 'string') : []
    };
  }
  return null;
}

function positiveInt(value) {
  return Number.isInteger(value) && value > 0 ? value : null;
}

/**
 * The series a watch page describes: `{id, title, episodeCount, path, provider, episodes}`.
 * When `id8` is given, only a payload whose series UUID starts with it is accepted, so a page
 * that redirected to, or embeds, another title is never read as this one.
 * @param {string} html
 * @param {{id8?: string}} [options]
 * @returns {object|null}
 */
function parseFreedramaPage(html, options = {}) {
  const wanted = options.id8 ? String(options.id8).toLowerCase() : null;
  for (const [key, payload] of hydratedQueries(html)) {
    if (!DETAIL_KEYS.some(prefix => key.startsWith(prefix))) continue;
    if (!payload || typeof payload !== 'object' || !payload.series || typeof payload.series !== 'object') continue;
    const series = payload.series;
    const id = typeof series.id === 'string' ? series.id.toLowerCase() : '';
    if (!UUID.test(id) || (wanted && !id.startsWith(wanted))) continue;
    const provider = payload.provider && typeof payload.provider === 'object' ? payload.provider : {};
    const episodes = (Array.isArray(payload.episodes) ? payload.episodes : [])
      .filter(e => e && typeof e === 'object' && positiveInt(e.ordinal))
      .map(e => ({
        id: typeof e.id === 'string' ? e.id : null,
        ordinal: e.ordinal,
        durationS: typeof e.durationS === 'number' ? e.durationS : null,
        lock: typeof e.lock === 'string' ? e.lock : null
      }))
      .sort((a, b) => a.ordinal - b.ordinal);
    return {
      id,
      title: typeof series.title === 'string' ? series.title.trim() : '',
      episodeCount: positiveInt(series.episodeCount) || episodes.length,
      path: typeof series.path === 'string' ? series.path : null,
      slug: typeof series.slug === 'string' ? series.slug : null,
      freeEpisodes: Number.isInteger(series.freeEpisodes) ? series.freeEpisodes : null,
      provider: {
        slug: typeof provider.slug === 'string' ? provider.slug : null,
        name: typeof provider.name === 'string' ? provider.name : null
      },
      episodes
    };
  }
  return null;
}

// --- streams -------------------------------------------------------------------------------

const STREAM_HOSTS = new Set(['cdn.freedrama.ai', 'cdn.shortvideocdn.com']);
// Anchored at the end, so a token segment earlier in the path cannot stand in for the real one.
const STREAM_PATH = /\/media\/series\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/episodes\/(\d{4})\/video\/([A-Za-z0-9-]{1,16})\/(\d{3,4})p?\/index\.m3u8$/;

/**
 * Reads any FreeDrama HLS rendition URL.
 * @param {string} raw
 * @returns {{url: string, seriesUuid: string, ordinal: number, lang: string, height: number}|null}
 */
function parseFreedramaStreamUrl(raw) {
  let url;
  try { url = new URL(String(raw)); } catch { return null; }
  if (url.protocol !== 'https:' || !STREAM_HOSTS.has(url.hostname) || url.username || url.password) return null;
  const found = STREAM_PATH.exec(url.pathname);
  if (!found) return null;
  return { url: url.href, seriesUuid: found[1], ordinal: Number(found[2]), lang: found[3], height: Number(found[4]) };
}

/** The primary language subtag of a locale (`en-US` -> `en`), lowercased; '' when absent. */
function primaryLanguage(tag) {
  return String(tag || '').split(/[-_]/)[0].toLowerCase();
}

/**
 * Accepts a rendition only for this exact series UUID AND this exact episode (`/episodes/0007/`)
 * AND, when `lang` is given, the same primary language as the requested show URL
 * (`en` matches `/video/en/` and `/video/en-US/`; `es` matches `es-ES` and `es-419`). A dubbed
 * or subtitled rendition in another language is never saved as this language variant.
 * @param {string} raw
 * @param {string} seriesUuid
 * @param {number} ordinal
 * @param {string} [lang] - the show URL's locale, e.g. `en` or `pt-br`
 * @returns {{url: string, seriesUuid: string, ordinal: number, lang: string, height: number}|null}
 */
function matchFreedramaStreamUrl(raw, seriesUuid, ordinal, lang) {
  const stream = parseFreedramaStreamUrl(raw);
  if (!stream || !positiveInt(ordinal) || ordinal > 9999) return null;
  if (stream.seriesUuid !== String(seriesUuid || '').toLowerCase()) return null;
  if (lang && stream.lang && primaryLanguage(stream.lang) !== primaryLanguage(lang)) return null;
  if (!new URL(stream.url).pathname.includes(`/episodes/${String(ordinal).padStart(4, '0')}/`)) return null;
  return stream.ordinal === ordinal ? stream : null;
}

/** The tallest rendition among already-verified candidates. */
function pickBestRendition(candidates) {
  return [...(candidates || [])].filter(Boolean).sort((a, b) => (b.height || 0) - (a.height || 0))[0] || null;
}

function sleep(ms, signal) {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new Error('Cancelled.'));
    const onAbort = () => { clearTimeout(timer); reject(new Error('Cancelled.')); };
    // The listener goes when the timer fires too, or a long run piles them up on the job signal.
    const timer = setTimeout(() => { signal?.removeEventListener?.('abort', onAbort); resolve(); }, ms);
    signal?.addEventListener?.('abort', onAbort, { once: true });
  });
}

/**
 * Runs `work` while emitting `beat()` every `intervalMs`, so a slow navigation or capture keeps
 * the SSE stream to the backend alive (its read timeout is 60 s). Always cleared afterwards.
 */
async function withHeartbeat(work, beat, intervalMs) {
  const timer = intervalMs > 0 ? setInterval(() => { try { beat(); } catch { /* never fatal */ } }, intervalMs) : null;
  timer?.unref?.();
  try {
    return await work();
  } finally {
    if (timer) clearInterval(timer);
  }
}

function isFreedramaHost(raw) {
  try {
    const host = new URL(raw).hostname;
    return host === 'freedrama.ai' || host.endsWith('.freedrama.ai');
  } catch { return false; }
}

/** A 403 carrying `{"code":"check_required"}` is FreeDrama's Turnstile gate. */
async function isCheckRequired(response) {
  try {
    if (response.status() !== 403 || !isFreedramaHost(response.url())) return false;
    const body = JSON.parse(await response.text());
    return Boolean(body && body.code === 'check_required');
  } catch { return false; }
}

/**
 * Watches the network while one episode page loads. Listeners are attached before navigation.
 * @returns {{matches: Array, foreign: Array, challenged: () => boolean, stop: function}}
 */
function watchEpisodeStreams(page, seriesUuid, ordinal, lang) {
  const matches = [];
  const foreign = [];
  let challenged = false;
  const consider = raw => {
    const match = matchFreedramaStreamUrl(raw, seriesUuid, ordinal, lang);
    if (match) { if (!matches.some(m => m.url === match.url)) matches.push({ ...match, at: Date.now() }); return; }
    const other = parseFreedramaStreamUrl(raw);
    // This episode in another language is not a fallback to another episode; just not ours.
    if (other && other.seriesUuid === seriesUuid && other.ordinal === ordinal) return;
    if (other) foreign.push({ ordinal: other.ordinal, sameSeries: other.seriesUuid === seriesUuid, at: Date.now() });
  };
  const onRequest = request => { try { consider(request.url()); } catch { /* ignore */ } };
  const onResponse = response => {
    try { consider(response.url()); } catch { /* ignore */ }
    isCheckRequired(response).then(hit => { if (hit) challenged = true; }, () => {});
  };
  page.on('request', onRequest);
  page.on('response', onResponse);
  return {
    matches,
    foreign,
    challenged: () => challenged,
    stop() { page.off('request', onRequest); page.off('response', onResponse); }
  };
}

/**
 * Opens one episode page and returns its verified stream, or throws a FreedramaError.
 * Never returns a stream for any other episode.
 */
async function captureEpisodeStream(page, { url, seriesUuid, ordinal, lang, signedIn, free, signal, timing = {} }) {
  const {
    streamTimeoutMs = 45000,
    settleMs = 2500,
    fallbackGraceMs = 8000,
    pollMs = 250,
    navigationTimeoutMs = 60000
  } = timing;
  const watch = watchEpisodeStreams(page, seriesUuid, ordinal, lang);
  try {
    const response = await page.goto(url, { waitUntil: 'domcontentloaded', timeout: navigationTimeoutMs });
    if (response && typeof response.status === 'function') {
      if (await isCheckRequired(response)) {
        throw new FreedramaError('challenge', `FreeDrama asked for a browser check on episode ${ordinal}.`, { episode: ordinal });
      }
      if (response.status() >= 400) throw new Error(`FreeDrama episode page returned HTTP ${response.status()}`);
    }
    // Muted autoplay is allowed, but nudge the player in case it waits for a gesture.
    await Promise.resolve(page.evaluate(() => {
      const video = document.querySelector('video');
      if (video) { video.muted = true; const p = video.play(); if (p && p.catch) p.catch(() => {}); }
    })).catch(() => {});

    const started = Date.now();
    for (;;) {
      if (signal?.aborted) throw new Error('Cancelled.');
      if (watch.challenged()) {
        throw new FreedramaError('challenge', `FreeDrama asked for a browser check on episode ${ordinal}.`, { episode: ordinal });
      }
      const now = Date.now();
      if (watch.matches.length && now - watch.matches[0].at >= settleMs) break;
      const fellBack = watch.foreign.find(f => f.sameSeries);
      if (!watch.matches.length && fellBack && now - fellBack.at >= fallbackGraceMs) {
        // The player is playing another episode of this series instead: the classic paywall
        // fallback. Saving it would file the wrong video under this episode's name.
        throw new FreedramaError(signedIn ? 'locked' : 'login_required',
          `FreeDrama played episode ${fellBack.ordinal} instead of episode ${ordinal}; `
          + (signedIn ? 'the episode is locked for this account.' : 'a signed-in account is required.'),
          { episode: ordinal });
      }
      if (now - started >= streamTimeoutMs) {
        if (watch.matches.length) break;
        if (signedIn || free) {
          throw new FreedramaError('unavailable', `FreeDrama did not start playback for episode ${ordinal}.`, { episode: ordinal });
        }
        throw new FreedramaError('login_required', `FreeDrama did not play episode ${ordinal} while signed out.`, { episode: ordinal });
      }
      await sleep(pollMs, signal);
    }
    return pickBestRendition(watch.matches);
  } finally {
    watch.stop();
  }
}

// --- browser -------------------------------------------------------------------------------

/**
 * Launches Chrome with the same Xvfb / executable / lock-clearing rules as extractor.js, but
 * on the FreeDrama profile.
 */
async function launchFreedramaBrowser({ userDataDir, headless, onProgress }) {
  const { connect } = require('puppeteer-real-browser');
  const extractor = require('./extractor');
  const chromePath = extractor.getChromeExecutablePath();
  const manageXvfb = process.platform === 'linux' && !process.env.DISPLAY;
  const connectOptions = {
    headless: headless ? 'new' : false,
    turnstile: true,
    disableXvfb: !manageXvfb,
    args: [
      '--disable-blink-features=AutomationControlled',
      '--window-size=1920,1080',
      '--mute-audio',
      '--autoplay-policy=no-user-gesture-required',
      ...(process.platform === 'linux' ? ['--disable-gpu'] : [])
    ],
    customConfig: {}
  };
  if (chromePath) connectOptions.customConfig.chromePath = chromePath;
  let activeDir = null;
  if (userDataDir) {
    fs.mkdirSync(userDataDir, { recursive: true });
    await extractor.killStaleProfileChrome(userDataDir);
    extractor.clearProfileLocks(userDataDir);
    connectOptions.customConfig.userDataDir = userDataDir;
    activeDir = userDataDir;
    markBrowserProfileActive(activeDir);
  }
  try {
    return await connect(connectOptions);
  } catch (err) {
    if (activeDir) {
      markBrowserProfileInactive(activeDir);
      await extractor.killStaleProfileChrome(activeDir);
    }
    if (!connectOptions.customConfig.userDataDir) throw err;
    // Same recovery as extractor.js. A throwaway profile is signed out, so locked episodes
    // then stop with login_required instead of silently succeeding.
    onProgress({ stage: 'profile_reset', message: `Chrome could not use the FreeDrama profile (${err.message}). Retrying signed out with a fresh one...` });
    delete connectOptions.customConfig.userDataDir;
    return connect(connectOptions);
  }
}

async function requestContextFor(page, browser) {
  let cookies = [];
  try {
    cookies = typeof browser.cookies === 'function' ? await browser.cookies() : await page.cookies();
  } catch { cookies = []; }
  const userAgent = await Promise.resolve(page.evaluate(() => navigator.userAgent)).catch(() => undefined);
  return {
    userAgent,
    acceptLanguage: 'en-US,en;q=0.9',
    referer: `${FREEDRAMA_ORIGIN}/`,
    origin: FREEDRAMA_ORIGIN,
    // Only FreeDrama's own cookies travel with the downloads; the profile also holds Google's.
    cookies: (cookies || [])
      .filter(c => c && typeof c.domain === 'string' && /(^|\.)freedrama\.ai$/.test(c.domain.replace(/^\./, '')))
      .map(c => ({ name: c.name, value: c.value, domain: c.domain, path: c.path, secure: c.secure }))
  };
}

// --- acquisition ---------------------------------------------------------------------------

/**
 * Downloads a FreeDrama series, one verified episode at a time.
 * @param {string} url - a freedrama.ai show URL
 * @param {object} [options]
 * @returns {Promise<{cleanTitle: string, downloadedCount: number, failedCount: number, total: number, episodesTotal: number, signedIn: boolean, route: 'freedrama'}>}
 */
async function acquireFreedramaSeries(url, options = {}) {
  const parsed = parseFreedramaUrl(url);
  if (!parsed) throw new Error('Use an HTTPS freedrama.ai show URL.');
  const {
    baseDir,
    signal,
    onProgress = () => {},
    episodes: requested,
    maxEpisodes = Number(process.env.MAX_EPISODES) || 0,
    headless = process.env.HEADLESS === '1',
    concurrency = 1,
    force = false,
    timing = {},
    navigationTimeoutMs = Number(process.env.NAVIGATION_TIMEOUT_MS) || 60000,
    heartbeatMs = 15000
  } = options;
  const userDataDir = 'userDataDir' in options ? options.userDataDir : freedramaProfileDir();
  const launch = options.launch || (() => launchFreedramaBrowser({ userDataDir, headless, onProgress }));
  const download = options.download || require('./downloader').downloadDramaEpisodes;
  const wanted = Array.isArray(requested) ? [...new Set(requested.map(Number).filter(n => positiveInt(n)))].sort((a, b) => a - b) : null;
  const abortIfCancelled = () => { if (signal?.aborted) throw new Error('Cancelled.'); };
  const episodeUrl = (showPath, n) => `${FREEDRAMA_ORIGIN}/${parsed.lang}${showPath}/${n}`;

  onProgress({ stage: 'browser_start', message: 'Launching browser for FreeDrama...' });
  const { page, browser } = await launch();
  try {
    if (typeof page.setDefaultNavigationTimeout === 'function') page.setDefaultNavigationTimeout(navigationTimeoutMs);
    abortIfCancelled();

    // One page load reads the series, its episode locks and whether the profile is signed in.
    const first = wanted && wanted.length ? wanted[0] : (parsed.episode || 1);
    const reading = { stage: 'metadata', message: 'Reading FreeDrama series metadata...' };
    onProgress(reading);
    const response = await withHeartbeat(
      () => page.goto(episodeUrl(`/show/${parsed.slug}-${parsed.id8}`, first), { waitUntil: 'domcontentloaded', timeout: navigationTimeoutMs }),
      () => onProgress({ ...reading, heartbeat: true }),
      heartbeatMs
    );
    if (response && typeof response.status === 'function') {
      if (await isCheckRequired(response)) throw new FreedramaError('challenge', 'FreeDrama asked for a browser check.');
      if (response.status() >= 400) throw new Error(`FreeDrama show page returned HTTP ${response.status()}`);
    }
    let html = '';
    if (response && typeof response.text === 'function') {
      try { html = await response.text(); } catch { /* fall back to DOM */ }
    }
    if (!html || !html.includes('$R[')) {
      html = await page.content();
    }
    const series = parseFreedramaPage(html, { id8: parsed.id8 });
    if (!series || !series.episodes.length) throw new Error('FreeDrama page did not expose the episode list.');
    const session = parseSsrState(html);
    const signedIn = Boolean(session && session.signedIn);
    onProgress({ stage: 'freedrama_session', signedIn, provider: series.provider.slug,
      message: signedIn ? 'FreeDrama profile is signed in.' : 'FreeDrama profile is signed out; only free episodes are reachable.' });

    const showPath = series.path && new RegExp(`^/show/[a-z0-9]+(?:-[a-z0-9]+)*-${parsed.id8}$`).test(series.path)
      ? series.path : `/show/${parsed.slug}-${parsed.id8}`;
    const byOrdinal = new Map(series.episodes.map(e => [e.ordinal, e]));
    let plan = wanted ? wanted.filter(n => byOrdinal.has(n)).map(n => byOrdinal.get(n)) : series.episodes;
    const missingRequested = wanted ? wanted.filter(n => !byOrdinal.has(n)).length : 0;
    if (maxEpisodes > 0) plan = plan.slice(0, maxEpisodes);
    if (!wanted && !(maxEpisodes > 0)) {
      // A full-series run must not report success on a truncated episode list.
      const listed = new Set(series.episodes.map(e => e.ordinal));
      const absent = [];
      for (let n = 1; n <= series.episodeCount; n++) if (!listed.has(n)) absent.push(n);
      if (absent.length) {
        throw new FreedramaError('unavailable',
          `FreeDrama lists ${series.episodes.length} usable episodes of ${series.episodeCount} advertised `
          + `(missing ${absent.slice(0, 10).join(', ')}${absent.length > 10 ? ', ...' : ''}).`,
          { episode: absent[0] });
      }
    }
    const total = plan.length;
    const width = Math.max(2, String(Math.max(series.episodeCount, ...series.episodes.map(e => e.ordinal))).length);
    const canonical = `${FREEDRAMA_ORIGIN}/${parsed.lang}${showPath}`;

    let downloadedCount = 0;
    let failedCount = missingRequested;
    let cleanTitle = null;
    const manifest = [];

    for (const [index, episode] of plan.entries()) {
      abortIfCancelled();
      const n = episode.ordinal;
      const free = episode.lock === 'free';
      if (!free && !signedIn) {
        throw new FreedramaError('login_required', `FreeDrama episode ${n} is locked and the profile is signed out.`, { episode: n });
      }
      const resolving = { stage: 'resolving', episode: n, total, completed: index,
        message: `[${index + 1}/${total}] Resolving FreeDrama episode ${n}...` };
      onProgress(resolving);
      const stream = await withHeartbeat(
        () => captureEpisodeStream(page, {
          url: episodeUrl(showPath, n), seriesUuid: series.id, ordinal: n, lang: parsed.lang, signedIn, free, signal,
          timing: { navigationTimeoutMs, ...timing }
        }),
        () => onProgress({ ...resolving, heartbeat: true }),
        heartbeatMs
      );
      // Download at once: the signed CDN path expires within minutes.
      const context = await requestContextFor(page, browser);
      const item = { episode: n, uri: stream.url };
      manifest.push(item);
      const before = index;
      const summary = await download(
        { dramaTitle: series.title || `FreeDrama ${parsed.id8}`, episodes: [item], requestContext: context,
          sourceUrl: canonical, strategy: 'freedrama', totalEpisodes: series.episodeCount },
        {
          baseDir, signal, force, concurrency,
          manifestEpisodes: manifest,
          sourceUrl: canonical,
          strategy: 'freedrama',
          totalEpisodes: series.episodeCount,
          episodeNumberWidth: width,
          onProgress: event => {
            // Each call covers one episode; report series-wide counts, and hold back the
            // per-call all_done so only the run's own end announces completion.
            if (event.stage === 'all_done' || event.stage === 'start') return;
            onProgress({ ...event, total, completed: before + (Number(event.completed) || 0) });
          }
        }
      );
      downloadedCount += Number(summary.downloadedCount) || 0;
      failedCount += Number(summary.failedCount) || 0;
      cleanTitle = summary.cleanTitle || cleanTitle;
    }

    if (!cleanTitle) cleanTitle = require('./downloader').sanitizeTitle(series.title || `FreeDrama ${parsed.id8}`);
    const result = { cleanTitle, downloadedCount, failedCount, total, episodesTotal: series.episodeCount,
      signedIn, route: 'freedrama', provider: series.provider.slug };
    onProgress({ stage: 'all_done', total, completed: downloadedCount, failed: failedCount,
      message: `FreeDrama: ${downloadedCount}/${total} episodes downloaded${failedCount ? `, ${failedCount} failed` : ''}.` });
    return result;
  } finally {
    await Promise.resolve(browser && browser.close && browser.close()).catch(() => {});
    if (userDataDir) markBrowserProfileInactive(userDataDir);
  }
}

/**
 * Opens the FreeDrama home page on the FreeDrama profile and reports whether it is signed in.
 * Used by scripts/freedrama-login.sh to verify a login; performs no sign-in itself.
 */
async function checkFreedramaSession(options = {}) {
  const userDataDir = 'userDataDir' in options ? options.userDataDir : freedramaProfileDir();
  const onProgress = options.onProgress || (() => {});
  const launch = options.launch || (() => launchFreedramaBrowser({ userDataDir, headless: options.headless, onProgress }));
  const { page, browser } = await launch();
  try {
    await page.goto(`${FREEDRAMA_ORIGIN}/en`, { waitUntil: 'domcontentloaded', timeout: 60000 });
    const state = parseSsrState(await page.content());
    return { signedIn: Boolean(state && state.signedIn), providers: state ? state.providers : [], profile: userDataDir || null };
  } finally {
    await Promise.resolve(browser && browser.close && browser.close()).catch(() => {});
    if (userDataDir) markBrowserProfileInactive(userDataDir);
  }
}

module.exports = {
  FreedramaError,
  DEFAULT_PROFILE_DIR,
  freedramaProfileDir,
  parseSeroval,
  hydratedQueries,
  parseSsrState,
  parseFreedramaPage,
  parseFreedramaStreamUrl,
  matchFreedramaStreamUrl,
  pickBestRendition,
  captureEpisodeStream,
  acquireFreedramaSeries,
  checkFreedramaSession
};
