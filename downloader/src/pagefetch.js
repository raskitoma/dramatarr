'use strict';

/**
 * Browser-backed page fetching for the catalogue service (POST /api/fetch).
 *
 * Some catalogue hosts (reelfren.net) sit behind a Cloudflare managed challenge
 * that every plain HTTP client fails. This module keeps ONE long-lived, real
 * browser session that has cleared the challenge on the host's origin, and
 * fetches each requested URL from *inside* that page with
 * `fetch(url, {credentials: 'include', redirect: 'manual'})`. The body comes
 * back as the raw response bytes — never `page.content()`, which would wrap XML
 * in Chrome's viewer and re-serialise HTML.
 *
 * It is deliberately separate from the download browser in extractor.js:
 *
 *  - Its own Chrome process and its own user-data-dir (see `resolveProfileDir`),
 *    so it never contends for the download profile's SingletonLock, and never
 *    clears that profile's locks.
 *  - It never touches `extractionInFlight` in server.js and is never blocked by
 *    it: downloads keep working while the catalogue fetches.
 *  - Requests are serialised through a bounded promise queue (one page).
 *
 * The browser driver is injectable (`createPageFetcher({driver})`), so the URL
 * rules, redirect handling, challenge retry and queue are testable offline.
 */

const os = require('os');
const fs = require('fs');
const path = require('path');

const { isPrivateHost } = require('./net');

const DEFAULT_ALLOWED_HOSTS = ['reelfren.net', 'www.reelfren.net'];
const RESPONSE_HEADER_SUBSET = ['content-type', 'retry-after', 'etag', 'last-modified'];
const REDIRECT_STATUS = new Set([301, 302, 303, 307, 308]);

const DEFAULTS = {
  maxQueue: 32,
  maxRedirects: 5,
  idleMs: 5 * 60 * 1000,
  navigationTimeoutMs: 60000,
  challengeTimeoutMs: 60000,
  challengeAttempts: 2,
  fetchTimeoutMs: 30000,
  maxBodyBytes: 16 * 1024 * 1024,
  // Extra time a driver call gets beyond its own in-page timeout before Node gives up on it.
  driverGraceMs: 5000
};

class PageFetchError extends Error {
  /**
   * @param {number} status - HTTP status the endpoint should answer with
   * @param {string} message
   */
  constructor(status, message) {
    super(message);
    this.name = 'PageFetchError';
    this.status = status;
  }
}

/**
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {Set<string>}
 */
function allowedHostsFromEnv(env = process.env) {
  const raw = String(env.PAGE_FETCH_ALLOWED_HOSTS || '').trim();
  const list = raw
    ? raw.split(',').map(h => h.trim().toLowerCase()).filter(Boolean)
    : DEFAULT_ALLOWED_HOSTS;
  return new Set(list);
}

/**
 * Validates a URL the endpoint is asked to fetch — and every redirect hop.
 *
 * https only, exact host allowlist, no credentials, default port, never a
 * private/loopback host (DRAMADOWN_ALLOW_PRIVATE_HOSTS is deliberately ignored
 * here), and never under /api/ (robots-disallowed on reelfren.net).
 *
 * @param {string} raw
 * @param {{hosts?: Set<string>}} [options]
 * @returns {URL}
 */
function validateFetchUrl(raw, options = {}) {
  const hosts = options.hosts || allowedHostsFromEnv();

  let url;
  try {
    url = new URL(String(raw));
  } catch (err) {
    throw new PageFetchError(400, 'Not a valid URL.');
  }

  if (url.protocol !== 'https:') throw new PageFetchError(400, 'Only https URLs may be fetched.');
  if (url.username || url.password) throw new PageFetchError(400, 'URLs with credentials are refused.');
  // WHATWG URL drops the scheme's default port, so any non-empty port is non-default.
  if (url.port) throw new PageFetchError(400, 'Only the default https port is allowed.');

  const host = url.hostname.toLowerCase();
  if (isPrivateHost(host)) throw new PageFetchError(400, 'Private or loopback hosts are refused.');
  if (!hosts.has(host)) throw new PageFetchError(400, `Host "${host}" is not allowed.`);

  if (isApiPath(url.pathname)) throw new PageFetchError(400, 'Paths under /api/ are not fetched (robots-disallowed).');

  url.hash = '';
  return url;
}

