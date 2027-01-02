'use strict';

// FlareSolverr clearance for discovery and extraction. Mock FlareSolverr over local HTTP,
// fake pages: no browser, no outside network.

const test = require('node:test');
const assert = require('node:assert/strict');
const http = require('http');

const fs = require('../src/flaresolverr');
const { waitForChallenge } = require('../src/extractor');

const SECRET = 'cf-secret-value-should-never-be-logged';
const FS_UA = 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/152.0.0.0 Safari/537.36';
const WATCH = 'https://reelshort.dramafren.org/index.php?page=watch&id=6a0f8432be29f7108105f4f8&lang=es';

async function mockFlareSolverr(handler) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let body = '';
    req.on('data', chunk => { body += chunk; });
    req.on('end', async () => {
      const payload = JSON.parse(body || '{}');
      requests.push({ url: req.url, payload });
      const reply = await handler(payload, requests.length);
      res.writeHead(reply.http || 200, { 'content-type': 'application/json' });
      res.end(JSON.stringify(reply.body));
    });
  });
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  return {
    url: `http://127.0.0.1:${server.address().port}/v1`,
    requests,
    close: () => new Promise(resolve => server.close(resolve))
  };
}

function okSolution(extra = {}) {
  return {
    body: {
      status: 'ok',
      message: 'Challenge solved!',
      solution: {
        url: WATCH,
        status: 200,
        userAgent: FS_UA,
        cookies: [
          { name: 'cf_clearance', value: SECRET, domain: '.dramafren.org', path: '/', expires: Date.now() / 1000 + 3600, httpOnly: true, secure: true, sameSite: 'None' },
          { name: '__cf_bm', value: 'bm-' + SECRET, domain: '.dramafren.org', path: '/', expires: -1 },
          { name: 'foreign', value: 'x', domain: '.example.com', path: '/' },
          ...(extra.cookies || [])
        ]
      }
    }
  };
}

function failedSolution() {
  return { http: 500, body: { status: 'error', message: 'Error: Error solving the challenge. Timeout after 60.0 seconds.' } };
}

async function withEnv(vars, fn) {
  const saved = {};
  for (const [k, v] of Object.entries(vars)) {
    saved[k] = process.env[k];
    if (v === undefined) delete process.env[k]; else process.env[k] = v;
  }
  fs._cache.clear();
  try { return await fn(); } finally {
    for (const [k, v] of Object.entries(saved)) {
      if (v === undefined) delete process.env[k]; else process.env[k] = v;
    }
    fs._cache.clear();
  }
}

async function captureLogs(fn) {
  const lines = [];
  const original = console.log;
  console.log = line => lines.push(String(line));
  try { await fn(); } finally { console.log = original; }
  return lines;
}

function tagged(message, code) {
  return Object.assign(new Error(message), { code });
}

/** Fake page: `challenged()` says whether the current document is the interstitial. */
function fakePage({ href = WATCH, challenged }) {
  const page = {
    href,
    ua: [],
    cookies: [],
    gotos: [],
    url: () => page.href,
    setUserAgent: async (ua, metadata) => { page.ua.push({ ua, metadata }); },
    setCookie: async (...cookies) => { page.cookies.push(...cookies); },
    goto: async target => { page.gotos.push(target); page.href = target; return null; }
  };
  page.wait = async () => {
    if (challenged(page)) throw tagged('Cloudflare challenge looped (3 reloads without clearing).', 'challenge_loop');
  };
  return page;
}

test('endpoint normalization and disabled by default', async () => {
  assert.equal(fs.normalizeEndpoint('http://10.0.50.240:8191'), 'http://10.0.50.240:8191/v1');
  assert.equal(fs.normalizeEndpoint('http://10.0.50.240:8191/'), 'http://10.0.50.240:8191/v1');
  assert.equal(fs.normalizeEndpoint('http://flaresolverr:8191/v1'), 'http://flaresolverr:8191/v1');
  assert.equal(fs.normalizeEndpoint('not a url'), null);
  assert.equal(fs.normalizeEndpoint('ftp://x/v1'), null);
  await withEnv({ FLARESOLVERR_URL: undefined }, async () => {
    assert.equal(fs.isEnabled(), false);
    assert.equal(await fs.getClearance(WATCH), null);
  });
});

