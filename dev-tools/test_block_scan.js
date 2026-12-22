#!/usr/bin/env node
'use strict';

// Block scanning: module lookup cost, real reach, ordering and the time cap.
// Load the engine exactly as production does: bot.js pulls in mineflayer, which
// loads vec3 first. Requiring vec3 from here beforehand would hide the slow path.
const assert = require('node:assert/strict');
const Module = require('node:module');
require('../engine/bot');
const { StateTracker } = require('../engine/state');
const { vec3 } = require('../engine/util');

const tests = [];
const test = (name, run) => tests.push({ name, run });

function tracker(nameAt, pos = vec3(0.5, 64, 0.5)) {
  let reads = 0;
  const bot = {
    entity: { position: pos }, entities: {},
    blockAt: (p) => { reads += 1; return { name: nameAt(p.x, p.y, p.z), diggable: true }; },
  };
  const state = new StateTracker({ emit() {} });
  state.attach(bot);
  return { state, reads: () => reads };
}

/** Straightforward reference: read every cell, stable-sort by distance, then cut. */
function reference(nameAt, pos, names, radius, limit) {
  const [cx, cy, cz] = [Math.floor(pos.x), Math.floor(pos.y), Math.floor(pos.z)];
  const cols = [];
  for (let dx = -radius; dx <= radius; dx += 1) for (let dz = -radius; dz <= radius; dz += 1) {
    const d = Math.hypot(dx, dz);
    if (d <= radius) cols.push({ x: cx + dx, z: cz + dz, d });
  }
  cols.sort((a, b) => a.d - b.d);
  const found = [];
  for (const col of cols) for (let y = cy - 8; y <= cy + 8; y += 1) {
    const name = nameAt(col.x, y, col.z);
    if (!names.includes(name)) continue;
    const d = Math.hypot(col.x + 0.5 - pos.x, y + 0.5 - pos.y, col.z + 0.5 - pos.z);
    if (d <= radius) found.push({ name, x: col.x, y, z: col.z, distance: Math.round(d * 10) / 10, diggable: true });
  }
  return found.sort((a, b) => a.distance - b.distance).slice(0, limit);
}

/** Deterministic pseudo-random value in [0, 1) for one cell. */
function noise(seed, x, y, z) {
  let h = (seed ^ Math.imul(x, 374761393) ^ Math.imul(y, 668265263) ^ Math.imul(z, 2147483647)) | 0;
  h = Math.imul(h ^ (h >>> 13), 1274126177);
  return ((h ^ (h >>> 16)) >>> 0) / 4294967296;
}

test('building coordinates does not resolve the vec3 module again each time', () => {
  vec3(0, 0, 0);
  const original = Module._resolveFilename;
  let resolves = 0;
  Module._resolveFilename = function counted(request, ...rest) {
    if (request === 'vec3') resolves += 1;
    return original.call(this, request, ...rest);
  };
  try { for (let i = 0; i < 500; i += 1) vec3(i, 64, i); }
  finally { Module._resolveFilename = original; }
  assert.equal(resolves, 0, `500 coordinates triggered ${resolves} module lookups`);
  assert.equal(typeof vec3(1, 2, 3).floored, 'function', 'still a real Vec3');
  assert.deepEqual({ ...vec3('4', undefined, null) }, { x: 4, y: 0, z: 0 });
});

test('a radius 16 scan really reaches 16 blocks', () => {
  for (let distance = 1; distance <= 15; distance += 1) {
    const { state } = tracker((x, y, z) => (x === distance && y === 64 && z === 0 ? 'oak_log' : 'air'));
    const found = state.scanBlocks({ names: ['oak_log'], radius: 16 });
    assert.equal(found.length, 1, `missed a log ${distance} blocks away`);
    assert.equal(found[0].x, distance);
  }
  const { state, reads } = tracker(() => 'air');
  const none = state.scanBlocks({ names: ['oak_log'], radius: 16 });
  assert.equal(none.length, 0);
  assert.equal(!!none.truncated, false, 'a finished scan must not be reported as cut short');
  assert.equal(none.scannedRadius, 16);
  assert.equal(reads(), 797 * 17, 'every column inside the circle is read once');
});

test('results match reading every cell and sorting', () => {
  const positions = [vec3(0.5, 64, 0.5), vec3(0.98, 64, 0.02), vec3(-3.01, 63.5, 7.99), vec3(0.01, 64.94, -0.99)];
  let cases = 0;
  for (const [seed, density] of [[1, 0.0005], [2, 0.004], [3, 0.03], [4, 0.3], [5, 1]]) {
    for (const pos of positions) for (const limit of [1, 5, 20, 100]) for (const radius of [4, 16]) {
      const nameAt = (x, y, z) => (noise(seed, x, y, z) < density ? (noise(seed + 9, x, y, z) < 0.5 ? 'stone' : 'coal_ore') : 'air');
      const { state } = tracker(nameAt, pos);
      const found = state.scanBlocks({ names: ['stone', 'coal_ore'], radius, limit });
      assert.deepEqual([...found], reference(nameAt, pos, ['stone', 'coal_ore'], radius, limit),
        `density ${density}, position ${pos}, limit ${limit}, radius ${radius}`);
      cases += 1;
    }
  }
  assert.equal(cases, 160);
});

test('a dense target stops the scan early', () => {
  const { state, reads } = tracker(() => 'stone');
  assert.equal(state.scanBlocks({ names: ['stone'], radius: 16, limit: 20 }).length, 20);
  assert.ok(reads() < 1500, `read ${reads()} cells for the 20 nearest blocks`);
});

test('a slow machine stops at the time cap and reports how far it looked', () => {
  const originalNow = performance.now;
  let clock = 0;
  const { state, reads } = tracker((x, y, z) => { clock += 0.2; return x === 8 && y === 64 && z === 0 ? 'oak_log' : 'air'; });
  performance.now = () => clock;
  let near;
  try { near = state.scanBlocks({ names: ['oak_log'], radius: 16 }); }
  finally { performance.now = originalNow; }
  assert.equal(near.length, 1, 'the guaranteed inner area is still searched');
  assert.equal(near.truncated, true);
  assert.equal(near.scannedRadius, 9);
  assert.ok(reads() >= 5000 && reads() < 5000 + 17, `read ${reads()} cells`);
});

test('unusual limits fall back to a usable value', () => {
  const { state } = tracker(() => 'stone');
  for (const [limit, expected] of [[-5, 1], [NaN, 30], [2.7, 2]]) {
    assert.equal(state.scanBlocks({ names: ['stone'], limit }).length, expected, `limit ${limit}`);
  }
});

(async () => {
  let passed = 0;
  for (const { name, run } of tests) {
    try { await run(); passed += 1; console.log(`PASS ${name}`); }
    catch (err) { console.error(`FAIL ${name}: ${err.stack}`); }
  }
  console.log(`${passed}/${tests.length} block scan scenarios passed`);
  process.exitCode = passed === tests.length ? 0 : 1;
})().catch((err) => { console.error(err); process.exitCode = 1; });
