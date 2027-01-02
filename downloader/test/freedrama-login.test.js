'use strict';
// scripts/freedrama-login.sh runs under `set -euo pipefail`. Its one-time VNC password used to
// come from `tr </dev/urandom | head -c 8`: head closing the pipe killed tr with SIGPIPE, and
// pipefail turned that 141 into an abort before any instructions were printed.
const test = require('node:test');
const assert = require('node:assert/strict');
const { spawnSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');

const SCRIPT = path.join(__dirname, '..', 'scripts', 'freedrama-login.sh');
const source = fs.readFileSync(SCRIPT, 'utf8');

test('freedrama-login.sh parses', () => {
  const run = spawnSync('bash', ['-n', SCRIPT], { encoding: 'utf8' });
  assert.equal(run.status, 0, run.stderr);
});

test('the VNC password line exits 0 under set -euo pipefail and yields 12 hex chars', () => {
  const lines = source.split('\n').filter(l => /^\s*password="\$\(/.test(l));
  assert.equal(lines.length, 1, 'exactly one password assignment');
  assert.doesNotMatch(lines[0], /\|/, 'no pipeline in the password command');
  for (let i = 0; i < 20; i++) {
    const run = spawnSync('bash', ['-c', `set -euo pipefail\n${lines[0].trim()}\nprintf %s "$password"`], { encoding: 'utf8' });
    assert.equal(run.status, 0, `exit ${run.status}: ${run.stderr}`);
    assert.match(run.stdout, /^[0-9a-f]{12}$/);
  }
});

