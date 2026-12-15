#!/usr/bin/env node
"use strict";
// 0.8.13: Summary card, speaker turns, US phone display, DOM-only rendering. Fake data only.

const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const appJs = fs.readFileSync(path.join(root, "rootfs/app/static/app.js"), "utf8");
const css = fs.readFileSync(path.join(root, "rootfs/app/static/style.css"), "utf8");

function extractFunction(name) {
  const re = new RegExp("function " + name + "\\s*\\([^)]*\\)\\s*\\{");
  const m = re.exec(appJs);
  if (!m) throw new Error("missing function " + name);
  let i = m.index + m[0].length;
  let depth = 1;
  while (i < appJs.length && depth > 0) {
    const c = appJs[i];
    if (c === "'" || c === '"' || c === "`") {
      const q = c;
      i++;
      while (i < appJs.length && appJs[i] !== q) {
        if (appJs[i] === "\\") i++;
        i++;
      }
    } else if (c === "{") depth++;
    else if (c === "}") depth--;
    i++;
  }
  return appJs.slice(m.index, i);
}
function extractConst(name) {
  const m = new RegExp("^  const " + name + " = .*;$", "m").exec(appJs);
  if (!m) throw new Error("missing const " + name);
  return m[0];
}

// Minimal DOM: enough to prove what the renderer builds and that no markup is parsed.
class FakeNode {
  constructor(tag) { this.tag = tag; this.children = []; this.className = ""; this.attrs = {}; this._text = ""; }
  set textContent(v) { this._text = String(v); this.children = []; }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(""); }
  set href(v) { this.attrs.href = v; }
  get href() { return this.attrs.href; }
  set innerHTML(_v) { throw new Error("innerHTML must never be used for transcript text"); }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); return c; }
  get firstChild() { return this.children[0] || null; }
  findAll(pred, out = []) { if (pred(this)) out.push(this); this.children.forEach((c) => c.findAll && c.findAll(pred, out)); return out; }
}
class FakeText { constructor(t) { this.text = t; } get textContent() { return this.text; } }
const fakeDocument = {
  createElement: (tag) => new FakeNode(tag),
  createTextNode: (t) => new FakeText(String(t)),
};

const api = new Function(
  "document",
  ["PHONE_RE", "NANP_RE", "SPEAKER_RE", "META_RE", "NUMBER_ONLY_RE"].map(extractConst).join("\n") + "\n" +
    ["phoneSegments", "prettyUs", "formatPhones", "appendPhoneText", "appendRich", "parseTranscript", "el", "renderTranscript"]
      .map(extractFunction).join("\n") +
    "\nreturn { phoneSegments, formatPhones, appendPhoneText, parseTranscript, renderTranscript };"
)(fakeDocument);

const failures = [];
function eq(actual, expected, label) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) failures.push(label + "\n  got:  " + a + "\n  want: " + e);
}

// ---- phone formatting: every written / spoken form becomes (XXX) XXX-XXXX ----
const want = "(443) 555-0142";
for (const form of [
  "443-555-0142", "443.555.0142", "+14435550142", "1-443-555-0142", "4435550142",
  "(443) 555-0142", "443 555 0142", "+1 443 555 0142", "+1 (443) 555-0142", "1 (443) 555-0142", "14435550142",
  "4 4 3 5 5 5 0 1 4 2", "1 4 4 3 5 5 5 0 1 4 2", "4, 4, 3, 5, 5, 5, 0, 1, 4, 2", "4-4-3-5-5-5-0-1-4-2",
]) {
  eq(api.formatPhones(form), want, "form " + form);
  eq(api.formatPhones("Call me at " + form + " tonight."), "Call me at " + want + " tonight.", "sentence " + form);
}
eq(api.formatPhones("+12085550143"), "(208) 555-0143", "Bryson example +12085550143");
eq(api.formatPhones("Call 443-555-0142 or 208.555.0143."), "Call (443) 555-0142 or (208) 555-0143.", "two numbers");
eq(api.formatPhones("443-555-0142, 208-555-0143"), "(443) 555-0142, (208) 555-0143", "comma separated numbers");
eq(api.formatPhones("My number is 4 4 3 5 5 5 0 1 4 2 thanks"), "My number is (443) 555-0142 thanks", "spoken inside speech");
eq(api.formatPhones("(555) 555-0100"), "(555) 555-0100", "already formatted");

// ---- false positives are never touched ----
for (const keep of [
  "CC-MVRP3", "ref CC-MVRP3 at 10 AM", "Meet at 4:30", "at 10 AM on 12/12/2026", "2026-12-12", "2026-12-12 14:30:05",
  "Order 12345", "call 911", "extension 1234", "1 2 3 4 5 6 7 8 9 10", "0 4 4 3 4 2 1 5 9 9",
  "1234567890", "443-021-0142", "043-555-0142", "my card 4111 1111 1111 1111", "version 0.8.13", "$4435550142x",
  "1 4 4 3", "•••0142", "10 people, 4 cats, 3 dogs", "invoice 2026-1234-5678",
]) {
  eq(api.formatPhones(keep), keep, "unchanged " + keep);
}

// ---- segments carry validated digits only ----
const segs = api.phoneSegments("Reach me at +1 (443) 555-0142 now");
eq(segs.map((s) => s.digits || null), [null, "4435550142", null], "segment digits");
eq(segs.every((s) => !s.digits || /^[2-9]\d{2}[2-9]\d{2}\d{4}$/.test(s.digits)), true, "digits are NANP only");