/**
 * True for /api and anything under it, including percent-encoded and
 * doubled-slash spellings a server would normalise to the same path.
 * @param {string} pathname
 */
function isApiPath(pathname) {
  let decoded = pathname;
  try {
    decoded = decodeURIComponent(pathname);
  } catch (err) {
    /* malformed escapes: check the raw form */
  }
  return [pathname, decoded].some(p => {
    const collapsed = p.replace(/\/{2,}/g, '/').toLowerCase();
    return collapsed === '/api' || collapsed.startsWith('/api/');
  });
}

/**
 * The fetch browser's own user-data-dir.
 *
 * Default: `<CHROME_USER_DATA_DIR>/pagefetch-profile`. In the container that is
 * inside the one volume that is mounted and writable by the service uid, so the
 * cf_clearance cookie survives restarts without a new mount. Nesting is safe:
 * Chrome only treats the profiles named in its own `Local State` ("Default",
 * "Profile N", ...) as profiles and never deletes unknown top-level entries,
 * and the download browser's lock clearing only touches top-level `Singleton*`
 * files. Our Chrome keeps its own SingletonLock inside this subdirectory.
 *
 * @param {NodeJS.ProcessEnv} [env]
 * @returns {string}
 */
function resolveProfileDir(env = process.env) {
  if (env.PAGE_FETCH_CHROME_USER_DATA_DIR) return path.resolve(env.PAGE_FETCH_CHROME_USER_DATA_DIR);
  if (env.CHROME_USER_DATA_DIR) return path.join(path.resolve(env.CHROME_USER_DATA_DIR), 'pagefetch-profile');
  return path.join(os.tmpdir(), 'dramadown-pagefetch-profile');
}

/**
 * Cloudflare's interstitial, as seen by an in-page fetch.
 * @param {{status: number, headers: object, bodyBase64?: string}} result
 */
function isChallengeResponse(result) {
  if (result.status !== 403 && result.status !== 503) return false;
  if (String(result.headers?.['cf-mitigated'] || '').toLowerCase() === 'challenge') return true;
  const body = Buffer.from(result.bodyBase64 || '', 'base64').toString('latin1');
  return body.includes('_cf_chl_opt') || /<title>\s*Just a moment/i.test(body);
}

function withTimeout(promise, ms, message) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new PageFetchError(504, message)), ms);
  });
  return Promise.race([promise, timeout]).finally(() => clearTimeout(timer));
}

function checkAbort(signal) {
  if (signal?.aborted) throw new PageFetchError(499, 'Client went away.');
}

/**
 * @param {object} [config]
 * @param {object} [config.driver] - {launch, navigate, waitForChallenge, fetchOnce, close}
 * @param {Set<string>} [config.hosts]
 * @returns {{fetch: function, close: function, stats: function}}
 */
