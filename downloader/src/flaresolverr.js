'use strict';

// Cloudflare clearance from a FlareSolverr instance, for the Chrome pages DramaDown drives.
//
// Same approach as the catalogue's solver (catalogue/app/fetch/flaresolverr.py, PR #58):
// ask FlareSolverr for the page, take the cookies it hands back plus the exact User-Agent
// they were issued to, and replay both. cf_clearance is bound to the User-Agent (and the
// egress IP), so the page's UA is overridden to FlareSolverr's before the cookies are used.
//
// Differences from the catalogue:
//   * The catalogue solves <origin>/robots.txt because it only needs the cookie for plain
//     HTTP. On *.dramafren.org robots.txt is NOT challenged (measured 2027-01-02), so that
//     would return no cf_clearance. Here the challenged URL itself is solved.
//   * The cookies go into a real Chrome page (page.setCookie), not into an HTTP header.
//
// Off unless FLARESOLVERR_URL is set. Cookie values are never logged: cf_clearance is a
// bearer credential for the host. Only cookie names appear in logs.

const { logEvent } = require('./log');

const ENV_URL = 'FLARESOLVERR_URL';
// Seconds added to FlareSolverr's own maxTimeout for the HTTP call, so its error message
// arrives instead of a bare client-side timeout.
const HTTP_MARGIN_MS = 15_000;
// Used when cf_clearance is a session cookie (no expiry) or carries none.
const DEFAULT_TTL_MS = 25 * 60_000;
// Clearances are dropped this long before the cookie expires.
const EXPIRY_MARGIN_MS = 60_000;
// After a failed solve, the same host is not asked again for this long, so a search over
// several languages does not pay a full FlareSolverr timeout on every step.
const FAILURE_COOLDOWN_MS = 5 * 60_000;

class FlareSolverrError extends Error {}

function envMs(name, fallback, min, max) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? Math.min(max, Math.max(min, value)) : fallback;
}

/** Validate a FlareSolverr URL and make it end in /v1; null when unusable. */
function normalizeEndpoint(url) {
  const raw = String(url || '').trim();
  if (!raw) return null;
  let parsed;
  try { parsed = new URL(raw); } catch { return null; }
  if (!['http:', 'https:'].includes(parsed.protocol) || !parsed.hostname) return null;
  let path = parsed.pathname.replace(/\/+$/, '');
  if (!path.endsWith('/v1')) path = `${path}/v1`;
  return `${parsed.protocol}//${parsed.host}${path}`;
}

function configuredEndpoint() {
  return normalizeEndpoint(process.env[ENV_URL]);
}

function isEnabled() {
  return configuredEndpoint() !== null;
}

/** RFC 6265 domain-match. An empty domain is a host-only cookie for `host`. */
function cookieMatches(domain, host) {
  if (!domain) return true;
  const d = String(domain).trim().replace(/^\./, '').toLowerCase();
  return Boolean(d) && (host === d || host.endsWith(`.${d}`));
}

/** Hosts whose Cloudflare clearance this downloader may ask FlareSolverr for. */
function isSupportedHost(host) {
  const h = String(host || '').toLowerCase();
  return h === 'dramafren.org' || h.endsWith('.dramafren.org') || h === 'reelfren.net' || h.endsWith('.reelfren.net');
}

/**
 * Client-hint metadata matching a Chrome User-Agent, so the overridden UA and the
 * Sec-CH-UA headers Chrome sends agree. Undefined for a UA that is not Chrome's.
 */
