// Render in screen coordinates so marker sizes and text stay fixed as you zoom.
import { accuracyRadius, bounds, inView, project, trailOpacity } from "./map-geometry.js";

export const escapeText = value => String(value).replaceAll("&", "&amp;")
  .replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");

export const TRAIL_MS = 20000;

// Find horizontal runs through a room. The centre of a bounding box can fall
// in the next room for an L-shaped outline.
function* roomLabels(points, width) {
  const { minY, maxY } = bounds(points);
  for (const fraction of [0.5, 0.3, 0.7, 0.17, 0.83]) {
    const y = minY + fraction * (maxY - minY);
    if (Math.min(y - minY, maxY - y) < 10) continue;
    const xs = [];
    let prev = points.at(-1);
    for (const p of points) {
      if ((p.y > y) !== (prev.y > y)) {
        xs.push(p.x + (prev.x - p.x) * (y - p.y) / (prev.y - p.y));
      }
      prev = p;
    }
    xs.sort((a, b) => a - b);
    for (let i = 1; i < xs.length; i += 2) {
      if (xs[i] - xs[i - 1] >= width + 6) yield { x: (xs[i] + xs[i - 1]) / 2, y };
    }
  }
}

const translate = ({ x, y }) => `translate(${x} ${y})`;
const marker = p => ({ ...p, w: 15, h: 15 });

// Keep text away from pins, dots and other labels. If the floor is busy or
// zoomed too far out, the details are still available in the device list.
function reserve(occupied, points, width, height, w, h) {
  for (const { x, y } of points) {
    if (!inView({ x: x - w, y: y - h }, width, height) ||
        !inView({ x: x + w, y: y + h }, width, height)) continue;
    if (occupied.some(p => Math.abs(p.x - x) < p.w + w && Math.abs(p.y - y) < p.h + h)) continue;
    occupied.push({ x, y, w, h });
    return { x, y };
  }
}

function scannerPin(scanner, point, strings) {
  const state = scanner.online ? "online" : "offline";
  return `<g class="pin ${state}" transform="${translate(point)}">
    <title>${escapeText(scanner.name)} · ${escapeText(strings[state])}</title>
    <circle r="12" fill="currentColor" stroke="var(--paper)" stroke-width="2"/>
    <g fill="none" stroke="white" stroke-width="1.6" stroke-linecap="round">
      <path d="M-7 -2 Q0 -9 7 -2 M-4 1 Q0 -3 4 1"/>
      ${scanner.online ? "" : '<path d="M-6 -6 L6 6"/>'}
    </g>
    <circle cy="4" r="1.6" fill="white"/>
  </g>`;
}

export function drawPlan({ view, width, height, rooms, scanners, devices, active, strings, distance, now }) {
  const pixel = p => project(view, p);
  const pins = new Map(scanners.map(s => [s.address, pixel(s)]));
  const occupied = [...pins.values(), ...devices.map(d => pixel(d.fix))].map(marker);
  const walls = [], labels = [], ranges = [], dots = [], trails = [];
  const recent = [];

  for (const device of devices) {
    const { fix, color, trail, address, name } = device;
    const point = pixel(fix);
    const selected = address === active;
    const at = translate(point);
    trails.push(`<circle class="accuracy" transform="${at}" r="${accuracyRadius(fix.accuracy, view)}"
      stroke="${color}" fill="${color}"/>`);
    for (const sample of trail) {
      const alpha = trailOpacity(sample.time, now, TRAIL_MS);
      const p = pixel(sample);
      if (alpha > 0.5) recent.push({ ...p, w: 5, h: 5 });
      trails.push(`<circle transform="${translate(p)}" r="${1.5 + 2 * alpha}"
        fill="${color}" opacity="${alpha * 0.8}"/>`);
    }
    if (selected) {
      for (const anchor of fix.anchors) {
        const pin = pins.get(anchor.address);
        if (!pin) continue;
        ranges.push(`<line class="range" x1="${point.x}" y1="${point.y}" x2="${pin.x}" y2="${pin.y}"
          stroke="${color}"/>`);
        const candidates = [0.52, 0.68, 0.36, 0.8, 0.2].map(t => ({
          x: point.x + (pin.x - point.x) * t, y: point.y + (pin.y - point.y) * t,
        }));
        const text = distance(anchor.distance);
        // A short line can have no space between the two markers. Try beside its pin.
        for (const dy of [-30, 30]) candidates.push({ x: pin.x, y: pin.y + dy });
        const w = 3.3 * text.length + 6;
        const pos = reserve(occupied, candidates, width, height, w + 2, 13);
        if (pos) labels.push(`<g class="distance" transform="${translate(pos)}">
          <rect x="-${w}" y="-11" width="${2 * w}" height="22" rx="6"/>
          <text>${text}</text></g>`);
      }
    }
    dots.push(`<g data-address="${escapeText(address)}" transform="${at}" fill="${color}" class="dot">
      <title>${escapeText(name)}</title><circle r="16" fill="transparent"/>
      ${selected ? `<circle r="14" fill="none" stroke="${color}" stroke-width="2"/>` : ""}
      <circle r="${selected ? 10 : 8}" stroke="var(--paper)" stroke-width="3"/>
    </g>`);
  }
  occupied.push(...recent);
  for (const room of rooms) {
    const points = room.points.map(([x, y]) => pixel({ x, y }));
    const coords = points.map(p => `${p.x},${p.y}`).join(" ");
    const name = escapeText(room.name);
    walls.push(`<polygon class="room" points="${coords}"><title>${name}</title></polygon>`);
    const w = 4 * room.name.length + 5;
    const pos = reserve(occupied, roomLabels(points, w * 2), width, height, w, 12);
    if (pos) labels.push(`<text class="room-name" transform="${translate(pos)}">${name}</text>`);
  }
  return [...walls, ...trails, ...ranges, ...labels,
    ...scanners.map(s => scannerPin(s, pins.get(s.address), strings)), ...dots].join("");
}
