const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

let Card;
const context = {
  HTMLElement: class {},
  customElements: { define: (_name, card) => { Card = card; } },
};
vm.runInNewContext(
  fs.readFileSync(path.join(__dirname, "..", "tcpmesh-card.js"), "utf8"),
  context,
);

test("uses explicitly configured entity IDs for each peer", () => {
  const config = {
    peers: [
      { name: "Azure", connection: "binary_sensor.a", latency: "sensor.a", disconnects: "sensor.a_count" },
      { name: "Office", connection: "binary_sensor.b", latency: "sensor.b", disconnects: "sensor.b_count" },
    ],
  };
  const states = {
    "binary_sensor.a": { state: "on" },
    "sensor.a": { state: "22" },
    "sensor.a_count": { state: "1" },
    "binary_sensor.b": { state: "on" },
    "sensor.b": { state: "60" },
    "sensor.b_count": { state: "2" },
  };
  const result = Card.summarize(config, states);
  assert.equal(result.connected, 2);
  assert.equal(result.median, 41);
  assert.equal(result.slowest.name, "Office");
  assert.equal(result.disconnects, 3);
  assert.equal(result.disconnectsPartial, false);
  assert.equal(result.missing.length, 0);
});

test("distinguishes unknown and disconnected peers and excludes stale latency", () => {
  const config = {
    peers: [
      { name: "Up", connection: "binary_sensor.up", latency: "sensor.up", disconnects: "sensor.up_count" },
      { name: "Down", connection: "binary_sensor.down", latency: "sensor.down", disconnects: "sensor.down_count" },
      { name: "Missing", connection: "binary_sensor.missing" },
    ],
  };
  const result = Card.summarize(config, {
    "binary_sensor.up": { state: "on" },
    "sensor.up": { state: "25" },
    "sensor.up_count": { state: "2" },
    "binary_sensor.down": { state: "off" },
    "sensor.down": { state: "999" },
    "sensor.down_count": { state: "unavailable" },
  });
  assert.equal(result.connected, 1);
  assert.equal(result.disconnected, 1);
  assert.equal(result.unknown, 1);
  assert.equal(result.median, 25);
  assert.equal(result.slowest.name, "Up");
  assert.equal(result.disconnects, 2);
  assert.equal(result.disconnectsPartial, true);
  assert.equal(result.missing[0], "binary_sensor.missing");
});

test("rejects invalid numbers and incomplete card configuration", () => {
  for (const value of ["", "unknown", "unavailable", "-1", "Infinity", undefined]) {
    assert.equal(Card.number(value), null);
  }
  const card = new Card();
  assert.throws(() => card.setConfig({ site: "Farm", peers: [] }), /at least one peer/);
  assert.throws(() => card.setConfig({
    site: "Farm",
    peers: [{ name: "Azure", connection: "sensor.wrong" }],
  }), /binary_sensor/);
});