// ---- Summary and speaker turns ----
const p1 = api.parseTranscript(
  "Summary: Caller wants a callback about the quote.\nDuration: 10 seconds\nTranscript\nAssistant: Hi, you've reached the house.\nCaller: Hi, it's Sam.\nCall me at 443-555-0142.\nAssistant: Got it."
);
eq(p1.summary, "Caller wants a callback about the quote.", "summary text");
eq(p1.meta, ["Duration: 10 seconds"], "meta");
eq(p1.turns.map((t) => t.role), ["assistant", "caller", "assistant"], "turn roles");
eq(p1.turns[1].text, "Hi, it's Sam.\nCall me at 443-555-0142.", "continuation line stays in the caller turn");
const p2 = api.parseTranscript("Summary: line one\nline two\nCaller: hello");
eq(p2.summary, "line one\nline two", "multi-line summary stops at the first speaker");
eq(p2.turns.length, 1, "one turn after summary");
const p3 = api.parseTranscript("Please call me back about the invoice");
eq(p3.turns, [{ role: "note", text: "Please call me back about the invoice" }], "unprefixed text is one note block");
eq(api.parseTranscript("").turns, [], "empty transcript");
const p4 = api.parseTranscript("Caller: +1 (443) 555-0142\nTranscript\nCaller: hi");
eq(p4.meta, ["Caller: +1 (443) 555-0142"], "hangup header Caller: number is meta, not a turn");
eq(p4.turns.map((t) => t.role), ["caller"], "real caller turn kept");
const p5 = api.parseTranscript("Caller: one\nCaller: two\nAssistant: three");
eq(p5.turns.map((t) => t.role + ":" + t.text), ["caller:one", "caller:two", "assistant:three"], "same speaker twice stays separate");
const p6 = api.parseTranscript("Caller: a\n\nstill caller\nAssistant: b");
eq(p6.turns[0].text, "a\n\nstill caller", "blank line and continuation stay in the turn");
const p7 = api.parseTranscript("Summary: Needs a call\nCaller: Summary: not a second card");
eq(p7.turns[0].text, "Summary: not a second card", "Summary: inside a turn stays in the turn");

// ---- DOM render: separate blocks, safe text, tel links ----
const box = new FakeNode("div");
api.renderTranscript(box, "Summary: Call 4 4 3 5 5 5 0 1 4 2 <b>back</b>\nTranscript\nAssistant: Hello\nCaller: <img src=x onerror=alert(1)> reach me 443-555-0142", "");
const classes = (n) => n.className.split(" ");
eq(box.findAll((n) => n.className === "t-summary").length, 1, "one summary card");
eq(box.findAll((n) => classes(n).includes("t-turn")).map((n) => n.className), ["t-turn assistant", "t-turn caller"], "turn blocks");
eq(box.findAll((n) => n.className === "t-who").map((n) => n.textContent), ["CallCatch", "Caller"], "speaker pills");
eq(box.findAll((n) => n.className === "t-pill").map((n) => n.textContent), ["Summary"], "summary pill");
const links = box.findAll((n) => n.tag === "a");
eq(links.map((a) => a.href), ["tel:+14435550142", "tel:+14435550142"], "tel links are digits only");
eq(links.map((a) => a.textContent), [want, want], "tel link text");
const allText = box.textContent;
eq(allText.includes("<img src=x onerror=alert(1)>"), true, "markup stays literal text");
eq(allText.includes("<b>back</b>"), true, "summary markup stays literal text");
eq(box.findAll((n) => n.tag === "img" || n.tag === "b" || n.tag === "script").length, 0, "no element created from transcript text");
eq(box.findAll((n) => n.tag === "section").length, 1, "summary is one section");

// Heard highlight marks the first match and keeps the phone link inside it
const box2 = new FakeNode("div");
api.renderTranscript(box2, "Assistant: Hi\nCaller: please call 443-555-0142 today", "please call 443-555-0142");
eq(box2.findAll((n) => n.tag === "mark").length, 1, "one heard mark");
// Re-render clears the old content
api.renderTranscript(box2, "Caller: second", "");
eq(box2.findAll((n) => classes(n).includes("t-turn")).length, 1, "re-render replaces old blocks");

// ---- source rules ----
const renderSrc = ["parseTranscript", "renderTranscript", "appendPhoneText", "appendRich", "el"].map(extractFunction).join("\n");
if (/innerHTML|insertAdjacentHTML|outerHTML|document\.write/.test(renderSrc)) failures.push("transcript renderers must not use innerHTML");
if (/\.innerHTML\s*=\s*linkPhones|linkPhones\(/.test(appJs)) failures.push("linkPhones (innerHTML) must be gone");
if (!/href = "tel:\+1" \+ s\.digits/.test(appJs)) failures.push("tel links must be built from validated digits");
for (const sel of [".t-summary", ".t-pill", ".t-turns", ".t-turn.caller", ".t-turn.assistant", ".t-who", ".t-text", ".t-meta"]) {
  if (!css.includes(sel)) failures.push("css missing " + sel);
}
if (!/\.t-turns \{[^}]*gap: 14px/.test(css)) failures.push("turn gap is 14px");
if (!/\.t-summary \{[^}]*background: var\(--raise\)[^}]*border: 1px solid var\(--line\)[^}]*border-radius: 16px/s.test(css)) failures.push("summary card style");
if (!/\.t-summary-body \{[^}]*background: #1c1c1c/.test(css)) failures.push("summary inner tile #1c1c1c");
if (/orange|amber/i.test(css)) failures.push("no orange or amber");
for (const used of ["formatPhones(v.caller_pretty", "formatPhones(card.callback_display", "formatPhones((v.card && v.card.who)"]) {
  if (!appJs.includes(used)) failures.push("phone display missing: " + used);
}

if (failures.length) {
  console.error(failures.join("\n\n"));
  process.exit(1);
}
console.log("ok transcript ui");
