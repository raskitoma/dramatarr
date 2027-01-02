'use strict';

// One JSON object per line on stdout, so `docker logs` can be grepped and parsed.
// Only allow-listed fields are written: cookies, tokens, worker keys, request bodies and
// full URLs (whose query strings carry signed links and challenge tokens) never are.
const SAFE_FIELDS = [
  'jobId', 'provider', 'language', 'stage', 'host', 'durationMs', 'outcome', 'reason',
  'candidatesCount', 'errorsCount', 'timedOut', 'userDataDir'
];
const MAX_TEXT = 240;

/** Drops query strings and fragments from any URL inside free text, and caps its length. */
function safeText(value) {
  return String(value)
    .replace(/(\b[a-z][a-z0-9+.-]*:\/\/[^\s?#"'<>]*)[?#][^\s"'<>]*/gi, '$1')
    .replace(/[\r\n]+/g, ' ')
    .slice(0, MAX_TEXT);
}

function safeFields(fields = {}) {
  const clean = {};
  for (const key of SAFE_FIELDS) {
    const value = fields[key];
    if (value === undefined || value === null) continue;
    if (typeof value === 'number') {
      if (Number.isFinite(value)) clean[key] = value;
    } else if (typeof value === 'boolean') {
      clean[key] = value;
    } else {
      clean[key] = safeText(value);
    }
  }
  return clean;
}

/**
 * Writes one structured event line to stdout. Never throws.
 * @param {string} event
 * @param {object} [fields]
 */
function logEvent(event, fields) {
  try {
    console.log(JSON.stringify({ ts: new Date().toISOString(), event: String(event), ...safeFields(fields) }));
  } catch {
    /* logging must never break a job */
  }
}

module.exports = { logEvent, safeFields, SAFE_FIELDS };
