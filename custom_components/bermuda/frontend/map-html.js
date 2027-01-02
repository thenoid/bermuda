// HTML for the panel chrome, device rows and details. Device names arrive over
// the air and area or scanner names are user text, so every value is escaped.
import { escapeText as esc } from "./map-svg.js";

const icon = path => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
const layers = icon("M2 7l10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5");
const button = (id, title, path) =>
  `<button id="${id}" title="${esc(title)}" aria-label="${esc(title)}">${icon(path)}</button>`;

export function template(s, css) {
  return `<link rel="stylesheet" href="${esc(css)}">
    <header>
      ${button("menu", s.menu, "M3 6h18 M3 12h18 M3 18h18")}
      <h1>${esc(s.title)}</h1>
      <span id="live" hidden>${esc(s.live)}</span>
      <div class="units">
        <button id="m" title="${esc(s.metres)}">m</button>
        <button id="ft" title="${esc(s.feet)}">ft</button>
      </div>
      ${button("refresh", s.refresh, "M20 11a8 8 0 1 0-2 7 M20 4v7h-7")}
      <button id="toggle" aria-controls="picker" aria-expanded="false">
        ${icon("M3 6h4m4 0h10 M3 18h10m4 0h4 M7 3v6h4V3z M13 15v6h4v-6z")}${esc(s.devices)}
      </button>
    </header>
    <main>
      <section class="plan">
        <div class="floors">${layers}<nav aria-label="${esc(s.floors)}"></nav>
          <div class="legend" title="${esc(s.scanners)}">
            <strong>${esc(s.scanners)}</strong>
            <span class="online">${esc(s.online)}</span><span class="offline">${esc(s.offline)}</span>
          </div>
        </div>
        <div id="viewport">
          <svg id="map" aria-label="${esc(s.title)}"></svg>
          <div id="notice" role="status"></div>
          <div class="tools">
            <span id="scale"></span>
            <div class="zoom">
              ${button("out", s.zoom_out, "M5 12h14")}
              ${button("in", s.zoom_in, "M5 12h14 M12 5v14")}
              ${button("fit", s.fit, "M4 9V4h5 M15 4h5v5 M20 15v5h-5 M9 20H4v-5")}
            </div>
          </div>
        </div>
      </section>
      <aside>
        <section id="picker">
          <div class="heading">
            <h2>${esc(s.devices)}</h2><span id="count"></span>
            ${button("close", s.close, "M5 5l14 14 M19 5L5 19")}
          </div>
          <label class="search">${icon("M17 10a7 7 0 1 1-14 0 7 7 0 1 1 14 0 M15 15l6 6")}
            <input type="search" aria-label="${esc(s.search)}" placeholder="${esc(s.search)}"></label>
          <div id="list"></div><p id="hint" hidden></p>
        </section>
        <section id="details" aria-label="${esc(s.position)}"></section>
      </aside>
    </main>`;
}

// The description in <small> is filled in later with textContent.
export const deviceRow = (device, s) => `<button title="${esc(device.name)}"><i></i>
  <span><strong>${esc(device.name)}</strong><small></small></span></button>
  <input type="checkbox" aria-label="${esc(s.show)} · ${esc(device.name)}">`;

export const selectPrompt = s => `<p>${esc(s.select)}</p>`;

// `fix` has a point; `scanners` are the layout's, `distance` formats metres.
export function details({ device, description, fix, scanners, distance, strings: s }) {
  const heading = `<div class="heading" style="--device:${esc(device.color)}"><i></i>
    <h2>${esc(device.name)}</h2><span>${esc(description)}</span></div>`;
  if (!fix) return heading;
  const anchors = fix.anchors.map(a => {
    const scanner = scanners.find(sc => sc.address === a.address);
    return `<li><span>${esc(scanner?.name || a.address)}</span><strong>${esc(distance(a.distance))}</strong></li>`;
  });
  return `${heading}
    <div class="metrics">
      <div>X<strong>${esc(distance(fix.x))}</strong></div>
      <div>Y<strong>${esc(distance(fix.y))}</strong></div>
      <div>${esc(s.accuracy)}<strong>± ${esc(distance(fix.accuracy))}</strong></div>
    </div>
    <div class="anchors"><h3>${esc(s.anchors)} · ${anchors.length}</h3><ul>${anchors.join("")}</ul></div>`;
}
