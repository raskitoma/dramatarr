'use strict';

// Discovery time limits, Cloudflare loop detection, structured logs and saved-profile reuse.
// Everything here runs against fakes: no browser, no network.

const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('fs');
const os = require('os');
const path = require('path');
const { spawn } = require('child_process');

// extractor.js destructures `connect` when it loads, so the fake must be in place first.
const realBrowserPath = require.resolve('puppeteer-real-browser');
const connectCalls = [];
let connectImpl = async () => { throw new Error('connect not scripted'); };
require.cache[realBrowserPath] = {
  id: realBrowserPath, filename: realBrowserPath, loaded: true,
  exports: { connect: async options => { connectCalls.push(structuredClone(options)); return connectImpl(options); } }
};

const { sourceProvider, classifyCandidates, searchWithPage, providerFailure } = require('../src/discovery');
const { waitForChallenge, killStaleProfileChrome, chromeConnectionRetries, extractDramaVideoUris } = require('../src/extractor');
const { logEvent } = require('../src/log');

/** Captures the JSON lines logEvent writes while `fn` runs. */
async function captureLogs(fn) {
  const lines = [];
  const original = console.log;
  console.log = line => lines.push(line);
  try {
    await fn();
  } finally {
    console.log = original;
  }
  return lines.map(line => JSON.parse(line));
}

function tagged(message, code) {
  return Object.assign(new Error(message), { code });
}

// --- Reelfren ---------------------------------------------------------------------------

test('reelfren.net maps its subprovider, or itself, and keeps the id match', () => {
  assert.equal(sourceProvider('https://reelfren.net/drama/reelygo/20742'), 'reelfren');
  assert.equal(sourceProvider('https://www.reelfren.net/drama/reelshort/abc'), 'reelshort');
  assert.equal(sourceProvider('https://reelfren.net/about'), 'reelfren');
  assert.equal(sourceProvider('https://reelfren.net.evil/drama/reelshort/abc'), null);
  const [match, other] = classifyCandidates([
    { url: 'https://reelfren.dramafren.org/index.php?page=watch&id=20742&lang=es', title: 'Otra' },
    { url: 'https://reelfren.dramafren.org/index.php?page=watch&id=99999&lang=es', title: 'Otra' }
  ], 'Something', 'https://reelfren.net/drama/reelygo/20742');
  assert.equal(match.provider, 'reelfren');
  assert.equal(match.externalId, '20742');
  assert.equal(match.idMatch, true);
  assert.equal(other.idMatch, false);
});

// --- waitForChallenge -------------------------------------------------------------------

function challengePage(hrefs) {
  let calls = 0;
  return {
    mainFrame: () => ({}),
    on() {},
    off() {},
    evaluate: async () => ({
      title: 'Just a moment...',
      href: hrefs(calls++),
      hasChallenge: true,
      blocked: false,
      ready: false
    })
  };
}

test('a challenge that keeps reloading itself is abandoned long before the timeout', async () => {
  const page = challengePage(n => `https://reelshort.dramafren.org/?__cf_chl_rt_tk=token-${n}`);
  const started = Date.now();
  await assert.rejects(waitForChallenge(page, 90_000, () => {}, { maxReloads: 2 }),
    err => err.code === 'challenge_loop' && /looped/.test(err.message));
  assert.ok(Date.now() - started < 10_000, 'gave up early');
});

test('a challenge that sits still is not a loop; it times out as a challenge', async () => {
  const page = challengePage(() => 'https://reelshort.dramafren.org/?__cf_chl_rt_tk=same');
  await assert.rejects(waitForChallenge(page, 1500, () => {}, { maxReloads: 2 }),
    err => err.code === 'challenge_timeout');
});

test('an aborted signal ends the challenge wait at once', async () => {
  const controller = new AbortController();
  const page = challengePage(() => 'https://reelshort.dramafren.org/');
  setTimeout(() => controller.abort(), 50);
  const started = Date.now();
  await assert.rejects(waitForChallenge(page, 90_000, () => {}, { signal: controller.signal }),
    err => err.code === 'aborted');
  assert.ok(Date.now() - started < 1500);
});

