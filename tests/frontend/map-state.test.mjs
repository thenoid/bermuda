import assert from "node:assert/strict";
import test from "node:test";
import {
  eventAction, MapSession, noticeText, planView, retryDelay, RETRY_PATIENCE, shouldRetry,
} from "../../custom_components/bermuda/frontend/map-state.js";

const strings = {
  loading: "Connecting", reconnecting: "Reconnecting", disabled: "Unavailable",
  no_positions: "Set positions", pick: "Pick devices",
};
const layout = (rooms, scanners) => ({ rooms: Array(rooms).fill({}), scanners: Array(scanners).fill({}) });

test("reconnects back off quickly, then settle at every 10 s", () => {
  assert.deepEqual([0, 1, 2, 3, 4, 20].map(retryDelay), [1000, 2000, 5000, 10000, 10000, 10000]);
});

test("a reload asks for a retry, and the entry being away keeps it going", () => {
  assert.ok(shouldRetry("reloading", 0));
  assert.ok(shouldRetry("not_enabled", 2));
  // Switched off, admin access lost or an unknown failure: stop.
  assert.ok(!shouldRetry("not_enabled", 0));
  assert.ok(!shouldRetry("unauthorized", 3));
  assert.ok(!shouldRetry(undefined, 3));
});

test("subscription events choose between a snapshot, a layout refetch, a retry and a stop", () => {
  assert.equal(eventAction({ devices: [] }), "snapshot");
  assert.equal(eventAction({ layout_changed: true }), "layout");
  assert.equal(eventAction({ devices: [], error: "reloading" }), "retry");
  assert.equal(eventAction({ devices: [], error: "not_enabled" }), "fail");
  assert.equal(eventAction({ devices: [], error: "not_enabled" }, 1), "retry");
});

test("the notice says reconnecting while retrying, and unavailable only after a while", () => {
  assert.equal(noticeText({ attempts: 1, error: "Failed", strings }), "Reconnecting");
  assert.equal(noticeText({ attempts: RETRY_PATIENCE, strings }), "Reconnecting");
  assert.equal(noticeText({ attempts: RETRY_PATIENCE + 1, strings }), "Unavailable");
  assert.equal(noticeText({ error: "Failed", layout: layout(1, 1), strings }), "Failed");
  assert.equal(noticeText({ strings }), "Connecting");
});

test("the empty state needs neither rooms nor scanners on the plan", () => {
  assert.equal(noticeText({ layout: layout(0, 0), strings }), "Set positions");
  assert.equal(noticeText({ layout: layout(2, 0), strings }), "Pick devices");
  assert.equal(noticeText({ layout: layout(0, 3), strings }), "Pick devices");
  assert.equal(noticeText({ layout: layout(2, 0), selected: 1, strings }), "");
});

test("a layout refetch keeps the zoom and floor, and fits only a new view or a floor that went away", () => {
  const floors = [{ floor_id: "a" }, { floor_id: "b" }, { floor_id: null }];
  const view = { x: 1, y: 2, scale: 30 };
  assert.deepEqual(planView({ floors, floor: "b", view }), { floor: "b", fit: false });
  assert.deepEqual(planView({ floors, floor: null, view }), { floor: null, fit: false });
  assert.deepEqual(planView({ floors, floor: "b", view: null }), { floor: "b", fit: true });
  assert.deepEqual(planView({ floors, floor: "gone", view }), { floor: "a", fit: true });
  assert.deepEqual(planView({ floors, floor: undefined, view: null }), { floor: "a", fit: true });
  assert.deepEqual(planView({ floors: [], floor: "a", view }), { floor: undefined, fit: true });
});

// A stand-in for Home Assistant's connection that records every request.
function fakeConnection() {
  const connection = {
    layoutRequests: 0,
    layoutError: null,
    subscriptions: [],
    async sendMessagePromise({ type }) {
      assert.equal(type, "bermuda/map/layout");
      connection.layoutRequests++;
      if (connection.layoutError) throw { code: connection.layoutError };
      return { devices: [] };
    },
    async subscribeMessage(send, { type, addresses }) {
      assert.equal(type, "bermuda/map/subscribe");
      const subscription = {
        send, addresses, open: true,
        openBefore: connection.subscriptions.filter(s => s.open).length,
      };
      connection.subscriptions.push(subscription);
      if (connection.layoutError) throw { code: connection.layoutError };
      return () => { subscription.open = false; };
    },
    open: () => connection.subscriptions.filter(s => s.open),
  };
  return connection;
}

function fakeHost(selected) {
  const host = {
    selected, layouts: 0, snapshots: [], retries: 0, failures: [],
    addresses: () => [...host.selected],
    onLoad() {}, onChange() {},
    onLayout() { host.layouts++; },
    onSnapshot(fixes) { host.snapshots.push(fixes); },
    onRetry() { host.retries++; },
    onFail(code) { host.failures.push(code); },
  };
  return host;
}

