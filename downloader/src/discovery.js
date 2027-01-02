'use strict';

const { logEvent } = require('./log');
const flareSolverr = require('./flaresolverr');

// These are provider namespaces published by Dramafren, not arbitrary user-supplied hosts.
const PROVIDERS = ['reelshort', 'dramabox', 'goodshort', 'dramawave', 'netshort', 'shortmax', 'flickreels', 'radreel', 'stardusttv', 'idrama', 'flextv', 'starshort', 'kalostv', 'dramabite', 'shotshort', 'dramapops', 'microdrama', 'shortwave', 'moboreels', 'reelfren'];
const HOSTS = new Set(['dramafren.org', 'www.dramafren.org', ...PROVIDERS.map(p => `${p}.dramafren.org`)]);
// FreeDrama (freedrama.ai) hosts BlinkDrama and Melolo. It is only ever used for a title whose
// own source URL is a freedrama.ai show page; Dramafren providers never route here.
const FREEDRAMA_HOSTS = new Set(['freedrama.ai', 'www.freedrama.ai']);
// `/{lang}/show/{slug}-{id8}` or `/{lang}/show/{slug}-{id8}/{n}`. `id8` is the first eight hex
// digits of the series UUID and is the identity; the slug is decoration. Nothing else on the
// host is accepted: robots.txt disallows /api/, /media/, /u/ and /c/, and none is a show page.
const FREEDRAMA_SHOW_PATH = /^\/([a-z]{2,3}(?:-[A-Za-z0-9]{2,8})?)\/show\/([a-z0-9]+(?:-[a-z0-9]+)*)-([0-9a-f]{8})(?:\/([1-9]\d{0,4}))?\/?$/;

/**
 * The parts of a freedrama.ai show URL, or null for anything else (other hosts, non-show
 * paths, query strings or fragments, credentials, ports, plain http).
 * @param {string} raw
 * @returns {{lang: string, slug: string, id8: string, episode: number|null, canonical: string}|null}
 */
function parseFreedramaUrl(raw) {
  let url;
  try { url = new URL(String(raw)); } catch { return null; }
  if (url.protocol !== 'https:' || !FREEDRAMA_HOSTS.has(url.hostname) || url.username || url.password
    || (url.port && url.port !== '443') || url.search || url.hash) return null;
  const found = FREEDRAMA_SHOW_PATH.exec(url.pathname);
  if (!found) return null;
  const [, lang, slug, id8, episode] = found;
  return {
    lang: lang.toLowerCase(), slug, id8,
    episode: episode ? Number(episode) : null,
    canonical: `https://freedrama.ai/${lang.toLowerCase()}/show/${slug}-${id8}`
  };
}
function isFreedramaUrl(raw) {
  return parseFreedramaUrl(raw) !== null;
}
// ReelFren (reelfren.net) hosts ReelyGo, BlinkDrama, Melolo and 60+ other providers.
// `/drama/{provider}/{id}[-{slug}]` and `/watch/{provider}/{id}[-{slug}]` are accepted.
const REELFREN_ORIGIN = 'https://reelfren.net';
const REELFREN_HOSTS = new Set(['reelfren.net', 'www.reelfren.net']);
const REELFREN_DRAMA_PATH = /^\/(?:drama|watch)\/([a-z0-9_-]+)\/([A-Za-z0-9_-]+)\/?$/i;
const REELFREN_LANG_TAG = /^[a-z]{2,3}(?:-[a-z0-9]{1,8})*$/i;

/**
 * The parts of a reelfren.net drama or watch URL, or null for anything else.
 * @param {string} raw
 * @returns {{provider: string, id: string, slug: string|null, lang: string|null, episode: number|null, canonical: string}|null}
 */