function userAgentMetadata(ua) {
  const m = /Chrome\/(\d+)(?:\.[\d.]+)?/.exec(String(ua || ''));
  if (!m) return undefined;
  const major = m[1];
  let platform = 'Linux';
  let platformVersion = '';
  if (/Windows NT ([\d.]+)/.test(ua)) { platform = 'Windows'; platformVersion = /Windows NT 10/.test(ua) ? '10.0.0' : ''; }
  else if (/Mac OS X ([\d_]+)/.test(ua)) { platform = 'macOS'; platformVersion = /Mac OS X ([\d_]+)/.exec(ua)[1].replace(/_/g, '.'); }
  else if (/Android/.test(ua)) platform = 'Android';
  return {
    brands: [
      { brand: 'Chromium', version: major },
      { brand: 'Google Chrome', version: major },
      { brand: 'Not_A Brand', version: '24' }
    ],
    fullVersion: `${major}.0.0.0`,
    platform,
    platformVersion,
    architecture: 'x86',
    model: '',
    mobile: /Mobile/.test(ua)
  };
}

function hostKey(url) {
  try {
    const parsed = new URL(String(url));
    if (!['http:', 'https:'].includes(parsed.protocol)) return null;
    return parsed.hostname.toLowerCase();
  } catch { return null; }
}

class ClearanceCache {
  constructor() {
    this.entries = new Map(); // host -> clearance
    this.pending = new Map(); // host -> Promise
    this.failures = new Map(); // host -> timestamp of last failed solve
    this.generation = 0;
  }

  clear() {
    this.entries.clear();
    this.pending.clear();
    this.failures.clear();
  }

  /** The cached clearance for a host if it has not expired. */
  peek(host, now = Date.now()) {
    const entry = this.entries.get(host);
    if (!entry) return null;
    if (entry.expiresAt <= now) {
      this.entries.delete(host);
      return null;
    }
    return entry;
  }
}

const cache = new ClearanceCache();

async function solve(endpoint, url, host, timeoutMs, fetchImpl) {
  const started = Date.now();
  let response;
  try {
    response = await fetchImpl(endpoint, {
      method: 'POST',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ cmd: 'request.get', url, maxTimeout: timeoutMs, returnOnlyCookies: true }),
      signal: AbortSignal.timeout(timeoutMs + HTTP_MARGIN_MS)
    });
  } catch (err) {
    throw new FlareSolverrError(`FlareSolverr unreachable while clearing ${host}: ${err?.name || 'error'}`);
  }
  let data = null;
  try { data = await response.json(); } catch { data = null; }
  if (!data || typeof data !== 'object') {
    throw new FlareSolverrError(`FlareSolverr answered HTTP ${response.status} with no JSON while clearing ${host}`);
  }
  if (data.status !== 'ok') {
    throw new FlareSolverrError(`FlareSolverr failed to clear ${host} (HTTP ${response.status})`);
  }
  const solution = data.solution;
  if (!solution || typeof solution !== 'object') throw new FlareSolverrError(`FlareSolverr returned no solution for ${host}`);
  const userAgent = String(solution.userAgent || '').trim();
  if (!userAgent) throw new FlareSolverrError(`FlareSolverr returned no userAgent for ${host}`);

  const nowSec = Date.now() / 1000;
  const cookies = [];
  let clearanceExpiry = null;
  for (const raw of Array.isArray(solution.cookies) ? solution.cookies : []) {
    if (!raw || typeof raw !== 'object') continue;
    const { name, value } = raw;
    if (typeof name !== 'string' || !name || typeof value !== 'string' || !value) continue;
    if (!cookieMatches(raw.domain, host)) continue;
    const expires = Number(raw.expires);
    if (Number.isFinite(expires) && expires > 0 && expires < nowSec) continue;
    const cookie = { name, value, domain: raw.domain || host, path: raw.path || '/' };
    if (Number.isFinite(expires) && expires > 0) cookie.expires = expires;
    if (typeof raw.httpOnly === 'boolean') cookie.httpOnly = raw.httpOnly;
    if (typeof raw.secure === 'boolean') cookie.secure = raw.secure;
    if (['Strict', 'Lax', 'None'].includes(raw.sameSite)) cookie.sameSite = raw.sameSite;
    cookies.push(cookie);
    if (name === 'cf_clearance' && cookie.expires) clearanceExpiry = cookie.expires * 1000;
  }

  const ttlCap = Date.now() + envMs('FLARESOLVERR_CACHE_TTL_MS', DEFAULT_TTL_MS, 60_000, 24 * 3_600_000);
  const expiresAt = Math.min(ttlCap, clearanceExpiry ? clearanceExpiry - EXPIRY_MARGIN_MS : Infinity);
  const names = cookies.map(c => c.name).sort();
  logEvent('flaresolverr_solve', {
    host, outcome: names.includes('cf_clearance') ? 'cleared' : 'no_cf_clearance',
    reason: `cookies: ${names.join(',') || 'none'}`, durationMs: Date.now() - started
  });
  return { host, cookies, userAgent, expiresAt, hasClearance: names.includes('cf_clearance') };
}

