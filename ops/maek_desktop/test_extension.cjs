const { test } = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const src = fs.readFileSync(path.join(__dirname, "extension/worker.js"), "utf8");
const url = "https://chatgpt.com/dots/1234567890123456";
function fixture(rows = []) {
  const nop = { addListener() {} };
  const button = { innerText: "@pilot", checkVisibility: () => true };
  const editor = { innerText: "", focus() {}, checkVisibility: () => true };
  const send = { disabled: true, count: 0, checkVisibility: () => true, click() { this.count++; } };
  const context = vm.createContext({
    chrome: { action: { onClicked: nop }, tabs: { onRemoved: nop, onUpdated: nop } },
    location: new URL(url), TextEncoder,
    document: {
      querySelectorAll: (query) => query.startsWith("article") ? rows : [button],
      querySelector: (query) => query.startsWith("button") ? send : editor,
      execCommand: (_, __, text) => { editor.innerText = text; send.disabled = false; return true; },
    },
  });
  vm.runInContext(src, context);
  return { editor, send, run: (operation, fields = {}) =>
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
  assert.throws(() => f.run("pair", { handle: "@someone-else" }));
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