function parseReelfrenUrl(raw) {
  let url;
  try { url = new URL(String(raw)); } catch { return null; }
  if (url.protocol !== 'https:' || !REELFREN_HOSTS.has(url.hostname.toLowerCase()) || url.username || url.password
    || (url.port && url.port !== '443') || url.hash) return null;
  const found = REELFREN_DRAMA_PATH.exec(url.pathname);
  if (!found) return null;
  const provider = found[1].toLowerCase();
  const segment = found[2];
  const dash = segment.indexOf('-');
  const id = dash > 0 ? segment.slice(0, dash) : segment;
  const slug = dash > 0 ? segment.slice(dash + 1) || null : null;
  if (!id || !/^[A-Za-z0-9_]+$/.test(id)) return null;
  let lang = null;
  const rawLang = url.searchParams.get('lang');
  if (rawLang !== null) {
    const cleanLang = rawLang.trim().toLowerCase().replace(/_/g, '-');
    if (REELFREN_LANG_TAG.test(cleanLang)) lang = cleanLang;
  }
  const rawEp = url.searchParams.get('ep');
  const epNum = rawEp !== null ? Number(rawEp) : null;
  const episode = Number.isInteger(epNum) && epNum > 0 ? epNum : null;
  const canonical = `${REELFREN_ORIGIN}/drama/${provider}/${id}${lang ? `?lang=${encodeURIComponent(lang)}` : ''}`;
  return { provider, id, slug, lang, episode, canonical };
}
function isReelfrenUrl(raw) {
  return parseReelfrenUrl(raw) !== null;
}
function validateWatchUrl(raw) {
  const url = new URL(raw);
  if (FREEDRAMA_HOSTS.has(url.hostname)) {
    if (!parseFreedramaUrl(raw)) throw new Error('Use an HTTPS freedrama.ai show URL.');
    return url;
  }
  if (REELFREN_HOSTS.has(url.hostname.toLowerCase())) {
    if (!parseReelfrenUrl(raw)) throw new Error('Use an HTTPS reelfren.net drama URL.');
    return url;
  }
  if (url.protocol !== 'https:' || !HOSTS.has(url.hostname) || url.username || url.password || (url.port && url.port !== '443')) {
    throw new Error('Use an HTTPS Dramafren provider URL.');
  }
  return url;
}
function sourceProvider(raw) {
  try {
    const url = new URL(raw);
    const host = url.hostname;
    if (REELFREN_HOSTS.has(host)) {
      const sub = REELFREN_DRAMA_PATH.exec(url.pathname)?.[1].toLowerCase();
      return sub && PROVIDERS.includes(sub) ? sub : 'reelfren';
    }
    if (host === 'mydramawave.com' || host.endsWith('.mydramawave.com')) return 'dramawave';
    return PROVIDERS.find(p => host === `${p}.dramafren.org` || host === `${p}.com` || host.endsWith(`.${p}.com`)) || null;
  } catch { return null; }
}
function resolveLanguage(requested, published) {
  const exact=published.find(p=>p.code.toLowerCase()===requested.toLowerCase());
  if (exact) return exact.code;
  if (!/^[a-z]{2,3}$/.test(requested)) return null;
  const variants=published.filter(p=>p.code.toLowerCase().split('-')[0]===requested.toLowerCase());
  return variants.length===1 ? variants[0].code : null;
}
function normalizeTitle(raw) {
  return String(raw || '').normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase().replace(/[^\p{L}\p{N}_]+/gu, ' ').trim();
}
function classifyCandidates(rows, query, sourceUrl) {
  const unique = new Map();
  let sourceId = null;
  try { const u = new URL(sourceUrl); sourceId = u.searchParams.get('id') || u.pathname.split('/').filter(Boolean).pop(); } catch {}
  const provider = sourceProvider(sourceUrl);
  for (const row of rows) {
    let url;
    try { url = validateWatchUrl(row.url); } catch { continue; }
    if (url.searchParams.get('page') !== 'watch' && !/\/watch(?:\/|$)/.test(url.pathname)) continue;
    const externalId = url.searchParams.get('id') || null;
    const item = { title: String(row.title || '').trim().slice(0,500), url: url.href,
      provider: sourceProvider(url.href), language: url.searchParams.get('lang') || row.language || 'und',
      externalId, episodes: Number(row.episodes) || null,
      idMatch: Boolean(sourceId && externalId === sourceId && provider && provider === sourceProvider(url.href)),
      titleMatch: Boolean(normalizeTitle(query) && normalizeTitle(row.title) === normalizeTitle(query)) };
    if (item.title) unique.set(item.url, item);
  }
  return [...unique.values()].sort((a,b) => Number(b.idMatch)-Number(a.idMatch) || Number(b.titleMatch)-Number(a.titleMatch));
}

