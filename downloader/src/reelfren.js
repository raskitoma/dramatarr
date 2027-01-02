'use strict';

/**
 * ReelFren (reelfren.net) direct discovery and acquisition.
 *
 * Site structure (measured 2027-01-02):
 *   - Next.js App Router behind Cloudflare (cleared via FlareSolverr when FLARESOLVERR_URL is set).
 *   - Drama pages (/drama/{provider}/{id}[-{slug}]?lang={lang}) embed the full episode list
 *     in the RSC flight ("detail":{id, provider, title, episodes, videos:[...]}), bypassing the
 *     paginated Episode Matrix dropdown in the DOM.
 *   - Watch pages request episode streams from https://api.reelfren.net/api/video?provider=...&id=...&ep=...&lang=...&server=1&cv=v21.
 *   - Video URLs may be direct HLS (.m3u8), direct MP4, or relative /api/proxy/{provider}?url=...
 *     HLS playlists resolved against https://api.reelfren.net.
 *   - Search pages (/search?q=...&provider=...&lang=...) render results client-side.
 *
 * Dramadex remains the source of truth for titles and metadata: callers may pass options.title
 * so the staged download folder is named from Dramadex info rather than ReelFren's page title.
 */

const fs = require('fs');
const { connect } = require('puppeteer-real-browser');
const extractor = require('./extractor');
const flareSolverr = require('./flaresolverr');
const { logEvent } = require('./log');
const { markBrowserProfileActive, markBrowserProfileInactive } = require('./profile-pool');
const {
  parseReelfrenUrl,
  sourceProvider,
  discoveryLimits,
  providerFailure,
  REELFREN_ORIGIN
} = require('./discovery');

const REELFREN_API_ORIGIN = 'https://api.reelfren.net';
const VIDEO_API_VERSION = 'v21';

class ReelfrenError extends Error {
  constructor(code, message, extra = {}) {
    super(message);
    this.name = 'ReelfrenError';
    this.code = code;
    this.extra = extra;
  }
}

function positiveInt(value) {
  const n = Number(value);
  return Number.isInteger(n) && n > 0 ? n : null;
}

function normalizeTitle(raw) {
  return String(raw || '')
    .normalize('NFKD')
    .replace(/\p{M}/gu, '')
    .toLowerCase()
    .replace(/[^\p{L}\p{N}_]+/gu, ' ')
    .trim();
}

function isSafeHttpUrl(raw) {
  try {
    const u = new URL(String(raw));
    return (u.protocol === 'https:' || u.protocol === 'http:') && Boolean(u.hostname);
  } catch {
    return false;
  }
}

/**
 * Extracts and concatenates Next.js App Router RSC flight chunks from HTML without
 * catastrophic backtracking regexes.
 */
function extractRscFlightText(html) {
  const text = String(html || '');
  const marker = 'self.__next_f.push([1,"';
  const chunks = [];
  let pos = 0;
  while (pos < text.length) {
    const start = text.indexOf(marker, pos);
    if (start === -1) break;
    let i = start + marker.length;
    let escaped = false;
    while (i < text.length) {
      const ch = text[i];
      if (escaped) {
        escaped = false;
      } else if (ch === '\\') {
        escaped = true;
      } else if (ch === '"') {
        break;
      }
      i++;
    }
    if (i >= text.length) break;
    const rawLiteral = text.slice(start + marker.length - 1, i + 1);
    try {
      chunks.push(JSON.parse(rawLiteral));
    } catch {
      // Skip malformed chunk
    }
    pos = i + 1;
  }
  return chunks.join('');
}

/**
 * Reads a balanced JSON object starting at openBraceIndex in text.
 */
function readBalancedJsonObject(text, openBraceIndex) {
  if (text[openBraceIndex] !== '{') return null;
  let depth = 0;
  let inString = false;
  let escaped = false;
  for (let i = openBraceIndex; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (escaped) escaped = false;
      else if (ch === '\\') escaped = true;
      else if (ch === '"') inString = false;
      continue;
    }
    if (ch === '"') {
      inString = true;
    } else if (ch === '{') {
      depth++;
    } else if (ch === '}') {
      depth--;
      if (depth === 0) {
        try {
          return { value: JSON.parse(text.slice(openBraceIndex, i + 1)), end: i + 1 };
        } catch {
          return null;
        }
      }
    }
  }
  return null;
}