// --- searchWithPage ---------------------------------------------------------------------

const SOURCE = 'https://www.reelshort.com/movie/6a0f8432be29f7108105f4f8';
const handle = value => ({ dispose: async () => {}, jsonValue: async () => value });

/** A page where navigation runs `goto(href, count)` and a search answers with `found`. */
function searchPage({ goto, found = [], waitForSelector = async () => {} }) {
  const gotos = [];
  let evaluations = 0;
  return {
    gotos,
    mainFrame: () => ({}),
    on() {},
    off() {},
    goto: async href => { gotos.push(href); return goto(href, gotos.length); },
    waitForFunction: async () => handle('results'),
    waitForSelector,
    evaluate: async () => (evaluations++ % 2 === 0
      ? { action: '/index.php', method: 'get', name: 'q', fields: [['page', 'search']], languages: [], direct: null }
      : found)
  };
}

test('a DNS failure skips the provider\'s other languages immediately', async () => {
  let challenges = 0;
  const page = searchPage({ goto: () => { throw new Error('net::ERR_NAME_NOT_RESOLVED at https://reelshort.dramafren.org/'); } });
  const logs = await captureLogs(async () => {
    const result = await searchWithPage(page, { query: 'X', sourceUrl: SOURCE, languages: ['es', 'en', 'pt'] },
      async () => { challenges++; });
    assert.equal(page.gotos.length, 1);
    assert.equal(challenges, 0);
    assert.equal(result.errors.length, 1);
    assert.match(result.errors[0].error, /skipped en, pt$/);
    assert.equal(result.timedOut, false);
  });
  assert.ok(logs.some(l => l.event === 'discovery_provider_skipped' && l.reason === 'dns' && l.language === 'en,pt'));
});

test('a challenge failure on one language skips the rest of that provider', async () => {
  let challenges = 0;
  const page = searchPage({ goto: () => null });
  const result = await captureLogs(() => searchWithPage(page, { query: 'X', sourceUrl: SOURCE, languages: ['es', 'en'] },
    async () => { challenges++; throw tagged('Cloudflare challenge looped (3 reloads without clearing).', 'challenge_loop'); }));
  assert.equal(challenges, 1);
  assert.equal(page.gotos.length, 1);
  assert.equal(providerFailure(tagged('x', 'challenge_timeout')), 'challenge');
  assert.equal(providerFailure(new Error('HTTP 503')), 'http_5xx');
  assert.equal(providerFailure(new Error('Waiting for selector failed')), null);
  assert.ok(result.some(l => l.event === 'discovery_provider_skipped' && l.reason === 'challenge_loop'));
});

test('an ordinary page failure still tries the next language', async () => {
  const page = searchPage({ goto: () => null, waitForSelector: async () => { throw new Error('Waiting for selector failed'); } });
  const result = await captureLogs(() => searchWithPage(page, { query: 'X', sourceUrl: SOURCE, languages: ['es', 'en'] }, async () => {}));
  assert.equal(page.gotos.length, 2);
  assert.equal(result.filter(l => l.event === 'discovery_search_outcome' && l.outcome === 'error').length, 2);
});

test('the overall limit returns partial candidates with timedOut', async () => {
  const watch = 'https://reelshort.dramafren.org/index.php?page=watch&id=6a0f8432be29f7108105f4f8&lang=es';
  // Spanish completes; the English home page never answers.
  const page = searchPage({
    goto: (href, count) => (count <= 2 ? null : new Promise(() => {})),
    found: [{ url: watch, title: 'El Rey Dragón', language: 'es' }]
  });
  const started = Date.now();
  let result;
  const logs = await captureLogs(async () => {
    result = await searchWithPage(page, { query: 'X', sourceUrl: SOURCE, languages: ['es', 'en'], maxDurationMs: 300, jobId: 'a'.repeat(32) },
      async () => {});
  });
  assert.ok(Date.now() - started < 3000);
  assert.equal(result.timedOut, true);
  assert.deepEqual(result.candidates.map(c => [c.url, c.idMatch]), [[watch, true]]);
  assert.match(result.errors.at(-1).error, /overall time limit/);
  assert.ok(logs.some(l => l.event === 'discovery_overall_timeout' && l.timedOut === true && l.candidatesCount === 1));
});