function createPageFetcher(config = {}) {
  const opts = { ...DEFAULTS, ...config };
  const hosts = opts.hosts || allowedHostsFromEnv();
  const driver = opts.driver || createDefaultDriver(opts);

  /** @type {{browser: any, page: any, origin: string|null}|null} */
  let session = null;
  let closing = Promise.resolve();
  let tail = Promise.resolve();
  let pending = 0;
  let idleTimer = null;
  let launches = 0;

  function clearIdle() {
    if (idleTimer) clearTimeout(idleTimer);
    idleTimer = null;
  }

  function armIdle() {
    clearIdle();
    if (!session || !(opts.idleMs > 0)) return;
    idleTimer = setTimeout(() => {
      idleTimer = null;
      if (pending === 0) void shutdown();
    }, opts.idleMs);
    idleTimer.unref?.();
  }

  /** Closes the browser. `session` is cleared synchronously; a relaunch waits for `closing`. */
  function shutdown() {
    clearIdle();
    const current = session;
    session = null;
    if (current) {
      closing = closing
        .then(() => driver.close(current.browser))
        .catch(() => {});
    }
    return closing;
  }

  /**
   * Launch, and if the timeout wins, close the browser whenever it does show up,
   * so a late Chrome is never orphaned on the profile while the next request
   * launches another one.
   */
  async function launchTracked() {
    let timedOut = false;
    const launch = Promise.resolve().then(() => driver.launch());
    launch.then(
      (late) => {
        if (timedOut && late) {
          closing = closing.then(() => driver.close(late.browser)).catch(() => {});
        }
      },
      () => {}
    );
    try {
      return await withTimeout(launch, opts.navigationTimeoutMs, 'Timed out launching the fetch browser.');
    } catch (err) {
      timedOut = true;
      // Hold `closing` until the late launch has arrived AND been closed, so
      // the next request cannot launch a second Chrome on the same profile.
      closing = closing
        .then(() => launch)
        .then((late) => (late ? driver.close(late.browser) : undefined))
        .catch(() => {});
      throw err;
    }
  }

  async function ensureSession(origin, signal) {
    if (!session) {
      await closing;
      checkAbort(signal);
      try {
        const launched = await launchTracked();
        session = { browser: launched.browser, page: launched.page, origin: null };
        launches++;
      } catch (err) {
        if (err instanceof PageFetchError) throw err;
        throw new PageFetchError(502, `Could not launch the fetch browser: ${err.message}`);
      }
    }
    if (session.origin === origin) return session;

    // Visit the origin and clear its challenge; every fetch then rides that session.
    session.origin = null;
    let lastError;
    for (let attempt = 1; attempt <= opts.challengeAttempts; attempt++) {
      checkAbort(signal);
      try {
        await withTimeout(
          driver.navigate(session.page, `${origin}/`),
          opts.navigationTimeoutMs,
          `Timed out navigating to ${origin}.`
        );
        await withTimeout(
          driver.waitForChallenge(session.page, opts.challengeTimeoutMs),
          opts.challengeTimeoutMs + opts.driverGraceMs,
          `Timed out clearing the challenge on ${origin}.`
        );
        session.origin = origin;
        return session;
      } catch (err) {
        lastError = err;
        // A block page means rate limited or banned; retrying makes it worse.
        if (/block page/i.test(err.message || '')) break;
      }
    }
    // Setup failed (challenge never cleared, browser disconnected): do not keep
    // a possibly dead page cached for the next request.
    void shutdown();
    if (lastError instanceof PageFetchError) throw lastError;
    throw new PageFetchError(502, `Could not establish a browser session on ${origin}: ${lastError?.message}`);
  }

  async function fetchOnce(url, signal) {
    const current = await ensureSession(url.origin, signal);
    checkAbort(signal);
    let result;
    try {
      result = await withTimeout(
        driver.fetchOnce(current.page, url.href, {
          timeoutMs: opts.fetchTimeoutMs,
          maxBodyBytes: opts.maxBodyBytes
        }),
        opts.fetchTimeoutMs + opts.driverGraceMs,
        `Timed out fetching ${url.href}.`
      );
    } catch (err) {
      // The page may be wedged (protocol call never returned): start over next time.
      void shutdown();
      if (err instanceof PageFetchError) throw err;
      throw new PageFetchError(502, `Browser fetch failed: ${err.message}`);
    }

    if (result.kind === 'tooLarge') throw new PageFetchError(413, `Response exceeds ${opts.maxBodyBytes} bytes.`);
    if (result.kind === 'timeout') throw new PageFetchError(504, `Timed out fetching ${url.href}.`);
    if (result.kind !== 'response') throw new PageFetchError(502, `Browser fetch failed: ${result.message || result.kind}`);
    return result;
  }

  async function fetchClearingChallenge(url, signal) {
    let result = await fetchOnce(url, signal);
    if (isChallengeResponse(result) && session) {
      // cf_clearance expired or was revoked: re-visit the origin, then retry once.
      session.origin = null;
      result = await fetchOnce(url, signal);
    }
    return result;
  }

  async function run(target, signal) {
    let url = target;
    for (let hop = 0; hop <= opts.maxRedirects; hop++) {
      checkAbort(signal);
      const result = await fetchClearingChallenge(url, signal);
      const headers = result.headers || {};

      if (REDIRECT_STATUS.has(result.status)) {
        if (!headers.location) throw new PageFetchError(502, `Redirect from ${url.href} without a Location.`);
        let next;
        try {
          next = validateFetchUrl(new URL(headers.location, url).href, { hosts });
        } catch (err) {
          throw new PageFetchError(502, `Refused redirect from ${url.href}: ${err.message}`);
        }
        url = next;
        continue;
      }

      const subset = {};
      for (const name of RESPONSE_HEADER_SUBSET) {
        if (headers[name] != null) subset[name] = String(headers[name]);
      }
      return {
        status: result.status,
        finalUrl: url.href,
        headers: subset,
        bodyBase64: result.bodyBase64 || ''
      };
    }
    throw new PageFetchError(502, `Too many redirects (more than ${opts.maxRedirects}).`);
  }

  /**
   * @param {string} rawUrl
   * @param {{signal?: AbortSignal}} [options]
   * @returns {Promise<{status: number, finalUrl: string, headers: object, bodyBase64: string}>}
   */
  function fetch(rawUrl, { signal } = {}) {
    let target;
    try {
      target = validateFetchUrl(rawUrl, { hosts });
    } catch (err) {
      return Promise.reject(err);
    }
    if (pending >= opts.maxQueue) {
      return Promise.reject(new PageFetchError(429, 'Fetch queue is full.'));
    }
    pending++;
    clearIdle();
    let started = false;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      pending--;
      if (pending === 0) armIdle();
    };
    const job = tail.then(() => {
      if (released) throw new PageFetchError(499, 'Client went away.');
      started = true;
      checkAbort(signal);
      return run(target, signal);
    });
    tail = job.then(() => {}, () => {});
    // A caller that hangs up while still queued gives its slot back at once,
    // instead of holding it until every earlier job has finished.
    signal?.addEventListener?.('abort', () => {
      if (!started) release();
    }, { once: true });
    return job.finally(() => {
      release();
    });
  }

  return {
    fetch,
    close: shutdown,
    stats: () => ({ pending, launches, open: Boolean(session), origin: session?.origin || null })
  };
}

