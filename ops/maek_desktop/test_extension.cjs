const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const src = fs.readFileSync(path.join(__dirname, "extension/worker.js"), "utf8");
const url = "https://chatgpt.com/dots/1234567890123456";
function fixture(rows = [], address = url, { home = [], handle = "@pilot" } = {}) {
  const nop = { addListener() {} };
  const button = { innerText: handle, checkVisibility: () => true };
  const editor = { innerText: "", focus() {}, checkVisibility: () => true };
  const send = { disabled: true, count: 0, checkVisibility: () => true, click() { this.count++; } };
  const context = vm.createContext({
    chrome: { action: { onClicked: nop }, tabs: { onRemoved: nop, onUpdated: nop } },
    location: new URL(address), TextEncoder,
    document: {
      querySelectorAll(query) {
        if (query.startsWith("article")) return rows;
        if (query === '#app-shell-sidebar nav[aria-label="Home"] button[data-sidebar-destination^="builtin:orbit:"]') return home;
        if (query === '[role="dialog"] button') return handle ? [button] : [];
        throw new Error("Unexpected selector: " + query);
      },
      querySelector: (query) => query.startsWith("button") ? send : editor,
      execCommand: (_, __, text) => { editor.innerText = text; send.disabled = false; return true; },
    },
  });
  vm.runInContext(src, context);
  return { editor, send, enrolledAddress: context.enrolledAddress, run: (operation, fields = {}) =>
    context.dotOperation({ url, handle: "@pilot", operation, prompt: "question",
      marker: "MLAI-test", ...fields }) };
}
const row = (text, owner = false, dot = false) => ({
  dataset: { dotMessage: String(dot) }, classList: { contains: () => owner },
  querySelector: (s) => s === ".message-text" ? { innerText: text } : null,
});
test("only the pinned Dot can pair and only the unchanged draft can be submitted", () => {
  const f = fixture();
  assert.equal(f.run("pair"), true);
  assert.equal(f.run("pair", { handle: "@someone-else" }), false);
  assert.throws(() => f.run("pair", { url: url + "other" }));
  assert.equal(f.run("idle"), true);
  f.run("draft");
  assert.throws(() => f.run("draft"));
  f.editor.innerText = "owner draft";
  assert.throws(() => f.run("submit"));
  assert.equal(f.send.count, 0);
  f.editor.innerText = "question";
  f.run("submit");
  assert.equal(f.send.count, 1);
});
test("read correlates one Dot reply, stopping at intervening human messages", () => {
  const rows = [row("question", true), row("MLAI-test unrelated"), row("MLAI-test answer", false, true)];
  const f = fixture(rows);
  assert.equal(f.run("read").text, "answer");
  rows.splice(2, 0, row("different request", true));
  assert.equal(f.run("read").text, undefined);
});

test("the web-only link retains the exact enrolled conversation", () => {
  const web = fixture([], url + "?no_universal_links=1");
  assert.equal(web.enrolledAddress(url + "?no_universal_links=1"), url);
  assert.equal(web.run("pair"), true);
  assert.equal(web.run("idle"), true);
  assert.throws(() => web.run("pair", { url: url + "other" }));
  for (const suffix of ["?other=1", "?no_universal_links=1&room=other", "#other", "/more"]) {
    assert.equal(web.enrolledAddress(url + suffix), undefined);
    assert.throws(() => fixture([], url + suffix).run("pair"));
  }
});

test("the current Home entry must identify the enrolled conversation on every operation", () => {
  const destination = "builtin:orbit:" + new URL(url).pathname.slice("/dots/".length);
  const attrs = { "aria-current": "page", "data-sidebar-destination": destination,
    "data-initial-home-action": "destination:" + destination };
  const entry = { checkVisibility: () => true, getAttribute: (name) => attrs[name] };
  const home = [entry];
  const current = fixture([], url + "?no_universal_links=1", { home, handle: null });
  assert.equal(current.run("pair"), true);
  assert.equal(current.run("idle"), true);
  assert.equal(fixture([], url, { home, handle: "@other" }).run("pair"), false);
  home.push(entry);
  assert.equal(current.run("pair"), false);
  home.pop();
  for (const name of Object.keys(attrs)) {
    const saved = attrs[name];
    attrs[name] = "different";
    assert.equal(current.run("pair"), false);
    assert.throws(() => current.run("draft"));
    attrs[name] = saved;
  }
  entry.checkVisibility = () => false;
  assert.equal(current.run("pair"), false);
  assert.equal(fixture([], url, { handle: null }).run("pair"), false);
});
