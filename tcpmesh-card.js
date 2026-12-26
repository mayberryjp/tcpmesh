class TcpmeshCard extends HTMLElement {
  setConfig(config) {
    if (!config || typeof config.site !== "string" || !config.site.trim()) {
      throw new Error("tcpmesh-card requires a site name");
    }
    if (!Array.isArray(config.peers) || config.peers.length === 0) {
      throw new Error("tcpmesh-card requires at least one peer");
    }
    const peers = config.peers.map((peer, index) => {
      if (!peer || typeof peer.name !== "string" || !peer.name.trim()) {
        throw new Error(`Peer ${index + 1} requires a name`);
      }
      if (typeof peer.connection !== "string" || !peer.connection.startsWith("binary_sensor.")) {
        throw new Error(`Peer ${peer.name} requires a binary_sensor connection entity`);
      }
      for (const key of ["latency", "disconnects"]) {
        if (peer[key] !== undefined &&
            (typeof peer[key] !== "string" || !peer[key].startsWith("sensor."))) {
          throw new Error(`Peer ${peer.name}: ${key} must be a sensor entity`);
        }
      }
      return { ...peer };
    });
    const historyHours = config.history_hours ?? 24;
    if (!Number.isInteger(historyHours) || historyHours < 0 || historyHours > 168) {
      throw new Error("tcpmesh-card history_hours must be a whole number from 0 to 168");
    }
    this._config = { site: config.site, peers, historyHours };
    this._history = null;
    this._historyError = false;
    this._historyFetched = 0;
    this._historyVersion = 0;
    this._renderKey = null;
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    if (this._hass) this.hass = this._hass;
  }

  set hass(hass) {
    this._hass = hass;
    if (!this._config) return;
    this._loadHistory();
    this._update();
  }

  getCardSize() {
    return this._config?.historyHours ? 5 + Math.ceil(this._config.peers.length / 2) : 4;
  }

  static status(state) {
    return state === "on" ? "connected" : state === "off" ? "disconnected" : "unknown";
  }

  // Turns recorder history, plus any newer live state, into contiguous bar segments.
  static segments(history, current, start, end) {
    const points = history.map((entry) => ({ state: entry.s, time: (entry.lu ?? entry.lc) * 1000 }));
    const last = points[points.length - 1];
    const changed = Date.parse(current?.last_changed);
    if (current && current.state !== last?.state && Number.isFinite(changed)) {
      points.push({ state: current.state, time: Math.max(changed, last?.time ?? start) });
    }
    const segments = [];
    const add = (status, from, to) => {
      from = Math.max(from, start);
      to = Math.min(to, end);
      if (to <= from) return;
      const previous = segments[segments.length - 1];
      if (previous?.status === status) previous.to = to;
      else segments.push({ status, from, to });
    };
    add("unknown", start, points[0]?.time ?? end);
    points.forEach((point, index) => {
      add(TcpmeshCard.status(point.state), point.time, points[index + 1]?.time ?? end);
    });
    return segments;
  }

  static number(state) {
    if (typeof state !== "string" || state.trim() === "") return null;
    const value = Number(state);
    return Number.isFinite(value) && value >= 0 ? value : null;
  }

  static summarize(config, states) {
    const missing = [];
    const peers = config.peers.map((peer) => {
      for (const key of ["connection", "latency", "disconnects"]) {
        if (peer[key] && !states[peer[key]]) missing.push(peer[key]);
      }
      const status = TcpmeshCard.status(states[peer.connection]?.state);
      return {
        name: peer.name,
        status,
        latency: status === "connected" && peer.latency
          ? TcpmeshCard.number(states[peer.latency]?.state) : null,
        disconnects: peer.disconnects ? TcpmeshCard.number(states[peer.disconnects]?.state) : null,
      };
    });
    const connected = peers.filter((peer) => peer.status === "connected").length;
    const disconnected = peers.filter((peer) => peer.status === "disconnected").length;
    const unknown = peers.length - connected - disconnected;
    const latencies = peers.filter((peer) => peer.latency !== null)
      .sort((a, b) => a.latency - b.latency);
    const middle = Math.floor(latencies.length / 2);
    const median = !latencies.length ? null : latencies.length % 2
      ? latencies[middle].latency
      : (latencies[middle - 1].latency + latencies[middle].latency) / 2;
    const disconnectValues = peers.filter((peer) => peer.disconnects !== null);
    return {
      peers, connected, disconnected, unknown, median,
      slowest: latencies.length ? latencies[latencies.length - 1] : null,
      disconnects: disconnectValues.length
        ? disconnectValues.reduce((total, peer) => total + peer.disconnects, 0) : null,
      disconnectsPartial: disconnectValues.length !== peers.length,
      missing: [...new Set(missing)],
    };
  }

  async _loadHistory() {
    const config = this._config;
    const now = Date.now();
    if (!config.historyHours || !this._hass.callWS || now - this._historyFetched < 60000) return;
    this._historyFetched = now;
    try {
      const history = await this._hass.callWS({
        type: "history/history_during_period",
        start_time: new Date(now - config.historyHours * 3600000).toISOString(),
        end_time: new Date(now).toISOString(),
        entity_ids: config.peers.map((peer) => peer.connection),
        minimal_response: true,
        no_attributes: true,
        significant_changes_only: false,
      });
      if (config !== this._config) return;
      this._history = history;
      this._historyError = false;
    } catch (error) {
      if (config !== this._config) return;
      console.warn("tcpmesh-card: could not load history", error);
      this._historyError = true;
    }
    this._historyVersion += 1;
    this._update();
  }

  // Skips redraws for unrelated entity updates, which would otherwise dismiss tooltips.
  _update() {
    const key = JSON.stringify([
      Math.floor(Date.now() / 60000),
      this._historyVersion,
      this._config.peers.map((peer) => ["connection", "latency", "disconnects"]
        .map((name) => this._hass.states[peer[name]]?.state ?? null)),
    ]);
    if (key === this._renderKey) return;
    this._renderKey = key;
    this._render();
  }

  _render() {
    if (!this.shadowRoot || !this._config || !this._hass) return;
    const summary = TcpmeshCard.summarize(this._config, this._hass.states);
    this.shadowRoot.innerHTML = `
      <style>
        ha-card { display: block; overflow: hidden; color: var(--primary-text-color); }
        .header { padding: 16px 16px 8px; font-size: 20px; font-weight: 400; }
        .overview { display: flex; flex-wrap: wrap; gap: 16px; padding: 8px 16px 14px; align-items: stretch; }
        .summary { flex: 1 1 155px; min-width: 0; }
        .label, .details, .footer { color: var(--secondary-text-color); }
        .label, .details { font-size: 12px; }
        .big { margin: 4px 0; font-size: 36px; line-height: 1.15; }
        .total { color: var(--secondary-text-color); font-size: 21px; }
        .status { font-size: 12px; margin: 8px 0 16px; }
        .track { height: 6px; border-radius: 3px; background: var(--divider-color, #444); overflow: hidden; }
        .bar { height: 100%; background: var(--primary-color, #03a9f4); }
        .details { display: flex; justify-content: space-between; gap: 8px; margin-top: 8px; font-size: 10px; }
        .map { flex: 1 1 190px; min-width: 190px; background: var(--secondary-background-color, #292929); border-radius: 8px; padding: 8px; box-sizing: border-box; }
        .map-title { color: var(--secondary-text-color); font-size: 10px; }
        svg { display: block; width: 100%; }
        svg text { fill: var(--primary-text-color); font-family: var(--paper-font-body1_-_font-family, Roboto, sans-serif); }
        .metrics { border-top: 1px solid var(--divider-color, #383838); padding: 12px 16px; display: grid; grid-template-columns: repeat(auto-fit, minmax(155px, 1fr)); gap: 14px 16px; }
        .metric { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; }
        .metric span:first-child { color: var(--secondary-text-color); }
        .metric span:last-child { text-align: right; }
        .history { border-top: 1px solid var(--divider-color, #383838); padding: 12px 16px 8px; }
        .row { display: grid; grid-template-columns: 56px minmax(0, 1fr); gap: 8px; align-items: center; margin-top: 6px; font-size: 12px; }
        .name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .timeline { position: relative; height: 14px; overflow: hidden; border-radius: 2px; background: var(--divider-color, #444); }
        .segment { position: absolute; top: 0; bottom: 0; }
        .segment.disconnected { min-width: 2px; z-index: 1; }
        .ticks { position: relative; height: 14px; font-size: 10px; color: var(--secondary-text-color); }
        .ticks span { position: absolute; transform: translateX(-50%); white-space: nowrap; }
        .footer { border-top: 1px solid var(--divider-color, #383838); padding: 10px 16px; font-size: 11px; }
        .warning { color: var(--error-color, #db4437); margin-top: 5px; overflow-wrap: anywhere; }
      </style>
      <ha-card>
        <div class="header">Network mesh</div>
        <div class="overview">
          <div class="summary">
            <div class="label" id="source"></div>
            <div class="big"><span id="connected"></span><span class="total" id="total"></span></div>
            <div class="status" id="status"></div>
            <div class="track"><div class="bar" id="bar"></div></div>
            <div class="details"><span id="detail"></span><span id="peer-count"></span></div>
          </div>
          <div class="map"><div class="map-title">Connections</div><svg id="map" role="img"></svg></div>
        </div>
        <div class="metrics">
          <div class="metric"><span>Median latency</span><span id="median"></span></div>
          <div class="metric"><span>Highest latency</span><span id="highest"></span></div>
          <div class="metric"><span>Disconnects</span><span id="disconnects"></span></div>
          <div class="metric"><span>Slowest peer</span><span id="slowest"></span></div>
        </div>
        <div class="history" id="history" hidden>
          <div class="label" id="history-title"></div>
          <div id="history-rows"></div>
          <div class="row"><span></span><div class="ticks" id="ticks"></div></div>
        </div>
        <div class="footer"><div id="footer"></div><div class="warning" id="warning"></div></div>
      </ha-card>`;
    const set = (id, value) => { this.shadowRoot.getElementById(id).textContent = value; };
    const format = (number) => Number.isInteger(number) ? String(number) : String(Number(number.toFixed(1)));
    set("source", `Connections from ${this._config.site}`);
    set("connected", summary.connected);
    set("total", ` / ${summary.peers.length}`);
    set("status", summary.unknown === 0 && summary.disconnected === 0
      ? "All peers connected"
      : `${summary.disconnected} disconnected \u00b7 ${summary.unknown} unknown`);
    this.shadowRoot.getElementById("bar").style.width = `${100 * summary.connected / summary.peers.length}%`;
    set("detail", summary.unknown
      ? `${summary.disconnected} disconnected \u00b7 ${summary.unknown} unknown`
      : `${summary.disconnected} disconnected`);
    set("peer-count", `${summary.peers.length} peers`);
    set("median", summary.median === null ? "\u2014" : `${format(summary.median)} ms`);
    set("highest", summary.slowest ? `${format(summary.slowest.latency)} ms` : "\u2014");
    set("disconnects", summary.disconnects === null ? "\u2014"
      : `${format(summary.disconnects)}${summary.disconnectsPartial ? " (partial)" : ""}`);
    set("slowest", summary.slowest?.name ?? "\u2014");
    set("footer", `Connections measured from ${this._config.site}. Latency is for connected peers.`);
    set("warning", summary.missing.length ? `Missing entities: ${summary.missing.join(", ")}` : "");
    this._drawMap(this.shadowRoot.getElementById("map"), summary.peers);
    if (this._config.historyHours) this._drawHistory();
  }

  _drawHistory() {
    const byId = (id) => this.shadowRoot.getElementById(id);
    const { historyHours, peers } = this._config;
    byId("history").hidden = false;
    byId("history-title").textContent = `Last ${historyHours} hours${
      this._historyError ? " \u00b7 history unavailable"
        : this._history ? "" : " \u00b7 loading"}`;
    if (!this._history) return;

    const end = Date.now();
    const start = end - historyHours * 3600000;
    const percent = (time) => 100 * (time - start) / (end - start);
    const language = this._hass.locale?.language;
    const time = (value) => new Date(value)
      .toLocaleTimeString(language, { hour: "numeric", minute: "2-digit" });
    const day = (value) => new Date(value)
      .toLocaleDateString(language, { month: "short", day: "numeric" });
    const element = (tag, className, parent) => {
      const node = document.createElement(tag);
      node.className = className;
      parent.appendChild(node);
      return node;
    };
    const labels = { connected: "Connected", disconnected: "Disconnected", unknown: "Unknown" };

    for (const peer of peers) {
      const row = element("div", "row", byId("history-rows"));
      const name = element("span", "name", row);
      name.textContent = peer.name;
      name.title = peer.name;
      const timeline = element("div", "timeline", row);
      const segments = TcpmeshCard.segments(this._history[peer.connection] ?? [],
        this._hass.states[peer.connection], start, end);
      for (const segment of segments) {
        const bar = element("div", `segment ${segment.status}`, timeline);
        bar.style.left = `min(${percent(segment.from)}%, calc(100% - 2px))`;
        bar.style.width = `${percent(segment.to) - percent(segment.from)}%`;
        bar.style.background = TcpmeshCard.colors[segment.status];
        bar.title = `${peer.name}: ${labels[segment.status]}\n`
          + `${day(segment.from)}, ${time(segment.from)} \u2013 ${day(segment.to)}, ${time(segment.to)}`;
      }
    }

    const step = historyHours <= 6 ? 1 : historyHours <= 12 ? 2
      : historyHours <= 24 ? 4 : historyHours <= 72 ? 12 : 24;
    const tick = new Date(start);
    tick.setMinutes(0, 0, 0);
    do tick.setHours(tick.getHours() + 1); while (tick.getHours() % step);
    for (; tick.getTime() < end; tick.setHours(tick.getHours() + step)) {
      const position = percent(tick.getTime());
      if (position < 7 || position > 93) continue;
      const label = element("span", "", byId("ticks"));
      label.style.left = `${position}%`;
      label.textContent = tick.getHours() === 0 ? day(tick) : time(tick);
    }
  }

  _drawMap(svg, peers) {
    const ns = "http://www.w3.org/2000/svg";
    const rows = Math.ceil(peers.length / 2);
    const height = Math.max(158, rows * 42 + 18);
    svg.setAttribute("viewBox", `0 0 220 ${height}`);
    svg.setAttribute("aria-label", `Connections from ${this._config.site}`);
    const add = (tag, attrs, text) => {
      const element = document.createElementNS(ns, tag);
      for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
      if (text !== undefined) element.textContent = text;
      svg.appendChild(element);
      return element;
    };
    const { colors } = TcpmeshCard;
    const fivePeerPositions = [
      { x: 4, y: 26 }, { x: 158, y: 26 }, { x: 4, y: 97 },
      { x: 158, y: 97 }, { x: 81, y: 139 },
    ];
    const nodes = peers.map((peer, index) => {
      if (peers.length === 5) return { ...peer, ...fivePeerPositions[index] };
      const left = index % 2 === 0;
      const count = left ? Math.ceil(peers.length / 2) : Math.floor(peers.length / 2);
      return { ...peer, x: left ? 4 : 158, y: (Math.floor(index / 2) + 1) * height / (count + 1) };
    });
    for (const node of nodes) {
      add("line", { x1: 110, y1: height / 2, x2: node.x + 29, y2: node.y,
        stroke: colors[node.status], "stroke-opacity": ".8", "stroke-width": "1.2" });
    }
    const drawBox = (x, y, name, color, detail) => {
      const center = detail === undefined;
      const half = center ? 11 : 15;
      add("rect", { x, y: y - half, width: 58, height: 2 * half, rx: 5,
        fill: center ? "var(--primary-color, #4485b4)" : "var(--card-background-color, #333)",
        stroke: color });
      if (!center) add("circle", { cx: x + 8, cy: y - 5, r: 2.5, fill: color });
      const text = add("text", { x: center ? x + 29 : x + 14, y: center ? y + 3 : y - 2,
        "font-size": "9", "text-anchor": center ? "middle" : "start" },
      name.length > 8 ? `${name.slice(0, 7)}\u2026` : name);
      const title = document.createElementNS(ns, "title");
      title.textContent = name;
      text.appendChild(title);
      if (!center) add("text", { x: x + 14, y: y + 10, "font-size": "8", opacity: ".7" }, detail);
    };
    for (const node of nodes) {
      const detail = node.status === "disconnected" ? "Down"
        : node.status === "unknown" ? "Unknown"
          : node.latency === null ? "\u2014" : `${Number(node.latency.toFixed(1))} ms`;
      drawBox(node.x, node.y, node.name, colors[node.status], detail);
    }
    drawBox(81, height / 2, this._config.site, "var(--primary-color, #4485b4)");
  }
}

TcpmeshCard.colors = { connected: "#80c69f", disconnected: "#e57373", unknown: "#9e9e9e" };

customElements.define("tcpmesh-card", TcpmeshCard);
