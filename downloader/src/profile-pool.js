'use strict';

const crypto = require('crypto');
const fs = require('fs');
const os = require('os');
const path = require('path');

const DEFAULT_MAX_CONCURRENCY = 2;
const MAX_ALLOWED_CONCURRENCY = 8;

const LOCK_FILE_NAMES = new Set([
  'SingletonLock',
  'SingletonSocket',
  'SingletonCookie',
  'chrome.pid',
  'LOCK',
]);

// Paths inside a Chrome userDataDir that carry session cookies and site storage
// (e.g. cf_clearance, Google sign-in) without copying gigabytes of disk cache.
const SEED_ITEMS = [
  'Local State',
  path.join('Default', 'Cookies'),
  path.join('Default', 'Cookies-journal'),
  path.join('Default', 'Network'),
  path.join('Default', 'Preferences'),
  path.join('Default', 'Secure Preferences'),
  path.join('Default', 'Local Storage'),
  path.join('Default', 'Session Storage'),
];

// Normalized profile directories that currently have a live Chrome instance
// launched by this process. killStaleProfileChrome refuses to touch any of these.
const activeBrowserDirs = new Set();

function normalizeDir(dir) {
  return dir ? path.resolve(String(dir)) : '';
}

function isBrowserProfileActive(dir) {
  const norm = normalizeDir(dir);
  return norm ? activeBrowserDirs.has(norm) : false;
}

function markBrowserProfileActive(dir) {
  const norm = normalizeDir(dir);
  if (norm) activeBrowserDirs.add(norm);
}

function markBrowserProfileInactive(dir) {
  const norm = normalizeDir(dir);
  if (norm) activeBrowserDirs.delete(norm);
}

/**
 * Parses DOWNLOADER_MAX_CONCURRENCY into a bounded integer [1, 8].
 * @param {string|number|undefined} raw
 * @param {number} [fallback]
 * @returns {number}
 */
function parseMaxConcurrency(raw, fallback = DEFAULT_MAX_CONCURRENCY) {
  const parsed = Number.parseInt(String(raw ?? ''), 10);
  if (!Number.isFinite(parsed) || parsed < 1) return fallback;
  return Math.min(MAX_ALLOWED_CONCURRENCY, parsed);
}

/**
 * Copies essential cookie/storage files from the primary Chrome profile into a
 * secondary slot profile so concurrent jobs inherit cf_clearance / sign-in state
 * without sharing a live userDataDir.
 * @param {string} sourceDir
 * @param {string} targetDir
 * @returns {boolean} true if at least one item was copied
 */
function seedProfileDir(sourceDir, targetDir) {
  if (!sourceDir || !targetDir) return false;
  const srcNorm = normalizeDir(sourceDir);
  const dstNorm = normalizeDir(targetDir);
  if (srcNorm === dstNorm) return false;
  if (!fs.existsSync(srcNorm)) return false;

  fs.mkdirSync(dstNorm, { recursive: true });
  let copiedAny = false;

  for (const rel of SEED_ITEMS) {
    const srcPath = path.join(srcNorm, rel);
    if (!fs.existsSync(srcPath)) continue;
    const dstPath = path.join(dstNorm, rel);
    try {
      fs.mkdirSync(path.dirname(dstPath), { recursive: true });
      fs.cpSync(srcPath, dstPath, {
        recursive: true,
        force: true,
        filter: (src) => !LOCK_FILE_NAMES.has(path.basename(src)),
      });
      copiedAny = true;
    } catch {
      // Best-effort: the primary browser may be rotating a journal file right now.
    }
  }
  return copiedAny;
}

/**
 * Bounded concurrency pool with per-slot Chrome profile isolation.
 * Slot 0 reuses the primary profile directory directly (so earned cookies persist);
 * concurrent slots 1..N-1 get dedicated directories under slotRootDir seeded from
 * the primary profile so two Chrome processes never share a userDataDir.
 */
