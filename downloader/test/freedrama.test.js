'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { before, after } = require('node:test');
const { EventEmitter, getEventListeners } = require('node:events');
const fs = require('node:fs');
const path = require('node:path');

// The Dramafren engine must never run for a FreeDrama title. Stub it so a call is visible.
let dramafrenExtractions = 0;
require.cache[require.resolve('../src/extractor')] = { exports: {
  extractDramaVideoUris: async () => { dramafrenExtractions++; return { dramaTitle: 'X', episodes: [], candidates: [] }; },
  getChromeExecutablePath: () => undefined,
  clearProfileLocks: () => {}
}};

const discovery = require('../src/discovery');
const freedrama = require('../src/freedrama');
const {
  FreedramaError, freedramaProfileDir, parseSsrState, parseFreedramaPage, parseSeroval,
  matchFreedramaStreamUrl, pickBestRendition, captureEpisodeStream, acquireFreedramaSeries
} = freedrama;

const UUID = '05e6410b-5935-4668-acff-ec2f6185a3e1';
const OTHER_UUID = 'c53b8e59-48bf-47f9-bc2d-4feebe5515b8';
const SHOW = 'https://freedrama.ai/en/show/my-show-05e6410b';
const stream = (ordinal, height = 1080, uuid = UUID, lang = 'en') =>
  `https://cdn.freedrama.ai/bcdn_token=abc&expires=1&token_path=%2Fmedia%2F/media/series/${uuid}/episodes/${String(ordinal).padStart(4, '0')}/video/${lang}/${height}/index.m3u8`;

function page({ signedIn = false, locks = ['free', 'free', 'none'], extra = '', episodeCount = locks.length } = {}) {
  const episodes = locks.map((lock, i) => `$R[${20 + i}]={id:"e${i + 1}",ordinal:${i + 1},title:"",durationS:${70 + i},lock:"${lock}"}`).join(',');
  return String.raw`<html><head>
<script type="application/json" id="ssr-state">{"v":1,"session":{"identity":{"signedIn":${signedIn},"providers":${signedIn ? '["google"]' : '[]'},"displayName":"Private Person","avatarUrl":"https://x/a.png"}}}</script>
</head><body><script>self.$R=self.$R||[];_$HY.r["episodeSeries[\"my-show-05e6410b\"]"]=$R[0]=($R[1]=$R[2]()).p;
$R[9]=(()=>{globalThis.__freedramaPwned=1})();
$R[3]($R[1],$R[4]={series:$R[5]={id:"${UUID}",title:"My Show: \"Quoted\"",synopsis:"has $R[99]={bogus:1} inside",episodeCount:${episodeCount},path:"/show/my-show-05e6410b",slug:"my-show",freeEpisodes:2},provider:$R[6]={slug:"melolo",name:"Melolo"},episodes:$R[7]=[${episodes}],similar:$R[8]=[$R[5]],hot:!1,__proto__:{polluted:!0}})${extra}</script></body></html>`;
}

// --- URL validation --------------------------------------------------------------------------

test('accepts only freedrama.ai show pages', () => {
  for (const ok of [SHOW, `${SHOW}/1`, `${SHOW}/76/`, 'https://www.freedrama.ai/en/show/show-05e6410b/1',
    'https://freedrama.ai/pt-BR/show/a-b-c-05e6410b', 'https://freedrama.ai:443/en/show/x-05e6410b']) {
    assert.ok(discovery.isFreedramaUrl(ok), ok);
    assert.doesNotThrow(() => discovery.validateWatchUrl(ok), ok);
  }
  for (const bad of ['http://freedrama.ai/en/show/my-show-05e6410b', 'https://freedrama.ai/api/series/05e6410b',
    'https://freedrama.ai/media/series/x/index.m3u8', 'https://freedrama.ai/u/abc', 'https://freedrama.ai/c/abc',
    'https://freedrama.ai/en/categories/app/melolo', `${SHOW}?next=/api/`, `${SHOW}#x`, `${SHOW}/0`,
    'https://user:pw@freedrama.ai/en/show/my-show-05e6410b', 'https://freedrama.ai:8443/en/show/my-show-05e6410b',
    'https://freedrama.ai.evil.example/en/show/my-show-05e6410b', 'https://freedrama.ai/show/my-show-05e6410b',
    'https://freedrama.ai/en/show/my-show-05E6410B', 'https://freedrama.ai/en/show/my-show-05e6410', 'https://freedrama.ai/en/show/%2e%2e-05e6410b',
    'https://freedrama.ai/en/show/my-show-05e6410b/1/extra', 'https://cdn.freedrama.ai/en/show/my-show-05e6410b', 'not a url']) {
    assert.equal(discovery.isFreedramaUrl(bad), false, bad);
  }
  assert.throws(() => discovery.validateWatchUrl('https://freedrama.ai/api/x'), /freedrama\.ai show URL/);
  // Dramafren providers are untouched.
  assert.doesNotThrow(() => discovery.validateWatchUrl('https://reelshort.dramafren.org/index.php?page=watch&id=1'));
  assert.throws(() => discovery.validateWatchUrl('https://example.com/'), /Dramafren/);
});