test('watch links already found survive a timeout during a detail page', async () => {
  const watch = 'https://reelshort.dramafren.org/index.php?page=watch&id=6a0f8432be29f7108105f4f8&lang=es';
  const detail = 'https://reelshort.dramafren.org/index.php?page=detail&id=ffffffffffffffffffffffff&lang=es';
  // Home and results load; the detail page (listed first) never answers.
  const page = searchPage({
    goto: (href, count) => (count <= 2 ? null : new Promise(() => {})),
    found: [{ url: detail, title: 'Otro', language: 'es' }, { url: watch, title: 'El Rey Dragón', language: 'es' }]
  });
  let result;
  await captureLogs(async () => {
    result = await searchWithPage(page, { query: 'X', sourceUrl: SOURCE, languages: ['es'], maxDurationMs: 300 },
      async () => {});
  });
  assert.equal(page.gotos.at(-1), detail);
  assert.equal(result.timedOut, true);
  assert.deepEqual(result.candidates.map(c => [c.url, c.idMatch]), [[watch, true]]);
});

// --- Structured logs --------------------------------------------------------------------

test('log lines are one JSON object with allow-listed fields and no secrets', async () => {
  const [line] = await captureLogs(() => logEvent('acquire_end', {
    jobId: 'job-1',
    reason: 'failed at https://reelshort.dramafren.org/index.php?page=watch&id=1&token=SECRET#frag\nnext',
    cookie: 'cf_clearance=SECRET',
    workerKey: 'SECRET',
    headers: { 'X-Worker-Key': 'SECRET' },
    query: 'SECRET',
    durationMs: 12,
    timedOut: false
  }));
  const text = JSON.stringify(line);
  assert.doesNotMatch(text, /SECRET|token=|cookie|workerKey|headers|query/i);
  assert.equal(line.event, 'acquire_end');
  assert.equal(line.jobId, 'job-1');
  assert.equal(line.durationMs, 12);
  assert.equal(line.timedOut, false);
  assert.equal(line.reason, 'failed at https://reelshort.dramafren.org/index.php next');
  assert.ok(!Number.isNaN(Date.parse(line.ts)));
});

// --- Saved profile ----------------------------------------------------------------------

/** Starts a long-lived process named `chrome` holding `--user-data-dir=<profile>`. */
function fakeChrome(profile) {
  const bin = fs.mkdtempSync(path.join(os.tmpdir(), 'fake-chrome-'));
  fs.symlinkSync(process.execPath, path.join(bin, 'chrome'));
  const child = spawn('./chrome', ['-e', 'setInterval(() => {}, 1000)', '--', `--user-data-dir=${profile}`],
    { cwd: bin, stdio: 'ignore' });
  const exited = new Promise(resolve => child.once('exit', (code, signal) => resolve(signal || code)));
  return { child, exited, cleanup: () => { try { child.kill('SIGKILL'); } catch {} fs.rmSync(bin, { recursive: true, force: true }); } };
}

/** How the fake Chrome exited, or 'still running' — a regression fails instead of hanging. */
function exitWithin(fake, ms) {
  return Promise.race([fake.exited, new Promise(resolve => setTimeout(resolve, ms, 'still running').unref())]);
}

async function running(child) {
  for (let i = 0; i < 50 && child.pid === undefined; i++) await new Promise(r => setTimeout(r, 20));
  await new Promise(r => setTimeout(r, 300)); // let it exec
}

