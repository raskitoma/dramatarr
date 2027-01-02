'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const test = require('node:test');
const assert = require('node:assert/strict');
const { after, before } = require('node:test');

const {
  parseMaxConcurrency,
  createConcurrencyPool,
  seedProfileDir,
  markBrowserProfileActive,
  markBrowserProfileInactive,
} = require('../src/profile-pool');
const { killStaleProfileChrome } = require('../src/extractor');
const { server, workerPool } = require('../server');

test('parseMaxConcurrency defaults to 2 and clamps to [1, 8]', () => {
  assert.equal(parseMaxConcurrency(undefined), 2);
  assert.equal(parseMaxConcurrency(''), 2);
  assert.equal(parseMaxConcurrency('0'), 2);
  assert.equal(parseMaxConcurrency('-3'), 2);
  assert.equal(parseMaxConcurrency('1'), 1);
  assert.equal(parseMaxConcurrency('3'), 3);
  assert.equal(parseMaxConcurrency('99'), 8);
});

test('concurrency pool enforces slot limit and reuses freed slots', () => {
  const pool = createConcurrencyPool({ maxConcurrency: 2 });
  const s0 = pool.acquireSlot();
  const s1 = pool.acquireSlot();
  const s2 = pool.acquireSlot();

  assert.equal(s0.slot, 0);
  assert.equal(s1.slot, 1);
  assert.equal(s2, null);
  assert.equal(pool.activeCount, 2);

  s0.release();
  assert.equal(pool.activeCount, 1);
  const s0Again = pool.acquireSlot();
  assert.equal(s0Again.slot, 0);

  s0Again.release();
  s1.release();
  assert.equal(pool.activeCount, 0);
});

test('checkoutProfile isolates concurrent slots and seeds cookies without lock files', () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'dramadown-pool-test-'));
  try {
    const primary = path.join(tmp, 'primary-profile');
    const slotRoot = path.join(tmp, 'slots');
    fs.mkdirSync(path.join(primary, 'Default', 'Network'), { recursive: true });
    fs.writeFileSync(path.join(primary, 'Local State'), '{"ok":true}');
    fs.writeFileSync(path.join(primary, 'Default', 'Network', 'Cookies'), 'cf_clearance=abc');
    fs.writeFileSync(path.join(primary, 'SingletonLock'), 'stale-lock');
    fs.writeFileSync(path.join(primary, 'chrome.pid'), '12345');

    const pool = createConcurrencyPool({ maxConcurrency: 2, slotRootDir: slotRoot });
    const l0 = pool.acquireSlot();
    const l1 = pool.acquireSlot();

    const p0 = pool.checkoutProfile(primary, l0.slot);
    const p1 = pool.checkoutProfile(primary, l1.slot);

    assert.equal(p0.isPrimary, true);
    assert.equal(p0.userDataDir, path.resolve(primary));
    assert.equal(p1.isPrimary, false);
    assert.notEqual(p1.userDataDir, p0.userDataDir);
    assert.equal(p1.seeded, true);

    assert.equal(fs.readFileSync(path.join(p1.userDataDir, 'Local State'), 'utf8'), '{"ok":true}');
    assert.equal(
      fs.readFileSync(path.join(p1.userDataDir, 'Default', 'Network', 'Cookies'), 'utf8'),
      'cf_clearance=abc'
    );
    assert.equal(fs.existsSync(path.join(p1.userDataDir, 'SingletonLock')), false);
    assert.equal(fs.existsSync(path.join(p1.userDataDir, 'chrome.pid')), false);

    p0.release();
    p1.release();
    l0.release();
    l1.release();
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('killStaleProfileChrome never kills an active profile directory', async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'dramadown-active-test-'));
  try {
    fs.writeFileSync(path.join(tmp, 'chrome.pid'), String(process.pid));
    let killCalled = false;
    markBrowserProfileActive(tmp);
    try {
      const killed = await killStaleProfileChrome(tmp, {
        inspect: () => ({ names: ['chrome'], args: `chrome --user-data-dir=${tmp}` }),
        kill: () => { killCalled = true; },
      });
      assert.equal(killed, false);
      assert.equal(killCalled, false);
    } finally {
      markBrowserProfileInactive(tmp);
    }
  } finally {
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test('server health and 409 guard reflect pool capacity', async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address();
  const origin = `http://127.0.0.1:${port}`;
  workerPool.reset();
  try {
    const h0 = await (await fetch(`${origin}/api/health`)).json();
    assert.equal(h0.activeJobs, 0);
    assert.equal(h0.maxConcurrency, workerPool.maxConcurrency);

    const leases = [];
    for (let i = 0; i < workerPool.maxConcurrency; i += 1) {
      leases.push(workerPool.acquireSlot());
    }
    const hFull = await (await fetch(`${origin}/api/health`)).json();
    assert.equal(hFull.activeJobs, workerPool.maxConcurrency);

    const busyRes = await fetch(`${origin}/api/extract-stream?url=https://example.com/watch`);
    assert.equal(busyRes.status, 409);

    for (const l of leases) l.release();
  } finally {
    workerPool.reset();
    await new Promise(resolve => server.close(resolve));
  }
});
