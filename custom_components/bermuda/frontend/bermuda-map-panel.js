import { bounds, fit, pan, scaleBar, toFeet, trimTrail, zoom } from "./map-geometry.js";
import { drawPlan, escapeText as esc, TRAIL_MS } from "./map-svg.js";

const colors = ["#2975ed", "#d56420", "#9951dc", "#109787", "#e64e83", "#788833"];
const maxDevices = 50;
const hasPoint = fix => Number.isFinite(fix?.x) && Number.isFinite(fix?.y);
const icon = path => `<svg viewBox="0 0 24 24" aria-hidden="true"><path d="${path}"/></svg>`;
const layers = icon("M2 7l10-5 10 5-10 5z M2 12l10 5 10-5 M2 17l10 5 10-5");
const button = (id, title, path) =>
  `<button id="${id}" title="${esc(title)}" aria-label="${esc(title)}">${icon(path)}</button>`;

function template(s) {
  const css = new URL("./map.css", import.meta.url);
  return `<link rel="stylesheet" href="${css}">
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

class BermudaMapPanel extends HTMLElement {
  root = this.attachShadow({ mode: "open" });
  $ = selector => this.root.querySelector(selector);
  resize = new ResizeObserver(() => this.fitFloor());
  generation = 0;
  selected = new Set();
  devices = new Map();

  set narrow(value) { this.toggleAttribute("narrow", value); }
  set panel(value) {
    this.strings = value?.config?.strings;
    this.start();
  }
  set hass(value) {
    const key = `bermuda-map:${value.user?.id || ""}`;
    if (value.connection === this.connection && key === this.storageKey) return;
    this.disconnect();
    if (key !== this.storageKey) this.selected.clear();
    this.connection = value.connection;
    this.storageKey = key;
    this.start();
  }

  connectedCallback() { this.start(); }

  start() {
    if (!this.isConnected || !this.strings || !this.connection || this.running) return;
    this.running = true;
    this.root.innerHTML = template(this.strings);
    this.svg = this.$("#map");
    this.resize.observe(this.svg);
    this.$("#refresh").onclick = this.load;
    this.$("#menu").onclick = () => this.dispatchEvent(new Event("hass-toggle-menu", { bubbles: true, composed: true }));
    this.$("#toggle").onclick = () => this.drawer(!this.hasAttribute("open"));
    this.$("#close").onclick = () => this.drawer(false);
    this.root.onkeydown = e => { if (e.key === "Escape") this.drawer(false); };
    this.$(".search input").oninput = () => this.filter();
    for (const units of ["m", "ft"]) {
      this.$("#" + units).onclick = () => { this.units = units; this.render(); };
    }
    this.$("#fit").onclick = () => this.fitFloor();
    this.$("#in").onclick = () => this.magnify(1.4);
    this.$("#out").onclick = () => this.magnify(1 / 1.4);
    this.gestures();
    this.connection.addEventListener?.("ready", this.load);
    this.connection.addEventListener?.("disconnected", this.offline);
    this.load();
  }

  drawer(open) {
    this.toggleAttribute("open", open);
    this.$("#toggle").setAttribute("aria-expanded", open);
    if (open) this.$(".search input").focus();
  }

  disconnectedCallback() { this.disconnect(); }

  disconnect() {
    if (!this.running) return;
    this.running = false;
    this.resize.disconnect();
    this.connection.removeEventListener?.("ready", this.load);
    this.connection.removeEventListener?.("disconnected", this.offline);
    this.stop();
    this.clearPlan();
    this.root.replaceChildren();
  }

  clearPlan() {
    this.layout = this.view = this.plan = null;
    this.scanners = this.rooms = [];
    this.devices.clear();
    this.svg.replaceChildren();
    this.$("nav").replaceChildren();
    this.$("#list").replaceChildren();
    this.$("#scale").textContent = "";
  }

  stop() {
    // A previous request may still be in flight when the selection changes.
    this.generation++;
    this.unsubscribe?.();
    this.unsubscribe = null;
  }

  offline = () => this.fail();
  fail(code) {
    this.stop();
    this.error = code === "not_enabled" ? this.strings.disabled : this.strings.error;
    // The session may have lost admin access. Discard the plan as well as the fixes.
    this.clearPlan();
    this.drawer(false);
    this.render();
  }

  load = async () => {
    this.stop();
    const request = this.generation;
    this.error = "";
    this.$("#live").hidden = true;
    this.$("#notice").textContent = this.strings.loading;
    try {
      const layout = await this.connection.sendMessagePromise({ type: "bermuda/map/layout" });
      if (request !== this.generation) return;
      this.layout = layout;
      this.units ??= layout.units;
      this.devices = new Map(layout.devices.map((d, i) => {
        const color = colors[i] || `hsl(${(137 * i) % 360} 65% 48%)`;
        return [d.address, { ...d, color, trail: [] }];
      }));
      try {
        const saved = JSON.parse(localStorage.getItem(this.storageKey));
        if (Array.isArray(saved)) this.selected = new Set(saved);
      } catch { /* Browser storage can be disabled. */ }
      this.selected = new Set([...this.selected].filter(a => this.devices.has(a)).slice(0, maxDevices));
      if (!this.selected.has(this.active)) this.active = this.selected.values().next().value;
      this.buildList();
      const nav = this.$("nav");
      nav.replaceChildren();
      layout.floors.forEach(({ floor_id, name }) => {
        const tab = document.createElement("button");
        tab.textContent = floor_id == null ? this.strings.no_floor : name;
        tab.onclick = () => {
          const visible = [...this.selected].map(a => this.devices.get(a))
            .filter(d => hasPoint(d.fix) && d.fix.floor_id === floor_id);
          if (!visible.some(d => d.address === this.active)) this.active = visible[0]?.address;
          this.showFloor(floor_id);
          this.render();
        };
        nav.append(tab);
      });
      this.showFloor(layout.floors.some(f => f.floor_id === this.floor) ? this.floor : layout.floors[0]?.floor_id);
      this.subscribe();
    } catch (err) {
      if (request === this.generation) this.fail(err.code);
    }
  };

  async subscribe() {
    this.stop();
    const request = this.generation;
    this.error = "";
    this.render();
    if (!this.selected.size) return;
    try {
      const unsubscribe = await this.connection.subscribeMessage(event => {
        if (request !== this.generation) return;
        if (event.error) this.fail(event.error);
        else this.snapshot(event.devices);
      }, { type: "bermuda/map/subscribe", addresses: [...this.selected] });
      if (request === this.generation) this.unsubscribe = unsubscribe;
      else unsubscribe();
    } catch (err) {
      if (request === this.generation) this.fail(err.code);
    }
  }

  snapshot(fixes) {
    const time = performance.now();
    for (const fix of fixes) {
      const d = this.devices.get(fix.address);
      if (!d) continue;
      if (this.active === d.address && hasPoint(fix) && this.floor !== fix.floor_id) this.showFloor(fix.floor_id);
      if (!hasPoint(fix) || d.fix?.floor_id !== fix.floor_id) d.trail = [];
      else if (hasPoint(d.fix) && (fix.x !== d.fix.x || fix.y !== d.fix.y)) {
        d.trail.push({ x: d.fix.x, y: d.fix.y, time });
      }
      d.fix = fix;
      d.trail = trimTrail(d.trail, time, TRAIL_MS, 24);
    }
    this.render();
  }

  buildList() {
    const list = this.$("#list");
    list.replaceChildren();
    for (const d of this.devices.values()) {
      const row = document.createElement("div");
      row.className = "device";
      row.style.setProperty("--device", d.color);
      row.innerHTML = `<button title="${esc(d.name)}"><i></i>
        <span><strong>${esc(d.name)}</strong><small></small></span></button>
        <input type="checkbox" aria-label="${esc(this.strings.show)} · ${esc(d.name)}">`;
      d.row = row;
      d.check = row.querySelector("input");
      d.check.checked = this.selected.has(d.address);
      d.check.onchange = () => this.toggleDevice(d, d.check.checked);
      row.querySelector("button").onclick = () => {
        if (!this.selected.has(d.address)) this.toggleDevice(d, true);
        if (this.selected.has(d.address)) this.select(d.address);
      };
      list.append(row);
    }
    this.filter();
  }

  filter() {
    const query = this.$(".search input").value.toLowerCase().trim();
    let matches = 0;
    for (const d of this.devices.values()) {
      d.row.hidden = !`${d.name} ${d.address}`.toLowerCase().includes(query);
      if (!d.row.hidden) matches++;
    }
    const hint = this.$("#hint");
    hint.hidden = matches > 0 && this.selected.size < maxDevices;
    hint.textContent = matches ? this.strings.limit : this.devices.size ? this.strings.no_match : this.strings.no_devices;
  }

  toggleDevice(d, checked) {
    if (checked) {
      if (this.selected.size >= maxDevices) return;
      this.selected.add(d.address);
      this.active = d.address;
    } else {
      this.selected.delete(d.address);
      d.fix = null;
      d.trail = [];
      if (d.address === this.active) this.active = this.selected.values().next().value;
    }
    try { localStorage.setItem(this.storageKey, JSON.stringify([...this.selected])); } catch { /* Optional. */ }
    this.filter();
    this.subscribe();
  }

  select(address) {
    this.drawer(false);
    this.active = address;
    const fix = this.devices.get(address)?.fix;
    if (hasPoint(fix) && fix.floor_id !== this.floor) this.showFloor(fix.floor_id);
    this.render();
  }

  showFloor(id) {
    this.floor = id;
    const onFloor = item => item.floor_id === id;
    this.rooms = this.layout.rooms.filter(onFloor);
    this.scanners = this.layout.scanners.filter(onFloor);
    this.$("nav").querySelectorAll("button").forEach((tab, i) =>
      tab.setAttribute("aria-pressed", onFloor(this.layout.floors[i])));
    this.fitFloor();
  }

  fitFloor() {
    if (!this.layout) return;
    this.width = this.svg.clientWidth;
    this.height = this.svg.clientHeight;
    const corners = this.rooms.flatMap(r => r.points.map(([x, y]) => ({ x, y })));
    const box = bounds([...corners, ...this.scanners], 0.3);
    this.view = fit(box, this.width, this.height, this.width < 500 ? 16 : 48);
    this.baseScale = this.view.scale;
    this.draw();
  }

  magnify(factor, point = { x: this.width / 2, y: this.height / 2 }) {
    if (!this.view) return;
    this.view = zoom(this.view, point, factor, this.baseScale / 3, this.baseScale * 20);
    this.draw();
  }

  gestures() {
    const pointers = new Map();
    let tap;
    const position = e => {
      const rect = this.svg.getBoundingClientRect();
      return { x: e.clientX - rect.left, y: e.clientY - rect.top };
    };
    this.svg.onwheel = e => {
      e.preventDefault();
      this.magnify(Math.exp(-e.deltaY * 0.002), position(e));
    };
    this.svg.onpointerdown = e => {
      if (!this.view || e.button !== 0) return;
      this.svg.setPointerCapture(e.pointerId);
      pointers.set(e.pointerId, position(e));
      tap = pointers.size === 1 && { ...position(e), address: e.target.closest("[data-address]")?.dataset.address };
    };
    this.svg.onpointermove = e => {
      const prev = pointers.get(e.pointerId);
      if (!prev) return;
      const point = position(e);
      pointers.set(e.pointerId, point);
      const length = (a, b) => Math.hypot(a.x - b.x, a.y - b.y);
      if (tap && length(point, tap) > 5) tap = null;
      const other = [...pointers].find(([id]) => id !== e.pointerId)?.[1];
      if (other) {
        // Keep the stationary finger fixed as the other finger changes the span.
        this.magnify(length(point, other) / Math.max(1, length(prev, other)), other);
      } else {
        this.view = pan(this.view, point.x - prev.x, point.y - prev.y);
        this.draw();
      }
    };
    this.svg.onpointerup = e => {
      if (pointers.delete(e.pointerId) && tap) this.select(tap.address);
    };
    this.svg.onpointercancel = e => pointers.delete(e.pointerId);
  }

  distance = m => m == null ? "—" : `${(this.units === "ft" ? toFeet(m) : m).toFixed(1)} ${this.units}`;

  description(d) {
    const s = this.strings;
    const fix = d.fix;
    if (hasPoint(fix)) {
      const floor = this.layout.floors.find(f => f.floor_id === fix.floor_id)?.name;
      return [fix.floor_id == null ? s.no_floor : floor, fix.area].filter(Boolean).join(" · ");
    }
    if (!this.selected.has(d.address)) return d.published ? s.available : d.address;
    if (fix?.status === "stale") return s.stale;
    return fix?.status === "insufficient_anchors" ? s.insufficient : s.waiting;
  }

  render() {
    const s = this.strings;
    this.$("#live").hidden = !!this.error || !this.selected.size;
    this.$("#notice").textContent = this.error || (!this.layout?.scanners.length ? s.no_positions :
      !this.selected.size ? s.pick : "");
    this.$("#count").textContent = s.selected.replace("{count}", this.selected.size);
    for (const unit of ["m", "ft"]) this.$("#" + unit).setAttribute("aria-pressed", unit === this.units);
    for (const d of this.devices.values()) {
      d.row.classList.toggle("active", this.active === d.address);
      d.check.checked = this.selected.has(d.address);
      d.check.disabled = !d.check.checked && this.selected.size >= maxDevices;
      const summary = d.row.querySelector("small");
      const description = this.description(d);
      if (summary.textContent !== description) summary.textContent = description;
    }
    const current = this.devices.get(this.active);
    const details = this.$("#details");
    const content = current ? this.details(current) : `<p>${esc(s.select)}</p>`;
    if (details.innerHTML !== content) details.innerHTML = content;
    this.draw();
  }

  details(d) {
    const s = this.strings;
    const heading = `<div class="heading" style="--device:${d.color}"><i></i>
      <h2>${esc(d.name)}</h2><span>${esc(this.description(d))}</span></div>`;
    const fix = d.fix;
    if (!hasPoint(fix)) return heading;
    const anchors = fix.anchors.map(a => {
      const scanner = this.layout.scanners.find(sc => sc.address === a.address);
      return `<li><span>${esc(scanner?.name || a.address)}</span><strong>${this.distance(a.distance)}</strong></li>`;
    });
    return `${heading}
      <div class="metrics">
        <div>X<strong>${this.distance(fix.x)}</strong></div>
        <div>Y<strong>${this.distance(fix.y)}</strong></div>
        <div>${esc(s.accuracy)}<strong>± ${this.distance(fix.accuracy)}</strong></div>
      </div>
      <div class="anchors"><h3>${esc(s.anchors)} · ${anchors.length}</h3><ul>${anchors.join("")}</ul></div>`;
  }

  draw() {
    if (!this.view) return;
    const { view, width, height, rooms, scanners, active, strings, distance } = this;
    const devices = [...this.selected].map(a => this.devices.get(a))
      .filter(d => hasPoint(d.fix) && d.fix.floor_id === this.floor);
    const plan = drawPlan({ view, width, height, rooms, scanners, devices, active,
      strings, distance, now: performance.now() });
    if (this.plan !== plan) this.svg.innerHTML = this.plan = plan;
    const bar = scaleBar(view.scale, this.width < 500 ? 82 : 124, this.units);
    const scale = this.$("#scale");
    scale.style.width = `${bar.pixels}px`;
    scale.textContent = `${bar.value} ${this.units}`;
    this.svg.style.backgroundSize = `${bar.pixels / 2}px ${bar.pixels / 2}px`;
    this.svg.style.backgroundPosition = `${view.x}px ${view.y}px`;
  }
}

if (!customElements.get("bermuda-map-panel")) customElements.define("bermuda-map-panel", BermudaMapPanel);