/**
 * The clearance for `url`'s host, from cache or by solving. `stale` is a clearance that was
 * just rejected: it is replaced unless another caller already replaced it.
 * Returns null when FlareSolverr is disabled, the host is not supported, the host is in its
 * failure cooldown, or the solve failed.
 */
async function getClearance(url, options = {}) {
  const endpoint = options.endpoint || configuredEndpoint();
  const host = hostKey(url);
  if (!endpoint || !host || !(options.anyHost || isSupportedHost(host))) return null;
  const { stale = null, fetchImpl = fetch, jobId } = options;

  const usable = current => current && (!stale || current.generation !== stale.generation);
  const cached = cache.peek(host);
  if (usable(cached)) return cached;
  const failedAt = cache.failures.get(host);
  if (failedAt && Date.now() - failedAt < envMs('FLARESOLVERR_FAILURE_COOLDOWN_MS', FAILURE_COOLDOWN_MS, 10_000, 3_600_000)) {
    return null;
  }
  if (cache.pending.has(host)) return cache.pending.get(host);

  const timeoutMs = envMs('FLARESOLVERR_TIMEOUT_MS', 60_000, 5_000, 300_000);
  const target = new URL(String(url));
  target.hash = '';
  const task = (async () => {
    try {
      const solved = await solve(endpoint, target.href, host, timeoutMs, fetchImpl);
      if (!solved.hasClearance) {
        // Without cf_clearance there is nothing to replay; treat it as a failure.
        cache.failures.set(host, Date.now());
        if (stale && cache.entries.get(host)?.generation === stale.generation) cache.entries.delete(host);
        return null;
      }
      cache.failures.delete(host);
      const entry = { ...solved, generation: ++cache.generation };
      cache.entries.set(host, entry);
      return entry;
    } catch (err) {
      cache.failures.set(host, Date.now());
      // A clearance that was rejected and could not be replaced must not be handed out again.
      if (stale && cache.entries.get(host)?.generation === stale.generation) cache.entries.delete(host);
      logEvent('flaresolverr_solve', { jobId, host, outcome: 'error', reason: String(err?.message || err) });
      return null;
    } finally {
      cache.pending.delete(host);
    }
  })();
  cache.pending.set(host, task);
  return task;
}

const appliedByPage = new WeakMap(); // page -> Map(host -> generation applied)

function appliedGeneration(page, host) {
  return appliedByPage.get(page)?.get(host) ?? null;
}

/** Sets the page UA to the clearance's UA and installs its cookies. */
async function applyClearance(page, clearance) {
  const metadata = userAgentMetadata(clearance.userAgent);
  if (typeof page.setUserAgent === 'function') {
    if (metadata) await page.setUserAgent(clearance.userAgent, metadata);
    else await page.setUserAgent(clearance.userAgent);
  }
  if (typeof page.setCookie === 'function' && clearance.cookies.length) {
    await page.setCookie(...clearance.cookies.map(c => ({ ...c })));
  }
  if (!appliedByPage.has(page)) appliedByPage.set(page, new Map());
  appliedByPage.get(page).set(clearance.host, clearance.generation);
  logEvent('flaresolverr_apply', { host: clearance.host, outcome: 'ok', candidatesCount: clearance.cookies.length });
}

/**
 * Before navigating: if a clearance for this host is already cached, put it on the page so
 * the navigation carries it. Never triggers a solve.
 */
