'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { parseReelfrenUrl, isReelfrenUrl, validateWatchUrl } = require('../src/discovery');
const reelfren = require('../src/reelfren');

function mockDramaHtml({ id = '20742', provider = 'reelygo', title = 'Test Drama', episodes = 25, lang = 'en' } = {}) {
  const videos = [];
  for (let i = 1; i <= episodes; i++) {
    videos.push({ episode: i, vid: String(i), duration: 0, available: true });
  }
  const flightPayload = JSON.stringify({
    detail: { id, provider, title, cover: 'https://example.com/c.jpg', intro: 'x', episodes, videos },
    lang
  });
  // Wrap inside Next.js App Router RSC flight format
  const escaped = JSON.stringify('14:["$","$L15",null,' + flightPayload + ']\n');
  const ld = JSON.stringify({ '@context': 'https://schema.org', '@type': 'TVSeries', name: title, numberOfEpisodes: episodes });
  return `<!doctype html><html><head>
<script type="application/ld+json">${ld}<\/script>
</head><body>
<script>self.__next_f.push([1,${escaped}])<\/script>
</body></html>`;
}

test('parseReelfrenUrl accepts drama and watch URLs and strips slugs', () => {
  const p1 = parseReelfrenUrl('https://reelfren.net/drama/reelygo/20742');
  assert.deepEqual(p1, {
    provider: 'reelygo', id: '20742', slug: null, lang: null, episode: null,
    canonical: 'https://reelfren.net/drama/reelygo/20742'
  });

  const p2 = parseReelfrenUrl('https://www.reelfren.net/drama/BlinkDrama/66408-he-left-me-at-the-altar?lang=en');
  assert.equal(p2.provider, 'blinkdrama');
  assert.equal(p2.id, '66408');
  assert.equal(p2.slug, 'he-left-me-at-the-altar');
  assert.equal(p2.lang, 'en');
  assert.equal(p2.canonical, 'https://reelfren.net/drama/blinkdrama/66408?lang=en');

  const p3 = parseReelfrenUrl('https://reelfren.net/watch/melolo/7611784446542351413-the-mafia?ep=11&lang=es');
  assert.equal(p3.provider, 'melolo');
  assert.equal(p3.id, '7611784446542351413');
  assert.equal(p3.episode, 11);
  assert.equal(p3.lang, 'es');
  assert.equal(p3.canonical, 'https://reelfren.net/drama/melolo/7611784446542351413?lang=es');

  assert.equal(isReelfrenUrl('https://reelfren.net/drama/reelygo/20742'), true);
  assert.doesNotThrow(() => validateWatchUrl('https://reelfren.net/drama/reelygo/20742?lang=en'));
});

test('parseReelfrenUrl rejects invalid hosts, schemes, ports, credentials, and disallowed paths', () => {
  for (const bad of [
    'http://reelfren.net/drama/reelygo/20742',
    'https://reelfren.net:8443/drama/reelygo/20742',
    'https://user:pass@reelfren.net/drama/reelygo/20742',
    'https://reelfren.net/drama/reelygo/20742#frag',
    'https://reelfren.net/api/video?provider=reelygo&id=20742',
    'https://reelfren.net/search?q=test',
    'https://reelfren.net.evil.example/drama/reelygo/20742',
    'https://reelfren.net/drama/onlyone'
  ]) {
    assert.equal(parseReelfrenUrl(bad), null, bad);
    assert.throws(() => validateWatchUrl(bad), bad);
  }
});

test('parseReelfrenDramaPage extracts full episode list from RSC flight beyond paginated DOM', () => {
  const html = mockDramaHtml({ id: '66408', provider: 'blinkdrama', title: 'He Left Me at the Altar', episodes: 25, lang: 'en' });
  const parsed = reelfren.parseReelfrenDramaPage(html);
  assert.ok(parsed);
  assert.equal(parsed.id, '66408');
  assert.equal(parsed.provider, 'blinkdrama');
  assert.equal(parsed.title, 'He Left Me at the Altar');
  assert.equal(parsed.lang, 'en');
  assert.equal(parsed.episodeCount, 25);
  assert.equal(parsed.episodes.length, 25);
  assert.equal(parsed.episodes[0].ordinal, 1);
  assert.equal(parsed.episodes[10].ordinal, 11);
  assert.equal(parsed.episodes[24].ordinal, 25);
});