test('solves the challenged URL itself, keeps host cookies, caches per host', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const logs = await captureLogs(async () => {
        const first = await fs.getClearance(WATCH);
        assert.equal(first.userAgent, FS_UA);
        assert.deepEqual(first.cookies.map(c => c.name).sort(), ['__cf_bm', 'cf_clearance']);
        const second = await fs.getClearance('https://reelshort.dramafren.org/index.php?page=home&lang=en');
        assert.equal(second, first);
        const other = await fs.getClearance('https://freedrama.ai/en/show/x-12345678');
        assert.equal(other, null);
      });
      assert.equal(mock.requests.length, 1);
      assert.equal(mock.requests[0].url, '/v1');
      assert.equal(mock.requests[0].payload.cmd, 'request.get');
      assert.equal(mock.requests[0].payload.url, WATCH);
      assert.equal(mock.requests[0].payload.returnOnlyCookies, true);
      assert.ok(!logs.join('\n').includes(SECRET), 'cookie value leaked into logs');
    });
  } finally { await mock.close(); }
});

test('concurrent callers share one solve per host', async () => {
  const mock = await mockFlareSolverr(async () => { await new Promise(r => setTimeout(r, 50)); return okSolution(); });
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const results = await Promise.all([fs.getClearance(WATCH), fs.getClearance(WATCH), fs.getClearance(WATCH)]);
      assert.equal(mock.requests.length, 1);
      assert.ok(results.every(r => r === results[0] && r));
    });
  } finally { await mock.close(); }
});

test('expired cache entries are solved again', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const first = await fs.getClearance(WATCH);
      first.expiresAt = Date.now() - 1;
      const second = await fs.getClearance(WATCH);
      assert.notEqual(second, first);
      assert.equal(mock.requests.length, 2);
    });
  } finally { await mock.close(); }
});

test('cache expiry honours the cf_clearance cookie expiry', async () => {
  const soon = Date.now() / 1000 + 300;
  const mock = await mockFlareSolverr(() => {
    const reply = okSolution();
    reply.body.solution.cookies[0].expires = soon;
    return reply;
  });
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const entry = await fs.getClearance(WATCH);
      assert.ok(entry.expiresAt <= soon * 1000 - 59_000 && entry.expiresAt > soon * 1000 - 61_000);
    });
  } finally { await mock.close(); }
});

test('a failed solve returns null and starts a cooldown', async () => {
  const mock = await mockFlareSolverr(() => failedSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      assert.equal(await fs.getClearance(WATCH), null);
      assert.equal(await fs.getClearance(WATCH), null);
      assert.equal(mock.requests.length, 1);
    });
  } finally { await mock.close(); }
});

test('a solution without cf_clearance is not cached', async () => {
  const mock = await mockFlareSolverr(() => {
    const reply = okSolution();
    reply.body.solution.cookies = [];
    return reply;
  });
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      assert.equal(await fs.getClearance(WATCH), null);
    });
  } finally { await mock.close(); }
});

test('challenge that clears on its own never calls FlareSolverr', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const page = fakePage({ challenged: () => false });
      await fs.clearChallenge(page, 1000, () => {}, {}, page.wait);
      assert.equal(mock.requests.length, 0);
      assert.equal(page.ua.length, 0);
    });
  } finally { await mock.close(); }
});

test('looping challenge: clearance injected with matching UA, page reloaded, then passes', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      let cleared = false;
      const page = fakePage({ challenged: () => !cleared });
      const goto = page.goto;
      page.goto = async target => { await goto(target); cleared = page.cookies.some(c => c.name === 'cf_clearance'); };
      const logs = await captureLogs(() => fs.clearChallenge(page, 1000, () => {}, { reloadUrl: WATCH }, page.wait));
      assert.equal(mock.requests.length, 1);
      assert.deepEqual(page.gotos, [WATCH]);
      assert.equal(page.ua[0].ua, FS_UA);
      assert.equal(page.ua[0].metadata.platform, 'Linux');
      assert.equal(page.ua[0].metadata.brands.find(b => b.brand === 'Google Chrome').version, '152');
      const clearance = page.cookies.find(c => c.name === 'cf_clearance');
      assert.equal(clearance.value, SECRET);
      assert.equal(clearance.domain, '.dramafren.org');
      assert.equal(clearance.sameSite, 'None');
      assert.ok(!logs.join('\n').includes(SECRET), 'cookie value leaked into logs');

      // A later navigation on the same host reuses the cached clearance without solving again.
      const next = fakePage({ challenged: () => false });
      assert.equal(await fs.applyCachedClearance(next, 'https://reelshort.dramafren.org/index.php?page=home&lang=es'), true);
      assert.equal(await fs.applyCachedClearance(next, 'https://reelshort.dramafren.org/index.php?page=home&lang=es'), false);
      assert.equal(next.ua[0].ua, FS_UA);
      assert.equal(mock.requests.length, 1);
    });
  } finally { await mock.close(); }
});

