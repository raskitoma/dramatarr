'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('path');

const {
  PageFetchError,
  allowedHostsFromEnv,
  createPageFetcher,
  isChallengeResponse,
  resolveProfileDir,
  validateFetchUrl
} = require('../src/pagefetch');

const HOSTS = new Set(['reelfren.net', 'www.reelfren.net']);
const b64 = text => Buffer.from(text).toString('base64');

function rejects400(raw) {
  assert.throws(() => validateFetchUrl(raw, { hosts: HOSTS }), err => {
    assert.ok(err instanceof PageFetchError, `${raw}: ${err}`);
    assert.equal(err.status, 400, raw);
    return true;
  });
}

test('accepts allowlisted https URLs and drops the fragment', () => {
  const url = validateFetchUrl('https://reelfren.net/sitemaps/reelygo-en-1.xml#x', { hosts: HOSTS });
  assert.equal(url.href, 'https://reelfren.net/sitemaps/reelygo-en-1.xml');
  assert.equal(validateFetchUrl('https://WWW.reelfren.net/robots.txt', { hosts: HOSTS }).hostname, 'www.reelfren.net');
  assert.equal(validateFetchUrl('https://reelfren.net:443/drama/reelygo/1', { hosts: HOSTS }).port, '');
  assert.ok(validateFetchUrl('https://reelfren.net/apiary', { hosts: HOSTS }));
});

test('rejects other schemes, hosts, credentials and ports', () => {
  rejects400('http://reelfren.net/');
  rejects400('ftp://reelfren.net/');
  rejects400('not a url');
  rejects400('https://evil.example/');
  rejects400('https://reelfren.net.evil.example/');
  rejects400('https://sub.reelfren.net/');
  rejects400('https://user:pw@reelfren.net/');
  rejects400('https://user@reelfren.net/');
  rejects400('https://reelfren.net:8443/');
});

test('rejects private and loopback hosts even when allowlisted or env-permitted', () => {
  const hosts = new Set(['127.0.0.1', 'localhost', '10.0.0.5', '[::1]', '::1']);
  const previous = process.env.DRAMADOWN_ALLOW_PRIVATE_HOSTS;
  process.env.DRAMADOWN_ALLOW_PRIVATE_HOSTS = '1';
  try {
    for (const raw of ['https://127.0.0.1/', 'https://localhost/', 'https://10.0.0.5/', 'https://[::1]/']) {
      assert.throws(() => validateFetchUrl(raw, { hosts }), /Private or loopback/, raw);
    }
  } finally {
    if (previous === undefined) delete process.env.DRAMADOWN_ALLOW_PRIVATE_HOSTS;
    else process.env.DRAMADOWN_ALLOW_PRIVATE_HOSTS = previous;
  }
});

test('rejects robots-disallowed /api/ paths in every spelling', () => {
  for (const raw of [
    'https://reelfren.net/api/home',
    'https://reelfren.net/api',
    'https://reelfren.net/API/explore',
    'https://reelfren.net//api/home',
    'https://reelfren.net/%61pi/home',
    'https://reelfren.net/api%2Fhome'
  ]) rejects400(raw);
});

test('host allowlist is overridable from the environment', () => {
  assert.deepEqual([...allowedHostsFromEnv({})], ['reelfren.net', 'www.reelfren.net']);
  assert.deepEqual([...allowedHostsFromEnv({ PAGE_FETCH_ALLOWED_HOSTS: ' A.example , b.example,' })], ['a.example', 'b.example']);
});

test('the fetch profile never coincides with the download profile', () => {
  assert.equal(
    resolveProfileDir({ CHROME_USER_DATA_DIR: '/app/.chrome-profile' }),
    path.join('/app/.chrome-profile', 'pagefetch-profile')
  );
  assert.equal(resolveProfileDir({ PAGE_FETCH_CHROME_USER_DATA_DIR: '/x/y' }), path.resolve('/x/y'));
  assert.notEqual(resolveProfileDir({}), '');
});