test('pickBestReelfrenStream picks highest quality, resolves relative proxy URLs, and flags locked episodes', () => {
  const picked = reelfren.pickBestReelfrenStream({
    locked: false,
    videoUrl: '/api/proxy/blinkdrama?url=https%3A%2F%2Fcdn.example%2F480.m3u8',
    qualityList: [
      { label: '480p', url: '/api/proxy/blinkdrama?url=https%3A%2F%2Fcdn.example%2F480.m3u8', format: 'hls' },
      { label: '720p', url: '/api/proxy/blinkdrama?url=https%3A%2F%2Fcdn.example%2F720.m3u8', format: 'hls' }
    ],
    subtitles: []
  }, 11);
  assert.equal(picked.quality, '720p');
  assert.equal(picked.url, 'https://api.reelfren.net/api/proxy/blinkdrama?url=https%3A%2F%2Fcdn.example%2F720.m3u8');

  assert.throws(
    () => reelfren.pickBestReelfrenStream({ locked: true, episodeNumber: 12 }, 12),
    err => err instanceof reelfren.ReelfrenError && err.code === 'locked' && err.extra.episode === 12
  );

  assert.throws(
    () => reelfren.pickBestReelfrenStream({ locked: false, videoUrl: 'javascript:alert(1)', qualityList: [] }, 1),
    err => err instanceof reelfren.ReelfrenError && err.code === 'unavailable'
  );
});

test('fetchReelfrenEpisodeVideo falls back to browser fetch on 403 and throws not_found on 404', async () => {
  const direct403 = async () => ({ ok: false, status: 403 });
  const mockPage = {
    async evaluate() {
      return {
        ok: true,
        status: 200,
        text: JSON.stringify({ locked: false, videoUrl: 'https://cdn.example/ep11.mp4', qualityList: [] })
      };
    }
  };
  const stream = await reelfren.fetchReelfrenEpisodeVideo({
    provider: 'melolo', id: '7611', episode: 11, lang: 'en', page: mockPage, fetchImpl: direct403
  });
  assert.equal(stream.url, 'https://cdn.example/ep11.mp4');

  await assert.rejects(
    () => reelfren.fetchReelfrenEpisodeVideo({
      provider: 'melolo', id: '7611', episode: 99, lang: 'en',
      fetchImpl: async () => ({ ok: false, status: 404 })
    }),
    err => err instanceof reelfren.ReelfrenError && err.code === 'not_found'
  );
});

test('acquireReelfrenSeries uses Dramadex preferredTitle and downloads all planned episodes', async () => {
  let closed = false;
  const html = mockDramaHtml({ id: '20742', provider: 'reelygo', title: 'ReelFren Page Title', episodes: 3, lang: 'en' });
  const page = {
    setDefaultNavigationTimeout() {},
    async goto() { return { status: () => 200, headers: () => ({}) }; },
    async content() { return html; },
    async evaluate() { return 'MockUA'; },
    async cookies() { return []; }
  };
  const browser = { async close() { closed = true; }, async cookies() { return []; } };
  const downloaded = [];

  const summary = await reelfren.acquireReelfrenSeries('https://reelfren.net/drama/reelygo/20742?lang=en', {
    title: 'Dramadex Authoritative Title',
    userDataDir: '',
    launch: async () => ({ page, browser }),
    clearChallenge: async () => {},
    resolveEpisode: async ({ episode }) => ({ url: `https://cdn.example/ep-${episode}.m3u8`, quality: '720p', format: 'hls', subtitles: [] }),
    download: async (meta) => {
      downloaded.push({ title: meta.dramaTitle, ep: meta.episodes[0].episode, uri: meta.episodes[0].uri });
      return { cleanTitle: 'Dramadex Authoritative Title', downloadedCount: 1, failedCount: 0 };
    }
  });

  assert.equal(closed, true);
  assert.equal(summary.route, 'reelfren');
  assert.equal(summary.provider, 'reelygo');
  assert.equal(summary.downloadedCount, 3);
  assert.equal(summary.episodesTotal, 3);
  assert.equal(summary.cleanTitle, 'Dramadex Authoritative Title');
  assert.deepEqual(downloaded.map(d => d.ep), [1, 2, 3]);
  assert.ok(downloaded.every(d => d.title === 'Dramadex Authoritative Title'));
});