const RESULT_LINK = 'a[href*="page=detail"],a[href*="page=watch"],a[href*="/watch/"]';

// Discovery gives up on one provider step long before the generic extraction limits: a
// provider that cannot load its search page in this time is skipped, not waited on.
function envMs(name, fallback, min, max) {
  const value = Number(process.env[name]);
  return Number.isFinite(value) && value > 0 ? Math.min(max, Math.max(min, value)) : fallback;
}
function positive(value) {
  const number = Number(value);
  return Number.isFinite(number) && number > 0 ? number : undefined;
}
function discoveryLimits(options = {}) {
  return {
    challengeTimeoutMs: positive(options.challengeTimeoutMs) || envMs('DISCOVERY_CHALLENGE_TIMEOUT_MS', 35_000, 5_000, 180_000),
    navTimeoutMs: positive(options.navTimeoutMs) || envMs('DISCOVERY_NAV_TIMEOUT_MS', 45_000, 5_000, 180_000),
    maxDurationMs: positive(options.maxDurationMs) || envMs('DISCOVERY_MAX_DURATION_MS', 600_000, 30_000, 3_600_000),
    maxReloads: Math.round(positive(options.maxReloads)
      || envMs('DISCOVERY_CHALLENGE_MAX_RELOADS', 0, 1, 20)
      || envMs('CHALLENGE_MAX_RELOADS', 3, 1, 20)),
  };
}

// Failures that say the provider itself is unreachable for now; trying its other languages
// would only repeat them.
function providerFailure(err) {
  const message = String(err?.message || '');
  if (/ERR_NAME_NOT_RESOLVED|ERR_NAME_RESOLUTION_FAILED|ENOTFOUND/.test(message)) return 'dns';
  if (err?.code === 'challenge_loop' || /challenge looped/i.test(message)) return 'challenge_loop';
  if (err?.code === 'blocked' || /block page/i.test(message)) return 'blocked';
  if (err?.code === 'challenge_timeout' || /challenge/i.test(message)) return 'challenge';
  if (/\bHTTP 5\d\d\b/.test(message)) return 'http_5xx';
  return null;
}

async function navigateDiscovery(page, url, readySelector, timeout = discoveryLimits().navTimeoutMs) {
  let response;
  const readiness = new AbortController();
  const remember = candidate => {
    if (candidate.request().isNavigationRequest() && candidate.frame() === page.mainFrame()) {
      response = candidate;
    }
  };
  page.on('response', remember);
  try {
    await flareSolverr.applyCachedClearance(page, url.href);
    const navigation = page.goto(url.href, {waitUntil:'domcontentloaded', timeout});
    // Child frames can stall the lifecycle. Only accept early readiness after the requested
    // main document has received a successful response and contains the expected content.
    const content = page.waitForFunction(({href, selector}) =>
      location.href === href && Boolean(document.querySelector(selector)),
    {timeout, signal:readiness.signal}, {href:url.href, selector:readySelector})
      .then(handle => {
        void handle.dispose();
        if (response?.ok() && response.url() === url.href) return response;
        return navigation;
      }, () => navigation);
    return await Promise.race([navigation, content]);
  } catch (error) {
    if (error.name === 'TimeoutError' && response?.headers()['cf-mitigated'] === 'challenge') {
      // With FlareSolverr configured, hand the stuck challenge to the challenge handler,
      // which can ask FlareSolverr for a clearance.
      if (flareSolverr.isEnabled()) return response;
      throw new Error('Provider access challenge did not finish loading before the navigation deadline', {cause:error});
    }
    throw error;
  } finally {
    readiness.abort();
    page.off('response', remember);
  }
}

async function waitForSearchOutcome(page, timeout = discoveryLimits().navTimeoutMs) {
  const handle = await page.waitForFunction(selector => {
    if (document.querySelector(selector)) return 'results';
    const text = document.body?.innerText || '';
    return /no results found|no dramas found|no search results|no se encontraron resultados|nenhum resultado encontrado/i.test(text)
      ? 'empty' : false;
  }, {timeout}, RESULT_LINK);
  try {
    return await handle.jsonValue();
  } finally {
    await handle.dispose();
  }
}

