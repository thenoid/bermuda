// Connection decisions for the panel, kept free of the DOM so they can be tested.

// Saving any Bermuda option reloads the integration and ends the subscription
// with "reloading". While the entry is away, requests fail with "not_enabled".
export const RETRY_DELAYS_MS = [1000, 2000, 5000];
export const RETRY_EVERY_MS = 10000;
// About 40 s of retries. Then the reload has probably failed or the integration
// was removed, so say so, but keep trying in case it comes back.
export const RETRY_PATIENCE = 6;

// `attempt` counts the failed reconnects so far, from 0.
export const retryDelay = attempt => RETRY_DELAYS_MS[attempt] ?? RETRY_EVERY_MS;

export const shouldRetry = (code, attempts) =>
  code === "reloading" || (attempts > 0 && code === "not_enabled");

// "layout": fetch the plan again; "retry": reconnect after a delay; "fail": stop.
export function eventAction(event, attempts = 0) {
  if (event.error) return shouldRetry(event.error, attempts) ? "retry" : "fail";
  if (event.layout_changed) return "layout";
  return "snapshot";
}

export function noticeText({ error, attempts = 0, layout, selected, strings: s }) {
  if (attempts) return attempts > RETRY_PATIENCE ? s.disabled : s.reconnecting;
  if (error) return error;
  if (!layout) return s.loading;
  // Rooms are worth showing even before any scanner is placed.
  if (!layout.scanners.length && !layout.rooms.length) return s.no_positions;
  return selected ? "" : s.pick;
}

// After a layout fetch, stay on the current floor and keep the zoom and pan.
// Fit the view only when it was never set or the floor has gone.
export function planView({ floors, floor, view }) {
  const kept = floors.some(f => f.floor_id === floor);
  return { floor: kept ? floor : floors[0]?.floor_id, fit: !view || !kept };
}

const sameAddresses = (a, b) => a.length === b.length && a.every(address => b.includes(address));

// The panel's link to Bermuda. It always holds one subscription while the page
// is open, with no devices if none is picked, so that layout changes and
// reloads reach it. `host` draws: addresses() lists the picked devices, and
// onLoad, onLayout(layout), onSnapshot(fixes), onRetry, onFail(code) and
// onChange report progress.
export class MapSession {
  attempts = 0; // Failed reconnects in a row, after a reload or a lost connection.
  addresses = []; // Sent with the newest subscription.
  unsubscribe = null;
  retryTimer = null;
  generation = 0; // Ends every request in flight.
  subscriptions = 0; // The newest subscription request.
  layouts = 0; // The newest layout refetch.

  constructor(connection, host, timers = globalThis) {
    this.connection = connection;
    this.host = host;
    this.timers = timers;
  }

  stop() {
    this.generation++;
    this.timers.clearTimeout(this.retryTimer);
    this.retryTimer = null;
    this.unsubscribe?.();
    this.unsubscribe = null;
  }

  close() {
    this.stop();
    this.attempts = 0;
  }

  // Start over: fetch the plan, then subscribe.
  load = async () => {
    this.stop();
    const generation = this.generation;
    this.host.onLoad();
    try {
      const layout = await this.connection.sendMessagePromise({ type: "bermuda/map/layout" });
      if (generation !== this.generation) return;
      this.host.onLayout(layout);
    } catch (err) {
      if (generation === this.generation) this.fail(err?.code);
      return;
    }
    await this.subscribe();
  };

  // Fetch the plan again but keep the subscription, so that Bermuda keeps
  // solving the shown devices and their dots and trails stay.
  refresh = async () => {
    if (this.attempts || !this.unsubscribe) return this.load();
    const generation = this.generation;
    const request = ++this.layouts;
    const current = () => generation === this.generation && request === this.layouts;
    try {
      const layout = await this.connection.sendMessagePromise({ type: "bermuda/map/layout" });
      if (!current()) return;
      this.host.onLayout(layout);
    } catch (err) {
      if (current()) this.fail(err?.code);
      return;
    }
    // Devices that are no longer tracked drop out of the selection.
    if (!sameAddresses(this.host.addresses(), this.addresses)) await this.subscribe();
  };

  // The picked devices changed. While reconnecting, start over now; the
  // retries go on if Bermuda is still away.
  select() {
    return this.attempts ? this.load() : this.subscribe();
  }

  // The new subscription starts before the old one ends, so the devices that
  // stay picked never lose their fix in between.
  async subscribe() {
    const generation = this.generation;
    const id = ++this.subscriptions;
    const current = () => generation === this.generation && id === this.subscriptions;
    this.addresses = this.host.addresses();
    try {
      const unsubscribe = await this.connection.subscribeMessage(event => {
        if (generation !== this.generation) return;
        const action = eventAction(event, this.attempts);
        if (action === "layout") this.refresh();
        else if (action === "retry" || action === "fail") this.fail(event.error);
        // A replaced subscription still sends the old devices until it ends.
        else if (id === this.subscriptions) this.host.onSnapshot(event.devices);
      }, { type: "bermuda/map/subscribe", addresses: this.addresses });
      if (!current()) {
        unsubscribe();
        return;
      }
      const previous = this.unsubscribe;
      this.unsubscribe = unsubscribe;
      previous?.();
      if (this.attempts) {
        this.attempts = 0;
        this.host.onChange();
      }
    } catch (err) {
      if (current()) this.fail(err?.code);
    }
  }

  fail(code) {
    this.stop();
    if (shouldRetry(code, this.attempts)) {
      this.retryTimer = this.timers.setTimeout(this.load, retryDelay(this.attempts));
      this.attempts++;
      this.host.onRetry();
    } else {
      this.attempts = 0;
      this.host.onFail(code);
    }
  }

  offline = () => this.fail();
  // Home Assistant can answer before Bermuda has finished starting again.
  resume = () => {
    this.attempts ||= 1;
    this.load();
  };
}
