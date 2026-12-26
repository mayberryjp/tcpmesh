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
    this._config = { site: config.site, peers };
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._render();
  }

  set hass(hass) {
    this._hass = hass;
    if (this._config) this._render();
  }

  getCardSize() {
    return 4;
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
      const state = states[peer.connection]?.state;
      const status = state === "on" ? "connected" : state === "off" ? "disconnected" : "unknown";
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
  }

  _drawMap(svg, peers) {
    const ns = "http://www.w3.org/2000/svg";
    const rows = Math.ceil(peers.length / 2);
    const height = Math.max(145, rows * 32 + 18);
    svg.setAttribute("viewBox", `0 0 220 ${height}`);
    svg.setAttribute("aria-label", `Connections from ${this._config.site}`);
    const add = (tag, attrs, text) => {
      const element = document.createElementNS(ns, tag);
      for (const [key, value] of Object.entries(attrs)) element.setAttribute(key, value);
      if (text !== undefined) element.textContent = text;
      svg.appendChild(element);
      return element;
    };
    const colors = { connected: "#80c69f", disconnected: "#e57373", unknown: "#9e9e9e" };
    const fivePeerPositions = [
      { x: 4, y: 28 }, { x: 158, y: 28 }, { x: 4, y: 97 },
      { x: 158, y: 97 }, { x: 81, y: 130 },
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
    const drawBox = (x, y, name, color, center = false) => {
      add("rect", { x, y: y - 11, width: 58, height: 22, rx: 5,
        fill: center ? "var(--primary-color, #4485b4)" : "var(--card-background-color, #333)",
        stroke: color });
      if (!center) add("circle", { cx: x + 8, cy: y, r: 2.5, fill: color });
      const text = add("text", { x: center ? x + 29 : x + 14, y: y + 3,
        "font-size": "9", "text-anchor": center ? "middle" : "start" },
      name.length > 8 ? `${name.slice(0, 7)}\u2026` : name);
      const title = document.createElementNS(ns, "title");
      title.textContent = name;
      text.appendChild(title);
    };
    for (const node of nodes) drawBox(node.x, node.y, node.name, colors[node.status]);
    drawBox(81, height / 2, this._config.site, "var(--primary-color, #4485b4)", true);
  }
}

customElements.define("tcpmesh-card", TcpmeshCard);