/**
 * Extracts application/ld+json blocks from HTML using a linear script scanner.
 */
function extractLdJsonBlocks(html) {
  const text = String(html || '');
  const lower = text.toLowerCase();
  const blocks = [];
  let pos = 0;
  while (pos < text.length) {
    const open = lower.indexOf('<script', pos);
    if (open === -1) break;
    const tagEnd = text.indexOf('>', open);
    if (tagEnd === -1) break;
    const close = lower.indexOf('<\/script>', tagEnd + 1);
    if (close === -1) break;
    const header = lower.slice(open, tagEnd);
    if (header.includes('application/ld+json')) {
      const body = text.slice(tagEnd + 1, close).trim();
      try {
        const parsed = JSON.parse(body);
        if (Array.isArray(parsed)) {
          for (const item of parsed) if (item && typeof item === 'object') blocks.push(item);
        } else if (parsed && typeof parsed === 'object') {
          blocks.push(parsed);
        }
      } catch {
        // Ignore invalid JSON-LD
      }
    }
    pos = close + 9;
  }
  return blocks;
}

/**
 * Parses a ReelFren drama page (/drama/{provider}/{id}) into its full episode list.
 * Reads the RSC flight "detail" object so all episodes are captured regardless of
 * Episode Matrix dropdown pagination.
 */
function parseReelfrenDramaPage(html, fallback = {}) {
  const flight = extractRscFlightText(html);
  let detail = null;
  let flightLang = null;

  let searchFrom = 0;
  while (searchFrom < flight.length) {
    const idx = flight.indexOf('"detail":', searchFrom);
    if (idx === -1) break;
    let brace = idx + '"detail":'.length;
    while (brace < flight.length && /\s/.test(flight[brace])) brace++;
    const parsed = readBalancedJsonObject(flight, brace);
    if (parsed && parsed.value && typeof parsed.value === 'object') {
      const cand = parsed.value;
      if (Array.isArray(cand.videos) || cand.episodes != null || cand.title) {
        detail = cand;
        const after = flight.slice(parsed.end, parsed.end + 120);
        const lm = /^\s*,\s*"lang"\s*:\s*"([A-Za-z]{2,3}(?:[-_][A-Za-z0-9]+)*)"/.exec(after);
        if (lm) flightLang = lm[1].toLowerCase().replace(/_/g, '-');
        break;
      }
    }
    searchFrom = idx + 9;
  }

  const ldBlocks = extractLdJsonBlocks(html);
  const tvSeries = ldBlocks.find(b => b['@type'] === 'TVSeries') || null;

  if (!detail && !tvSeries) return null;

  const id = String(detail?.id || fallback.id || '').trim();
  const provider = String(detail?.provider || fallback.provider || '').trim().toLowerCase();
  const title = String(detail?.title || tvSeries?.name || '').trim();
  const ldLang = typeof tvSeries?.inLanguage === 'string' && tvSeries.inLanguage.trim()
    ? tvSeries.inLanguage.trim().toLowerCase().replace(/_/g, '-')
    : null;
  const observedLang = flightLang || ldLang || null;
  const lang = String(observedLang || fallback.lang || 'en').trim().toLowerCase();

  const byOrdinal = new Map();
  if (Array.isArray(detail?.videos)) {
    for (const row of detail.videos) {
      if (!row || typeof row !== 'object') continue;
      const ordinal = positiveInt(row.episode ?? row.episodeNumber ?? row.vid);
      if (!ordinal) continue;
      byOrdinal.set(ordinal, {
        ordinal,
        vid: String(row.vid ?? ordinal),
        available: row.available !== false
      });
    }
  }

  const advertised = positiveInt(detail?.episodes) || positiveInt(tvSeries?.numberOfEpisodes) || byOrdinal.size;
  if (!byOrdinal.size && advertised) {
    for (let n = 1; n <= advertised; n++) {
      byOrdinal.set(n, { ordinal: n, vid: String(n), available: true });
    }
  }

  const episodes = [...byOrdinal.values()].sort((a, b) => a.ordinal - b.ordinal);
  if (!episodes.length) return null;

  return {
    id,
    provider,
    title,
    lang,
    observedLang,
    episodeCount: Math.max(advertised || 0, episodes.length),
    episodes
  };
}

/**
 * Resolves a ReelFren video URL (absolute or /api/proxy/... relative) against the API origin.
 */
