/* CallCatch — list + detail */
(() => {
  const $ = (id) => document.getElementById(id);
  const listEl = $("vm-list");
  const emptyEl = $("empty");
  const subEl = $("list-sub");
  const viewList = $("view-list");
  const viewDetail = $("view-detail");
  const audio = $("audio");
  const scrubber = $("scrubber");

  let items = [];
  let current = null;
  let mediaPlayer = "";
  let editMode = false;
  let listFilter = "action";
  let lastDiagAt = 0;
  let selected = new Set();
  let pollTimer = null;
  let toastTimer = null;
  let toastUndo = null;
  const viewNumbers = $("view-numbers");

  function esc(s) {
    return String(s || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  // US phone display (0.8.13). Every NANP number shows as (XXX) XXX-XXXX and links to
  // tel:+1XXXXXXXXXX. Two shapes only, so dates, times and reference IDs are never touched:
  // A = written (443-421-5993, +1 443 421 5993, (443) 421-5993, 4434215993),
  // B = spoken one digit at a time (4 4 3 4 2 1 5 9 9 3). Stored text is never changed.
  const PHONE_RE = /(?<![\w\-\/.])(?:(?:\+?1[ .\-]?)?(?:\(\d{3}\)[ .\-]?|\d{3}[ .\-]?)\d{3}[ .\-]?\d{4}|(?:1[ ,.\-]+)?\d(?:[ ,.\-]+\d){9})(?!\w|[\-.:\/]\d)/g;
  const NANP_RE = /^[2-9]\d{2}[2-9]\d{2}\d{4}$/;
  const SPEAKER_RE = /^[ \t]*(caller|assistant)[ \t]*:[ \t]*(.*)$/i;
  const META_RE = /^[ \t]*(duration|when|call id|source):/i;
  const NUMBER_ONLY_RE = /^[+()\d\s.\-•*·]*$/;

  // [{ text }] and [{ text, digits }] segments; digits is 10 NANP digits for a phone.
  function phoneSegments(text) {
    const src = String(text == null ? "" : text);
    const out = [];
    let last = 0;
    for (const m of src.matchAll(PHONE_RE)) {
      let d = m[0].replace(/\D/g, "");
      if (d.length === 11 && d[0] === "1") d = d.slice(1);
      if (!NANP_RE.test(d)) continue;
      if (m.index > last) out.push({ text: src.slice(last, m.index) });
      out.push({ text: m[0], digits: d });
      last = m.index + m[0].length;
    }
    if (last < src.length) out.push({ text: src.slice(last) });
    return out;
  }

  function prettyUs(d) {
    return "(" + d.slice(0, 3) + ") " + d.slice(3, 6) + "-" + d.slice(6);
  }

  // Plain text with every US number in (XXX) XXX-XXXX. No markup.
  function formatPhones(text) {
    return phoneSegments(text).map((s) => (s.digits ? prettyUs(s.digits) : s.text)).join("");
  }

  // DOM only: text nodes and validated digit-only tel: links. Never innerHTML.
  function appendPhoneText(parent, text) {
    phoneSegments(text).forEach((s) => {
      if (s.digits) {
        const a = document.createElement("a");
        a.href = "tel:+1" + s.digits;
        a.textContent = prettyUs(s.digits);
        parent.appendChild(a);
      } else if (s.text) {
        parent.appendChild(document.createTextNode(s.text));
      }
    });
  }

  // quote.used lets the first matching turn win, so one Heard tap marks one place.
  function appendRich(parent, text, quote) {
    const q = quote && !quote.used ? String(quote.text || "") : "";
    const at = q ? String(text).indexOf(q) : -1;
    if (at < 0) { appendPhoneText(parent, text); return; }
    quote.used = true;
    appendPhoneText(parent, String(text).slice(0, at));
    const mark = document.createElement("mark");
    mark.className = "heard-mark";
    appendPhoneText(mark, q);
    parent.appendChild(mark);
    appendPhoneText(parent, String(text).slice(at + q.length));
  }

  // Split polished transcript text into { summary, meta[], turns[{ role, text }] }.
  // role: caller | assistant | note (text with no speaker label).
  function parseTranscript(text) {
    const lines = String(text == null ? "" : text).split(/\r?\n/);
    const out = { summary: "", meta: [], turns: [] };
    let mode = "none";
    let turn = null;
    const flushTurn = () => { if (turn) turn.text = turn.text.replace(/\s+$/, ""); };
    for (const line of lines) {
      if (mode !== "turn" && /^[ \t]*transcript:?[ \t]*$/i.test(line)) { mode = "none"; continue; }
      const sp = SPEAKER_RE.exec(line);
      if (sp && !(mode !== "turn" && NUMBER_ONLY_RE.test(sp[2]) && sp[1].toLowerCase() === "caller")) {
        flushTurn();
        turn = { role: sp[1].toLowerCase(), text: sp[2] };
        out.turns.push(turn);
        mode = "turn";
        continue;
      }
      if (sp) { if (sp[2].trim()) out.meta.push("Caller: " + sp[2].trim()); continue; }
      const sm = /^[ \t]*summary:[ \t]*(.*)$/i.exec(line);
      if (sm && mode !== "turn") { out.summary = sm[1]; mode = "summary"; continue; }
      if (mode !== "turn" && META_RE.test(line)) { out.meta.push(line.trim()); if (mode === "summary") mode = "none"; continue; }
      if (mode === "summary") {
        if (line.trim()) out.summary += (out.summary ? "\n" : "") + line.trim();
        continue;
      }
      if (mode === "turn") { turn.text += "\n" + line; continue; }
      if (!line.trim()) continue;
      flushTurn();
      turn = { role: "note", text: line };
      out.turns.push(turn);
      mode = "turn";
    }
    flushTurn();
    out.summary = out.summary.trim();
    return out;
  }

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  // Summary card, then one block per speaker turn. quoteText marks a "Heard" quote.
  function renderTranscript(container, plain, quoteText) {
    const parsed = parseTranscript(plain);
    const quote = quoteText ? { text: String(quoteText), used: false } : null;
    while (container.firstChild) container.removeChild(container.firstChild);
    if (parsed.summary) {
      const card = el("section", "t-summary");
      card.appendChild(el("span", "t-pill", "Summary"));
      const body = el("div", "t-summary-body");
      appendRich(body, parsed.summary, quote);
      card.appendChild(body);
      container.appendChild(card);
    }
    if (parsed.meta.length) {
      const meta = el("div", "t-meta");
      parsed.meta.forEach((m) => meta.appendChild(el("span", "t-meta-item", formatPhones(m))));
      container.appendChild(meta);
    }
    const list = el("div", "t-turns");
    parsed.turns.forEach((t) => {
      const block = el("div", "t-turn " + t.role);
      if (t.role !== "note") block.appendChild(el("span", "t-who", t.role === "caller" ? "Caller" : "CallCatch"));
      const body = el("div", "t-text");
      appendRich(body, t.text, quote);
      block.appendChild(body);
      list.appendChild(block);
    });
    container.appendChild(list);
  }

  // Display-only. Stored hangup text is left as-is; the share sheet still copies it.
  // Speaker prefixes are display labels. house / assistant / agent → Assistant,
  // caller → Caller. The sentence after the colon is unchanged, so "his assistant"
  // stays as spoken. Saved transcripts that still say House: keep working.
  function mapSpeakerLine(line) {
    const m = /^([ \t]*)(house|assistant|agent|caller)[ \t]*:[ \t]*(.*)$/i.exec(line);
    if (!m) return line;
    const name = m[2].toLowerCase() === "caller" ? "Caller" : "Assistant";
    return m[3] ? `${m[1]}${name}: ${m[3]}` : `${m[1]}${name}:`;
  }

  function mapSpeakerText(text) {
    return String(text).split(/\r?\n/).map(mapSpeakerLine).join("\n");
  }

  function spokenDuration(raw) {
    const total = Math.floor(Number(raw));
    if (!Number.isFinite(total) || total < 0) return null;
    const minutes = Math.floor(total / 60);
    const seconds = total % 60;
    const parts = [];
    if (minutes > 0) parts.push(minutes === 1 ? "1 minute" : `${minutes} minutes`);
    if (seconds > 0 || minutes === 0) {
      parts.push(seconds === 1 ? "1 second" : `${seconds} seconds`);
    }
    return parts.join(" ");
  }

  function polishTranscript(text) {
    const lines = String(text).split(/\r?\n/);
    // The hangup "Source:" line names internal plumbing (and the old add-on), not the caller: drop it.
    return lines.filter((line) => !/^Source:\s*(twilio_house_voice|CallCatch)\s*$/i.test(line)).map((line) => {
      const dur = /^Duration_s:\s*([0-9.]+)\s*$/i.exec(line);
      if (dur) {
        const spoken = spokenDuration(dur[1]);
        if (spoken) return `Duration: ${spoken}`;
      }
      if (/^TRANSCRIPT:?\s*$/i.test(line)) return "Transcript";
      return mapSpeakerLine(line);
    }).join("\n");
  }

  // List preview only: strip the hangup header (masked number, Source, Duration, TRANSCRIPT)
  // so the 3 visible lines are what the caller said. Stored text is unchanged.
  function previewText(raw) {
    let t = String(raw || "").replace(/\s+/g, " ").trim();
    const head = /^(?:[•*·]{2,}\s*\d{2,4}|Source:\s*\S+|Duration(?:_s)?:\s*(?:[0-9.]+(?:\s*(?:minutes?|seconds?|s))?\s*)+|TRANSCRIPT:?)\s*/i;
    let prev;
    do { prev = t; t = t.replace(head, ""); } while (t !== prev && t);
    return t;
  }

  function fmt(sec) {
    sec = Math.max(0, Math.floor(sec || 0));
    const m = Math.floor(sec / 60);
    const s = sec % 60;
    return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
  }

  async function api(path, opts) {
    const r = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(opts && opts.headers) },
      ...opts,
    });
    let body = null;
    try { body = await r.json(); } catch (_) { body = null; }
    if (!r.ok) throw new Error((body && body.error) || `HTTP ${r.status}`);
    return body;
  }

  // STIR/SHAKEN is shown as a signal. It never blocks or hides a message.
  function stirLabel(stir) {
    if (!stir || !stir.status || stir.status === "absent") return "";
    if (stir.status === "passed") return `Caller ID verified by carrier (${stir.level || "?"})`;
    if (stir.status === "failed") return "Caller ID failed carrier verification";
    return "Caller ID not verified";
  }

  function showToast(text, undo) {
    clearTimeout(toastTimer);
    toastUndo = undo || null;
    $("toast-text").textContent = text;
    $("toast-undo").classList.toggle("hidden", !undo);
    $("toast").classList.remove("hidden");
    toastTimer = setTimeout(() => { $("toast").classList.add("hidden"); toastUndo = null; }, 10000);
  }

  async function trustAdd(list, number) {
    return api("api/trust/add", { method: "POST", body: JSON.stringify({ list, number }) });
  }

  async function trustRemove(list, number) {
    return api("api/trust/remove", { method: "POST", body: JSON.stringify({ list, number }) });
  }

  // Add, then offer an undo that restores whatever list the number was on.
  async function trustAddWithUndo(list, number, label) {
    const res = await trustAdd(list, number);
    const entry = (res && res.entry && res.entry.number) || number;
    const previous = res && res.previous;
    showToast(`${label} ${entry}`, async () => {
      await trustRemove(list, entry);
      if (previous) await trustAdd(previous, entry);
      showToast(`Undone: ${entry}`);
      if (!viewNumbers.classList.contains("hidden")) await loadNumbers();
    });
    return res;
  }

  function renderNumbers(listName, rows) {
    const ul = $(`numbers-${listName}`);
    ul.innerHTML = "";
    if (!rows.length) {
      ul.innerHTML = `<li class="empty-row">None</li>`;
      return;
    }
    rows.forEach((row) => {
      const li = document.createElement("li");
      li.innerHTML = `<span>${esc(formatPhones(row.number))}${row.note ? ` <span class="dim tiny">${esc(row.note)}</span>` : ""}</span>
        <button type="button" class="linkish">Remove</button>`;
      li.querySelector("button").addEventListener("click", async () => {
        try {
          await trustRemove(listName, row.number);
          showToast(`Removed ${formatPhones(row.number)}`, async () => {
            await trustAdd(listName, row.number);
            await loadNumbers();
          });
          await loadNumbers();
        } catch (e) { showToast(e.message); }
      });
      ul.appendChild(li);
    });
  }

  async function loadNumbers() {
    try {
      const data = await api("api/trust");
      renderNumbers("block", data.block || []);
      renderNumbers("allow", data.allow || []);
      $("numbers-sub").textContent = `Allowed callers skip screening. Blocked callers are rejected before they ring.${data.blocked_calls ? ` ${data.blocked_calls} rejected since the last restart.` : ""}`;
    } catch (e) {
      $("numbers-sub").textContent = e.message === "trust-not-configured"
        ? "Set voice_trust_url and voice_trust_token in the CallCatch options to edit these lists."
        : `Error: ${e.message}`;
      renderNumbers("block", []);
      renderNumbers("allow", []);
    }
  }

  const CONTACT_STATE = {
    ok: "OK", disabled: "iCloud sync off", not_configured: "Apple ID or app password not set",
    auth: "iCloud rejected the sign-in", http: "iCloud error", network: "network error",
    parse: "unexpected iCloud reply", no_addressbook: "no address book found",
    empty: "no numbers found; directory unchanged", write: "could not write caller_names.json",
    too_large: "file too large", bad_upload: "not a .vcf file",
  };

  function contactsLine(d) {
    const when = d.last_success ? new Date(d.last_success * 1000).toLocaleString() : "never";
    const src = d.source === "upload" ? "upload" : d.source === "icloud" ? "iCloud" : "";
    const state = CONTACT_STATE[d.state] || d.state || "";
    return `Last sync: ${when}${src ? ` (${src})` : ""} · ${d.numbers || 0} numbers from ${d.contacts || 0} contacts · ${d.directory_entries || 0} in directory · Status: ${state}`;
  }

  async function loadContacts() {
    try {
      const d = await api("api/contacts/status");
      $("contacts-status").textContent = contactsLine(d);
      $("btn-contacts-sync").disabled = !(d.enabled && d.configured);
    } catch (e) {
      $("contacts-status").textContent = `Contacts: ${e.message}`;
    }
  }

  $("btn-contacts-sync").addEventListener("click", async () => {
    $("contacts-status").textContent = "Syncing…";
    try { await api("api/contacts/sync", { method: "POST", body: "{}" }); } catch (_) { /* status shows reason */ }
    loadContacts();
  });

  const shell = $("app");

  function showNumbers() {
    shell.classList.add("numbers-open");
    shell.classList.remove("has-detail");
    viewList.classList.add("hidden");
    viewDetail.classList.add("hidden");
    viewNumbers.classList.remove("hidden");
    loadNumbers();
    loadContacts();
  }

  function phoneSvg() {
    return `<svg viewBox="0 0 24 24" width="18" height="18" aria-hidden="true"><path fill="currentColor" d="M6.6 10.8c1.4 2.8 3.8 5.1 6.6 6.6l2.2-2.2c.3-.3.7-.4 1.1-.2 1.2.4 2.5.6 3.8.6.6 0 1 .4 1 1V20c0 .6-.4 1-1 1C10.6 21 3 13.4 3 4c0-.6.4-1 1-1h3.5c.6 0 1 .4 1 1 0 1.3.2 2.6.6 3.8.1.4 0 .8-.3 1.1L6.6 10.8z"/></svg>`;
  }

  const URGENCY_LABEL = { urgent: "Urgent", low: "Low", normal: "Normal" };
  function urgencyPill(s) {
    const u = s && URGENCY_LABEL[s.urgency] ? s.urgency : "";
    return u && u !== "normal" ? `<span class="urgency-pill ${u}">${URGENCY_LABEL[u]}</span>` : "";
  }

  function quoteOf(span) {
    return span && span.quote ? String(span.quote) : "";
  }

  function bindQuote(button, quote) {
    const text = String(quote || "");
    button.classList.toggle("hidden", !text);
    button.onclick = () => highlightQuote(text);
  }

  function highlightQuote(quote) {
    const box = $("d-transcript");
    const text = String(quote || "");
    if (!text || !box) return;
    renderTranscript(box, box.dataset.plain || "", text);
    const mark = box.querySelector("mark");
    if (mark && mark.scrollIntoView) mark.scrollIntoView({ block: "nearest" });
  }

  function renderSummary(v) {
    const box = $("d-summary");
    const card = v.card || {};
    const has = card.who || card.wants || card.callback || card.heard_quote || card.medical;
    if (!has) { box.classList.add("hidden"); return; }
    box.classList.remove("hidden");
    const u = card.urgency_quote && URGENCY_LABEL[card.urgency] ? card.urgency : "normal";
    const pill = $("s-urgency");
    pill.textContent = u === "normal" ? "" : URGENCY_LABEL[u];
    pill.className = `urgency-pill ${u}${u === "normal" ? " hidden" : ""}`;
    $("s-name").textContent = formatPhones(card.who || "");
    $("s-name-from").textContent = card.who ? (card.who_provenance || "") : "";
    $("s-reason").textContent = formatPhones(card.wants || "");
    const cb = $("s-callback");
    cb.textContent = card.callback ? formatPhones(card.callback_display || card.callback) : "";
    cb.classList.toggle("dim", !card.callback);
    const spokenPhone = $("s-callback-phone");
    const spoken = String(card.callback || "").replace(/\D/g, "");
    const callerDigits = String(v.caller_digits || "").replace(/\D/g, "");
    const sameNumber = spoken && callerDigits && spoken.slice(-10) === callerDigits.slice(-10);
    const tel = spoken
      ? (spoken.length === 11 ? `tel:+${spoken}` : (spoken.length === 10 ? `tel:+1${spoken}` : ""))
      : "";
    if (tel && !sameNumber) {
      spokenPhone.href = tel;
      spokenPhone.classList.remove("hidden");
    } else {
      spokenPhone.classList.add("hidden");
      spokenPhone.removeAttribute("href");
    }
    $("s-heard").textContent = card.heard_quote ? `“${formatPhones(card.heard_quote)}”` : "";
    bindQuote($("s-name-quote"), quoteOf(card.who_quote));
    bindQuote($("s-reason-quote"), quoteOf(card.wants_quote));
    bindQuote($("s-callback-quote"), quoteOf(card.callback_quote));
    bindQuote($("s-heard-quote"), card.heard_quote || "");
    $("s-note").textContent = card.medical ? "Check transcript" : formatPhones(card.note || "");
  }

  const FOLLOWUP_LABEL = {
    needs_callback: "Needs callback",
    queued: "Queued",
    draft_ready: "Draft ready",
    approved: "Approved",
    in_progress: "In progress",
    returned: "Returned",
    no_answer: "No answer",
    failed: "Failed",
    cancelled: "Cancelled",
    snoozed: "Snoozed",
    spam: "Spam",
    done: "Done",
    fyi: "FYI",
  };

  function needsBadge(v) {
    return v.followup_state === "needs_callback" && !v.alert_silent;
  }

  // 0.9.0 triage buckets come from the server (v.triage). Older payloads fall back here.
  const TRIAGE_WAITING = ["queued", "draft_ready", "approved", "in_progress", "no_answer", "snoozed"];
  const TRIAGE_HANDLED = ["seen", "fyi", "done", "returned", "cancelled"];
  function triageOf(v) {
    if (v.triage) return v.triage;
    const st = v.followup_state || "";
    if (st === "spam" || v.trust_verdict === "blocked") return "spam";
    if (TRIAGE_WAITING.includes(st)) return "waiting";
    if (TRIAGE_HANDLED.includes(st) || v.alert_silent) return "handled";
    return "action";
  }

  function passesFilter(v) {
    if (listFilter === "all") return true;
    return triageOf(v) === listFilter;
  }

  const EMPTY_TEXT = {
    action: "All caught up. Nothing needs you.",
    waiting: "No callbacks in flight",
    handled: "Nothing handled yet",
    spam: "No spam",
    older: "No older calls waiting",
    all: "No Recents",
  };

  function plural(n, one, many) { return n + " " + (n === 1 ? one : many); }

  function renderCounts() {
    const counts = { action: 0, waiting: 0, handled: 0, spam: 0, older: 0, all: items.length };
    items.forEach((v) => { const t = triageOf(v); if (t in counts) counts[t] += 1; });
    document.querySelectorAll("#filters .chip-count").forEach((n) => {
      const c = counts[n.dataset.count] || 0;
      n.textContent = c ? String(c) : "";
      n.classList.toggle("hidden", !c);
    });
    return counts;
  }

  function setHealth(state, text) {
    $("health").dataset.state = state;
    $("health-text").textContent = text;
  }

  async function loadHealth(force) {
    const now = Date.now();
    if (!force && now - lastDiagAt < 60000) return;
    lastDiagAt = now;
    try {
      const d = await api("api/diag");
      const ag = (d && d.agent) || {};
      const problems = [];
      if (ag.configured && ag.capture_on === false) problems.push("call capture off");
      if (ag.configured && ag.mail_ready === false) problems.push("email not ready");
      if (ag.configured && ag.push_ready === false) problems.push("push not ready");
      if (d && d.queue_depth > 5) problems.push(d.queue_depth + " jobs queued");
      if (!d || !d.ok) setHealth("bad", "CallCatch reports a problem");
      else if (problems.length) setHealth("warn", "Needs a look: " + problems.join(", "));
      else setHealth("ok", "Live · answering, transcribing and alerting");
    } catch (e) {
      setHealth("bad", "Status unavailable: " + e.message);
    }
  }

  function renderLastCall() {
    const first = items[0];
    $("health-last").textContent = first && first.timestamp_display ? "Last call " + first.timestamp_display : "";
  }

  function renderList() {
    listEl.innerHTML = "";
    const counts = renderCounts();
    renderLastCall();
    const needs = counts.action;
    const badge = $("followup-badge");
    badge.textContent = needs ? String(needs) : "";
    badge.classList.toggle("hidden", !needs);
    badge.setAttribute("aria-label", plural(needs, "needs action", "need action"));
    if (!items.length) {
      emptyEl.classList.remove("hidden");
      emptyEl.textContent = "No Recents";
      subEl.textContent = "No voicemails";
      return;
    }
    const visible = items.map((v, idx) => ({ v, idx })).filter((row) => passesFilter(row.v));
    if (!visible.length) {
      emptyEl.classList.remove("hidden");
      emptyEl.textContent = EMPTY_TEXT[listFilter] || "Nothing in this filter";
      subEl.textContent = plural(items.length, "message", "messages") + " · " + plural(counts.action, "needs you", "need you");
      return;
    }
    emptyEl.classList.add("hidden");
    subEl.textContent = listFilter === "action"
      ? plural(visible.length, "needs you", "need you") + " · " + items.length + " total"
      : visible.length + " shown · " + plural(counts.action, "needs you", "need you");

    visible.forEach(({ v, idx }) => {
      const li = document.createElement("li");
      li.className = "vm-row" + (v.heard ? "" : " unheard") + (current && current.voicemail_id === v.voicemail_id ? " active" : "");
      li.dataset.index = String(idx);
      const avatarClass = v.business ? "avatar square" : "avatar";
      const left = editMode
        ? `<input type="checkbox" class="edit-check" data-id="${esc(v.voicemail_id)}" ${selected.has(v.voicemail_id) ? "checked" : ""} aria-label="Select" />`
        : `<div class="${avatarClass}" aria-hidden="true"><svg viewBox="0 0 24 24" width="22" height="22"><path fill="currentColor" d="M12 12a5 5 0 1 0-5-5 5 5 0 0 0 5 5zm0 2c-4.4 0-8 2-8 4.5V21h16v-2.5C20 14 16.4 14 12 14z"/></svg></div>`;
      // 0.9.10: rows in Older (dated before the fixed cutoff) no longer show a green
      // "Needs callback"; it reads as if they still need attention.
      const stale = triageOf(v) === "older" && (v.followup_state || "needs_callback") === "needs_callback"
        && v.callback_status !== "pending";
      const cbLabel = stale ? "" : FOLLOWUP_LABEL[v.followup_state]
        || (v.callback_status === "pending" ? "Callback requested"
        : v.callback_status === "returned" ? "Returned"
        : v.callback_status === "failed" ? "Failed"
        : "");
      const cb = v.tel && !editMode
        ? `<button type="button" class="cb-btn${v.callback_status === "pending" ? " pending" : ""}" title="Call back" aria-label="Call back">${phoneSvg()}</button>`
        : `<span></span>`;
      // 0.5.5: server-masked preview only; never the raw snippet (a number would show in full).
      const preview = formatPhones((v.summary && v.summary.reason) || previewText(v.preview || "") || "No transcript");
      const title = formatPhones((v.card && v.card.who) || v.caller_title);
      const meta = [v.date_display, v.duration_sec ? fmt(v.duration_sec) : ""].filter(Boolean).map(esc).join(" · ");
      li.innerHTML = `
        ${left}
        <div class="main">
          <div class="top">
            <div class="name">${v.heard ? "" : '<span class="dot-unheard"></span>'}${esc(title)}</div>
            ${urgencyPill(v.summary)}
          </div>
          <div class="meta">${meta}</div>
          <div class="snippet">${esc(preview)}</div>
          ${cbLabel ? `<div class="cb-state">${esc(cbLabel)}</div>` : ""}
        </div>
        ${cb}`;
      const cbBtn = li.querySelector(".cb-btn");
      if (cbBtn) cbBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        requestCallback(v);
      });
      li.addEventListener("click", (ev) => {
        if (editMode) {
          const id = v.voicemail_id;
          if (selected.has(id)) selected.delete(id); else selected.add(id);
          renderList();
          return;
        }
        openDetail(idx);
      });
      bindSwipe(li, v);
      listEl.appendChild(li);
    });
  }

  function showList() {
    current = null;
    shell.classList.remove("has-detail", "numbers-open");
    renderList();
    viewNumbers.classList.add("hidden");
    audio.pause();
    audio.removeAttribute("src");
    viewDetail.classList.add("hidden");
    viewList.classList.remove("hidden");
  }

  function openDetail(idx) {
    const v = items[idx];
    if (!v) return;
    current = v;
    shell.classList.add("has-detail");
    shell.classList.remove("numbers-open");
    viewNumbers.classList.add("hidden");
    viewList.classList.add("hidden");
    viewDetail.classList.remove("hidden");
    listEl.querySelectorAll(".vm-row").forEach((row) => {
      row.classList.toggle("active", row.dataset.index === String(idx));
    });

    $("d-when").textContent = formatPhones(`${v.caller_title === v.caller_pretty ? ((v.summary && v.summary.name) || "Unknown") : v.caller_title} — ${v.timestamp_display || v.date_display}`);
    const num = $("d-number");
    const numText = formatPhones(v.caller_pretty || v.caller_title).trim();
    num.textContent = numText;
    // 0.9.10: legacy calls with no number showed an empty pill; hide it.
    num.classList.toggle("hidden", !/\d/.test(numText));
    const stirEl = $("d-stir");
    const stirText = stirLabel(v.stir);
    stirEl.textContent = stirText;
    stirEl.className = `stir-badge ${(v.stir && v.stir.status) || ""}${stirText ? "" : " hidden"}`;
    $("btn-allow").classList.toggle("hidden", !v.caller_digits);
    renderCallback(v);
    renderSummary(v);
    const recording = $("d-recording");
    if (v.recording_verbatim) {
      recording.textContent = "Verbatim carrier recording";
      recording.classList.remove("hidden");
    } else {
      recording.textContent = "";
      recording.classList.add("hidden");
    }
    const plain = polishTranscript(v.transcript || v.snippet || "No transcript");
    const transcriptEl = $("d-transcript");
    transcriptEl.dataset.plain = plain;
    renderTranscript(transcriptEl, plain, "");
    $("draft-sheet").classList.add("hidden");

    // Contacts suggest: pick first linked phone in transcript that differs from caller
    const matches = phoneSegments(v.transcript || "").filter((s) => s.digits).map((s) => s.digits);
    const suggest = $("suggest");
    if (matches.length) {
      const pick = matches.find((m) => m !== String(v.caller_digits || "").replace(/\D/g, "").slice(-10)) || matches[0];
      $("suggest-name").textContent = "Suggested";
      $("suggest-num").textContent = prettyUs(pick);
      suggest.classList.remove("hidden");
    } else {
      suggest.classList.add("hidden");
    }

    // Audio
    $("t-cur").textContent = "00:00";
    $("t-rem").textContent = v.duration_sec ? `-${fmt(v.duration_sec)}` : "-00:00";
    scrubber.value = 0;
    const hint = $("audio-hint");
    if (v.has_audio && v.call_id) {
      audio.src = `api/audio/${encodeURIComponent(v.call_id)}`;
      hint.textContent = mediaPlayer
        ? "Scrubber plays here. Speaker sends to the configured media player."
        : "Plays here.";
    } else {
      audio.removeAttribute("src");
      hint.textContent = mediaPlayer
        ? "No recording yet."
        : "No recording yet. Playback stays in this app.";
    }
    setPlaying(false);

    // mark heard (best-effort)
    if (!v.heard) {
      api("api/mark_heard", {
        method: "POST",
        body: JSON.stringify({ voicemail_id: v.voicemail_id, short_id: v.short_id || undefined }),
      }).then(() => { v.heard = true; }).catch(() => {});
    }
  }

  function setPlaying(on) {
    $("icon-play").classList.toggle("hidden", on);
    $("icon-pause").classList.toggle("hidden", !on);
  }

  function openFromHash() {
    const raw = (location.hash || "").replace(/^#/, "").trim();
    if (!raw) return false;
    const key = raw.toLowerCase();
    const idx = items.findIndex((v) =>
      [v.voicemail_id, v.agent_ref, v.short_id, v.call_id].some((x) => String(x || "").toLowerCase() === key)
    );
    if (idx < 0) return false;
    openDetail(idx);
    return true;
  }

  window.addEventListener("hashchange", () => {
    if (!openFromHash() && location.hash) showList();
  });

  async function refresh() {
    try {
      loadHealth(false);
      const data = await api("api/voicemails");
      items = data.voicemails || [];
      mediaPlayer = data.media_player || "";
      if (data.mock) subEl.dataset.mock = "1";
      renderList();
      if (current) {
        const again = items.find((x) => x.voicemail_id === current.voicemail_id);
        if (!again) showList();
        else { current = again; renderCallback(current); renderSummary(current); }
      } else {
        openFromHash();
      }
    } catch (e) {
      subEl.textContent = `Error: ${e.message}`;
    }
  }

  // Events
  function localTime(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "";
    return d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function stampCallback(v, body) {
    if (!v || !body) return;
    v.callback_status = body.callback_status || "";
    v.callback_requested_at = body.callback_requested_at || "";
    v.callback_status_at = body.callback_status_at || "";
    v.callback_note = body.callback_note || "";
    if (body.followup_state) v.followup_state = body.followup_state;
  }

  function bindSwipe(li, v) {
    let startX = null;
    li.addEventListener("pointerdown", (ev) => {
      if (editMode) return;
      startX = ev.clientX;
    });
    li.addEventListener("pointerup", (ev) => {
      if (startX == null || editMode) { startX = null; return; }
      const dx = ev.clientX - startX;
      startX = null;
      if (dx <= -72) setFollowup(v, "done");
      else if (dx >= 72) setFollowup(v, "spam");
    });
    li.addEventListener("pointercancel", () => { startX = null; });
  }

  function showDraft(v) {
    const draft = (v && v.draft) || { text: "", brief: "" };
    $("draft-text").textContent = draft.text || "";
    $("draft-brief").textContent = draft.brief || "";
    $("draft-note").textContent = "Queue only. CallCatch does not send this.";
    $("draft-sheet").classList.remove("hidden");
  }

  async function setFollowup(v, state, extra) {
    if (!v) return;
    try {
      const body = await api("api/followup", {
        method: "POST",
        body: JSON.stringify(Object.assign({ id: v.voicemail_id, state: state, actor: "bryson" }, extra || {})),
      });
      stampCallback(v, body);
      const row = items.find((x) => x.voicemail_id === v.voicemail_id);
      if (row && row !== v) stampCallback(row, body);
      renderList();
      if (current && current.voicemail_id === v.voicemail_id) {
        renderCallback(current);
        renderSummary(current);
      }
    } catch (e) {
      showToast(e.message === "not-found" ? "That voicemail is not in the inbox." : e.message);
    }
  }

  async function queueDraft(v) {
    if (!v) return;
    const pipeline = ["queued", "draft_ready", "approved", "in_progress", "no_answer"];
    if (!pipeline.includes(v.followup_state)) await requestCallback(v);
    if (v.followup_state === "queued") await setFollowup(v, "draft_ready");
    showDraft(v);
  }

  function doneTarget(v) {
    const st = (v && v.followup_state) || "";
    if (st === "queued" || st === "draft_ready" || st === "approved" || st === "in_progress") return "cancelled";
    return "done";
  }

  function renderCallback(v) {
    const status = (v && v.callback_status) || "";
    const pending = status === "pending";
    const canCall = !!(v && v.tel);
    const top = $("btn-call-top");
    top.classList.toggle("hidden", !canCall);
    top.classList.toggle("pending", pending);
    top.disabled = !canCall;
    const ask = $("btn-callback");
    ask.classList.toggle("hidden", pending || !canCall);
    ask.disabled = pending || !canCall;
    $("callback-actions").classList.toggle("hidden", !pending);
    const line = $("callback-line");
    const when = localTime(v && v.callback_status_at);
    if (status === "returned") line.textContent = when ? `Returned · ${when}` : "Returned";
    else if (status === "failed") line.textContent = when ? `Failed · ${when}` : "Failed";
    else if (pending) line.textContent = "Callback requested";
    else if (status === "cancelled") line.textContent = "Cancelled";
    else line.textContent = "";
    const open = $("btn-open-phone");
    if (canCall) { open.href = v.tel; open.classList.remove("hidden"); }
    else { open.classList.add("hidden"); open.removeAttribute("href"); }
  }

  async function requestCallback(v) {
    if (!v) return;
    try {
      const body = await api("api/request_callback", {
        method: "POST",
        body: JSON.stringify({ voicemail_id: v.voicemail_id }),
      });
      stampCallback(v, body);
      const row = items.find((x) => x.voicemail_id === v.voicemail_id);
      if (row && row !== v) stampCallback(row, body);
      showToast(body.idempotent ? "Callback already requested" : "Callback requested");
      renderList();
      if (current && current.voicemail_id === v.voicemail_id) renderCallback(current);
    } catch (e) {
      showToast(e.message === "not-found" ? "That voicemail is not in the inbox." : e.message);
    }
  }

  async function setCallbackStatus(v, status) {
    if (!v) return;
    try {
      const body = await api("api/callback_status", {
        method: "POST",
        body: JSON.stringify({ voicemail_id: v.voicemail_id, status }),
      });
      stampCallback(v, body);
      const row = items.find((x) => x.voicemail_id === v.voicemail_id);
      if (row && row !== v) stampCallback(row, body);
      renderList();
      if (current && current.voicemail_id === v.voicemail_id) renderCallback(current);
    } catch (e) {
      showToast(e.message === "not-found" ? "That voicemail is not in the inbox." : e.message);
    }
  }

  $("btn-back").addEventListener("click", showList);
  $("btn-call-top").addEventListener("click", () => requestCallback(current));
  $("btn-callback").addEventListener("click", () => requestCallback(current));
  $("btn-callback-returned").addEventListener("click", () => setCallbackStatus(current, "returned"));
  $("btn-callback-cancel").addEventListener("click", () => setCallbackStatus(current, "cancelled"));
  $("filters").addEventListener("click", (ev) => {
    const btn = ev.target.closest("button[data-filter]");
    if (!btn) return;
    listFilter = btn.dataset.filter || "all";
    $("filters").querySelectorAll("button").forEach((el) => {
      el.setAttribute("aria-pressed", el === btn ? "true" : "false");
    });
    renderList();
  });
  $("btn-draft").addEventListener("click", () => showDraft(current));
  $("btn-draft-copy").addEventListener("click", async () => {
    const text = [$("draft-text").textContent, $("draft-brief").textContent].filter(Boolean).join("\n\n");
    try { await navigator.clipboard.writeText(text); showToast("Draft copied"); }
    catch (_) { showToast("Could not copy the draft"); }
  });
  $("btn-draft-queue").addEventListener("click", () => queueDraft(current));
  $("btn-done").addEventListener("click", () => setFollowup(current, doneTarget(current)));
  $("btn-snooze").addEventListener("click", () => {
    const until = new Date(Date.now() + 4 * 60 * 60 * 1000).toISOString();
    setFollowup(current, "snoozed", { snooze_until: until });
  });
  $("btn-edit").addEventListener("click", () => {
    editMode = !editMode;
    selected.clear();
    $("btn-edit").setAttribute("aria-pressed", editMode ? "true" : "false");
    $("btn-edit").textContent = editMode ? "Done" : "Edit";
    renderList();
  });

  $("btn-clear-all").addEventListener("click", async () => {
    if (!confirm("Clear the entire voicemail Inbox?")) return;
    await api("api/clear_all", { method: "POST", body: "{}" });
    showList();
    await refresh();
  });

  $("btn-play").addEventListener("click", async () => {
    if (!audio.src) {
      // No in-app file yet; ask the configured speaker if one is set.
      if (current && current.call_id) {
        try {
          await api("api/play", { method: "POST", body: JSON.stringify({ call_id: current.call_id }) });
          $("audio-hint").textContent = "Sent play to the configured speaker.";
        } catch (e) {
          $("audio-hint").textContent = e.message;
        }
      }
      return;
    }
    if (audio.paused) { await audio.play(); setPlaying(true); }
    else { audio.pause(); setPlaying(false); }
  });

  $("btn-back15").addEventListener("click", () => {
    if (!audio.src) return;
    audio.currentTime = Math.max(0, audio.currentTime - 15);
  });

  $("btn-speaker").addEventListener("click", async () => {
    if (!current || !current.call_id) {
      $("audio-hint").textContent = "No call_id for speaker play.";
      return;
    }
    try {
      await api("api/play", { method: "POST", body: JSON.stringify({ call_id: current.call_id }) });
      $("audio-hint").textContent = "Playing on the configured speaker…";
    } catch (e) {
      $("audio-hint").textContent = e.message;
    }
  });

  $("btn-trash").addEventListener("click", async () => {
    if (!current) return;
    if (!confirm("Delete this voicemail?")) return;
    await api("api/clear_one", {
      method: "POST",
      body: JSON.stringify({ voicemail_id: current.voicemail_id }),
    });
    showList();
    await refresh();
  });

  $("btn-share").addEventListener("click", async () => {
    if (!current) return;
    const text = `${current.caller_title}\n${current.caller_pretty}\n\n${current.transcript || current.snippet || ""}`;
    try {
      if (navigator.share) await navigator.share({ title: "CallCatch", text });
      else {
        await navigator.clipboard.writeText(text);
        $("audio-hint").textContent = "Transcript copied.";
      }
    } catch (_) {}
  });

  $("btn-add-contact").addEventListener("click", async () => {
    if (!current) return;
    const line = `${current.caller_title}\t${current.caller_pretty}`;
    try { await navigator.clipboard.writeText(line); } catch (_) {}
    if (current.tel) location.href = current.tel;
    $("audio-hint").textContent = "Number copied — add in Phone/Contacts.";
  });

  $("btn-suggest-add").addEventListener("click", () => $("btn-add-contact").click());

  // Report Spam blocks the number (future calls are rejected by CallCatch Voice).
  // The voicemail itself stays, so Undo is a true undo. Trash still deletes it.
  $("btn-spam").addEventListener("click", async () => {
    if (!current) return;
    const number = current.caller_pretty || current.caller_digits;
    if (!current.caller_digits) { $("audio-hint").textContent = "No caller number to block."; return; }
    if (!confirm(`Block ${number}? Future calls from this number will be rejected before they ring.`)) return;
    try {
      await trustAddWithUndo("block", current.caller_digits, "Blocked");
    } catch (e) {
      $("audio-hint").textContent = e.message === "trust-not-configured"
        ? "Blocking needs voice_trust_url and voice_trust_token in the CallCatch options."
        : `Could not block: ${e.message}`;
    }
  });

  $("btn-allow").addEventListener("click", async () => {
    if (!current || !current.caller_digits) return;
    try {
      await trustAddWithUndo("allow", current.caller_digits, "Always allowing");
    } catch (e) {
      $("audio-hint").textContent = `Could not allow: ${e.message}`;
    }
  });

  $("toast-undo").addEventListener("click", async () => {
    const fn = toastUndo;
    toastUndo = null;
    $("toast").classList.add("hidden");
    if (fn) {
      try { await fn(); } catch (e) { showToast(`Undo failed: ${e.message}`); }
    }
  });

  $("btn-numbers").addEventListener("click", showNumbers);
  $("btn-numbers-back").addEventListener("click", showList);
  $("numbers-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const number = $("numbers-input").value.trim();
    const list = $("numbers-list").value;
    if (!number) return;
    try {
      await trustAddWithUndo(list, number, list === "block" ? "Blocked" : "Allowed");
      $("numbers-input").value = "";
      await loadNumbers();
    } catch (e) { showToast(e.message); }
  });

  audio.addEventListener("timeupdate", () => {
    const d = audio.duration || current?.duration_sec || 0;
    const c = audio.currentTime || 0;
    $("t-cur").textContent = fmt(c);
    $("t-rem").textContent = d ? `-${fmt(Math.max(0, d - c))}` : "-00:00";
    if (d) scrubber.value = String((c / d) * 100);
  });
  audio.addEventListener("ended", () => setPlaying(false));
  audio.addEventListener("play", () => setPlaying(true));
  audio.addEventListener("pause", () => setPlaying(false));
  scrubber.addEventListener("input", () => {
    const d = audio.duration || current?.duration_sec || 0;
    if (!d || !audio.src) return;
    audio.currentTime = (Number(scrubber.value) / 100) * d;
  });

  refresh();
  pollTimer = setInterval(refresh, 15000);
})();