test('parses the canonical show URL, language and id8', () => {
  assert.deepEqual(discovery.parseFreedramaUrl('https://www.freedrama.ai/en/show/guarded-by-a-queen-2-05e6410b/11'), {
    lang: 'en', slug: 'guarded-by-a-queen-2', id8: '05e6410b', episode: 11,
    canonical: 'https://freedrama.ai/en/show/guarded-by-a-queen-2-05e6410b'
  });
  assert.equal(discovery.parseFreedramaUrl('https://freedrama.ai/api/x'), null);
});

// --- page data -------------------------------------------------------------------------------

test('reads signed-in state from ssr-state without exposing the account name', () => {
  assert.deepEqual(parseSsrState(page()), { signedIn: false, providers: [] });
  assert.deepEqual(parseSsrState(page({ signedIn: true })), { signedIn: true, providers: ['google'] });
  assert.doesNotMatch(JSON.stringify(parseSsrState(page({ signedIn: true }))), /Private Person|avatar/);
  assert.equal(parseSsrState('<html></html>'), null);
  assert.equal(parseSsrState('<script type="application/json" id="ssr-state">{broken</script>'), null);
});

test('parses embedded $R series data without evaluating anything', () => {
  delete globalThis.__freedramaPwned;
  const series = parseFreedramaPage(page());
  assert.equal(globalThis.__freedramaPwned, undefined);
  assert.equal(({}).polluted, undefined);
  assert.equal(series.id, UUID);
  assert.equal(series.title, 'My Show: "Quoted"');
  assert.equal(series.episodeCount, 3);
  assert.equal(series.path, '/show/my-show-05e6410b');
  assert.equal(series.provider.slug, 'melolo');
  assert.deepEqual(series.episodes.map(e => [e.id, e.ordinal, e.durationS, e.lock]),
    [['e1', 1, 70, 'free'], ['e2', 2, 71, 'free'], ['e3', 3, 72, 'none']]);
  assert.equal(parseFreedramaPage(page(), { id8: '05e6410b' }).id, UUID);
  assert.equal(parseFreedramaPage(page(), { id8: 'c53b8e59' }), null, 'another title is never read as this one');
  assert.equal(parseFreedramaPage('<html>404</html>'), null);
  // A `$R[...]=` inside a string literal is text, not an assignment.
  assert.equal(parseSeroval('$R[1]="x $R[2]={a:1}"').has(2), false);
});

const FIXTURES = path.join(__dirname, '..', '..', 'catalogue', 'tests', 'fixtures');
test('parses the real captured Melolo and BlinkDrama watch pages', { skip: !fs.existsSync(path.join(FIXTURES, 'freedrama_melolo_detail.body')) }, () => {
  const melolo = fs.readFileSync(path.join(FIXTURES, 'freedrama_melolo_detail.body'), 'utf8');
  const blink = fs.readFileSync(path.join(FIXTURES, 'freedrama_blinkdrama_detail.body'), 'utf8');
  const m = parseFreedramaPage(melolo, { id8: '05e6410b' });
  assert.equal(m.id, UUID);
  assert.equal(m.provider.slug, 'melolo');
  assert.equal(m.episodeCount, 76);
  assert.equal(m.episodes.length, 76);
  assert.equal(m.episodes.filter(e => e.lock === 'free').length, 10);
  const b = parseFreedramaPage(blink, { id8: 'c53b8e59' });
  assert.equal(b.id, OTHER_UUID);
  assert.equal(b.provider.slug, 'blinkdrama');
  assert.equal(b.episodeCount, 35);
  assert.deepEqual(parseSsrState(melolo), { signedIn: false, providers: [] });
});