/**
 * The real driver: puppeteer-real-browser, same launch recipe as extractor.js.
 * @param {object} opts
 */
function createDefaultDriver(opts) {
  return {
    async launch() {
      // Required lazily so unit tests with a fake driver never load Chrome tooling.
      const { connect } = require('puppeteer-real-browser');
      const { clearProfileLocks, getChromeExecutablePath } = require('./extractor');

      const userDataDir = opts.userDataDir || resolveProfileDir();
      const downloadProfile = process.env.CHROME_USER_DATA_DIR
        ? path.resolve(process.env.CHROME_USER_DATA_DIR)
        : null;
      if (downloadProfile && path.resolve(userDataDir) === downloadProfile) {
        throw new Error('PAGE_FETCH_CHROME_USER_DATA_DIR must differ from CHROME_USER_DATA_DIR.');
      }

      const headless = process.env.HEADLESS === '1';
      const manageXvfb = process.platform === 'linux' && !process.env.DISPLAY;
      const connectOptions = {
        headless: headless ? 'new' : false,
        turnstile: true,
        disableXvfb: !manageXvfb,
        args: [
          '--disable-blink-features=AutomationControlled',
          '--window-size=1920,1080',
          '--mute-audio',
          ...(process.platform === 'linux' ? ['--disable-gpu'] : [])
        ],
        customConfig: {}
      };
      const chromePath = getChromeExecutablePath();
      if (chromePath) connectOptions.customConfig.chromePath = chromePath;

      // Our own profile only. Its locks are ours: there is one fetch browser per
      // process, and a relaunch always waits for the previous one to close.
      fs.mkdirSync(userDataDir, { recursive: true });
      clearProfileLocks(userDataDir);
      connectOptions.customConfig.userDataDir = userDataDir;

      let connected;
      try {
        connected = await connect(connectOptions);
      } catch (err) {
        // Same policy as extractor.js: a corrupt profile must not break the service.
        delete connectOptions.customConfig.userDataDir;
        connected = await connect(connectOptions);
      }
      connected.page.setDefaultNavigationTimeout(opts.navigationTimeoutMs);
      return { browser: connected.browser, page: connected.page };
    },

    async navigate(page, url) {
      // page.goto follows redirects before any of our checks run, so every
      // main-frame navigation request is vetted before Chrome sends it.
      const hosts = opts.hosts || allowedHostsFromEnv();
      let refused = null;
      const guard = (request) => {
        if (request.isNavigationRequest() && request.frame() === page.mainFrame()) {
          try {
            validateFetchUrl(request.url(), { hosts });
          } catch (err) {
            refused = `${request.url()}: ${err.message}`;
            request.abort('blockedbyclient').catch(() => {});
            return;
          }
        }
        request.continue().catch(() => {});
      };
      await page.setRequestInterception(true);
      page.on('request', guard);
      try {
        await page.goto(url, { waitUntil: 'domcontentloaded', timeout: opts.navigationTimeoutMs });
      } catch (err) {
        if (refused) throw new PageFetchError(502, `Refused navigation redirect to ${refused}`);
        throw err;
      } finally {
        page.off('request', guard);
        await page.setRequestInterception(false).catch(() => {});
      }
      if (refused) throw new PageFetchError(502, `Refused navigation redirect to ${refused}`);
      // The page must actually be on the origin we asked for, or its in-page
      // fetches would be cross-origin.
      let landed;
      try {
        landed = new URL(page.url());
      } catch (err) {
        throw new PageFetchError(502, 'Could not read the page URL after navigation.');
      }
      if (landed.origin !== new URL(url).origin) {
        throw new PageFetchError(502, `Navigation to ${url} ended on ${landed.origin}.`);
      }
    },

    async waitForChallenge(page, timeoutMs) {
      const { waitForChallenge } = require('./extractor');
      await waitForChallenge(page, timeoutMs, () => {});
    },

    fetchOnce: inPageFetch,

    async close(browser) {
      await browser?.close();
    }
  };
}