test('recognises the Cloudflare interstitial only on 403/503', () => {
  assert.equal(isChallengeResponse({ status: 403, headers: {}, bodyBase64: b64('<title>Just a moment...</title>') }), true);
  assert.equal(isChallengeResponse({ status: 503, headers: {}, bodyBase64: b64('window._cf_chl_opt={}') }), true);
  assert.equal(isChallengeResponse({ status: 403, headers: { 'cf-mitigated': 'challenge' }, bodyBase64: '' }), true);
  assert.equal(isChallengeResponse({ status: 403, headers: {}, bodyBase64: b64('Forbidden') }), false);
  assert.equal(isChallengeResponse({ status: 200, headers: {}, bodyBase64: b64('Just a moment') }), false);
});

/**
 * A scripted browser. `routes` maps a URL to a list of responses served in order
 * (the last one repeats).
 */
function fakeDriver(routes = {}, hooks = {}) {
  const log = [];
  const served = new Map();
  let active = 0;
  let maxActive = 0;
  const driver = {
    log,
    get maxActive() { return maxActive; },
    async launch() {
      log.push('launch');
      return { browser: { id: log.length }, page: {} };
    },
    async navigate(page, url) {
      log.push(`navigate ${url}`);
    },
    async waitForChallenge() {
      log.push('challenge');
      if (hooks.challenge) await hooks.challenge();
    },
    async fetchOnce(page, href) {
      active++;
      maxActive = Math.max(maxActive, active);
      try {
        log.push(`fetch ${href}`);
        if (hooks.fetch) await hooks.fetch(href);
        const list = routes[href];
        if (!list) return { kind: 'response', status: 404, headers: {}, bodyBase64: '' };
        const index = served.get(href) || 0;
        served.set(href, index + 1);
        return list[Math.min(index, list.length - 1)];
      } finally {
        active--;
      }
    },
    async close() {
      log.push('close');
    }
  };
  return driver;
}

const ok = (body, headers = {}) => ({
  kind: 'response',
  status: 200,
  headers: { 'content-type': 'application/xml', 'set-cookie': 'x=1', ...headers },
  bodyBase64: b64(body)
});

test('navigates to the origin once, then fetches raw bytes in-page', async () => {
  const driver = fakeDriver({
    'https://reelfren.net/sitemap.xml': [ok('<sitemapindex/>', { etag: '"e1"' })],
    'https://reelfren.net/robots.txt': [ok('User-agent: *', { 'content-type': 'text/plain' })]
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });

  const first = await fetcher.fetch('https://reelfren.net/sitemap.xml');
  assert.equal(first.status, 200);
  assert.equal(first.finalUrl, 'https://reelfren.net/sitemap.xml');
  assert.deepEqual(first.headers, { 'content-type': 'application/xml', etag: '"e1"' }, 'only the header subset');
  assert.equal(Buffer.from(first.bodyBase64, 'base64').toString(), '<sitemapindex/>');

  await fetcher.fetch('https://reelfren.net/robots.txt');
  assert.deepEqual(driver.log, [
    'launch',
    'navigate https://reelfren.net/',
    'challenge',
    'fetch https://reelfren.net/sitemap.xml',
    'fetch https://reelfren.net/robots.txt'
  ]);
  await fetcher.close();
});

test('an upstream 404 or 403 is a result, not an endpoint error', async () => {
  const driver = fakeDriver({
    'https://reelfren.net/drama/reelygo/1': [{ kind: 'response', status: 403, headers: {}, bodyBase64: b64('Forbidden') }]
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });
  assert.equal((await fetcher.fetch('https://reelfren.net/drama/reelygo/1')).status, 403);
  assert.equal((await fetcher.fetch('https://reelfren.net/missing')).status, 404);
});