function searchSummary(state, options, timedOut) {
  const { query, sourceUrl, languages = ['es','en'] } = options;
  return {candidates:classifyCandidates(state.rows,query,sourceUrl),errors:[...state.errors],provider:sourceProvider(sourceUrl),
    languages:[...new Set(languages)].slice(0,5),availableLanguages:state.availableLanguages,perLanguageLimit:10,timedOut};
}

const EXPIRED = Symbol('expired');
/**
 * Searches the source's provider (or every provider) under one overall deadline. When the
 * deadline passes the search stops where it is and returns what it found, with `timedOut`.
 */
async function searchWithPage(page, options, waitForChallenge) {
  const limits = discoveryLimits(options);
  const callerSignal = options.signal;
  const expiry = new AbortController();
  const signal = callerSignal ? AbortSignal.any([callerSignal, expiry.signal]) : expiry.signal;
  const state = {rows:[], errors:[], availableLanguages:{}};
  const deadline = Date.now() + limits.maxDurationMs;
  let timer;
  const expired = new Promise(resolve => {
    timer = setTimeout(() => { expiry.abort(); resolve(EXPIRED); }, limits.maxDurationMs);
  });
  const run = runSearch(page, {...options, signal}, waitForChallenge, {state, limits, deadline});
  run.catch(() => {}); // an abandoned run rejects once its page is torn down
  try {
    if (await Promise.race([run, expired]) !== EXPIRED) return searchSummary(state, options, false);
  } catch (err) {
    // The loop's own deadline check can run a moment before the timer fires.
    if (callerSignal?.aborted || !(expiry.signal.aborted || Date.now() >= deadline)) throw err;
  } finally {
    clearTimeout(timer);
  }
  const seconds = Math.round(limits.maxDurationMs / 1000);
  state.errors.push({provider:'discovery', language:'all', error:`Search exceeded overall time limit (${seconds}s)`});
  const result = searchSummary(state, options, true);
  logEvent('discovery_overall_timeout', {jobId:options.jobId, outcome:'timed_out', durationMs:limits.maxDurationMs,
    candidatesCount:result.candidates.length, errorsCount:result.errors.length, timedOut:true});
  return result;
}