/**
 * One in-page fetch. With `redirect: 'manual'` the page sees an opaque redirect
 * (status 0, no headers), so the 3xx status and Location are read from the
 * DevTools `response` event for that same request instead.
 *
 * @param {import('puppeteer-core').Page} page
 * @param {string} href
 * @param {{timeoutMs: number, maxBodyBytes: number}} limits
 */
async function inPageFetch(page, href, { timeoutMs, maxBodyBytes }) {
  let wire = null;
  const onResponse = response => {
    try {
      if (response.url() !== href) return;
      const type = response.request()?.resourceType?.();
      if (type && type !== 'fetch') return;
      wire = { status: response.status(), headers: response.headers() };
    } catch (err) {
      /* best effort */
    }
  };
  page.on('response', onResponse);
  try {
    const result = await page.evaluate(
      async (target, ms, limit) => {
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), ms);
        try {
          const res = await fetch(target, {
            credentials: 'include',
            redirect: 'manual',
            cache: 'no-store',
            signal: controller.signal
          });
          const headers = {};
          res.headers.forEach((value, key) => { headers[key.toLowerCase()] = value; });
          if (res.type === 'opaqueredirect') return { kind: 'opaqueredirect' };

          const declared = Number(res.headers.get('content-length'));
          if (Number.isFinite(declared) && declared > limit) {
            try { await res.body?.cancel(); } catch (e) { /* ignore */ }
            return { kind: 'tooLarge' };
          }
          const chunks = [];
          let total = 0;
          if (res.body) {
            const reader = res.body.getReader();
            for (;;) {
              const { done, value } = await reader.read();
              if (done) break;
              total += value.byteLength;
              if (total > limit) {
                try { await reader.cancel(); } catch (e) { /* ignore */ }
                return { kind: 'tooLarge' };
              }
              chunks.push(value);
            }
          }
          let binary = '';
          for (const chunk of chunks) {
            for (let i = 0; i < chunk.length; i += 0x8000) {
              binary += String.fromCharCode.apply(null, chunk.subarray(i, i + 0x8000));
            }
          }
          return { kind: 'response', status: res.status, headers, bodyBase64: btoa(binary) };
        } catch (err) {
          return { kind: controller.signal.aborted ? 'timeout' : 'error', message: String(err && err.message || err) };
        } finally {
          clearTimeout(timer);
        }
      },
      href,
      timeoutMs,
      maxBodyBytes
    );

    if (result.kind !== 'opaqueredirect') return result;

    // The DevTools event can trail the in-page promise by a tick.
    for (let i = 0; i < 10 && !wire; i++) await new Promise(r => setTimeout(r, 50));
    if (!wire || !wire.headers?.location) {
      return { kind: 'error', message: 'Redirect Location was not visible to the browser driver.' };
    }
    const headers = {};
    for (const [key, value] of Object.entries(wire.headers)) headers[key.toLowerCase()] = value;
    return { kind: 'response', status: wire.status, headers, bodyBase64: '' };
  } finally {
    page.off('response', onResponse);
  }
}

module.exports = {
  DEFAULT_ALLOWED_HOSTS,
  PageFetchError,
  allowedHostsFromEnv,
  createPageFetcher,
  inPageFetch,
  isApiPath,
  isChallengeResponse,
  resolveProfileDir,
  validateFetchUrl
};