// --- streams ---------------------------------------------------------------------------------

test('accepts a stream only for the exact series UUID and zero-padded ordinal', () => {
  assert.deepEqual(matchFreedramaStreamUrl(stream(1, 1920), UUID, 1) && { ...matchFreedramaStreamUrl(stream(1, 1920), UUID, 1), url: 'x' },
    { url: 'x', seriesUuid: UUID, ordinal: 1, lang: 'en', height: 1920 });
  assert.equal(matchFreedramaStreamUrl(stream(10), UUID, 11), null, 'fallback to episode 10 is not episode 11');
  assert.equal(matchFreedramaStreamUrl(stream(11, 1080, OTHER_UUID), UUID, 11), null);
  assert.equal(matchFreedramaStreamUrl(stream(11).replace('https:', 'http:'), UUID, 11), null);
  assert.equal(matchFreedramaStreamUrl(stream(11).replace('cdn.freedrama.ai', 'cdn.evil.example'), UUID, 11), null);
  assert.equal(matchFreedramaStreamUrl(stream(11).replace('/0011/', '/011/'), UUID, 11), null);
  assert.equal(matchFreedramaStreamUrl(stream(11).replace('index.m3u8', 'seg0.ts'), UUID, 11), null);
  // A token segment naming this episode cannot stand in for a path that names another.
  const spoof = `https://cdn.freedrama.ai/media/series/${UUID}/episodes/0011/video/en/1080/index.m3u8/../x/media/series/${UUID}/episodes/0010/video/en/1080/index.m3u8`;
  assert.equal(matchFreedramaStreamUrl(spoof, UUID, 11), null);
  assert.ok(matchFreedramaStreamUrl(stream(11), UUID, 11));
});

test('accepts a stream only in the requested show language (primary subtag, case-insensitive)', () => {
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'en'), UUID, 1, 'en'));
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'en-US'), UUID, 1, 'en'));
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'EN-us'), UUID, 1, 'en'));
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'es-419'), UUID, 1, 'es'));
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'es-ES'), UUID, 1, 'es'));
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'pt'), UUID, 1, 'pt-br'));
  assert.equal(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'es-419'), UUID, 1, 'en'), null, 'Spanish is not English');
  assert.equal(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'en-US'), UUID, 1, 'es'), null);
  assert.equal(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'eng'), UUID, 1, 'en'), null, 'no prefix matching');
  assert.ok(matchFreedramaStreamUrl(stream(1, 1920, UUID, 'es'), UUID, 1), 'no language requested: not filtered');
});

test('capture drops a wrong-language rendition before ranking, even a taller one', async () => {
  const p = new FakePage(() => ({ streams: [stream(2, 2160, UUID, 'es-419'), stream(2, 1080, UUID, 'en-US'), stream(2, 720, UUID, 'en')] }));
  const picked = await captureEpisodeStream(p, { url: `${SHOW}/2`, seriesUuid: UUID, ordinal: 2, lang: 'en', signedIn: true, free: true, timing });
  assert.equal(picked.lang, 'en-US');
  assert.equal(picked.height, 1080);
  const only = new FakePage(() => ({ streams: [stream(2, 1080, UUID, 'es')] }));
  await assert.rejects(captureEpisodeStream(only, { url: `${SHOW}/2`, seriesUuid: UUID, ordinal: 2, lang: 'en', signedIn: true, free: true, timing }),
    err => err.code === 'unavailable', 'only a Spanish rendition is not English playback, and not a locked fallback either');
});

test('prefers the highest resolution rendition', () => {
  const picks = [854, 1920, 1080].map(h => matchFreedramaStreamUrl(stream(1, h), UUID, 1));
  assert.equal(pickBestRendition(picks).height, 1920);
  assert.equal(pickBestRendition([]), null);
});

// --- browser fakes ---------------------------------------------------------------------------

function response(status, body, url) {
  return { status: () => status, url: () => url, text: async () => (typeof body === 'string' ? body : JSON.stringify(body)) };
}

