/* Live UI-4 Main tab (0.4.1): brokerage layout served at GET /. GET only.
   Same data and tab switcher as before; the hero, range pills and SVG chart replace
   the old stacked cards. Colors come from the trial.css tokens. */
(function () {
  var mv = document.getElementById("mainview"), desk = document.getElementById("deskview"),
      av = document.getElementById("assetsview"), tabs = document.querySelectorAll("#tabs button");
  var S = null, RANGE = "1D", seriesCache = {};
  var bbMode = "gain", bbInfo = false, bbTip = "", bbUsedWidth = 0, bbFrame = 0;
  try {
    var bbSaved = sessionStorage.getItem("td-bubble-mode");
    if (bbSaved === "day" || bbSaved === "gain") bbMode = bbSaved;
  } catch (err) { /* session storage can be blocked */ }
  var LABEL = { "1D": "Day", "1W": "Week", "1M": "Month", "1A": "Year", "5A": "All" };
  var SPAN_DAYS = { "1W": 7, "1M": 30, "1A": 365, "5A": 1826 };
  function esc(t) { return String(t == null ? "" : t).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); }
  function ok(v) { return v != null && !isNaN(v); }
  function money(v, d) { return ok(v) ? "$" + Math.abs(v).toLocaleString("en-US", { minimumFractionDigits: d == null ? 2 : d, maximumFractionDigits: d == null ? 2 : d }) : "—"; }
  function smoney(v) { return ok(v) ? (v > 0 ? "+" : v < 0 ? "−" : "") + money(v) : "—"; }
  function spct(v) { return ok(v) ? (v > 0 ? "+" : v < 0 ? "−" : "") + Math.abs(v).toFixed(2) + "%" : ""; }
  function tone(v) { return !ok(v) ? "flat" : v > 0 ? "good" : v < 0 ? "bad" : "flat"; }
  function word(v) { return !ok(v) ? "" : v >= 0 ? "Up" : "Down"; }
  function day(ts) { return new Date(ts * 1000).toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "America/New_York" }); }
  function etStamp(ms) { return ms ? new Date(ms).toLocaleString("en-US", { month: "short", day: "numeric", hour: "numeric", minute: "2-digit", timeZone: "America/New_York" }) + " ET" : "?"; }

  function parts() {
    var t = S.totals || {}, c = S.crypto || {};
    return { schwab: t.schwab_total, alpaca: t.alpaca_equity, btc: c.value,
             total: [t.schwab_total, t.alpaca_equity, c.value].filter(ok).reduce(function (a, b) { return a + b; }, 0) };
  }

  /* Gain for the selected range. Only real numbers; anything missing is said out loud. */
  function gain(key) {
    var t = S.totals || {}, c = S.crypto || {}, p = parts();
    if (key === "1D") {
      var d = t.day || {}, pieces = [d.alpaca_pl, d.schwab_pl, c.day_pl].filter(ok);
      if (!pieces.length) return { na: "Today's change isn't available yet." };
      var pl = pieces.reduce(function (a, b) { return a + b; }, 0), start = p.total - pl;
      var miss = [];
      if (!ok(d.schwab_pl)) miss.push("Schwab");
      if (!ok(d.alpaca_pl)) miss.push("Alpaca");
      if (!ok(c.day_pl)) miss.push("Bitcoin");
      return { pl: pl, pct: start ? pl / start * 100 : null,
               note: "Stocks: since yesterday's close. Bitcoin: last 24 hours." + (miss.length ? " Missing: " + miss.join(", ") + "." : "") };
    }
    var r = (S.ranges || {})[key];
    if (!r || !ok(r.pl)) return { na: LABEL[key] + " history isn't available" + (r && r.error ? " (" + r.error + ")." : " yet."), disabled: true };
    var note = "Alpaca trading account only, not counting deposits. Schwab and Trezor history isn't available, so they're left out.";
    var limited = false;
    if (r.covers_from && (Date.now() / 1000 - r.covers_from) < (SPAN_DAYS[key] - 3) * 86400) {
      limited = true;
      note = "Only covers " + day(r.covers_from) + " to today (the Alpaca account's full history). " + note;
    }
    return { pl: r.pl, pct: r.plpc, note: note, limited: limited };
  }

  function holdings() {
    var rows = {}, sw = S.schwab, h = (S.desk || {}).holdings || {}, live = {};
    function add(sym, name, qty, px, dpc, val, cost) {
      var r = rows[sym] || (rows[sym] = { sym: sym, name: name, qty: 0, px: px, dpc: dpc, val: 0, cost: 0, noBasis: false });
      if (name && !r.name) r.name = name;
      qty = Number(qty); cost = Number(cost);   // feeds may send numeric strings
      r.qty += ok(qty) ? qty : 0; r.val += Number(val) || 0;
      if (ok(qty) && qty < 0) r.noBasis = true;                          // short: basis n/a, not in unrealized
      else if (ok(cost) && cost > 0) r.cost += cost; else r.noBasis = true;   // never invent a basis
      if (ok(px)) r.px = px; if (ok(dpc)) r.dpc = dpc;
    }
    if (sw && sw.ok) {
      (sw.accounts || []).forEach(function (a) { (a.positions || []).forEach(function (p) {
        live[p.symbol] = 1;
        add(p.symbol, p.name, p.qty, p.price, p.day_plpc, p.value, p.cost_basis); }); });
    } else {
      (h.accounts || []).forEach(function (a) { (a.positions || []).forEach(function (p) {
        var dpc = ok(p.prev_close) && p.prev_close ? (p.price / p.prev_close - 1) * 100 : null;
        add(p.symbol, p.name, p.qty, p.price, dpc, p.value, p.cost_basis); }); });
    }
    (S.positions || []).forEach(function (p) { add(p.symbol, null, p.qty, p.price, p.day_change_pct, p.market_value,
      ok(p.avg_entry) && p.avg_entry > 0 ? Math.abs(p.qty * p.avg_entry) : null); });
    var hp = S.ha_prices || {};   // HA keyless price sensors win when present, except live Schwab rows
    Object.keys(rows).forEach(function (k) { if (live[k]) return; var x = hp[k], r = rows[k];
      if (x && ok(x.price)) { if (r.qty) r.val = r.qty * x.price; r.px = x.price; if (ok(x.prev_close) && x.prev_close) r.dpc = (x.price / x.prev_close - 1) * 100; } });
    Object.keys(rows).forEach(function (k) { var r = rows[k];
      if (!r.noBasis && r.cost > 0) { r.unrl = r.val - r.cost; r.unrlPct = r.unrl / r.cost * 100; } });
    var out = Object.keys(rows).map(function (k) { return rows[k]; }).sort(function (a, b) { return b.val - a.val; });
    var c = S.crypto || {};
    if (ok(c.value)) out.push({ sym: "BTC", name: "Bitcoin (Trezor)", qty: c.btc_qty, px: c.btc_price, dpc: c.day_plpc, val: c.value, btc: true, noBasis: true });
    return out;
  }

  function bubbleBoxWidth() {
    var plot = document.getElementById("bbplot");
    if (plot && plot.clientWidth >= 260) return plot.clientWidth;
    var inner = mv.clientWidth || 0;
    if (inner < 80) return 320;
    var padL = 0, padR = 0;
    try {
      var cs = getComputedStyle(mv);
      padL = parseFloat(cs.paddingLeft) || 0;
      padR = parseFloat(cs.paddingRight) || 0;
    } catch (err) { /* layout not ready */ }
    return Math.max(260, inner - padL - padR - 38);
  }
  function bubbleCard() {
    if (!window.TDBubbles) return "";
    bbUsedWidth = bubbleBoxWidth();
    return window.TDBubbles.cardHtml(S, bbUsedWidth, 320, bbMode, bbInfo, bbTip);
  }
  function syncBubbleChrome() {
    var buttons = mv.querySelectorAll("[data-bb='mode']"), i, on, info;
    for (i = 0; i < buttons.length; i++) {
      on = buttons[i].getAttribute("data-mode") === bbMode;
      buttons[i].setAttribute("aria-pressed", on ? "true" : "false");
    }
    info = mv.querySelector("[data-bb='info']");
    if (info) info.setAttribute("aria-expanded", bbInfo ? "true" : "false");
  }
  function scheduleBubbleFit() {
    if (bbFrame || !window.requestAnimationFrame) return;
    bbFrame = requestAnimationFrame(function () {
      bbFrame = 0;
      var plot = document.getElementById("bbplot");
      if (!plot || !S || mv.classList.contains("hidden")) return;
      if (plot.clientWidth >= 260 && Math.abs(plot.clientWidth - bbUsedWidth) > 2) render();
    });
  }
  /* Bubble clicks only change the chart on this page. They do not call the network. */
  function onBubbleClick(ev) {
    var t = ev.target;
    var el = t && t.closest ? t.closest("[data-bb]") : null;
    if (!el || !mv.contains(el)) return;
    var kind = el.getAttribute("data-bb");
    if (kind === "mode") {
      var next = el.getAttribute("data-mode") === "day" ? "day" : "gain";
      if (next === bbMode) return;
      bbMode = next;
      bbTip = "";
      try { sessionStorage.setItem("td-bubble-mode", bbMode); } catch (err) { /* session storage can be blocked */ }
      render();
      return;
    }
    if (kind === "info") { bbInfo = !bbInfo; render(); return; }
    if (kind === "close") { bbInfo = false; render(); return; }
    if (kind === "bubble") {
      var id = el.getAttribute("data-id") || "";
      bbTip = (bbTip === id) ? "" : id;
      render();
    }
  }

  function unrealized(rows) {
    var pl = 0, cost = 0, n = 0, ex = [];
    rows.forEach(function (r) {
      if (ok(r.unrl)) { pl += r.unrl; cost += r.cost; n++; }
      else ex.push(r.btc ? "Bitcoin (Trezor)" : r.sym);
    });
    return n ? { pl: pl, pct: cost ? pl / cost * 100 : null, ex: ex } : { na: true, ex: ex };
  }

  /* ---- 0.4.1 brokerage Main tab on the live UI-4 page. Data never goes through innerHTML
     except the existing bubble card, which TDBubbles escapes itself. ---- */
  var PILLS = [["1D", "1D"], ["1W", "1W"], ["1M", "1M"], ["1A", "1Y"], ["5A", "ALL"]];
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text != null) e.textContent = text; return e; }
  function clear(n) { while (n.firstChild) n.removeChild(n.firstChild); }
  function kids(p) { for (var i = 1; i < arguments.length; i++) if (arguments[i]) p.appendChild(arguments[i]); return p; }
  function toneEl(tag, cls, v, text) { return el(tag, cls + " " + tone(v), text); }
  function wkday(sec) { return new Date(sec * 1000).toLocaleDateString("en-US", { weekday: "short", timeZone: "America/New_York" }); }
  /* 0.4.2: /api/state carries ISO strings (schwab.as_of, desk.updated); older
     payloads carry *_ms numbers. Accept either, plus epoch seconds. */
  function toMs(v) {
    if (v == null || v === "" || typeof v === "boolean") return null;
    if (typeof v === "number" || (typeof v === "string" && /^\s*\d+(\.\d+)?\s*$/.test(v))) {
      var n = Number(v);
      if (!isFinite(n) || n <= 0) return null;
      return n < 1e11 ? n * 1000 : n;
    }
    if (typeof v === "string") { var p = Date.parse(v.trim()); return isFinite(p) ? p : null; }
    return null;
  }
  function firstMs() {
    for (var i = 0; i < arguments.length; i++) { var m = toMs(arguments[i]); if (m) return m; }
    return null;
  }
  /* 0.4.2: the header env badge was only written by app.js renderAccount(), which
     runs when the Detail tab is visible, so Main showed "…" on load. */
  function headerBadge() {
    if (!S) return;
    var env = document.getElementById("env");
    if (env) {
      var txt = String(S.env || "").toUpperCase(), cls = "badge " + (S.env === "live" ? "live" : "paper");
      if (txt && env.textContent !== txt) env.textContent = txt;
      if (txt && env.className !== cls) env.className = cls;
    }
    var mk = document.getElementById("mock");
    if (mk) mk.classList.toggle("hidden", !S.mock);
  }
  function ago(ms) {
    if (!ms) return null; var m = Math.round((Date.now() - ms) / 60000);
    return m < 1 ? "just now" : m < 60 ? m + "m ago" : m < 1440 ? Math.round(m / 60) + "h ago" : Math.round(m / 1440) + "d ago";
  }
  function stale(ms, maxMin) { return !ms || (Date.now() - ms) > maxMin * 60000; }

  function marketBadge() {
    var m = (S.schwab || {}).market || {}, r1 = (S.ranges || {})["1D"] || {};
    if (m.is_open) return el("span", "bk-mkt open", "Market open");
    var t = "Market closed";
    if (r1.covers_from) t += " · " + wkday(r1.covers_from) + " close";
    return el("span", "bk-mkt", t);
  }

  function freshness() {
    var row = el("div", "bk-fresh"), c = S.crypto || {}, d = S.desk || {}, sw = S.schwab || {};
    function chip(label, ms, maxMin) {
      var a = ago(ms), bad = stale(ms, maxMin);
      var ch = el("span", "bk-fchip" + (bad ? " stale" : ""));
      kids(ch, el("i", "dot"), el("b", null, label), el("span", null, a ? a : "no timestamp"));
      return ch;
    }
    kids(row,
      chip("Desk", S.ts_ms, 5),
      chip("Schwab", firstMs(sw.as_of_ms, sw.as_of, sw.ts_ms, (S.totals || {}).schwab_as_of), 60 * 24 * 3),
      chip("Bitcoin", c.price_as_of_ms, 30),
      chip("Bots feed", firstMs(d.updated_ms, d.updated, d.ts_ms, d.feed && typeof d.feed === "object" ? d.feed.ts_ms : null), 60 * 24 * 3));
    return row;
  }

  function hero(p) {
    var g = gain(RANGE), card = el("section", "bk-hero");
    var top = el("div", "bk-hero-top");
    kids(top, el("div", "bk-label", "Total portfolio"), marketBadge());
    kids(card, top, el("div", "bk-total", money(p.total)));
    card.lastChild.setAttribute("data-k", "total");
    if (g.na) card.appendChild(el("div", "bk-chg flat", g.na));
    else {
      var chg = el("div", "bk-chg " + tone(g.pl));
      kids(chg, el("span", null, (g.pl > 0 ? "▲ " : g.pl < 0 ? "▼ " : "") + smoney(g.pl).replace(/^[+−]/, "")),
        el("span", null, " (" + spct(g.pct) + ")"), el("span", "bk-chg-lbl", " " + (RANGE === "1D" ? "Today" : "Past " + LABEL[RANGE].toLowerCase())));
      card.appendChild(chg);
    }
    var pills = el("div", "bk-pills");
    pills.setAttribute("role", "group"); pills.setAttribute("aria-label", "Gain or loss range");
    PILLS.forEach(function (k) {
      var gk = gain(k[0]), b = el("button", "bk-pill" + (RANGE === k[0] ? " on" : "") + (gk.limited ? " limited" : ""), k[1]);
      b.type = "button"; b.setAttribute("data-r", k[0]); b.setAttribute("aria-pressed", RANGE === k[0] ? "true" : "false");
      if (gk.disabled) { b.disabled = true; b.title = gk.na; }
      b.onclick = function () { RANGE = k[0]; render(); };
      pills.appendChild(b);
    });
    var ch = el("div", "bk-chart"); ch.id = "mvchart";
    kids(card, ch, pills);
    if (!g.na && g.note) card.appendChild(el("div", "bk-note", g.note));
    return card;
  }

  function stats(p, rows) {
    var u = unrealized(rows), s = el("div", "bk-stats"), seg = [["Schwab", p.schwab, "var(--schwab)"], ["Alpaca", p.alpaca, "var(--alpaca)"], ["Bitcoin", p.btc, "var(--bitcoin)"]];
    function tile(lbl, val, sub, v) {
      var t = el("div", "bk-stat"); kids(t, el("div", "bk-label", lbl), v === undefined ? el("div", "bk-sv", val) : toneEl("div", "bk-sv", v, val));
      if (sub) t.appendChild(el("div", "bk-sub", sub)); return t;
    }
    kids(s, tile("Unrealized gain", u.na ? "—" : smoney(u.pl), u.na ? "No cost basis yet" : spct(u.pct) + (u.ex.length ? " · basis n/a: " + u.ex.join(", ") : ""), u.na ? null : u.pl),
      tile("Buying power", money((S.account || {}).buying_power), "Alpaca"),
      tile("Cash", money((S.account || {}).cash), "Alpaca"));
    var tot = seg.reduce(function (a, x) { return a + (ok(x[1]) ? x[1] : 0); }, 0) || 1;
    var al = el("div", "bk-stat bk-alloc"), bar = el("div", "bk-bar"), leg = el("div", "bk-leg");
    bar.setAttribute("role", "img"); bar.setAttribute("aria-label", "Allocation: Schwab, Alpaca, and Bitcoin");
    seg.forEach(function (x) {
      if (!ok(x[1])) return; var i = el("i"); i.style.width = (x[1] / tot * 100).toFixed(2) + "%"; i.style.background = x[2]; bar.appendChild(i);
      var l = el("span"), sw = el("i"); sw.style.background = x[2]; kids(l, sw, document.createTextNode(x[0] + " " + Math.round(x[1] / tot * 100) + "%")); leg.appendChild(l);
    });
    kids(al, el("div", "bk-label", "Allocation"), bar, leg);
    s.appendChild(al);
    return s;
  }

  function accounts() {
    var c = el("section", "bk-card"), a = S.account || {}, cr = S.crypto || {};
    c.appendChild(el("h2", "bk-h", "Accounts"));
    function row(name, sub, val, pl, pct) {
      var r = el("div", "bk-row"), l = el("div", "bk-rl"), rr = el("div", "bk-rr");
      kids(l, el("div", "bk-rn", name), el("div", "bk-sub", sub));
      kids(rr, el("div", "bk-rv", money(val)), toneEl("div", "bk-rc", pl, ok(pl) ? smoney(pl) + " " + spct(pct) : "—"));
      return kids(r, l, rr);
    }
    c.appendChild(row("Alpaca", "Trading desk · paper", a.equity, a.day_pl, a.day_plpc));
    ((S.schwab || {}).accounts || []).forEach(function (x) { c.appendChild(row(x.name || "Schwab", "Schwab · view-only" + (x.day_excluded ? " · day excluded" : ""), x.total, x.day_pl, x.day_plpc)); });
    if (ok(cr.value)) c.appendChild(row("Bitcoin", "Trezor · " + (cr.price_source || "price feed"), cr.value, cr.day_pl, cr.day_plpc));
    return c;
  }

  function stopsBySym() {
    var m = {};
    (S.orders || []).forEach(function (o) {
      if (String(o.type || "").indexOf("stop") >= 0 && String(o.side) === "sell" && ok(Number(o.stop_price))) m[o.symbol] = Number(o.stop_price);
    });
    return m;
  }

  function risk() {
    var r = S.risk || {}, caps = r.caps || {}, c = el("section", "bk-card bk-risk");
    c.appendChild(el("h2", "bk-h", "Risk"));
    var g = el("div", "bk-rgrid"), cap = (caps.temp_open_risk_pct || {}).value, sn = (caps.single_name_cap_pct || {}).value;
    function cell(lbl, val, frac, warn) {
      var x = el("div", "bk-rcell" + (warn ? " warn" : "")); kids(x, el("div", "bk-label", lbl), el("div", "bk-sv", val));
      if (frac != null) { var b = el("div", "bk-meter"), i = el("i"); i.style.width = Math.max(0, Math.min(100, frac * 100)).toFixed(1) + "%"; b.appendChild(i); x.appendChild(b); }
      return x;
    }
    var orp = Number(r.open_risk_pct), lg = r.largest || {}, unp = r.unprotected || [];
    var lgPct = ok(Number(lg.pct)) ? Number(lg.pct) : ok(Number(lg.weight_pct)) ? Number(lg.weight_pct) : null;
    kids(g,
      cell("Open risk", ok(orp) ? orp.toFixed(1) + "%" + (ok(cap) ? " of " + cap + "%" : "") : "—", ok(orp) && cap ? orp / cap : null, ok(orp) && cap && orp > cap),
      cell("Largest name", (lg.symbol || "—") + (lgPct != null ? " " + lgPct.toFixed(1) + "%" : ""), lgPct != null && sn ? lgPct / sn : null, lgPct != null && sn && lgPct > sn),
      cell("Unprotected", String(unp.length), null, unp.length > 0));
    c.appendChild(g);
    if (unp.length) c.appendChild(el("div", "bk-note bad", "No stop: " + unp.map(function (u) { return typeof u === "string" ? u : u.symbol; }).join(", ")));
    return c;
  }

  function movers(rows) {
    var m = rows.filter(function (r) { return ok(r.dpc); }).slice().sort(function (a, b) { return Math.abs(b.dpc) - Math.abs(a.dpc); }).slice(0, 5);
    var c = el("section", "bk-card"); c.appendChild(el("h2", "bk-h", "Top movers"));
    if (!m.length) { c.appendChild(el("div", "bk-empty", "No price changes yet.")); return c; }
    var w = el("div", "bk-movers");
    m.forEach(function (r) { var t = el("div", "bk-mover"); kids(t, el("b", null, r.sym), toneEl("span", "bk-mc", r.dpc, spct(r.dpc))); w.appendChild(t); });
    c.appendChild(w); return c;
  }

  function positions(rows) {
    var c = el("section", "bk-card"), st = stopsBySym(), alp = {};
    (S.positions || []).forEach(function (p) { alp[p.symbol] = true; });
    c.appendChild(el("h2", "bk-h", "Positions"));
    if (!rows.length) { c.appendChild(el("div", "bk-empty", "No holdings reported yet.")); return c; }
    rows.forEach(function (r) {
      var row = el("div", "bk-row"), l = el("div", "bk-rl"), rr = el("div", "bk-rr"), sub = el("div", "bk-sub");
      var nm = el("div", "bk-rn"); kids(nm, el("b", null, r.sym));
      var pill;
      if (r.btc) pill = el("span", "bk-tag", "Cold storage");
      else if (alp[r.sym] && ok(st[r.sym]) && ok(r.px) && r.px) {
        var dist = (st[r.sym] / r.px - 1) * 100;
        pill = el("span", "bk-tag ok", "Stop " + money(st[r.sym]) + " · " + Math.abs(dist).toFixed(1) + "% away");
      } else if (alp[r.sym]) pill = el("span", "bk-tag bad", "No stop");
      else pill = el("span", "bk-tag", "Schwab · view-only");
      nm.appendChild(pill);
      sub.textContent = (r.name ? r.name + " · " : "") + (ok(Number(r.qty)) ? Number(r.qty).toLocaleString("en-US", { maximumFractionDigits: 6 }) + (r.btc ? " BTC" : " sh") : "") + (ok(r.px) ? " @ " + money(r.px) : "");
      kids(l, nm, sub);
      kids(rr, el("div", "bk-rv", money(r.val)), toneEl("div", "bk-rc", r.dpc, ok(r.dpc) ? spct(r.dpc) + " today" : "—"),
        r.noBasis ? el("div", "bk-sub", "basis n/a") : toneEl("div", "bk-sub", r.unrl, smoney(r.unrl) + " total"));
      c.appendChild(kids(row, l, rr));
    });
    return c;
  }

  function bubbles() {
    var h = bubbleCard();
    if (!h) return null;
    var w = el("div", "bk-bubbles");
    w.innerHTML = h;   // TDBubbles escapes every value it writes
    return w;
  }

  /* Equity chart: inline SVG on a fixed viewBox that stretches to the card, so it needs no layout measuring. */
  var SVGNS = "http://www.w3.org/2000/svg", CW = 600, CH = 180, CPAD = 6;
  function svg(tag, attrs) { var e = document.createElementNS(SVGNS, tag); for (var k in attrs) e.setAttribute(k, attrs[k]); return e; }
  function chartSvg(t, e) {
    var pts = [];
    for (var i = 0; i < (t || []).length; i++) if (ok(t[i]) && ok(e[i])) pts.push([t[i], e[i]]);
    if (pts.length < 2) return el("div", "bk-empty", "No chart data for this range yet.");
    var t0 = pts[0][0], t1 = pts[pts.length - 1][0], lo = Infinity, hi = -Infinity;
    pts.forEach(function (q) { lo = Math.min(lo, q[1]); hi = Math.max(hi, q[1]); });
    if (hi === lo) { hi += 1; lo -= 1; }
    function X(v) { return ((v - t0) / ((t1 - t0) || 1) * (CW - 2 * CPAD) + CPAD).toFixed(1); }
    function Y(v) { return (CH - CPAD - (v - lo) / (hi - lo) * (CH - 2 * CPAD)).toFixed(1); }
    var up = pts[pts.length - 1][1] >= pts[0][1], col = up ? "#3ddc84" : "#ff5d73";
    var d = pts.map(function (q, j) { return (j ? "L" : "M") + X(q[0]) + " " + Y(q[1]); }).join(" ");
    var s = svg("svg", { viewBox: "0 0 " + CW + " " + CH, width: "100%", height: CH, preserveAspectRatio: "none", role: "img", "aria-label": "Equity chart, " + (up ? "up" : "down") + " over range" });
    var gid = "bkg" + (up ? "u" : "d"), defs = svg("defs", {}), lg = svg("linearGradient", { id: gid, x1: 0, y1: 0, x2: 0, y2: 1 });
    lg.appendChild(svg("stop", { offset: "0", "stop-color": col, "stop-opacity": ".22" }));
    lg.appendChild(svg("stop", { offset: "1", "stop-color": col, "stop-opacity": "0" }));
    defs.appendChild(lg); s.appendChild(defs);
    s.appendChild(svg("line", { x1: CPAD, x2: CW - CPAD, y1: Y(pts[0][1]), y2: Y(pts[0][1]), stroke: "#3a3a3a", "stroke-dasharray": "3 4", "vector-effect": "non-scaling-stroke" }));
    s.appendChild(svg("path", { d: d + " L" + X(t1) + " " + (CH - CPAD) + " L" + X(t0) + " " + (CH - CPAD) + " Z", fill: "url(#" + gid + ")" }));
    s.appendChild(svg("path", { d: d, fill: "none", stroke: col, "stroke-width": "2", "stroke-linejoin": "round", "stroke-linecap": "round", "vector-effect": "non-scaling-stroke" }));
    return s;
  }
  var chartFetching = {};
  function fillChart(host) {
    var series = null;
    if (RANGE === "1D") { var cv = S.curve || {}; series = { t: cv.t, equity: cv.equity }; }
    else { var hit = seriesCache[RANGE]; if (hit && Date.now() - hit.at < 120000) series = hit.d; }
    if (series) { host.appendChild(chartSvg(series.t, series.equity)); return; }
    host.appendChild(el("div", "bk-empty", "Loading chart…"));
    var want = RANGE;
    if (chartFetching[want]) return;
    chartFetching[want] = true;
    fetch("api/history?range=" + want, { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (d) {
      chartFetching[want] = false;
      seriesCache[want] = { at: Date.now(), d: d };
      if (RANGE === want) render();
    }).catch(function () {
      chartFetching[want] = false;
      seriesCache[want] = { at: Date.now(), d: { t: [], equity: [] } };
      if (RANGE === want) render();
    });
  }

  var lastMainHtml = "";
  function render() {
    headerBadge();
    if (!S) { clear(mv); mv.appendChild(el("div", "bk-card bk-empty", "Loading…")); return; }
    var p = parts(), rows = holdings(), c = S.crypto || {};
    var wrap = el("div", "bk"), left = el("div", "bk-main"), right = el("div", "bk-side");
    kids(left, hero(p), freshness(), stats(p, rows), positions(rows), bubbles());
    kids(right, accounts(), risk(), movers(rows));
    kids(wrap, left, right);
    var chartHost = wrap.querySelector("#mvchart");
    if (chartHost) fillChart(chartHost);
    var foot = el("div", "bk-foot", "Updated " + etStamp(S.ts_ms) + " · Schwab and Bitcoin are view-only; history covers the Alpaca account. Stock prices: Alpaca live trades; funds without a quote use their snapshot price. Bitcoin: " +
      (c.price_source || "—") + (c.price_as_of_ms ? " at " + etStamp(c.price_as_of_ms) : "") + ". Change the Trezor amount in Home Assistant: Trezor Bitcoin helper." +
      (ok(c.value) ? "" : " Bitcoin isn't counted yet: " + (c.qty_error || c.price_error || "waiting for the BTC price") + "."));
    var box = el("div", "bk-root"); kids(box, wrap, foot);
    var sig = box.innerHTML + "|" + bbMode + "|" + bbInfo + "|" + bbTip;
    if (sig === lastMainHtml && mv.firstChild) return;
    lastMainHtml = sig;
    var apply = function () { clear(mv); mv.appendChild(box); };
    if (window.TDGuard) window.TDGuard(apply); else apply();
    syncBubbleChrome();
    scheduleBubbleFit();
  }


  var lastMain = 0, mainTimer = null, mainPending = false;
  function mainVisible() { return !mv.classList.contains("hidden"); }
  function runMain() {
    if (!mainVisible() || !S) return;
    lastMain = Date.now();
    if (window.TDRenderCounts) window.TDRenderCounts.main++;
    render();
  }
  window.TDRenderMain = function (force) {
    if (window.TDShared) S = window.TDShared;
    headerBadge();
    if (!S || !mainVisible()) return;
    if (document.hidden && !force) return;
    if (force) {
      if (mainTimer) { clearTimeout(mainTimer); mainTimer = null; }
      mainPending = false;
      runMain();
      return;
    }
    if (mainPending) return;
    var wait = Math.max(0, 1000 - (Date.now() - lastMain));
    mainPending = true;
    mainTimer = setTimeout(function () {
      mainTimer = null;
      mainPending = false;
      requestAnimationFrame(function () { if (window.TDShared) S = window.TDShared; runMain(); });
    }, wait);
  };

  var current = null;
  var savedY = { main: 0, desk: 0, assets: 0 };
  var seenTab = {};
  var pinScroll = 0;
  function writeHash(tab) {
    var hash = tab === "desk" ? "#detail" : (tab === "assets" ? "#assets" : "#");
    try { history.replaceState(null, "", (location.pathname || "/") + (location.search || "") + hash); }
    catch (e) { /* ignore */ }
  }
  function show(tab, fromClick) {
    // A click focuses the tab button and WebKit scrolls that button to the top
    // before the click event. pointerdown already stored the real scrollY.
    if (current && tab !== current && (Date.now() - pinScroll > 700))
      savedY[current] = window.scrollY || window.pageYOffset || 0;
    var first = !seenTab[tab];
    seenTab[tab] = true;
    current = tab;
    document.body.classList.toggle("slate", tab === "main");
    mv.classList.toggle("hidden", tab !== "main");
    desk.classList.toggle("hidden", tab !== "desk");
    av.classList.toggle("hidden", tab !== "assets");
    tabs.forEach(function (b) {
      var on = b.dataset.tab === tab;
      b.classList.toggle("on", on);
      b.setAttribute("aria-selected", on ? "true" : "false");
    });
    if (window.TDAssets) {
      if (tab === "assets") window.TDAssets.start();
      else if (window.TDAssets.stop) window.TDAssets.stop();
    }
    if (tab === "desk" && window.TDRenderDetail) window.TDRenderDetail();
    if (tab === "main" && window.TDRenderMain) window.TDRenderMain(true);
    var y = first ? 0 : (savedY[tab] || 0);
    // Focus can scroll the tab button into view after the click. Put the saved
    // position back once the focus scroll has happened.
    function put() { if (window.TDRestoreScroll) window.TDRestoreScroll(y); }
    requestAnimationFrame(put);
    setTimeout(put, 60);
    setTimeout(put, 180);
    if (fromClick) writeHash(tab);
    setTimeout(function () { window.dispatchEvent(new Event("resize")); }, 0);
  }
  tabs.forEach(function (b) {
    b.addEventListener("pointerdown", function () {
      if (!current) return;
      savedY[current] = window.scrollY || window.pageYOffset || 0;
      pinScroll = Date.now();
    });
    b.addEventListener("click", function () { show(b.dataset.tab, true); });
  });
  mv.addEventListener("click", onBubbleClick);
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape" || !bbInfo) return;
    bbInfo = false;
    render();
  });
  window.addEventListener("resize", function () {
    if (mv.classList.contains("hidden")) return;
    render();
  });
  if (!window.TDShared) {
    fetch("api/state", { cache: "no-store" }).then(function (r) { return r.json(); }).then(function (d) {
      if (!window.TDShared && window.TDApplyState) window.TDApplyState(d);
    }).catch(function () { if (mainVisible()) { clear(mv); mv.appendChild(el("div", "bk-card bk-empty", "Can't reach the Trading Desk right now.")); } });
  }
  var hsh = location.hash.replace("#", "");
  show(hsh === "assets" ? "assets" : (hsh === "detail" || hsh === "desk") ? "desk" : "main", false);
})();
