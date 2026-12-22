'use strict';

// POST /api/fetch: authentication, validation and status mapping, against a fake
// fetcher. Separate file (and so a separate process) because it sets
// DRAMATARR_WORKER_KEY, which changes the auth behaviour of every route.

const test = require('node:test');
const assert = require('node:assert/strict');
const { after, before } = require('node:test');

const { server, setPageFetcher } = require('../server');
const { PageFetchError } = require('../src/pagefetch');

const KEY = 'test-worker-key-0123456789';
let origin;
const calls = [];

before(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${server.address().port}`;
  setPageFetcher({
    async fetch(url) {
      calls.push(url);
      if (url.endsWith('/full')) throw new PageFetchError(429, 'Fetch queue is full.');
      if (url.endsWith('/big')) throw new PageFetchError(413, 'too large');
      if (url.endsWith('/slow')) throw new PageFetchError(504, 'timed out');
      if (url.endsWith('/boom')) throw new Error('browser crashed');
      if (url.endsWith('/forbidden')) return { status: 403, finalUrl: url, headers: {}, bodyBase64: '' };
      return { status: 200, finalUrl: url, headers: { 'content-type': 'text/plain' }, bodyBase64: Buffer.from('ok').toString('base64') };
    },
    close() {}
  });
});

after(async () => {
  delete process.env.DRAMATARR_WORKER_KEY;
  await new Promise(resolve => server.close(resolve));
});

function post(body, key, extraHeaders = {}) {
  const headers = { 'Content-Type': 'application/json', ...extraHeaders };
  if (key !== undefined) headers['x-worker-key'] = key;
  return fetch(`${origin}/api/fetch`, { method: 'POST', headers, body: JSON.stringify(body) });
}

test('answers 503 when no worker key is configured', async () => {
  delete process.env.DRAMATARR_WORKER_KEY;
  const response = await post({ url: 'https://reelfren.net/' });
  assert.equal(response.status, 503);
  assert.equal(calls.length, 0);
});

test('rejects a missing or wrong worker key with 401', async () => {
  process.env.DRAMATARR_WORKER_KEY = KEY;
  assert.equal((await post({ url: 'https://reelfren.net/' })).status, 401);
  assert.equal((await post({ url: 'https://reelfren.net/' }, 'nope')).status, 401);
  assert.equal((await post({ url: 'https://reelfren.net/' }, KEY + 'x')).status, 401);
  assert.equal(calls.length, 0);
});

test('keeps refusing cross-origin callers', async () => {
  process.env.DRAMATARR_WORKER_KEY = KEY;
  const response = await post({ url: 'https://reelfren.net/' }, KEY, { Origin: 'https://evil.example' });
  assert.equal(response.status, 403);
});

test('rejects invalid URLs with 400 before reaching the browser', async () => {
  process.env.DRAMATARR_WORKER_KEY = KEY;
  for (const url of ['http://reelfren.net/', 'https://evil.example/', 'https://reelfren.net/api/home', 'https://127.0.0.1/', '']) {
    const response = await post({ url }, KEY);
    assert.equal(response.status, 400, url);
  }
  const malformed = await fetch(`${origin}/api/fetch`, {
    method: 'POST', headers: { 'x-worker-key': KEY }, body: '{nope'
  });
  assert.equal(malformed.status, 400);
  assert.equal(calls.length, 0);
});

test('returns the upstream result, including upstream errors, as 200', async () => {
  process.env.DRAMATARR_WORKER_KEY = KEY;
  const okResponse = await post({ url: 'https://reelfren.net/robots.txt' }, KEY);
  assert.equal(okResponse.status, 200);
  const body = await okResponse.json();
  assert.equal(body.status, 200);
  assert.equal(Buffer.from(body.bodyBase64, 'base64').toString(), 'ok');

  const forbidden = await post({ url: 'https://reelfren.net/forbidden' }, KEY);
  assert.equal(forbidden.status, 200);
  assert.equal((await forbidden.json()).status, 403);
});

test('maps fetcher failures to endpoint statuses', async () => {
  process.env.DRAMATARR_WORKER_KEY = KEY;
  assert.equal((await post({ url: 'https://reelfren.net/full' }, KEY)).status, 429);
  assert.equal((await post({ url: 'https://reelfren.net/big' }, KEY)).status, 413);
  assert.equal((await post({ url: 'https://reelfren.net/slow' }, KEY)).status, 504);
  assert.equal((await post({ url: 'https://reelfren.net/boom' }, KEY)).status, 502);
});