function resolveReelfrenStreamUrl(raw) {
  const value = String(raw || '').trim();
  if (!value) return null;
  if (value.startsWith('/')) {
    try {
      const resolved = new URL(value, REELFREN_API_ORIGIN);
      return isSafeHttpUrl(resolved.href) ? resolved.href : null;
    } catch {
      return null;
    }
  }
  return isSafeHttpUrl(value) ? value : null;
}

function qualityScore(label, format) {
  const m = /(\d{3,4})\s*p/i.exec(String(label || ''));
  const height = m ? Number(m[1]) : 0;
  const fmtBonus = String(format || '').toLowerCase() === 'hls' ? 1 : 0;
  return height * 10 + fmtBonus;
}

/**
 * Picks the best playable stream URL from a /api/video JSON response.
 * Throws ReelfrenError('locked', ...) when the episode is locked.
 */
function pickBestReelfrenStream(payload, episode) {
  if (!payload || typeof payload !== 'object') {
    throw new ReelfrenError('unavailable', `ReelFren returned no video data for episode ${episode || '?'}.`, { episode });
  }
  if (payload.locked === true) {
    throw new ReelfrenError('locked', `ReelFren episode ${episode || payload.episodeNumber || '?'} is locked.`, {
      episode: episode || payload.episodeNumber
    });
  }

  const candidates = [];
  if (Array.isArray(payload.qualityList)) {
    for (const q of payload.qualityList) {
      if (!q || typeof q !== 'object') continue;
      const url = resolveReelfrenStreamUrl(q.url);
      if (!url) continue;
      candidates.push({
        url,
        quality: q.label ? String(q.label) : null,
        format: q.format ? String(q.format) : null,
        score: qualityScore(q.label, q.format)
      });
    }
  }
  const fallbackUrl = resolveReelfrenStreamUrl(payload.videoUrl);
  if (fallbackUrl && !candidates.some(c => c.url === fallbackUrl)) {
    candidates.push({ url: fallbackUrl, quality: null, format: null, score: -1 });
  }
  if (!candidates.length) {
    throw new ReelfrenError('unavailable', `ReelFren returned no playable video URL for episode ${episode || '?'}.`, { episode });
  }
  candidates.sort((a, b) => b.score - a.score);
  const best = candidates[0];
  const subtitles = Array.isArray(payload.subtitles) ? payload.subtitles : [];
  return { url: best.url, quality: best.quality, format: best.format, subtitles };
}

function buildVideoApiUrl({ provider, id, episode, lang = 'en', server = '1' }) {
  const u = new URL('/api/video', REELFREN_API_ORIGIN);
  u.searchParams.set('provider', String(provider).toLowerCase());
  u.searchParams.set('id', String(id));
  u.searchParams.set('ep', String(episode));
  u.searchParams.set('lang', String(lang || 'en'));
  u.searchParams.set('server', String(server));
  u.searchParams.set('cv', VIDEO_API_VERSION);
  return u.href;
}

/**
 * Fetches episode video metadata from api.reelfren.net/api/video.
 * Uses direct HTTP fetch first, falling back to in-browser fetch on the cleared page if blocked.
 */
async function fetchReelfrenEpisodeVideo({
  provider,
  id,
  episode,
  lang = 'en',
  page = null,
  fetchImpl = globalThis.fetch,
  signal,
  timeoutMs = 30_000
}) {
  const apiUrl = buildVideoApiUrl({ provider, id, episode, lang });
  let lastError = null;

  for (let attempt = 1; attempt <= 2; attempt++) {
    if (signal?.aborted) throw new Error('Cancelled.');
    try {
      const res = await fetchImpl(apiUrl, {
        headers: {
          accept: 'application/json',
          origin: REELFREN_ORIGIN,
          referer: `${REELFREN_ORIGIN}/`,
          'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
        },
        signal: signal
          ? AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)])
          : AbortSignal.timeout(timeoutMs)
      });
      if (res.ok) {
        const data = await res.json();
        return pickBestReelfrenStream(data, episode);
      }
      if (res.status === 404) {
        throw new ReelfrenError('not_found', `ReelFren episode ${episode} not found (HTTP 404).`, { episode });
      }
      lastError = new Error(`ReelFren video API returned HTTP ${res.status}`);
    } catch (err) {
      if (err instanceof ReelfrenError || signal?.aborted) throw err;
      lastError = err;
    }

    if (page && typeof page.evaluate === 'function') {
      try {
        const browserRes = await page.evaluate(async (target) => {
          const r = await fetch(target, { headers: { accept: 'application/json' } });
          const text = await r.text();
          return { ok: r.ok, status: r.status, text };
        }, apiUrl);
        if (browserRes.ok) {
          return pickBestReelfrenStream(JSON.parse(browserRes.text), episode);
        }
        if (browserRes.status === 404) {
          throw new ReelfrenError('not_found', `ReelFren episode ${episode} not found (HTTP 404).`, { episode });
        }
        lastError = new Error(`ReelFren video API (browser) returned HTTP ${browserRes.status}`);
      } catch (err) {
        if (err instanceof ReelfrenError || signal?.aborted) throw err;
        lastError = err;
      }
    }
  }

  throw lastError || new ReelfrenError('unavailable', `Could not resolve ReelFren episode ${episode}.`, { episode });
}