/** A page whose network behaviour per URL is scripted: which streams the player asks for. */
class FakePage extends EventEmitter {
  constructor(script) { super(); this.script = script; this.visited = []; }
  async goto(url) {
    this.current = url;
    this.visited.push(url);
    const plan = this.script(url);
    setTimeout(() => {
      for (const u of plan.streams || []) this.emit('request', { url: () => u });
      if (plan.check) this.emit('response', response(403, { code: 'check_required' }, 'https://freedrama.ai/api/check'));
    }, 2);
    return response(plan.status || 200, plan.html || '', url);
  }
  async content() { return this.script(this.current).html || ''; }
  async evaluate() { return 'TestAgent/1.0'; }
  async cookies() { return []; }
  setDefaultNavigationTimeout() {}
}
const timing = { streamTimeoutMs: 250, settleMs: 15, fallbackGraceMs: 40, pollMs: 5 };
const browser = () => {
  const b = { closed: false, close: async () => { b.closed = true; },
    cookies: async () => [{ name: 'fd', value: '1', domain: '.freedrama.ai', path: '/' }, { name: 'SID', value: 'google', domain: '.google.com', path: '/' }] };
  return b;
};

test('captures the best verified rendition for the requested episode', async () => {
  const p = new FakePage(() => ({ streams: [stream(2, 854), stream(3, 1920), stream(2, 1920), stream(2, 1080)] }));
  const picked = await captureEpisodeStream(p, { url: `${SHOW}/2`, seriesUuid: UUID, ordinal: 2, signedIn: true, free: true, timing });
  assert.equal(picked.ordinal, 2);
  assert.equal(picked.height, 1920);
  assert.equal(p.listenerCount('request'), 0, 'listeners are removed');
});

test('rejects a player fallback to another episode instead of saving it', async () => {
  const p = new FakePage(() => ({ streams: [stream(10)] }));
  for (const [signedIn, code] of [[true, 'locked'], [false, 'login_required']]) {
    await assert.rejects(captureEpisodeStream(p, { url: `${SHOW}/11`, seriesUuid: UUID, ordinal: 11, signedIn, free: false, timing }),
      err => err instanceof FreedramaError && err.code === code && err.extra.episode === 11 && !/cdn|token/.test(err.message));
  }
});

test('no matching playback is unavailable when signed in and login_required when signed out', async () => {
  const p = new FakePage(() => ({ streams: [] }));
  await assert.rejects(captureEpisodeStream(p, { url: `${SHOW}/5`, seriesUuid: UUID, ordinal: 5, signedIn: true, free: false, timing }),
    err => err.code === 'unavailable');
  await assert.rejects(captureEpisodeStream(p, { url: `${SHOW}/5`, seriesUuid: UUID, ordinal: 5, signedIn: false, free: false, timing }),
    err => err.code === 'login_required');
  await assert.rejects(captureEpisodeStream(p, { url: `${SHOW}/1`, seriesUuid: UUID, ordinal: 1, signedIn: false, free: true, timing }),
    err => err.code === 'unavailable', 'a free episode that never plays is not a login problem');
});

test('a 403 check_required response is a challenge', async () => {
  const p = new FakePage(() => ({ streams: [], check: true }));
  await assert.rejects(captureEpisodeStream(p, { url: `${SHOW}/1`, seriesUuid: UUID, ordinal: 1, signedIn: true, free: true, timing }),
    err => err instanceof FreedramaError && err.code === 'challenge');
  const direct = new FakePage(() => ({ status: 403, html: '{"code":"check_required"}' }));
  direct.goto = async url => response(403, { code: 'check_required' }, url);
  await assert.rejects(captureEpisodeStream(direct, { url: `${SHOW}/1`, seriesUuid: UUID, ordinal: 1, signedIn: true, free: true, timing }),
    err => err.code === 'challenge');
});

test('polling never leaves abort listeners behind on the job signal', async () => {
  const controller = new AbortController();
  const p = new FakePage(() => ({ streams: [stream(1)] }));
  // settleMs well above pollMs: many sleeps resolve by timer before the capture settles.
  await captureEpisodeStream(p, { url: `${SHOW}/1`, seriesUuid: UUID, ordinal: 1, signedIn: true, free: true,
    signal: controller.signal, timing: { ...timing, settleMs: 40, pollMs: 2 } });
  assert.equal(getEventListeners(controller.signal, 'abort').length, 0);
});