test('classifyReelfrenCandidates dedupes and ranks idMatch and titleMatch first', () => {
  const ranked = reelfren.classifyReelfrenCandidates([
    { provider: 'blinkdrama', id: '999', title: 'Other Title', episodes: 20, language: 'en' },
    { provider: 'blinkdrama', id: '66408', title: 'He Left Me at the Altar', episodes: 25, language: 'en' },
    { provider: 'blinkdrama', id: '66408', title: 'He Left Me at the Altar', episodes: 25, language: 'en' }
  ], { query: 'He Left Me at the Altar' });
  assert.equal(ranked.length, 2);
  assert.equal(ranked[0].externalId, '66408');
  assert.equal(ranked[0].titleMatch, true);
  assert.equal(ranked[0].route, 'reelfren');
  assert.equal(ranked[0].url, 'https://reelfren.net/drama/blinkdrama/66408?lang=en');
});


test('acquireReelfrenSeries rejects a fallback language edition that disagrees with requested lang', async () => {
  const html = mockDramaHtml({ id: '20742', provider: 'reelygo', title: 'Test', episodes: 2, lang: 'en' });
  const page = {
    setDefaultNavigationTimeout() {},
    async goto() { return { status: () => 200, headers: () => ({}) }; },
    async content() { return html; }
  };
  const browser = { async close() {} };
  await assert.rejects(
    () => reelfren.acquireReelfrenSeries('https://reelfren.net/drama/reelygo/20742?lang=es', {
      userDataDir: '',
      launch: async () => ({ page, browser }),
      clearChallenge: async () => {}
    }),
    err => err instanceof reelfren.ReelfrenError && err.code === 'language_mismatch'
  );
});

test('acquireReelfrenSeries fails full-series jobs when an episode is unavailable', async () => {
  const flightPayload = JSON.stringify({
    detail: {
      id: '20742', provider: 'reelygo', title: 'Test', episodes: 3,
      videos: [
        { episode: 1, vid: '1', duration: 0, available: true },
        { episode: 2, vid: '2', duration: 0, available: false },
        { episode: 3, vid: '3', duration: 0, available: true }
      ]
    },
    lang: 'en'
  });
  const escaped = JSON.stringify('14:["$","$L15",null,' + flightPayload + ']\n');
  const html = '<html><body><script>self.__next_f.push([1,' + escaped + '])<\/script></body></html>';
  const page = {
    setDefaultNavigationTimeout() {},
    async goto() { return { status: () => 200, headers: () => ({}) }; },
    async content() { return html; }
  };
  const browser = { async close() {} };
  await assert.rejects(
    () => reelfren.acquireReelfrenSeries('https://reelfren.net/drama/reelygo/20742?lang=en', {
      userDataDir: '',
      launch: async () => ({ page, browser }),
      clearChallenge: async () => {}
    }),
    err => err instanceof reelfren.ReelfrenError && err.code === 'unavailable' && err.extra.episode === 2
  );
});

test('classifyReelfrenCandidates sets idMatch for platform watch URLs (e.g. DramaBox)', () => {
  const ranked = reelfren.classifyReelfrenCandidates([
    { provider: 'dramabox', id: '42000032699', title: 'Translated Title', episodes: 50, language: 'es' }
  ], { query: 'Original Title', sourceUrl: 'https://www.dramabox.com/drama/42000032699' });
  assert.equal(ranked.length, 1);
  assert.equal(ranked[0].idMatch, true);
});
