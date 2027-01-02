// Floor coordinates are metres, +x right and +y down. A view's x and y
// locate the origin in screen pixels and its scale is pixels per metre.
export function bounds(points, padding = 0) {
  let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
  for (const { x, y } of points) {
    minX = Math.min(minX, x);
    minY = Math.min(minY, y);
    maxX = Math.max(maxX, x);
    maxY = Math.max(maxY, y);
  }
  if (!points.length) minX = minY = maxX = maxY = 0;
  return {
    minX: minX - padding, minY: minY - padding,
    maxX: maxX + padding, maxY: maxY + padding,
  };
}

// Padding here is in pixels so markers stay visible at the edges.
export function fit({ minX, minY, maxX, maxY }, width, height, padding = 0) {
  const scale = Math.min(
    Math.max(1, width - 2 * padding) / (maxX - minX || 1),
    Math.max(1, height - 2 * padding) / (maxY - minY || 1),
  );
  return {
    x: (width - (minX + maxX) * scale) / 2,
    y: (height - (minY + maxY) * scale) / 2,
    scale,
  };
}

export function project(view, point) {
  return { x: view.x + point.x * view.scale, y: view.y + point.y * view.scale };
}

export function pan(view, dx, dy) {
  return { x: view.x + dx, y: view.y + dy, scale: view.scale };
}

export function zoom(view, cursor, factor, min = 1, max = 1000) {
  const scale = Math.min(max, Math.max(min, view.scale * factor));
  const ratio = scale / view.scale;
  return {
    x: cursor.x + (view.x - cursor.x) * ratio,
    y: cursor.y + (view.y - cursor.y) * ratio,
    scale,
  };
}

export const toFeet = (metres) => metres / 0.3048;
export const toMetres = (feet) => feet * 0.3048;

// Choose the longest 1, 2 or 5 x 10^n bar that fits, in the displayed unit.
export function scaleBar(pixelsPerMetre, maxPixels, units) {
  if (maxPixels <= 0 || pixelsPerMetre <= 0) return { value: 0, pixels: 0 };
  const pixelsPerUnit = units === "ft" ? pixelsPerMetre * toMetres(1) : pixelsPerMetre;
  const span = maxPixels / pixelsPerUnit;
  const exponent = Math.floor(Math.log10(span));
  const fraction = span / 10 ** exponent;
  const step = fraction >= 5 ? 5 : fraction >= 2 ? 2 : 1;
  const value = Number(`${step}e${exponent}`);
  return { value, pixels: value * pixelsPerUnit };
}

export function accuracyRadius(metres, view) {
  return Math.max(0, metres ?? 0) * view.scale;
}

export function inView({ x, y }, width, height) {
  return x >= 0 && x <= width && y >= 0 && y <= height;
}

// Keep samples in arrival order, newest last. Use the same time unit throughout.
export function trimTrail(points, now, maxAge, limit) {
  const first = Math.max(0, points.length - limit);
  return points.slice(first).filter((point) => now - point.time < maxAge);
}

export function trailOpacity(time, now, maxAge) {
  return Math.max(0, Math.min(1, 1 - (now - time) / maxAge));
}