// --- acquisition -----------------------------------------------------------------------------

function harness({ signedIn = false, locks = ['free', 'free', 'none'], streamsFor, episodeCount } = {}) {
  const html = page({ signedIn, locks, episodeCount });
  const p = new FakePage(url => {
    const n = Number(/\/(\d+)$/.exec(url)?.[1] || 1);
    return { html, streams: streamsFor ? streamsFor(n) : [stream(n, 1080), stream(n, 1920)] };
  });
  const b = browser();
  const downloads = [];
  const events = [];
  const options = {
    baseDir: '/staging/job', timing, userDataDir: undefined,
    launch: async () => ({ page: p, browser: b }),
    onProgress: e => events.push(e),
    download: async (data, opts) => {
      downloads.push({ data, opts });
      opts.onProgress({ stage: 'start', total: 1 });
      opts.onProgress({ stage: 'episode_done', total: 1, completed: 1, episode: data.episodes[0].episode });
      opts.onProgress({ stage: 'all_done', total: 1, completed: 1 });
      return { cleanTitle: 'My Show', downloadedCount: 1, failedCount: 0, total: 1 };
    }
  };
  return { p, b, downloads, events, options };
}

test('signed out: downloads free episodes, then stops at a locked one without touching it', async () => {
  const h = harness();
  await assert.rejects(acquireFreedramaSeries(`${SHOW}/1`, h.options),
    err => err instanceof FreedramaError && err.code === 'login_required' && err.extra.episode === 3);
  assert.deepEqual(h.downloads.map(d => d.data.episodes[0].episode), [1, 2]);
  assert.ok(h.downloads.every(d => d.data.episodes[0].uri.includes('/1920/index.m3u8')), 'highest rendition');
  assert.ok(!h.p.visited.some(u => u.endsWith('/3')), 'the locked episode page is never opened');
  assert.ok(h.events.some(e => e.stage === 'freedrama_session' && e.signedIn === false));
  assert.ok(h.b.closed);
});

test('signed in: downloads every episode immediately after capture, one at a time', async () => {
  const h = harness({ signedIn: true });
  const summary = await acquireFreedramaSeries(SHOW, h.options);
  assert.deepEqual(summary, { cleanTitle: 'My Show', downloadedCount: 3, failedCount: 0, total: 3, episodesTotal: 3,
    signedIn: true, route: 'freedrama', provider: 'melolo' });
  assert.deepEqual(h.downloads.map(d => d.data.episodes.length), [1, 1, 1]);
  const first = h.downloads[0];
  assert.equal(first.opts.baseDir, '/staging/job');
  assert.equal(first.opts.sourceUrl, SHOW);
  assert.equal(first.opts.episodeNumberWidth, 2);
  assert.equal(first.data.requestContext.referer, 'https://freedrama.ai/');
  assert.deepEqual(first.data.requestContext.cookies.map(c => c.name), ['fd'], 'Google cookies never travel');
  assert.deepEqual(h.downloads[2].opts.manifestEpisodes.map(e => e.episode), [1, 2, 3]);
  // Series-wide progress; the per-episode all_done is held back.
  const done = h.events.filter(e => e.stage === 'episode_done');
  assert.deepEqual(done.map(e => [e.total, e.completed]), [[3, 1], [3, 2], [3, 3]]);
  assert.equal(h.events.filter(e => e.stage === 'all_done').length, 1);
});

test('signed in: a locked episode that plays another one stops as locked and is never saved', async () => {
  const h = harness({ signedIn: true, streamsFor: n => (n === 3 ? [stream(2)] : [stream(n)]) });
  await assert.rejects(acquireFreedramaSeries(SHOW, h.options), err => err.code === 'locked' && err.extra.episode === 3);
  assert.deepEqual(h.downloads.map(d => d.data.episodes[0].episode), [1, 2]);
});

