import assert from "node:assert/strict";
import test from "node:test";
import { details, deviceRow, selectPrompt, template } from "../../custom_components/bermuda/frontend/map-html.js";

const evil = `<img src=x onerror=alert(1)> "quoted" 'single' & more`;
const strings = new Proxy({}, { get: () => evil });
const escaped = "&lt;img src=x onerror=alert(1)&gt; &quot;quoted&quot; 'single' &amp; more";

// Markup from names must stay text: no new tags, and no attribute can be closed early.
function assertInert(html) {
  assert.doesNotMatch(html, /<img/);
  assert.doesNotMatch(html, /"quoted"/);
  assert.doesNotMatch(html, /& more/);
  // Every attribute value that carries a name still ends where it should.
  for (const [, value] of html.matchAll(/="([^"]*)"/g)) assert.doesNotMatch(value, /[<>]/);
}

const device = { name: evil, address: evil, color: `red;}</style><img src=x onerror=alert(1)>` };
const fix = {
  x: 1, y: 2, accuracy: 0.5,
  anchors: [{ address: evil, distance: 3 }, { address: "s1", distance: 4 }],
};
const scanners = [{ address: "s1", name: evil }];

test("the panel template escapes every translated string and the stylesheet URL", () => {
  const html = template(strings, `https://example.invalid/map.css?a="b"&c=<d>`);
  assertInert(html);
  assert.match(html, /href="https:\/\/example.invalid\/map.css\?a=&quot;b&quot;&amp;c=&lt;d&gt;"/);
  assert.ok(html.includes(`<h1>${escaped}</h1>`));
  assert.ok(html.includes(`placeholder="${escaped}"`));
});

test("device rows escape over-the-air names in text, titles and labels", () => {
  const html = deviceRow(device, strings);
  assertInert(html);
  assert.ok(html.includes(`title="${escaped}"`));
  assert.ok(html.includes(`<strong>${escaped}</strong>`));
  assert.ok(html.includes(`aria-label="${escaped} · ${escaped}"`));
});

test("details escape the heading, description, scanner names, addresses and distances", () => {
  const distance = m => `${m} <b>"m"</b>`;
  const html = details({ device, description: evil, fix, scanners, distance, strings });
  assertInert(html);
  assert.doesNotMatch(html, /<b>|<\/style>/);
  assert.ok(html.includes(`<h2>${escaped}</h2><span>${escaped}</span>`));
  assert.ok(html.includes(`<li><span>${escaped}</span><strong>3 &lt;b&gt;&quot;m&quot;&lt;/b&gt;</strong></li>`));
  assert.equal(html.match(/<li>/g).length, 2);
  assert.ok(html.includes(`<h3>${escaped} · 2</h3>`));
  // Without a published point only the heading is shown.
  const heading = details({ device, description: evil, fix: null, scanners, distance, strings });
  assertInert(heading);
  assert.doesNotMatch(heading, /metrics|anchors/);
});

test("the select prompt escapes its text", () => {
  assert.equal(selectPrompt(strings), `<p>${escaped}</p>`);
});