test('a challenge mid-session re-clears the origin and retries once', async () => {
  const challenge = { kind: 'response', status: 403, headers: {}, bodyBase64: b64('<title>Just a moment...</title>') };
  const driver = fakeDriver({ 'https://reelfren.net/a': [challenge, ok('fine')] });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });

  const result = await fetcher.fetch('https://reelfren.net/a');
  assert.equal(result.status, 200);
  assert.deepEqual(driver.log.filter(l => l.startsWith('navigate')), [
    'navigate https://reelfren.net/',
    'navigate https://reelfren.net/'
  ]);
});

test('a persistent challenge is returned as the upstream status after one retry', async () => {
  const challenge = { kind: 'response', status: 403, headers: {}, bodyBase64: b64('_cf_chl_opt') };
  const driver = fakeDriver({ 'https://reelfren.net/a': [challenge] });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });

  const result = await fetcher.fetch('https://reelfren.net/a');
  assert.equal(result.status, 403);
  assert.equal(driver.log.filter(l => l.startsWith('fetch')).length, 2);
});

test('follows allowlisted redirects hop by hop and reports the final URL', async () => {
  const driver = fakeDriver({
    'https://reelfren.net/drama/reelygo/1-slug': [{ kind: 'response', status: 308, headers: { location: '/drama/reelygo/1' }, bodyBase64: '' }],
    'https://reelfren.net/drama/reelygo/1': [{ kind: 'response', status: 301, headers: { location: 'https://www.reelfren.net/drama/reelygo/1' }, bodyBase64: '' }],
    'https://www.reelfren.net/drama/reelygo/1': [ok('<html>')]
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });

  const result = await fetcher.fetch('https://reelfren.net/drama/reelygo/1-slug');
  assert.equal(result.status, 200);
  assert.equal(result.finalUrl, 'https://www.reelfren.net/drama/reelygo/1');
  // A different origin is visited (and its challenge cleared) before fetching from it.
  assert.ok(driver.log.includes('navigate https://www.reelfren.net/'));
});

test('refuses redirects that leave the allowlist or hit forbidden targets', async () => {
  for (const location of [
    'https://evil.example/x',
    'http://reelfren.net/x',
    'https://127.0.0.1/x',
    'https://reelfren.net/api/home',
    'https://reelfren.net:8443/x',
    'https://u:p@reelfren.net/x'
  ]) {
    const driver = fakeDriver({
      'https://reelfren.net/r': [{ kind: 'response', status: 302, headers: { location }, bodyBase64: '' }]
    });
    const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });
    await assert.rejects(fetcher.fetch('https://reelfren.net/r'), err => {
      assert.equal(err.status, 502, location);
      assert.match(err.message, /Refused redirect/);
      return true;
    });
    assert.equal(driver.log.filter(l => l.startsWith('fetch')).length, 1, `${location} was never requested`);
  }
});

test('caps redirect chains and requires a Location', async () => {
  const loop = { kind: 'response', status: 302, headers: { location: '/loop' }, bodyBase64: '' };
  const driver = fakeDriver({ 'https://reelfren.net/loop': [loop], 'https://reelfren.net/bare': [{ kind: 'response', status: 302, headers: {}, bodyBase64: '' }] });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0, maxRedirects: 5 });
  await assert.rejects(fetcher.fetch('https://reelfren.net/loop'), /Too many redirects/);
  assert.equal(driver.log.filter(l => l === 'fetch https://reelfren.net/loop').length, 6);
  await assert.rejects(fetcher.fetch('https://reelfren.net/bare'), /without a Location/);
});

test('maps oversized bodies, timeouts and browser failures to endpoint statuses', async () => {
  const driver = fakeDriver({
    'https://reelfren.net/big': [{ kind: 'tooLarge' }],
    'https://reelfren.net/slow': [{ kind: 'timeout' }],
    'https://reelfren.net/broken': [{ kind: 'error', message: 'TypeError: Failed to fetch' }]
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });
  await assert.rejects(fetcher.fetch('https://reelfren.net/big'), err => err.status === 413);
  await assert.rejects(fetcher.fetch('https://reelfren.net/slow'), err => err.status === 504);
  await assert.rejects(fetcher.fetch('https://reelfren.net/broken'), err => err.status === 502);
});