async function applyCachedClearance(page, url) {
  if (!isEnabled()) return false;
  const host = hostKey(url);
  if (!host || !isSupportedHost(host)) return false;
  const cached = cache.peek(host);
  if (!cached || appliedGeneration(page, host) === cached.generation) return false;
  try {
    await applyClearance(page, cached);
    return true;
  } catch {
    return false;
  }
}

/**
 * Resolves with `promise`, but rejects with `original` as soon as `signal` aborts. The shared
 * solve itself keeps running so other callers waiting on it are not affected.
 */
function untilAborted(promise, signal, original) {
  if (!signal) return promise;
  if (signal.aborted) return Promise.reject(original);
  return new Promise((resolve, reject) => {
    const onAbort = () => reject(original);
    signal.addEventListener('abort', onAbort, { once: true });
    promise.then(resolve, reject).finally(() => signal.removeEventListener('abort', onAbort));
  });
}

function isChallengeError(err) {
  const code = err?.code;
  return code === 'challenge_loop' || code === 'challenge_timeout' || /challenge/i.test(String(err?.message || ''));
}

/**
 * Waits for the Cloudflare interstitial like `waitForChallenge`. When that gives up with a
 * challenge error and FlareSolverr is configured, gets a clearance for the page's host,
 * applies it, reloads the page and waits again. The original error is rethrown if
 * FlareSolverr is off, fails, or the reloaded page is still challenged.
 */
async function clearChallenge(page, timeoutMs, onProgress, options = {}, waitForChallenge) {
  try {
    await waitForChallenge(page, timeoutMs, onProgress, options);
    return;
  } catch (err) {
    if (!isEnabled() || !isChallengeError(err) || options.signal?.aborted) throw err;
    const href = typeof page.url === 'function' ? page.url() : '';
    const host = hostKey(href);
    if (!host || !isSupportedHost(host)) throw err;

    const applied = appliedGeneration(page, host);
    const cached = cache.peek(host);
    // If the clearance already on this page is the cached one, it was rejected: ask for a new one.
    const stale = applied !== null && cached && cached.generation === applied ? cached : null;
    onProgress?.({ stage: 'flaresolverr', message: `Cloudflare challenge on ${host}; asking FlareSolverr for a clearance...` });
    const clearance = await untilAborted(getClearance(href, { stale, jobId: options.jobId }), options.signal, err);
    if (!clearance || options.signal?.aborted) throw err;
    try {
      await applyClearance(page, clearance);
      const timeout = options.navigationTimeoutMs || 60_000;
      if (options.reloadUrl) {
        await page.goto(options.reloadUrl, { waitUntil: 'domcontentloaded', timeout });
      } else if (typeof page.reload === 'function') {
        // Reload rather than GET the current URL: a discovery direct lookup can be a POST,
        // and reloading repeats it with its form fields.
        await page.reload({ waitUntil: 'domcontentloaded', timeout });
      } else {
        await page.goto(href, { waitUntil: 'domcontentloaded', timeout });
      }
    } catch (applyErr) {
      logEvent('flaresolverr_apply', { host, outcome: 'error', reason: String(applyErr?.message || applyErr) });
      throw err;
    }
    try {
      await waitForChallenge(page, timeoutMs, onProgress, options);
      logEvent('flaresolverr_challenge', { host, outcome: 'passed' });
    } catch (again) {
      if (isChallengeError(again)) {
        logEvent('flaresolverr_challenge', { host, outcome: 'still_challenged' });
        // The clearance did not help this browser; do not hand it out again.
        if (cache.entries.get(host)?.generation === clearance.generation) cache.entries.delete(host);
        cache.failures.set(host, Date.now());
      }
      throw again;
    }
  }
}

module.exports = {
  FlareSolverrError,
  normalizeEndpoint,
  isEnabled,
  isSupportedHost,
  cookieMatches,
  userAgentMetadata,
  getClearance,
  applyClearance,
  applyCachedClearance,
  clearChallenge,
  isChallengeError,
  _cache: cache
};
