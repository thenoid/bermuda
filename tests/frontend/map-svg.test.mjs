import assert from "node:assert/strict";
import test from "node:test";
import { drawPlan } from "../../custom_components/bermuda/frontend/map-svg.js";

const plan = {
  view: { x: 20, y: 20, scale: 30 },
  width: 340, height: 220, now: 1200,
  rooms: [{ name: "Room A", points: [[0, 0], [10, 0], [10, 6], [0, 6]] }],
  scanners: [{ name: "Scanner 1", address: "s1", x: 1, y: 1, online: true }],
  devices: [{
    name: "Demo Phone", address: "d1", color: "blue", trail: [],
    fix: { x: 9, y: 5, accuracy: 1.5, anchors: [
      { address: "s1", distance: 7.1 }, { address: "missing", distance: 12.5 },
    ] },
  }],
  distance: m => `${m} m`,
  strings: { online: "Online", offline: "Offline" },
};

test("only the selected device links to placed scanners, using reported ranges", () => {
  const unselected = drawPlan(plan);
  assert.match(unselected, /class="accuracy".*r="45"/);
  assert.doesNotMatch(unselected, /class="range"/);
  const selected = drawPlan({ ...plan, active: "d1" });
  assert.match(selected, /class="range".*x1="290" y1="170" x2="50" y2="50"/);
  assert.match(selected, />7.1 m</);
  assert.doesNotMatch(selected, /12.5 m/);
  assert.match(selected, /class="room-name"/);
});

test("names and identifiers cannot inject SVG markup", () => {
  const name = 'Demo "A" & <title>';
  const svg = drawPlan({
    ...plan,
    rooms: [{ ...plan.rooms[0], name }],
    scanners: [{ ...plan.scanners[0], name, online: false }],
    devices: [{ ...plan.devices[0], name, address: '" id="unexpected' }],
  });
  assert.match(svg, /class="pin offline"/);
  assert.match(svg, /Demo &quot;A&quot; &amp; &lt;title&gt; · Offline/);
  assert.doesNotMatch(svg, /id="unexpected|Demo "A"/);
  const img = drawPlan({ ...plan, rooms: [{ ...plan.rooms[0], name: "<img src=x onerror=alert(1)>" }] });
  assert.doesNotMatch(img, /<img/);
  assert.match(img, /&lt;img src=x onerror=alert\(1\)&gt;/);
});