test('the connection budget follows CHROME_LAUNCH_TIMEOUT_MS', () => {
  const saved = process.env.CHROME_LAUNCH_TIMEOUT_MS;
  try {
    delete process.env.CHROME_LAUNCH_TIMEOUT_MS;
    assert.equal(chromeConnectionRetries(), 120);
    process.env.CHROME_LAUNCH_TIMEOUT_MS = '90000';
    assert.equal(chromeConnectionRetries(), 180);
  } finally {
    if (saved === undefined) delete process.env.CHROME_LAUNCH_TIMEOUT_MS; else process.env.CHROME_LAUNCH_TIMEOUT_MS = saved;
  }
});

test('only a Chrome holding exactly this profile is stopped', async t => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'profile-'));
  const pidFile = path.join(profile, 'chrome.pid');
  t.after(() => fs.rmSync(profile, { recursive: true, force: true }));

  // A PID that is not Chrome: the stale file goes, the process stays.
  const other = spawn(process.execPath, ['-e', 'setInterval(() => {}, 1000)'], { stdio: 'ignore' });
  t.after(() => other.kill('SIGKILL'));
  fs.writeFileSync(pidFile, String(other.pid));
  assert.equal(await killStaleProfileChrome(profile), false);
  assert.equal(fs.existsSync(pidFile), false);
  assert.equal(other.exitCode, null);

  // Chrome on a different profile whose path merely starts with this one.
  const sibling = fakeChrome(`${profile}2`);
  t.after(sibling.cleanup);
  await running(sibling.child);
  fs.writeFileSync(pidFile, String(sibling.child.pid));
  assert.equal(await killStaleProfileChrome(profile), false);
  assert.equal(sibling.child.exitCode, null);

  // A dead PID.
  fs.writeFileSync(pidFile, '999999');
  assert.equal(await killStaleProfileChrome(profile), false);

  // The real orphan.
  const orphan = fakeChrome(profile);
  t.after(orphan.cleanup);
  await running(orphan.child);
  fs.writeFileSync(pidFile, String(orphan.child.pid));
  const logs = await captureLogs(async () => assert.equal(await killStaleProfileChrome(profile), true));
  assert.equal(await exitWithin(orphan, 5000), 'SIGTERM');
  assert.equal(fs.existsSync(pidFile), false);
  assert.ok(logs.some(l => l.event === 'browser_stale_pid_killed' && l.outcome === 'sigterm'));
});

test('a failed launch stops its orphaned Chrome before falling back to a fresh profile', async t => {
  const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'profile-'));
  t.after(() => fs.rmSync(profile, { recursive: true, force: true }));
  let orphan;
  t.after(() => orphan?.cleanup());
  connectCalls.length = 0;
  connectImpl = async options => {
    if (options.customConfig.userDataDir) {
      // chrome-launcher gave up polling, but the Chrome it spawned keeps running.
      orphan = fakeChrome(profile);
      await running(orphan.child);
      fs.writeFileSync(path.join(profile, 'chrome.pid'), String(orphan.child.pid));
      throw new Error('connect ECONNREFUSED 127.0.0.1:9222');
    }
    return { page: { setDefaultNavigationTimeout() {} }, browser: { close: async () => {} } };
  };
  const stages = [];
  const logs = await captureLogs(() => assert.rejects(
    extractDramaVideoUris('https://dramafren.org/', {
      userDataDir: profile,
      onProgress: p => stages.push(p.stage),
      discovery: { query: '', sourceUrl: SOURCE, languages: ['es'] }
    }),
    /Invalid search/
  ));
  assert.equal(connectCalls.length, 2);
  assert.equal(connectCalls[0].customConfig.userDataDir, profile);
  assert.equal(connectCalls[0].customConfig.maxConnectionRetries, chromeConnectionRetries());
  assert.equal(connectCalls[1].customConfig.userDataDir, undefined);
  assert.equal(await exitWithin(orphan, 5000), 'SIGTERM');
  assert.ok(stages.includes('profile_reset'));
  const events = logs.map(l => l.event);
  assert.ok(events.indexOf('browser_stale_pid_killed') < events.indexOf('browser_profile_fallback'));
  assert.ok(events.includes('browser_profile_fallback'));
});