async function withHeartbeat(fn, beat, intervalMs = 15_000) {
  const timer = intervalMs > 0 ? setInterval(() => { try { beat(); } catch {} }, intervalMs) : null;
  if (timer && typeof timer.unref === 'function') timer.unref();
  try {
    return await fn();
  } finally {
    if (timer) clearInterval(timer);
  }
}

async function launchReelfrenBrowser({ userDataDir, headless = false, onProgress = () => {} }) {
  const chromePath = extractor.getChromeExecutablePath();
  const connectOptions = {
    headless,
    turnstile: true,
    fingerprint: false,
    args: [
      '--no-sandbox',
      '--disable-setuid-sandbox',
      '--disable-dev-shm-usage',
      '--window-size=1280,800',
      '--disable-gpu'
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
    onProgress({
      stage: 'profile_reset',
      message: `Chrome could not use the saved profile (${err.message}). Retrying with a fresh one...`
    });
    delete connectOptions.customConfig.userDataDir;
    return connect(connectOptions);
  }
}

async function requestContextFor(page, browser) {
  let cookies = [];
  try {
    cookies = typeof browser?.cookies === 'function' ? await browser.cookies() : (typeof page?.cookies === 'function' ? await page.cookies() : []);
  } catch { cookies = []; }
  const userAgent = await Promise.resolve(page?.evaluate?.(() => navigator.userAgent)).catch(() => undefined);
  return {
    userAgent,
    acceptLanguage: 'en-US,en;q=0.9',
    referer: `${REELFREN_ORIGIN}/`,
    origin: REELFREN_ORIGIN,
    cookies: (cookies || [])
      .filter(c => c && typeof c.domain === 'string' && /(^|\.)reelfren\.net$/.test(c.domain.replace(/^\./, '')))
      .map(c => ({ name: c.name, value: c.value, domain: c.domain, path: c.path, secure: c.secure }))
  };
}

/**
 * Downloads a ReelFren series directly from reelfren.net.
 */
async function acquireReelfrenSeries(url, options = {}) {
  const parsed = parseReelfrenUrl(url);
  if (!parsed) throw new Error('Use an HTTPS reelfren.net drama URL.');

  const {
    baseDir,
    title: preferredTitle,
    signal,
    onProgress = () => {},
    episodes: requested,
    maxEpisodes = Number(process.env.MAX_EPISODES) || 0,
    headless = process.env.HEADLESS === '1',
    concurrency = 1,
    force = false,
    navigationTimeoutMs = Number(process.env.NAVIGATION_TIMEOUT_MS) || 60_000,
    challengeTimeoutMs = Number(process.env.CHALLENGE_TIMEOUT_MS) || 90_000,
    heartbeatMs = 15_000,
    jobId
  } = options;

  const userDataDir = 'userDataDir' in options ? options.userDataDir : process.env.CHROME_USER_DATA_DIR;
  const launch = options.launch || (() => launchReelfrenBrowser({ userDataDir, headless, onProgress }));
  const download = options.download || require('./downloader').downloadDramaEpisodes;
  const resolveEpisode = options.resolveEpisode || fetchReelfrenEpisodeVideo;
  const clearChallenge = options.clearChallenge || ((pg, timeout, progress, opts) =>
    flareSolverr.clearChallenge(pg, timeout, progress, opts, extractor.waitForChallenge));

  const wanted = Array.isArray(requested)
    ? [...new Set(requested.map(Number).filter(n => positiveInt(n)))].sort((a, b) => a - b)
    : null;
  const abortIfCancelled = () => { if (signal?.aborted) throw new Error('Cancelled.'); };

  const lang = parsed.lang || 'en';
  const dramaUrl = `${REELFREN_ORIGIN}/drama/${parsed.provider}/${parsed.id}?lang=${encodeURIComponent(lang)}`;

  onProgress({ stage: 'browser_start', message: 'Launching browser for ReelFren...' });
  const { page, browser } = await launch();
  try {
    if (typeof page.setDefaultNavigationTimeout === 'function') {
      page.setDefaultNavigationTimeout(navigationTimeoutMs);
    }
    abortIfCancelled();

    await flareSolverr.applyCachedClearance(page, dramaUrl);
    const reading = { stage: 'metadata', message: 'Reading ReelFren series metadata...' };
    onProgress(reading);

    let response = null;
    try {
      response = await withHeartbeat(
        () => page.goto(dramaUrl, { waitUntil: 'domcontentloaded', timeout: navigationTimeoutMs }),
        () => onProgress({ ...reading, heartbeat: true }),
        heartbeatMs
      );
    } catch (navErr) {
      if (!(flareSolverr.isEnabled() && navErr?.name === 'TimeoutError')) throw navErr;
    }
    abortIfCancelled();

    const status = typeof response?.status === 'function' ? response.status() : 0;
    const mitigated = typeof response?.headers === 'function'
      && String(response.headers()?.['cf-mitigated'] || '').toLowerCase() === 'challenge';
    if (status === 404) {
      throw new ReelfrenError('page_not_found', `ReelFren drama page not found (HTTP 404): ${dramaUrl}`);
    }
    if (status >= 500 && !mitigated) {
      throw new Error(`ReelFren returned HTTP ${status} (origin error).`);
    }

    await clearChallenge(page, challengeTimeoutMs, onProgress, {
      signal,
      reloadUrl: dramaUrl,
      navigationTimeoutMs,
      jobId
    });
    abortIfCancelled();

    const html = await page.content();
    const series = parseReelfrenDramaPage(html, {
      provider: parsed.provider,
      id: parsed.id,
      lang
    });
    if (!series || !series.episodes.length) {
      throw new ReelfrenError('unavailable', 'ReelFren drama page did not expose the episode list.');
    }

    // P1: If the URL explicitly asked for a language (e.g. ?lang=es), refuse a fallback edition
    // in another language so Dramatarr never publishes or fulfils the wrong language edition.
    if (parsed.lang && (!series.observedLang || !languageMatches(parsed.lang, series.observedLang))) {
      throw new ReelfrenError(
        'language_mismatch',
        `ReelFren served language "${series.observedLang || 'unknown'}" instead of requested "${parsed.lang}".`,
        { requestedLang: parsed.lang, actualLang: series.observedLang || null }
      );
    }

    const availableEpisodes = series.episodes.filter(e => e.available !== false);
    let plan = availableEpisodes;
    let missingRequested = 0;
    if (wanted && wanted.length) {
      const byNum = new Map(availableEpisodes.map(e => [e.ordinal, e]));
      plan = wanted.map(n => byNum.get(n)).filter(Boolean);
      missingRequested = wanted.length - plan.length;
    } else if (maxEpisodes <= 0) {
      // P1: For full-series jobs, fail loudly if any episode is unavailable or missing from the
      // advertised count so an incomplete series is never published as complete.
      const unavailable = series.episodes.filter(e => e.available === false).map(e => e.ordinal);
      const listed = new Set(availableEpisodes.map(e => e.ordinal));
      const absent = [];
      for (let n = 1; n <= series.episodeCount; n++) {
        if (!listed.has(n)) absent.push(n);
      }
      if (unavailable.length || absent.length) {
        const missing = [...new Set([...unavailable, ...absent])].sort((a, b) => a - b);
        throw new ReelfrenError(
          'unavailable',
          `ReelFren lists ${availableEpisodes.length} playable episodes of ${series.episodeCount} advertised (missing/unavailable: ${missing.slice(0, 10).join(', ')}${missing.length > 10 ? ', ...' : ''}).`,
          { episode: missing[0] }
        );
      }
    }
    if (maxEpisodes > 0 && plan.length > maxEpisodes) {
      plan = plan.slice(0, maxEpisodes);
    }
    if (!plan.length) {
      throw new ReelfrenError('unavailable', 'ReelFren has no playable episodes matching the request.');
    }

    const effectiveTitle = String(preferredTitle || '').trim() || series.title || `ReelFren ${parsed.provider} ${parsed.id}`;
    const total = plan.length;
    const width = Math.max(2, String(Math.max(series.episodeCount, ...plan.map(e => e.ordinal))).length);
    const canonical = parsed.canonical;

    logEvent('reelfren_acquire_plan', {
      jobId,
      provider: series.provider,
      id: series.id,
      lang: series.lang,
      episodesTotal: series.episodeCount,
      planned: total
    });

    let downloadedCount = 0;
    let failedCount = missingRequested;
    let cleanTitle = null;
    const manifest = [];

    for (const [index, episode] of plan.entries()) {
      abortIfCancelled();
      const n = episode.ordinal;
      const resolving = {
        stage: 'resolving',
        episode: n,
        total,
        completed: index,
        message: `[${index + 1}/${total}] Resolving ReelFren episode ${n}...`
      };
      onProgress(resolving);

      const stream = await withHeartbeat(
        () => resolveEpisode({
          provider: series.provider || parsed.provider,
          id: series.id || parsed.id,
          episode: n,
          lang: series.lang || lang,
          page,
          signal
        }),
        () => onProgress({ ...resolving, heartbeat: true }),
        heartbeatMs
      );

      const context = await requestContextFor(page, browser);
      const item = { episode: n, uri: stream.url };
      manifest.push(item);
      const before = index;
      const summary = await download(
        {
          dramaTitle: effectiveTitle,
          episodes: [item],
          requestContext: context,
          sourceUrl: canonical,
          strategy: 'reelfren',
          totalEpisodes: series.episodeCount
        },
        {
          baseDir,
          signal,
          force,
          concurrency,
          manifestEpisodes: manifest,
          sourceUrl: canonical,
          strategy: 'reelfren',
          totalEpisodes: series.episodeCount,
          episodeNumberWidth: width,
          onProgress: event => {
            if (event.stage === 'all_done' || event.stage === 'start') return;
            onProgress({ ...event, total, completed: before + (Number(event.completed) || 0) });
          }
        }
      );
      downloadedCount += Number(summary.downloadedCount) || 0;
      failedCount += Number(summary.failedCount) || 0;
      cleanTitle = summary.cleanTitle || cleanTitle;
    }

    if (!cleanTitle) {
      cleanTitle = require('./downloader').sanitizeTitle(effectiveTitle);
    }
    const result = {
      cleanTitle,
      downloadedCount,
      failedCount,
      total,
      episodesTotal: series.episodeCount,
      route: 'reelfren',
      provider: series.provider || parsed.provider
    };
    onProgress({
      stage: 'all_done',
      total,
      completed: downloadedCount,
      failed: failedCount,
      message: `ReelFren: ${downloadedCount}/${total} episodes downloaded${failedCount ? `, ${failedCount} failed` : ''}.`
    });
    return result;
  } finally {
    await Promise.resolve(browser && browser.close && browser.close()).catch(() => {});
    if (userDataDir) markBrowserProfileInactive(userDataDir);
  }
}

/**
 * Classifies raw ReelFren search results (from API JSON or DOM links) into Dramatarr candidates.
 */
function languageMatches(wanted, actual) {
  const w = String(wanted || '').trim().toLowerCase().replace(/_/g, '-');
  const a = String(actual || '').trim().toLowerCase().replace(/_/g, '-');
  if (!w || !a) return false;
  if (w.split('-')[0] !== a.split('-')[0]) return false;
  if (w.includes('-') && a.includes('-')) return w === a;
  return true;
}

function sourceEditionFromUrl(raw) {
  if (!raw) return null;
  const rf = parseReelfrenUrl(raw);
  if (rf) return { provider: rf.provider, id: rf.id };
  const prov = sourceProvider(raw);
  if (!prov) return null;
  try {
    const u = new URL(String(raw));
    for (const k of ['id', 'bookId', 'book_id']) {
      const v = u.searchParams.get(k);
      if (v && v.trim()) return { provider: prov, id: v.trim() };
    }
    if (prov === 'reelshort') {
      const m = /^\/movie\/([0-9a-f]{24})\/?$/i.exec(u.pathname);
      if (m) return { provider: prov, id: m[1] };
    } else if (prov === 'dramabox') {
      const m = /^\/drama\/(\d{6,25})\/?$/.exec(u.pathname);
      if (m) return { provider: prov, id: m[1] };
    } else if (prov === 'netshort') {
      const m = /^(?:\/[a-z]{2})?\/full-episodes\/(\d{15,25})\/?$/.exec(u.pathname);
      if (m) return { provider: prov, id: m[1] };
    }
  } catch {}
  return null;
}

function classifyReelfrenCandidates(rows, { query, sourceUrl = '', language = 'en' } = {}) {
  const unique = new Map();
  const sourceEdition = sourceEditionFromUrl(sourceUrl);
  const wantedTitle = normalizeTitle(query);

  for (const row of rows || []) {
    if (!row || typeof row !== 'object') continue;
    let parsed = row.url ? parseReelfrenUrl(row.url) : null;
    if (!parsed && row.provider && row.id) {
      const p = String(row.provider).trim().toLowerCase();
      const id = String(row.id).trim();
      const lang = String(row.language || language || 'en').trim().toLowerCase();
      parsed = parseReelfrenUrl(`${REELFREN_ORIGIN}/drama/${p}/${id}?lang=${encodeURIComponent(lang)}`);
    }
    if (!parsed) continue;
    const lang = (parsed.lang || row.language || language || 'en').toLowerCase();
    const canonical = `${REELFREN_ORIGIN}/drama/${parsed.provider}/${parsed.id}?lang=${encodeURIComponent(lang)}`;
    const title = String(row.title || '').trim().slice(0, 500);
    if (!title) continue;

    const idMatch = Boolean(
      sourceEdition
      && sourceEdition.provider === parsed.provider
      && sourceEdition.id === parsed.id
    );
    const titleMatch = Boolean(wantedTitle && normalizeTitle(title) === wantedTitle);

    const candidate = {
      title,
      url: canonical,
      provider: parsed.provider,
      language: lang,
      externalId: parsed.id,
      episodes: positiveInt(row.episodes),
      idMatch,
      titleMatch,
      route: 'reelfren'
    };
    const key = `${parsed.provider}:${parsed.id}:${lang}`;
    if (!unique.has(key)) unique.set(key, candidate);
  }

  return [...unique.values()].sort(
    (a, b) => Number(b.idMatch) - Number(a.idMatch) || Number(b.titleMatch) - Number(a.titleMatch)
  );
}

/**
 * Searches reelfren.net via its /search page using Chrome + FlareSolverr clearance.
 * Intercepts the page's /api/search JSON response when available and falls back to DOM links.
 */
async function searchReelfren(options = {}) {
  const {
    query,
    sourceUrl = '',
    providers = [null],
    languages = ['es', 'en'],
    signal,
    onProgress = () => {},
    headless = process.env.HEADLESS === '1',
    jobId
  } = options;

  const limits = discoveryLimits(options);
  const deadline = Date.now() + limits.maxDurationMs;
  const remainingMs = () => deadline - Date.now();
  const within = ms => Math.max(1000, Math.min(ms, remainingMs()));

  const userDataDir = 'userDataDir' in options ? options.userDataDir : process.env.CHROME_USER_DATA_DIR;
  const launch = options.launch || (() => launchReelfrenBrowser({ userDataDir, headless, onProgress }));
  const clearChallenge = options.clearChallenge || ((pg, timeout, progress, opts) =>
    flareSolverr.clearChallenge(pg, timeout, progress, opts, extractor.waitForChallenge));

  const providerList = Array.isArray(providers) && providers.length ? providers : [null];
  const languageList = [...new Set((languages && languages.length ? languages : ['es', 'en']).map(l => String(l).trim().toLowerCase()).filter(Boolean))];

  const rows = [];
  const errors = [];
  let timedOut = false;

  const { page, browser } = await launch();
  try {
    if (typeof page.setDefaultNavigationTimeout === 'function') {
      page.setDefaultNavigationTimeout(limits.navTimeoutMs);
    }

    let capturedApiRows = [];
    const onResponse = async (res) => {
      try {
        const u = res.url();
        if (!u.includes('/api/search') || res.status() >= 400) return;
        const data = await res.json();
        if (Array.isArray(data?.data)) {
          capturedApiRows = data.data.map(item => ({
            id: item.id,
            provider: item.provider,
            title: item.title,
            episodes: item.episodes ?? item.totalEpisodes ?? null
          }));
        }
      } catch {
        // Ignore non-JSON or closed page
      }
    };
    if (typeof page.on === 'function') page.on('response', onResponse);

    outer:
    for (const provider of providerList) {
      for (const lang of languageList) {
        if (signal?.aborted) throw new Error('Cancelled.');
        if (remainingMs() <= 2000) {
          timedOut = true;
          break outer;
        }
        const label = provider || 'all';
        const stepStarted = Date.now();
        onProgress({
          stage: 'searching',
          provider: label,
          language: lang,
          message: `Searching ReelFren (${label} / ${lang})...`
        });

        const searchUrl = new URL('/search', REELFREN_ORIGIN);
        searchUrl.searchParams.set('q', String(query || '').trim());
        if (provider) searchUrl.searchParams.set('provider', String(provider).toLowerCase());
        searchUrl.searchParams.set('lang', lang);

        capturedApiRows = [];
        try {
          await flareSolverr.applyCachedClearance(page, searchUrl.href);
          try {
            await page.goto(searchUrl.href, { waitUntil: 'domcontentloaded', timeout: within(limits.navTimeoutMs) });
          } catch (navErr) {
            if (!(flareSolverr.isEnabled() && navErr?.name === 'TimeoutError')) throw navErr;
          }
          await clearChallenge(page, within(limits.challengeTimeoutMs), onProgress, {
            signal,
            reloadUrl: searchUrl.href,
            navigationTimeoutMs: within(limits.navTimeoutMs),
            jobId
          });

          const waitUntil = Date.now() + Math.min(12_000, remainingMs());
          while (Date.now() < waitUntil && !capturedApiRows.length) {
            if (signal?.aborted) throw new Error('Cancelled.');
            const domCount = await page.evaluate(() => document.querySelectorAll('a[href*="/drama/"]').length).catch(() => 0);
            if (domCount > 0) break;
            const emptyState = await page.evaluate(() => /0\s+results|no\s+results/i.test(document.body?.innerText || '')).catch(() => false);
            if (emptyState) break;
            await new Promise(r => setTimeout(r, 350));
          }

          let found = capturedApiRows.map(r => ({ ...r, language: lang }));
          if (!found.length) {
            const domRows = await page.evaluate(() => {
              const out = [];
              for (const a of document.querySelectorAll('a[href*="/drama/"]')) {
                const href = a.href || '';
                const heading = a.querySelector('h2, h3, h4, [class*="title"]');
                const title = (heading?.textContent || a.textContent || '').trim().replace(/\s+/g, ' ');
                if (href && title) out.push({ url: href, title });
              }
              return out;
            }).catch(() => []);
            found = domRows.map(r => ({ ...r, language: lang }));
          }

          const slice = found.slice(0, 10);
          rows.push(...slice);
          logEvent('reelfren_search_outcome', {
            jobId,
            provider: label,
            language: lang,
            outcome: 'ok',
            durationMs: Date.now() - stepStarted,
            candidatesCount: slice.length
          });
        } catch (err) {
          if (signal?.aborted) throw err;
          const reason = providerFailure(err);
          errors.push({
            provider: label,
            language: lang,
            error: String(err?.message || err).slice(0, 240)
          });
          logEvent('reelfren_search_outcome', {
            jobId,
            provider: label,
            language: lang,
            outcome: 'error',
            reason: reason || 'search_error',
            durationMs: Date.now() - stepStarted
          });
          if (reason) break;
        }
      }
    }

    if (typeof page.off === 'function') page.off('response', onResponse);
  } finally {
    await Promise.resolve(browser && browser.close && browser.close()).catch(() => {});
    if (userDataDir) markBrowserProfileInactive(userDataDir);
  }

  return {
    candidates: classifyReelfrenCandidates(rows, { query, sourceUrl }),
    errors,
    languages: languageList,
    availableLanguages: {},
    perLanguageLimit: 10,
    route: 'reelfren',
    timedOut
  };
}

module.exports = {
  ReelfrenError,
  REELFREN_API_ORIGIN,
  extractRscFlightText,
  extractLdJsonBlocks,
  parseReelfrenDramaPage,
  resolveReelfrenStreamUrl,
  pickBestReelfrenStream,
  buildVideoApiUrl,
  fetchReelfrenEpisodeVideo,
  acquireReelfrenSeries,
  languageMatches,
  sourceEditionFromUrl,
  classifyReelfrenCandidates,
  searchReelfren
};