test('when FlareSolverr fails, the original challenge error is rethrown', async () => {
  const mock = await mockFlareSolverr(() => failedSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const page = fakePage({ challenged: () => true });
      await assert.rejects(fs.clearChallenge(page, 1000, () => {}, {}, page.wait),
        err => err.code === 'challenge_loop');
      assert.equal(page.gotos.length, 0);
      assert.equal(mock.requests.length, 1);
    });
  } finally { await mock.close(); }
});

test('when the clearance is rejected, the error propagates and the clearance is dropped', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const page = fakePage({ challenged: () => true });
      await assert.rejects(fs.clearChallenge(page, 1000, () => {}, {}, page.wait),
        err => err.code === 'challenge_loop');
      assert.equal(page.gotos.length, 1);
      assert.equal(fs._cache.peek('reelshort.dramafren.org'), null);
    });
  } finally { await mock.close(); }
});

test('disabled: challenge errors propagate untouched and nothing is injected', async () => {
  await withEnv({ FLARESOLVERR_URL: undefined }, async () => {
    const page = fakePage({ challenged: () => true });
    await assert.rejects(fs.clearChallenge(page, 1000, () => {}, {}, page.wait), err => err.code === 'challenge_loop');
    assert.equal(page.cookies.length, 0);
    assert.equal(await fs.applyCachedClearance(page, WATCH), false);
  });
});

test('non-challenge errors and unsupported hosts are not sent to FlareSolverr', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const blocked = fakePage({ challenged: () => false });
      await assert.rejects(fs.clearChallenge(blocked, 1000, () => {}, {}, async () => { throw tagged('block page', 'blocked'); }),
        err => err.code === 'blocked');
      const other = fakePage({ href: 'https://freedrama.ai/en/show/x-12345678', challenged: () => true });
      await assert.rejects(fs.clearChallenge(other, 1000, () => {}, {}, other.wait), err => err.code === 'challenge_loop');
      assert.equal(mock.requests.length, 0);
    });
  } finally { await mock.close(); }
});

test('real waitForChallenge loop error triggers the solver', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      let token = 0;
      let cleared = false;
      const page = fakePage({ challenged: () => !cleared });
      page.evaluate = async () => cleared
        ? { title: 'Watch', href: WATCH, hasChallenge: false, blocked: false }
        : { title: 'Just a moment...', href: `${WATCH}&__cf_chl_rt_tk=t${token++}`, hasChallenge: true, blocked: false };
      const goto = page.goto;
      page.goto = async target => { await goto(target); cleared = page.cookies.some(c => c.name === 'cf_clearance'); };
      await fs.clearChallenge(page, 30_000, () => {}, { maxReloads: 2 }, waitForChallenge);
      assert.equal(cleared, true);
      assert.equal(mock.requests.length, 1);
    });
  } finally { await mock.close(); }
});

test('userAgentMetadata follows the UA platform', () => {
  assert.equal(fs.userAgentMetadata(FS_UA).platform, 'Linux');
  assert.equal(fs.userAgentMetadata('Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/140.0.0.0 Safari/537.36').platform, 'Windows');
  assert.equal(fs.userAgentMetadata('Mozilla/5.0 (Macintosh) Firefox/1'), undefined);
});

test('cancelling while FlareSolverr is solving stops waiting promptly', async () => {
  const mock = await mockFlareSolverr(async () => { await new Promise(r => setTimeout(r, 3000)); return okSolution(); });
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const page = fakePage({ challenged: () => true });
      const controller = new AbortController();
      setTimeout(() => controller.abort(), 100);
      const started = Date.now();
      await assert.rejects(fs.clearChallenge(page, 1000, () => {}, { signal: controller.signal }, page.wait),
        err => err.code === 'challenge_loop');
      assert.ok(Date.now() - started < 1500);
    });
  } finally { await mock.close(); }
});

test('discovery reload repeats the current document instead of a GET', async () => {
  const mock = await mockFlareSolverr(() => okSolution());
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      let cleared = false;
      const page = fakePage({ challenged: () => !cleared });
      page.reloads = 0;
      page.reload = async () => { page.reloads++; cleared = true; };
      await fs.clearChallenge(page, 1000, () => {}, {}, page.wait);
      assert.equal(page.reloads, 1);
      assert.equal(page.gotos.length, 0);
    });
  } finally { await mock.close(); }
});

test('solver diagnostics are not copied into logs', async () => {
  const mock = await mockFlareSolverr(() => ({ http: 500, body: { status: 'error', message: 'echo cf_clearance=' + SECRET } }));
  try {
    await withEnv({ FLARESOLVERR_URL: mock.url }, async () => {
      const logs = await captureLogs(() => fs.getClearance(WATCH));
      assert.ok(!logs.join('\n').includes(SECRET));
    });
  } finally { await mock.close(); }
});
