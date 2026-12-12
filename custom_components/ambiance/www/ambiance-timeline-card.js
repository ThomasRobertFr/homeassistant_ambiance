// Ambiance timeline card: one lane per lamp over 24 h.
// Lane height = perceived brightness (L*), fill = the lamp's colour at that time.
//
//   type: custom:ambiance-timeline-card
//   room: bedroom
//   title: Bedroom        # optional

const pad = (n) => String(n).padStart(2, "0");
const hhmm = (m) => `${pad(Math.floor((m % 1440) / 60))}:${pad(Math.floor(m % 60))}`;
const lstar = (pct) => {
  const y = Math.max(0, pct) / 100;
  return y > 0.008856 ? 116 * Math.cbrt(y) - 16 : 903.3 * y;
};
// Names come from the room files and friendly names: escape them before any innerHTML.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const isoDate = (d) => `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
const MODES = { off: "Off", auto: "Auto", manual: "Manual", preset: "Preset", wake: "Wake" };

class AmbianceTimelineCard extends HTMLElement {
  static getStubConfig() {
    return { room: "bedroom" };
  }

  setConfig(config) {
    if (!config.room) throw new Error("ambiance-timeline-card: `room` is required");
    this._config = config;
    this._date = null; // null = today
    this._uid = Math.random().toString(36).slice(2, 8);
    if (!this.shadowRoot) this.attachShadow({ mode: "open" });
    this._data = null;
  }

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    const sensor = hass.states[`sensor.${this._config.room}_ambiance`];
    const stamp = sensor ? sensor.last_updated : "";
    if (first || stamp !== this._stamp) {
      this._stamp = stamp;
      this._fetch();
    }
  }

  connectedCallback() {
    this._timer = setInterval(() => this._fetch(), 60000);
  }

  disconnectedCallback() {
    clearInterval(this._timer);
  }

  getCardSize() {
    return 2 + (this._data ? Object.keys(this._data.lanes).length : 3);
  }

  async _fetch() {
    if (!this._hass) return;
    const msg = { type: "ambiance/preview", room: this._config.room };
    if (this._date) msg.date = this._date;
    try {
      this._data = await this._hass.callWS(msg);
      this._error = null;
    } catch (e) {
      this._error = e.message || String(e);
    }
    this._render();
  }

  _shiftDay(delta) {
    const base = this._date ? new Date(this._date + "T12:00:00") : new Date();
    base.setDate(base.getDate() + delta);
    this._setDate(isoDate(base));
  }

  _setDate(d) {
    this._date = d && d !== isoDate(new Date()) ? d : null;
    this._fetch();
  }

  _render() {
    const root = this.shadowRoot;
    if (this._error && !this._data) {
      root.innerHTML = `<ha-card><div style="padding:16px;color:var(--error-color)">${esc(this._error)}</div></ha-card>`;
      return;
    }
    const d = this._data;
    if (!d) return;
    const lamps = Object.keys(d.lanes);
    const W = 1000, L = 110, R = 990, laneH = 34, gap = 10, top = 34;
    const X = (m) => L + ((R - L) * m) / 1440;
    const H = top + lamps.length * (laneH + gap) + 22;
    const step = d.step;
    const uid = this._uid;

    let defs = "", lanes = "";
    lamps.forEach((lamp, i) => {
      const y0 = top + i * (laneH + gap);
      const base = y0 + laneH;
      const samples = d.lanes[lamp];
      // gradient with one stop per sample
      const stops = samples
        .map((s, j) => `<stop offset="${((j * step) / 1440).toFixed(4)}" stop-color="${s ? s[1] : "#000"}"/>`)
        .join("");
      defs += `<linearGradient id="g${uid}${i}" gradientUnits="userSpaceOnUse" x1="${L}" x2="${R}" y1="0" y2="0">${stops}</linearGradient>`;
      // one polygon per run of "on" samples
      let run = [], fx = null, nob = false;  // nob: on without a brightness
      const flush = () => {
        if (!run.length) return;
        const pts = run.map(([m, b]) => `${X(m).toFixed(1)},${(base - (laneH * lstar(b)) / 100).toFixed(1)}`);
        const a = X(run[0][0]).toFixed(1), z = X(run[run.length - 1][0]).toFixed(1);
        const poly = `${a},${base} ${pts.join(" ")} ${z},${base}`;
        lanes += `<polygon points="${poly}" fill="url(#g${uid}${i})" fill-opacity="${nob ? .45 : 1}" stroke="var(--primary-text-color)" stroke-opacity="${nob ? .6 : .25}" stroke-width="${nob ? 1 : .6}" stroke-dasharray="${nob ? "4 3" : ""}"/>`;
        if (nob && !fx && z - a > 40) lanes += `<text x="${(+a + +z) / 2}" y="${base - 4}" text-anchor="middle" class="onl">on</text>`;
        if (fx) {
          lanes += `<polygon points="${poly}" fill="url(#h${uid})"/>`;
          if (z - a > 40) lanes += `<text x="${(+a + +z) / 2}" y="${base - 4}" text-anchor="middle" class="fx">✦ ${esc(fx)}</text>`;
        }
        run = [];
      };
      samples.forEach((s, j) => {
        const e = s ? s[2] || null : null, nb = !!s && s[0] == null;
        if (!s || e !== fx || nb !== nob) { flush(); fx = e; nob = nb; }
        if (s) run.push([j * step, s[0] ?? 100]);
      });
      flush();
      lanes += `<line x1="${L}" x2="${R}" y1="${base}" y2="${base}" stroke="var(--divider-color)"/>`;
      const name = (d.lamp_names && d.lamp_names[lamp]) || lamp;
      lanes += `<text x="${L - 8}" y="${base - laneH / 2 + 4}" text-anchor="end" class="lbl">${esc(name)}</text>`;
    });

    const bottom = top + lamps.length * (laneH + gap) - gap;
    let marks = "";
    for (let h = 0; h <= 24; h += 3) {
      marks += `<line x1="${X(h * 60)}" x2="${X(h * 60)}" y1="${top}" y2="${bottom}" stroke="var(--divider-color)" stroke-opacity=".5"/>`;
      marks += `<text x="${X(h * 60)}" y="${bottom + 16}" text-anchor="middle" class="ax">${pad(h)}h</text>`;
    }
    if (d.wake) {
      marks += `<rect x="${X(d.wake[0])}" width="${X(d.wake[1]) - X(d.wake[0])}" y="${top}" height="${bottom - top}" fill="var(--warning-color)" fill-opacity=".15"/>`;
    }
    for (const [m, sym] of [[d.sunrise, "☀↑"], [d.sunset, "☀↓"]]) {
      if (m == null) continue;
      marks += `<text x="${X(m)}" y="${bottom + 16}" text-anchor="middle" class="sun">${sym}</text>`;
    }
    d.keyframes.forEach((k, i) => {
      const x = X(k.minute);
      marks += `<line x1="${x}" x2="${x}" y1="${top - 4}" y2="${bottom}" stroke="var(--primary-color)" stroke-dasharray="3 3"/>`;
      marks += `<text x="${x}" y="${i % 2 ? top - 18 : top - 7}" text-anchor="middle" class="kf"><title>${esc(k.at)}</title>${esc(k.name)} ${hhmm(k.minute)}</text>`;
    });
    if (d.now != null) {
      marks += `<line x1="${X(d.now)}" x2="${X(d.now)}" y1="${top - 4}" y2="${bottom}" stroke="var(--error-color)" stroke-width="1.5"/>`;
    }
    marks += `<line id="hv" x1="0" x2="0" y1="${top}" y2="${bottom}" stroke="var(--primary-text-color)" stroke-opacity=".6" visibility="hidden"/>`;
    const readout = (minute) => {
      const j = Math.round(minute / step);
      return `<b>${hhmm(j * step)}</b> ` + lamps.map((lamp) => {
        const s = d.lanes[lamp][j];
        const name = (d.lamp_names && d.lamp_names[lamp]) || lamp;
        return s
          ? `<span class="sw" style="background:${s[1]}"></span>${esc(name)} ${s[0] == null ? "on" : Math.round(s[0]) + " %"}${s[2] ? " ✦ " + esc(s[2]) : ""}`
          : `<span class="sw off"></span>${esc(name)} off`;
      }).join(" · ");
    };

    const mode = MODES[d.mode] || d.mode;
    const title = this._config.title || d.name;
    const dateLabel = this._date ? new Date(this._date + "T12:00:00").toLocaleDateString(this._hass?.locale?.language, { day: "numeric", month: "short" }) : "Today";
    const year = new Date().getFullYear();
    root.innerHTML = `
      <style>
        ha-card { padding: 12px 12px 8px; }
        .hdr { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:4px; }
        .t { font-weight:500; font-size:1.1em; margin-right:auto; }
        .chip { font-size:.8em; padding:2px 8px; border-radius:10px; background:var(--secondary-background-color); }
        .chip.auto, .chip.wake { background:var(--primary-color); color:var(--text-primary-color); }
        .chip.dry { background:var(--warning-color); color:#000; }
        button { font:inherit; font-size:.8em; border:1px solid var(--divider-color); background:none; color:var(--primary-text-color); border-radius:6px; padding:2px 7px; cursor:pointer; }
        svg { width:100%; height:auto; display:block; touch-action: pan-y; }
        .lbl { font-size:12px; fill:var(--primary-text-color); }
        .ax, .sun { font-size:11px; fill:var(--secondary-text-color); }
        .kf { font-size:10.5px; fill:var(--primary-color); }
        .onl { font-size:10px; fill:var(--secondary-text-color); font-style:italic; }
        .fx { font-size:10px; fill:#fff; paint-order:stroke; stroke:#000; stroke-width:2.5px; stroke-opacity:.55; }
        .ro { font-size:.8em; min-height:1.4em; color:var(--secondary-text-color); }
        .sw { display:inline-block; width:9px; height:9px; border-radius:2px; margin:0 3px 0 6px; vertical-align:middle; }
        .sw.off { border:1px solid var(--divider-color); }
        .err { color:var(--error-color); font-size:.85em; }
      </style>
      <ha-card>
        <div class="hdr">
          <span class="t">${esc(title)}</span>
          ${d.enabled ? "" : '<span class="chip dry" title="enabled: false — computes but sends nothing">test</span>'}
          <span class="chip ${esc(d.mode)}">${esc(mode)}${d.preset ? " · " + esc(d.preset) : ""}</span>
          <button data-a="prev">‹</button>
          <button data-a="today">${dateLabel}</button>
          <button data-a="next">›</button>
          <button data-a="dec">Dec 21</button>
          <button data-a="jun">Jun 21</button>
        </div>
        ${d.config_error ? `<div class="err">${esc(d.config_error)}</div>` : ""}
        <svg viewBox="0 0 ${W} ${H}" preserveAspectRatio="xMidYMid meet">
          <defs>${defs}<pattern id="h${uid}" width="7" height="7" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><line x1="0" y1="0" x2="0" y2="7" stroke="#000" stroke-opacity=".28" stroke-width="2.5"/></pattern></defs>${lanes}${marks}
        </svg>
        <div class="ro"></div>
      </ha-card>`;

    const svg = root.querySelector("svg");
    const toMinute = (ev) => {
      const r = svg.getBoundingClientRect();
      const x = ((ev.clientX - r.left) / r.width) * W;
      return Math.max(0, Math.min(1440, ((x - L) / (R - L)) * 1440));
    };
    const hv = root.getElementById("hv");
    const ro = root.querySelector(".ro");
    svg.addEventListener("pointermove", (ev) => {
      const m = toMinute(ev);
      hv.setAttribute("x1", X(m));
      hv.setAttribute("x2", X(m));
      hv.setAttribute("visibility", "visible");
      ro.innerHTML = readout(m);
    });
    svg.addEventListener("pointerleave", () => {
      hv.setAttribute("visibility", "hidden");
      ro.innerHTML = "";
    });
    root.querySelectorAll("button").forEach((b) =>
      b.addEventListener("click", () => {
        const a = b.dataset.a;
        if (a === "prev") this._shiftDay(-1);
        else if (a === "next") this._shiftDay(1);
        else if (a === "today") this._setDate(null);
        else if (a === "dec") this._setDate(`${year}-12-21`);
        else if (a === "jun") this._setDate(`${year}-06-21`);
      }),
    );
  }
}

customElements.define("ambiance-timeline-card", AmbianceTimelineCard);
window.customCards = window.customCards || [];
window.customCards.push({
  type: "ambiance-timeline-card",
  name: "Ambiance timeline",
  description: "Per-lamp brightness and colour over the day for one ambiance room.",
});
