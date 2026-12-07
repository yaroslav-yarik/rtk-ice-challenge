const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const source = fs.readFileSync(path.join(__dirname, "camera-lidar.js"), "utf8");
const meters = vm.runInNewContext(`${source}
rtkLidarSectorRanges`);

test("C1 scans use the measured chassis heading and ignore returns outside range", () => {
  const values = meters({
    angle_min: -Math.PI,
    angle_increment: Math.PI / 4,
    range_min: 0.1,
    range_max: 8,
    ranges: [2, 1, 0.05, 0.5, 6, 9, 3, 0.8, 1.8],
  });
  assert.deepEqual(Array.from(values), [Infinity, 1, 1.8, 0.8, 3]);
});

test("nonfinite and unavailable scans provide no distances", () => {
  assert.deepEqual(Array.from(meters(undefined)), Array(5).fill(Infinity));
  assert.deepEqual(Array.from(meters({
    angle_min: Math.PI,
    angle_increment: Math.PI / 4,
    range_min: 0.1,
    range_max: 8,
    ranges: Float32Array.of(NaN, Infinity, -Infinity),
  })), Array(5).fill(Infinity));
});

test("the overlay consumes the shared scan event and ages it out", () => {
  let onScan;
  let tick;
  let now = 0;
  let display;
  let cleanup;
  const window = {
    addEventListener(name, callback) {
      assert.equal(name, "rtk-snow-scan");
      onScan = callback;
    },
    removeEventListener(name, callback) {
      assert.equal(name, "rtk-snow-scan");
      assert.equal(callback, onScan);
      onScan = undefined;
    },
    setInterval(callback) {
      tick = callback;
      return 1;
    },
    clearInterval(id) {
      assert.equal(id, 1);
      tick = undefined;
    },
  };
  const globals = { window, document: { hidden: false }, performance: { now: () => now } };
  const overlay = vm.runInNewContext(`${source}
RtkCameraLidarOverlay`, globals);
  const props = {
    React: {
      useState: () => [display, (ranges) => { display = ranges; }],
      useEffect: (mount) => { cleanup ??= mount(); },
    },
    jsx: (type, options) => ({ type, ...options }),
    jsxs: (type, options) => ({ type, ...options }),
  };
  assert.match(overlay(props).children[0].children, /ждём/);
  onScan({ detail: { angle_min: Math.PI, angle_increment: 0.1, range_min: 0.1, range_max: 8, ranges: [2] } });
  tick();
  assert.equal(overlay(props).children[1].children[2].children[1].children, "2,00 м");
  now = 1201;
  tick();
  assert.match(overlay(props).children[0].children, /ждём/);
  cleanup();
  assert.equal(onScan, undefined);
  assert.equal(tick, undefined);
});