function fakeTimers() {
  const timers = {
    pending: null,
    setTimeout(run, delay) { timers.pending = { run, delay }; return 1; },
    clearTimeout() { timers.pending = null; },
    async fire() {
      const { run } = timers.pending;
      timers.pending = null;
      run();
      await settle();
    },
  };
  return timers;
}

const settle = () => new Promise(resolve => setImmediate(resolve));

async function open(selected = ["phone", "watch"]) {
  const connection = fakeConnection();
  const host = fakeHost(selected);
  const timers = fakeTimers();
  const session = new MapSession(connection, host, timers);
  session.load();
  await settle();
  return { connection, host, timers, session };
}

test("a layout change refetches the plan but keeps the subscription, so fixes stay wanted", async () => {
  const { connection, host } = await open();
  assert.equal(connection.open().length, 1);
  connection.subscriptions[0].send({ layout_changed: true });
  await settle();
  assert.equal(connection.layoutRequests, 2);
  assert.equal(host.layouts, 2);
  assert.equal(connection.subscriptions.length, 1);
  assert.ok(connection.subscriptions[0].open);
  connection.subscriptions[0].send({ devices: [{ address: "phone" }] });
  assert.equal(host.snapshots.length, 1);
});

test("a refetch that drops a picked device resubscribes before it lets go of the old devices", async () => {
  const { connection, host } = await open();
  host.selected = ["phone"];
  connection.subscriptions[0].send({ layout_changed: true });
  await settle();
  const [old, replacement] = connection.subscriptions;
  assert.deepEqual(replacement.addresses, ["phone"]);
  assert.equal(replacement.openBefore, 1);
  assert.ok(!old.open && replacement.open);
});

test("picking a device opens the new subscription first and ignores the old one's updates", async () => {
  const { connection, host, session } = await open(["phone"]);
  host.selected = ["phone", "watch"];
  const picked = session.select();
  const [old, replacement] = connection.subscriptions;
  assert.equal(replacement.openBefore, 1);
  old.send({ devices: [{ address: "phone" }] });
  assert.equal(host.snapshots.length, 0);
  await picked;
  assert.ok(!old.open && replacement.open);
  assert.equal(connection.layoutRequests, 1);
});

test("with nothing picked the page still subscribes, and hears layout changes and reloads", async () => {
  const { connection, host, timers, session } = await open([]);
  const [subscription] = connection.subscriptions;
  assert.deepEqual(subscription.addresses, []);
  assert.ok(subscription.open);
  subscription.send({ layout_changed: true });
  await settle();
  assert.equal(host.layouts, 2);
  subscription.send({ devices: [], error: "reloading" });
  assert.equal(session.attempts, 1);
  assert.equal(host.retries, 1);
  assert.equal(timers.pending.delay, 1000);
  await timers.fire();
  assert.equal(session.attempts, 0);
  assert.equal(connection.open().length, 1);
  assert.deepEqual(host.failures, []);
});

test("changing the picks while reconnecting starts over, and unpicking all devices keeps retrying", async () => {
  const { connection, host, timers, session } = await open(["phone"]);
  connection.subscriptions[0].send({ devices: [], error: "reloading" });
  assert.equal(session.attempts, 1);
  connection.layoutError = "not_enabled";
  host.selected = [];
  await session.select();
  await settle();
  // The layout was fetched again and the retries go on.
  assert.equal(connection.layoutRequests, 2);
  assert.equal(session.attempts, 2);
  assert.ok(timers.pending);
  assert.deepEqual(host.failures, []);
  connection.layoutError = null;
  await timers.fire();
  assert.equal(connection.layoutRequests, 3);
  assert.equal(session.attempts, 0);
  assert.deepEqual(connection.open().map(s => s.addresses), [[]]);
});

test("a refresh while reconnecting goes through a full load", async () => {
  const { connection, timers, session } = await open();
  connection.subscriptions[0].send({ devices: [], error: "reloading" });
  await session.refresh();
  await settle();
  assert.equal(connection.layoutRequests, 2);
  assert.equal(timers.pending, null);
  assert.equal(session.attempts, 0);
  assert.equal(connection.open().length, 1);
});

test("switching the map off stops the retries", async () => {
  const { connection, host, timers, session } = await open([]);
  connection.subscriptions[0].send({ devices: [], error: "not_enabled" });
  assert.deepEqual(host.failures, ["not_enabled"]);
  assert.equal(timers.pending, null);
  assert.equal(session.attempts, 0);
  assert.equal(connection.open().length, 0);
});