async function runSearch(page, options, waitForChallenge, {state, limits, deadline}) {
  const { query, sourceUrl, languages = ['es','en'], signal, onProgress = () => {}, jobId } = options;
  const provider = sourceProvider(sourceUrl);
  const providers = provider ? [provider] : PROVIDERS;
  const { rows, errors, availableLanguages } = state;
  // Every step waits at most its own limit, and never past the overall deadline.
  const within = ms => Math.max(1000, Math.min(ms, deadline - Date.now()));
  const clearChallenge = () => waitForChallenge(page, within(limits.challengeTimeoutMs), onProgress,
    {maxReloads:limits.maxReloads, signal});
  const languageList = [...new Set(languages)].slice(0,5);
  if (!query || String(query).length > 300 || !languageList.length || languageList.some(l => !/^[A-Za-z]{2,8}(?:-[A-Za-z0-9]{2,8})?$/.test(l))) throw new Error('Invalid search or language.');
  for (const p of providers) {
    for (const [langIndex, lang] of languageList.entries()) {
      if (signal?.aborted || Date.now() >= deadline) throw new Error('Cancelled.');
      onProgress({stage:'searching', provider:p, language:lang, message:`Searching ${p}: ${lang}`});
      logEvent('discovery_search_start', {jobId, provider:p, language:lang});
      const stepStarted = Date.now(), rowsBefore = rows.length;
      let step = 'Opening provider home';
      try {
        const home = new URL(`https://${p}.dramafren.org/index.php`);
        home.search = new URLSearchParams({page:'home',lang}).toString();
        const searchSelector = 'input[name="q"],input[name="query"],input[name="search"],input[name="keyword"],input[type="search"],input[placeholder*="Search"],input[placeholder*="search"]';
        const response = await navigateDiscovery(page, home, searchSelector, within(limits.navTimeoutMs));
        // Cloudflare serves its interstitial with 503 and `cf-mitigated: challenge`; that goes to
        // the challenge handler (and FlareSolverr, when configured), not treated as an origin error.
        const challenged = response && String(response.headers?.()?.['cf-mitigated'] || '').toLowerCase() === 'challenge';
        if (response && response.status() >= 500 && !challenged) throw new Error(`HTTP ${response.status()}`);
        step = response?.headers()['cf-mitigated'] === 'challenge' ? 'Provider access challenge' : 'Checking provider access';
        await clearChallenge();
        step = 'Reading provider search form';
        await page.waitForSelector(searchSelector,{timeout:within(limits.navTimeoutMs)});
        // Read the site's real search form. Preserve hidden fields (provider/language/page),
        // use the site's declared query field and reject actions leaving the chosen origin.
        const search = await page.evaluate(() => {
          const input = [...document.querySelectorAll('input')].find(e => /search|query|keyword|\bq\b|\bs\b/i.test(`${e.name} ${e.id} ${e.placeholder}`) && !['hidden','checkbox'].includes(e.type));
          if (!input || !input.form) return null;
          return {action:input.form.action,method:input.form.method,name:input.name,
            fields:[...input.form.elements].filter(e=>e.name && e.type==='hidden').map(e=>[e.name,e.value]),
            languages:[...input.form.querySelectorAll('select[name=lang] option')].map(e=>({code:e.value,label:e.textContent})),
            direct:(() => {const f=[...document.forms].find(f=>f.querySelector('input[name=input_raw]'));return f?{action:f.action,method:f.method}:null;})()};
        });
        if (!search || !search.name || search.method.toLowerCase() !== 'get') throw new Error('Search form is not supported');
        availableLanguages[p]=search.languages;
        const actualLang=search.languages.length ? resolveLanguage(lang,search.languages) : lang;
        if (!actualLang) {
          errors.push({provider:p,language:lang,error:'Language not published or region is ambiguous'});
          logEvent('discovery_search_outcome', {jobId, provider:p, language:lang, outcome:'language_unavailable', durationMs:Date.now()-stepStarted});
          continue;
        }
        const url = new URL(search.action,home);
        if (url.origin !== home.origin) throw new Error('Unexpected search origin');
        for (const [k,v] of search.fields) url.searchParams.set(k,v);
        url.searchParams.set(search.name,query);
        url.searchParams.set('lang',actualLang);
        step = 'Loading search results';
        await navigateDiscovery(page, url, RESULT_LINK, within(limits.navTimeoutMs));
        await clearChallenge();
        step = 'Waiting for search results';
        const outcome = await waitForSearchOutcome(page, within(limits.navTimeoutMs)).catch(error => {
          if (error.name !== 'TimeoutError') throw error;
          return 'unconfirmed';
        });
        const found = await page.evaluate(() => [...document.querySelectorAll('a[href]')].filter(a => /page=(?:watch|detail)|\/watch\//.test(a.href)).map(a => ({
          url:a.href, title:a.querySelector('[class*="title"],h2,h3,h4')?.textContent || a.querySelector('img')?.alt || a.title || a.innerText.replace(/\bWatch Now\b/gi,''),
          language:new URL(a.href).searchParams.get('lang') || document.documentElement.lang || 'und'
        })));
        // Keep the watch links this page already shows before the direct lookup or any detail
        // page: if the overall deadline fires during those, they still return as partial results.
        const seen=new Set();
        for (const item of found.slice(0,10)) {
          if (!/page=watch|\/watch\//.test(item.url)) continue;
          let candidateUrl;
          try { candidateUrl=validateWatchUrl(item.url); } catch { continue; }
          if (candidateUrl.origin !== home.origin || seen.has(candidateUrl.href)) continue;
          seen.add(candidateUrl.href);
          rows.push(item);
        }
        if (search.direct && sourceProvider(sourceUrl) === p) {
          try {
            const direct=new URL(search.direct.action,home);
            if (direct.origin !== home.origin) throw new Error('Unexpected direct-lookup origin');
            if (search.direct.method.toLowerCase() === 'post') {
              await Promise.all([
                page.waitForNavigation({waitUntil:'domcontentloaded',timeout:within(limits.navTimeoutMs)}),
                page.evaluate(({action,sourceUrl,lang})=>{
                  const f=document.createElement('form');f.method='post';f.action=action;
                  for(const [name,value] of Object.entries({input_raw:sourceUrl,lang})) {
                    const i=document.createElement('input');i.name=name;i.value=value;f.appendChild(i);
                  }
                  document.body.appendChild(f);f.submit();
                },{action:direct.href,sourceUrl,lang:actualLang})
              ]);
            } else {
              direct.searchParams.set('input_raw',sourceUrl);direct.searchParams.set('lang',actualLang);
              await flareSolverr.applyCachedClearance(page, direct.href);
              await page.goto(direct.href,{waitUntil:'domcontentloaded',timeout:within(limits.navTimeoutMs)});
            }
            await clearChallenge();
            await page.waitForSelector('a[href*="page=watch"]',{timeout:within(20000)});
            const linked=await page.evaluate(() => ({title:document.querySelector('h1')?.textContent || document.title,
              watch:document.querySelector('a[href*="page=watch"]')?.href,
              episodes:new Set([...document.querySelectorAll('a[href*="page=watch"]')].map(a=>new URL(a.href).searchParams.get('ep'))).size}));
            if (linked.watch) found.unshift({url:linked.watch,title:linked.title,language:actualLang,episodes:linked.episodes});
          } catch (err) {
            if (signal?.aborted) throw err;
            errors.push({provider:p,language:actualLang,error:'Direct language lookup unavailable'});
          }
        }
        if (outcome === 'unconfirmed' && !found.length) {
          errors.push({provider:p,language:actualLang,error:'Search did not publish results or an explicit no-results message before the deadline'});
        }
        for (const item of found.slice(0,10)) {
          const candidateUrl=validateWatchUrl(item.url);
          if (candidateUrl.origin !== home.origin || seen.has(candidateUrl.href)) continue;
          seen.add(candidateUrl.href);
          if (candidateUrl.searchParams.get('page') === 'detail') {
            if (signal?.aborted) throw new Error('Cancelled.');
            step = 'Opening candidate details';
            await navigateDiscovery(page, candidateUrl, 'a[href*="page=watch"]', within(limits.navTimeoutMs));
            await clearChallenge();
            await page.waitForSelector('a[href*="page=watch"]',{timeout:within(20000)});
            const detail=await page.evaluate(() => {
              const links=[...document.querySelectorAll('a[href*="page=watch"]')];
              return {watch:links[0]?.href,title:document.querySelector('h1')?.textContent,
                episodes:new Set(links.map(a=>new URL(a.href).searchParams.get('ep'))).size || null};
            });
            if (detail.watch) rows.push({...item,url:detail.watch,title:detail.title || item.title,episodes:detail.episodes});
          } else rows.push(item);
        }
        logEvent('discovery_search_outcome', {jobId, provider:p, language:actualLang, outcome:'ok',
          durationMs:Date.now()-stepStarted, candidatesCount:rows.length-rowsBefore});
      } catch (err) {
        if (signal?.aborted) throw err;
        const reason = providerFailure(err);
        const skipped = reason ? languageList.slice(langIndex + 1) : [];
        const note = skipped.length ? `; skipped ${skipped.join(', ')}` : '';
        errors.push({provider:p,language:lang,error:`${step}: ${String(err.message).slice(0,200)}`.slice(0,240-note.length)+note});
        logEvent('discovery_search_outcome', {jobId, provider:p, language:lang, outcome:'error', reason:reason || step,
          durationMs:Date.now()-stepStarted});
        if (reason) {
          if (skipped.length) logEvent('discovery_provider_skipped', {jobId, provider:p, language:skipped.join(','), reason});
          break;
        }
      }
    }
  }
  return searchSummary(state, options, false);
}
module.exports = { PROVIDERS, REELFREN_ORIGIN, validateWatchUrl, isFreedramaUrl, parseFreedramaUrl, isReelfrenUrl, parseReelfrenUrl, sourceProvider, classifyCandidates, searchWithPage, resolveLanguage, navigateDiscovery, discoveryLimits, providerFailure };