function createConcurrencyPool(options = {}) {
  let maxConcurrency = parseMaxConcurrency(options.maxConcurrency, DEFAULT_MAX_CONCURRENCY);
  const slotRootDir = options.slotRootDir || path.join(os.tmpdir(), 'dramadown-profile-slots');
  const activeSlots = new Set();
  const leasedProfileDirs = new Set();

  function acquireSlot() {
    for (let slot = 0; slot < maxConcurrency; slot += 1) {
      if (!activeSlots.has(slot)) {
        activeSlots.add(slot);
        let released = false;
        return {
          slot,
          release() {
            if (released) return;
            released = true;
            activeSlots.delete(slot);
          },
        };
      }
    }
    return null;
  }

  function profileKeyFor(normBase) {
    const baseName = path.basename(normBase).replace(/[^a-zA-Z0-9._-]/g, '_') || 'profile';
    const hash = crypto.createHash('sha256').update(normBase).digest('hex').slice(0, 12);
    return `${baseName}-${hash}`;
  }

  function snapshotDirFor(normBase) {
    return normalizeDir(path.join(slotRootDir, '.snapshots', profileKeyFor(normBase)));
  }

  function refreshQuiescentSnapshot(normBase) {
    if (isBrowserProfileActive(normBase)) return false;
    const snapDir = snapshotDirFor(normBase);
    const stageDir = `${snapDir}.staging-${process.pid}-${Date.now()}`;
    try {
      const copied = seedProfileDir(normBase, stageDir);
      if (!copied) {
        fs.rmSync(stageDir, { recursive: true, force: true });
        return false;
      }
      fs.rmSync(snapDir, { recursive: true, force: true });
      fs.renameSync(stageDir, snapDir);
      return true;
    } catch {
      fs.rmSync(stageDir, { recursive: true, force: true });
      return false;
    }
  }

  function checkoutProfile(baseProfileDir, slot) {
    if (!baseProfileDir) {
      return { userDataDir: undefined, isPrimary: false, seeded: false, release() {} };
    }
    const normBase = normalizeDir(baseProfileDir);
    const canUsePrimary = slot === 0 && !leasedProfileDirs.has(normBase) && !isBrowserProfileActive(normBase);

    if (canUsePrimary) {
      // Refresh the quiescent snapshot BEFORE Chrome opens the primary profile so any
      // concurrent secondary slot launched while slot 0 is running reads a consistent
      // cookie snapshot rather than live SQLite + journal files mid-write.
      refreshQuiescentSnapshot(normBase);
      leasedProfileDirs.add(normBase);
      let released = false;
      return {
        userDataDir: normBase,
        isPrimary: true,
        seeded: false,
        release() {
          if (released) return;
          released = true;
          leasedProfileDirs.delete(normBase);
          // Refresh again once Chrome has closed and flushed cookies to disk.
          refreshQuiescentSnapshot(normBase);
        },
      };
    }

    const slotDir = normalizeDir(path.join(slotRootDir, `${profileKeyFor(normBase)}-slot-${slot}`));
    const snapDir = snapshotDirFor(normBase);
    let seedSource = normBase;
    if (isBrowserProfileActive(normBase) && fs.existsSync(snapDir)) {
      seedSource = snapDir;
    } else if (!isBrowserProfileActive(normBase)) {
      refreshQuiescentSnapshot(normBase);
      if (fs.existsSync(snapDir)) seedSource = snapDir;
    }
    const seeded = seedProfileDir(seedSource, slotDir);
    leasedProfileDirs.add(slotDir);
    let released = false;
    return {
      userDataDir: slotDir,
      isPrimary: false,
      seeded,
      release() {
        if (released) return;
        released = true;
        leasedProfileDirs.delete(slotDir);
      },
    };
  }

  return {
    acquireSlot,
    checkoutProfile,
    get activeCount() {
      return activeSlots.size;
    },
    get maxConcurrency() {
      return maxConcurrency;
    },
    setMaxConcurrency(n) {
      maxConcurrency = parseMaxConcurrency(n, DEFAULT_MAX_CONCURRENCY);
    },
    reset() {
      activeSlots.clear();
      leasedProfileDirs.clear();
    },
  };
}

module.exports = {
  DEFAULT_MAX_CONCURRENCY,
  parseMaxConcurrency,
  isBrowserProfileActive,
  markBrowserProfileActive,
  markBrowserProfileInactive,
  seedProfileDir,
  createConcurrencyPool,
};