test('a hung driver call times out with 504 and the browser is recycled', async () => {
  let hang = true;
  const driver = fakeDriver({ 'https://reelfren.net/a': [ok('x')] }, {
    fetch: () => (hang ? new Promise(() => {}) : undefined)
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0, fetchTimeoutMs: 10, driverGraceMs: 10 });
  await assert.rejects(fetcher.fetch('https://reelfren.net/a'), err => err.status === 504);
  hang = false;
  assert.equal((await fetcher.fetch('https://reelfren.net/a')).status, 200);
  assert.equal(driver.log.filter(l => l === 'launch').length, 2);
  assert.ok(driver.log.includes('close'));
});

test('a failed challenge is a 502 and the next request tries again', async () => {
  let fail = true;
  const driver = fakeDriver({ 'https://reelfren.net/a': [ok('x')] }, {
    challenge: () => { if (fail) throw new Error('Failed to resolve the Cloudflare challenge within 60s.'); }
  });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0, challengeAttempts: 2 });
  await assert.rejects(fetcher.fetch('https://reelfren.net/a'), err => err.status === 502);
  assert.equal(driver.log.filter(l => l === 'challenge').length, 2, 'bounded attempts');
  fail = false;
  assert.equal((await fetcher.fetch('https://reelfren.net/a')).status, 200);
});

test('requests are serialised through one page', async () => {
  const driver = fakeDriver({}, { fetch: () => new Promise(r => setTimeout(r, 5)) });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });
  const urls = ['a', 'b', 'c', 'd'].map(p => `https://reelfren.net/${p}`);
  await Promise.all(urls.map(u => fetcher.fetch(u)));
  assert.equal(driver.maxActive, 1);
  assert.deepEqual(driver.log.filter(l => l.startsWith('fetch')), urls.map(u => `fetch ${u}`), 'in arrival order');
  assert.equal(driver.log.filter(l => l === 'launch').length, 1);
});

test('a full queue answers 429 and invalid URLs never enter it', async () => {
  let release;
  const gate = new Promise(r => { release = r; });
  const driver = fakeDriver({}, { fetch: () => gate });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0, maxQueue: 2 });
  const a = fetcher.fetch('https://reelfren.net/a');
  const b = fetcher.fetch('https://reelfren.net/b');
  await assert.rejects(fetcher.fetch('https://reelfren.net/c'), err => err.status === 429);
  await assert.rejects(fetcher.fetch('https://evil.example/'), err => err.status === 400);
  release();
  await Promise.all([a, b]);
  assert.equal(fetcher.stats().pending, 0);
  assert.equal((await fetcher.fetch('https://reelfren.net/d')).status, 404, 'queue drains');
});

test('a queued request whose client went away is skipped', async () => {
  let release;
  const gate = new Promise(r => { release = r; });
  const driver = fakeDriver({}, { fetch: href => (href.endsWith('/a') ? gate : undefined) });
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 0 });
  const controller = new AbortController();
  const a = fetcher.fetch('https://reelfren.net/a');
  const b = fetcher.fetch('https://reelfren.net/b', { signal: controller.signal });
  controller.abort();
  release();
  await a;
  await assert.rejects(b, err => err.status === 499);
  assert.ok(!driver.log.includes('fetch https://reelfren.net/b'));
});

test('the browser closes after the idle timeout and relaunches on demand', async () => {
  const driver = fakeDriver({});
  const fetcher = createPageFetcher({ driver, hosts: HOSTS, idleMs: 20 });
  await fetcher.fetch('https://reelfren.net/a');
  assert.equal(fetcher.stats().open, true);
  await new Promise(r => setTimeout(r, 60));
  assert.equal(fetcher.stats().open, false);
  assert.ok(driver.log.includes('close'));
  await fetcher.fetch('https://reelfren.net/b');
  assert.equal(driver.log.filter(l => l === 'launch').length, 2);
  await fetcher.close();
});