test('honours an episode selection and a cap', async () => {
  const h = harness({ signedIn: true, locks: ['free', 'free', 'none', 'none'] });
  const summary = await acquireFreedramaSeries(SHOW, { ...h.options, episodes: [4, 2, 9], maxEpisodes: 0 });
  assert.deepEqual(h.downloads.map(d => d.data.episodes[0].episode), [2, 4]);
  assert.equal(summary.failedCount, 1, 'a requested episode the series lacks is not silently dropped');
  const capped = harness({ signedIn: true });
  await acquireFreedramaSeries(SHOW, { ...capped.options, maxEpisodes: 1 });
  assert.deepEqual(capped.downloads.map(d => d.data.episodes[0].episode), [1]);
});

test('a full-series run refuses an episode list shorter than the advertised count', async () => {
  const h = harness({ signedIn: true, episodeCount: 5 });
  await assert.rejects(acquireFreedramaSeries(SHOW, h.options),
    err => err instanceof FreedramaError && err.code === 'unavailable' && err.extra.episode === 4 && /3 usable episodes of 5/.test(err.message));
  assert.equal(h.downloads.length, 0, 'nothing is downloaded toward a run that cannot complete');
  // An explicit selection or a cap is not a full-series run, so the same page still serves it.
  const selected = harness({ signedIn: true, episodeCount: 5 });
  await acquireFreedramaSeries(SHOW, { ...selected.options, episodes: [1, 2] });
  assert.deepEqual(selected.downloads.map(d => d.data.episodes[0].episode), [1, 2]);
  const capped = harness({ signedIn: true, episodeCount: 5 });
  await acquireFreedramaSeries(SHOW, { ...capped.options, maxEpisodes: 2 });
  assert.deepEqual(capped.downloads.map(d => d.data.episodes[0].episode), [1, 2]);
});

test('emits a resolving heartbeat while an episode capture is slow, and stops afterwards', async () => {
  const h = harness({ signedIn: true, locks: ['free'] });
  const summary = await acquireFreedramaSeries(SHOW, { ...h.options, heartbeatMs: 5, timing: { ...timing, settleMs: 60 } });
  assert.equal(summary.downloadedCount, 1);
  const beats = h.events.filter(e => e.heartbeat);
  assert.ok(beats.some(e => e.stage === 'resolving' && e.episode === 1 && e.total === 1 && e.completed === 0), 'heartbeat during capture');
  const count = beats.length;
  await new Promise(resolve => setTimeout(resolve, 30));
  assert.equal(h.events.filter(e => e.heartbeat).length, count, 'the interval is cleared');
});

test('refuses a page that belongs to another title', async () => {
  const h = harness({ signedIn: true });
  await assert.rejects(acquireFreedramaSeries('https://freedrama.ai/en/show/other-c53b8e59', h.options), /episode list/);
  assert.equal(h.downloads.length, 0);
});

// --- profile ---------------------------------------------------------------------------------

test('uses a separate FreeDrama Chrome profile, never the Dramafren one', () => {
  assert.equal(freedramaProfileDir({ CHROME_USER_DATA_DIR: '/app/.chrome-profile' }), '/app/.chrome-profile-freedrama');
  assert.equal(freedramaProfileDir({ CHROME_USER_DATA_DIR: '/app/.chrome-profile', FREEDRAMA_CHROME_USER_DATA_DIR: '/data/fd' }), '/data/fd');
  assert.equal(freedramaProfileDir({ FREEDRAMA_CHROME_USER_DATA_DIR: '/data/fd' }), '/data/fd');
  assert.equal(freedramaProfileDir({}), undefined);
  assert.throws(() => freedramaProfileDir({ CHROME_USER_DATA_DIR: '/app/.chrome-profile', FREEDRAMA_CHROME_USER_DATA_DIR: '/app/.chrome-profile/' }), /must not be the Dramafren profile/);
});

// --- server routing --------------------------------------------------------------------------

let acquireCalls = [];
let acquireImpl = async () => ({ cleanTitle: 'My Show', downloadedCount: 3, failedCount: 0, total: 3, episodesTotal: 3, signedIn: true, route: 'freedrama' });
require.cache[require.resolve('../src/freedrama')].exports = {
  ...freedrama,
  acquireFreedramaSeries: async (url, options) => { acquireCalls.push({ url, options }); return acquireImpl(url, options); }
};
process.env.DRAMATARR_WORKER_KEY = 'test-key';
const { server } = require('../server');
let origin;
before(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  origin = `http://127.0.0.1:${server.address().port}`;
});
after(async () => { await new Promise(resolve => server.close(resolve)); });
const post = (endpoint, body) => fetch(`${origin}/api/${endpoint}`, { method: 'POST',
  headers: { 'Content-Type': 'application/json', 'X-Worker-Key': 'test-key' }, body: JSON.stringify(body) });
