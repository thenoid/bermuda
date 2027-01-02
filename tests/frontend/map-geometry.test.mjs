import assert from "node:assert/strict";
import test from "node:test";
import {
  accuracyRadius, bounds, fit, inView, pan, project, scaleBar,
  toFeet, toMetres, trailOpacity, trimTrail, zoom,
} from "../../custom_components/bermuda/frontend/map-geometry.js";

const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} differs from ${b}`);
const floor = [{ x: 7, y: 2 }, { x: 0, y: 6 }, { x: -3, y: 4 }];

test("bounds add metre padding on all sides", () => {
  assert.deepEqual(bounds(floor, 2), { minX: -5, minY: 0, maxX: 9, maxY: 8 });
});

test("fit centres the plan, keeps square metres square and reserves pixel margins", () => {
  const view = fit(bounds(floor), 240, 180, 20);
  assert.deepEqual(view, { x: 80, y: 10, scale: 20 });
  assert.deepEqual(project(view, { x: -3, y: 2 }), { x: 20, y: 50 });
  assert.deepEqual(project(view, { x: 7, y: 6 }), { x: 220, y: 130 });
  assert.equal(fit(bounds(floor), 300, 60, 10).scale, 10);
});

test("an empty plan or a single scanner has a finite centred view", () => {
  const scanner = { x: -1, y: 3 };
  for (const points of [[], [scanner]]) {
    const view = fit(bounds(points), 200, 100);
    assert.ok(Number.isFinite(view.scale) && view.scale > 0);
    assert.deepEqual(project(view, points[0] ?? { x: 0, y: 0 }), { x: 100, y: 50 });
  }
});

test("panning is in pixels and leaves the original view intact", () => {
  const view = { x: 4, y: 8, scale: 12 };
  assert.deepEqual(pan(view, 10, -8), { x: 14, y: 0, scale: 12 });
  assert.deepEqual(view, { x: 4, y: 8, scale: 12 });
});

test("zoom keeps the cursor's world point still even at both scale limits", () => {
  const view = { x: -42, y: 83, scale: 10 };
  const cursor = project(view, floor[0]);
  for (const [factor, expected] of [[1.5, 15], [100, 25], [0.01, 3]]) {
    const updated = zoom(view, cursor, factor, 3, 25);
    assert.equal(updated.scale, expected);
    assert.deepEqual(project(updated, floor[0]), cursor);
  }
});

test("feet and metres convert in both directions", () => {
  near(toMetres(10), 3.048);
  near(toFeet(0.3048), 1);
  near(toMetres(toFeet(5.9)), 5.9);
});

test("scale bar steps fit in metric and imperial at different zoom levels", () => {
  for (const [scale, units, value, pixels] of [
    [10, "m", 10, 100],
    [20, "m", 5, 100],
    [201, "m", 0.2, 40.2],
    [10, "ft", 20, 60.96],
    [60, "ft", 5, 91.44],
    [300, "ft", 1, 91.44],
  ]) {
    const bar = scaleBar(scale, 100, units);
    assert.equal(bar.value, value);
    near(bar.pixels, pixels);
  }
});

test("accuracy radius scales with zoom and is zero without an estimate", () => {
  const view = fit(bounds(floor), 100, 100);
  assert.equal(accuracyRadius(2.5, view), 25);
  assert.equal(accuracyRadius(null, view), 0);
  assert.equal(accuracyRadius(-1, view), 0);
});

test("visible points include the viewport edges", () => {
  for (const [x, y, visible] of [[0, 0, true], [20, 10, true], [1, -1, false], [21, 5, false]]) {
    assert.equal(inView({ x, y }, 20, 10), visible);
  }
});

test("trails retain the newest samples within both the time and count limits", () => {
  const points = [0, 4, 6, 9, 10].map((time) => ({ time }));
  assert.deepEqual(trimTrail(points, 10, 6, 12), points.slice(2));
  assert.deepEqual(trimTrail(points, 10, 60, 2), points.slice(3));
  assert.deepEqual(trimTrail(points, 100, 5, 10), []);
  assert.deepEqual(trimTrail(points, 10, 60, 0), []);
  assert.equal(points.length, 5);
});

test("trail opacity fades with age and stays in [0, 1]", () => {
  assert.equal(trailOpacity(20, 10, 10), 1);
  assert.equal(trailOpacity(10, 10, 10), 1);
  assert.equal(trailOpacity(5, 10, 10), 0.5);
  assert.equal(trailOpacity(0, 10, 10), 0);
  assert.equal(trailOpacity(0, 50, 10), 0);
});