const events = text => text.split('\n').filter(l => l.startsWith('data: ')).map(l => JSON.parse(l.slice(6)));

test('discover: a FreeDrama source yields its own verified candidate without searching Dramafren', async () => {
  const before = dramafrenExtractions;
  const res = await post('discover', { query: 'Guarded by a Queen', sourceUrl: `${SHOW}/1`, languages: ['es', 'en'] });
  assert.equal(res.status, 200);
  const complete = events(await res.text()).find(e => e.kind === 'complete');
  assert.deepEqual(complete.candidates, [{ title: 'Guarded by a Queen', url: SHOW, provider: 'freedrama', language: 'en',
    externalId: '05e6410b', episodes: null, idMatch: true, titleMatch: false, route: 'freedrama' }]);
  assert.equal(dramafrenExtractions, before);
});

test('discover: a Dramafren source still searches Dramafren', async () => {
  const before = dramafrenExtractions;
  const res = await post('discover', { query: 'A Show', sourceUrl: 'https://www.reelshort.com/movie/abc' });
  await res.text();
  assert.equal(dramafrenExtractions, before + 1);
});

test('acquire: a FreeDrama URL dispatches to the FreeDrama engine under the job folder', async () => {
  acquireCalls = [];
  const before = dramafrenExtractions;
  const res = await post('acquire', { url: `${SHOW}/1`, jobId: 'b'.repeat(32) });
  const complete = events(await res.text()).find(e => e.kind === 'complete');
  assert.deepEqual(complete, { kind: 'complete', route: 'freedrama', cleanTitle: 'My Show', failedCount: 0,
    downloadedCount: 3, episodesTotal: 3, signedIn: true });
  assert.equal(acquireCalls.length, 1);
  assert.match(acquireCalls[0].options.baseDir, /b{32}$/);
  assert.equal(dramafrenExtractions, before, 'Dramafren is never asked');
});

test('acquire: FreeDrama non-show URLs are refused before any work', async () => {
  acquireCalls = [];
  assert.equal((await post('acquire', { url: 'https://freedrama.ai/api/series/1', jobId: 'b'.repeat(32) })).status, 400);
  assert.equal(acquireCalls.length, 0);
});

test('acquire: typed FreeDrama failures keep their reason in the error event', async () => {
  const cases = [
    [new FreedramaError('login_required', 'locked while signed out', { episode: 11 }), { reason: 'login_required', code: 'login_required', episode: 11 }],
    [new FreedramaError('locked', 'locked', { episode: 12 }), { reason: 'locked', code: 'locked', episode: 12 }],
    [new FreedramaError('unavailable', 'no playback', { episode: 4 }), { reason: 'unavailable', code: 'unavailable', episode: 4 }],
    [new FreedramaError('challenge', 'check'), { reason: 'provider_access', code: 'challenge' }]
  ];
  try {
    for (const [error, expected] of cases) {
      acquireImpl = async () => { throw error; };
      const failure = events(await (await post('acquire', { url: SHOW, jobId: 'c'.repeat(32) })).text()).find(e => e.kind === 'error');
      assert.deepEqual(failure, { kind: 'error', phase: 'extracting', route: 'freedrama', ...expected });
    }
  } finally {
    acquireImpl = async () => ({ cleanTitle: 'My Show', downloadedCount: 1, failedCount: 0, total: 1, episodesTotal: 1, signedIn: true });
  }
});


test('accepts cdn.shortvideocdn.com as a verified FreeDrama stream host', () => {
  const url = 'https://cdn.shortvideocdn.com/bcdn_token=abc&expires=1798864380&token_path=%2Fmedia%2F/media/series/c53b8e59-48bf-47f9-bc2d-4feebe5515b8/episodes/0001/video/en-US/1920/index.m3u8';
  const m = matchFreedramaStreamUrl(url, 'c53b8e59-48bf-47f9-bc2d-4feebe5515b8', 1, 'en');
  assert.ok(m);
  assert.equal(m.height, 1920);
  assert.equal(m.ordinal, 1);
});
