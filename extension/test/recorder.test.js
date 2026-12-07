// node --test   (no VS Code needed: a fake vscode object drives the recorder)
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const { createRecorder, globToRegExp } = require("../recorder.js");

function fakeDoc(fsPath, text, scheme = "file") {
  return {
    uri: { scheme, fsPath },
    languageId: "typescript",
    text,
    getText() { return this.text; },
    offsetAt(pos) { return pos; }, // positions are plain offsets in this fake
  };
}

function setup(docs = [], opts = {}) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fel-"));
  let t = 1000;
  const vscode = { version: "test", workspace: { textDocuments: docs } };
  const rec = createRecorder(vscode, { outputDirectory: dir, exclude: [".env", "*.pem"], now: () => (t += 10), ...opts });
  const read = () => fs.readFileSync(rec.file, "utf8").trim().split("\n").map(JSON.parse);
  return { rec, read, dir, vscode };
}

test("logs open text, edits, cursor and undo", () => {
  const a = fakeDoc("/p/src/a.ts", "abc");
  const { rec, read } = setup([a]);
  a.text = "aXbc";
  rec.onChange({ document: a, contentChanges: [{ rangeOffset: 1, rangeLength: 0, text: "X" }] });
  rec.onSelection({ textEditor: { document: a }, selections: [{ start: 2, end: 2 }] });
  rec.onChange({ document: a, reason: 1, contentChanges: [{ rangeOffset: 1, rangeLength: 1, text: "" }] });
  rec.dispose();
  const ev = read();
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "change", "cursor", "change"]);
  assert.strictEqual(ev[1].text, "abc");
  assert.deepStrictEqual(ev[2].changes, [{ offset: 1, length: 0, text: "X" }]);
  assert.strictEqual(ev[2].reason, null);
  assert.strictEqual(ev[4].reason, "undo");
  assert.deepStrictEqual([ev[3].offset, ev[3].length], [2, 0]);
  assert.ok(ev.every((e, i) => i === 0 || e.t > ev[i - 1].t));
});

test("skips excluded, non-file and too-big documents", () => {
  const env = fakeDoc("/p/.env", "SECRET=1");
  const pem = fakeDoc("/p/k.PEM", "x");
  const out = fakeDoc("extension-output-x", "log", "output");
  const big = fakeDoc("/p/big.ts", "x".repeat(50));
  const { rec, read } = setup([env, pem, out, big], { maxFileBytes: 10 });
  rec.onChange({ document: env, contentChanges: [{ rangeOffset: 0, rangeLength: 0, text: "A" }] });
  rec.onChange({ document: big, contentChanges: [{ rangeOffset: 0, rangeLength: 0, text: "A" }] });
  rec.dispose();
  assert.deepStrictEqual(read().map((e) => e.type), ["session"]);
});

test("first edit to an unseen file logs its text after the edit", () => {
  const { rec, read } = setup([]);
  const b = fakeDoc("/p/b.ts", "hello!");
  rec.onChange({ document: b, contentChanges: [{ rangeOffset: 5, rangeLength: 0, text: "!" }] });
  rec.onChange({ document: b, contentChanges: [{ rangeOffset: 0, rangeLength: 0, text: "> " }] });
  rec.dispose();
  const ev = read();
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "change"]);
  assert.strictEqual(ev[1].text, "hello!");
});

test("pause drops edits and resume resends full text", () => {
  const a = fakeDoc("/p/a.ts", "abc");
  const { rec, read, vscode } = setup([a]);
  rec.setPaused(true);
  a.text = "abcd";
  rec.onChange({ document: a, contentChanges: [{ rangeOffset: 3, rangeLength: 0, text: "d" }] });
  rec.setPaused(false);
  rec.dispose();
  const ev = read();
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "pause", "resume", "open"]);
  assert.strictEqual(ev[4].text, "abcd");
});

test("close then reopen logs the text again", () => {
  const a = fakeDoc("/p/a.ts", "abc");
  const { rec, read } = setup([a]);
  rec.onClose(a);
  a.text = "changed on disk";
  rec.onOpen(a);
  rec.dispose();
  const ev = read();
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "close", "open"]);
  assert.strictEqual(ev[3].text, "changed on disk");
});

test("glob patterns", () => {
  assert.ok(globToRegExp(".env.*").test(".env.local"));
  assert.ok(globToRegExp("*secret*").test("MySecrets.json"));
  assert.ok(!globToRegExp(".env").test("env.ts"));
});

test("log file is private to the user", { skip: process.platform === "win32" }, () => {
  const { rec } = setup([]);
  rec.dispose();
  assert.strictEqual(fs.statSync(rec.file).mode & 0o777, 0o600);
});

test("suggest and accept events, with chunks once and repeated request parts left out", () => {
  const a = fakeDoc("/p/a.ts", "function f() {\n  ret\n}\n");
  const { rec, read } = setup([a]);
  const chunk = { text: "const x = 1;\n", time: 1, filename: "/p/b.ts" };
  const req = (prompt) => ({ input_prefix: "function f() {\n", input_suffix: "\n}\n", prompt, n_indent: 2, input_extra: [chunk] });
  rec.onSuggest({ id: "1", doc: a, offset: 20, cached: false, request: req("  ret"), completions: ["urn 1;"], shown: ["urn 1;"] });
  rec.onSuggest({ id: "2", doc: a, offset: 21, cached: true, request: req("  retu"), completions: ["rn 1;"], shown: ["rn 1;"] });
  rec.onAccept({ id: "2", doc: a, kind: "full", index: 0, text: "rn 1;" });
  rec.dispose();
  const ev = read();
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "chunk", "suggest", "suggest", "accept"]);
  assert.strictEqual(ev[0].version, 2);
  assert.strictEqual(ev[2].text, chunk.text);
  assert.strictEqual(ev[2].file, "/p/b.ts");
  assert.deepStrictEqual(ev[3].request, { input_prefix: "function f() {\n", input_suffix: "\n}\n", prompt: "  ret", n_indent: 2, extra: [ev[2].id] });
  assert.strictEqual(ev[3].same, undefined);
  assert.deepStrictEqual(ev[4].same, ["input_prefix", "input_suffix"]);
  assert.deepStrictEqual(ev[4].request, { prompt: "  retu", n_indent: 2, extra: [ev[2].id] });
  assert.strictEqual(ev[4].cached, true);
  assert.deepStrictEqual([ev[5].id, ev[5].kind, ev[5].index, ev[5].text], ["2", "full", 0, "rn 1;"]);
});

test("suggestions in excluded files are not recorded", () => {
  const env = fakeDoc("/p/.env", "A=");
  const { rec, read } = setup([env]);
  const request = { input_prefix: "", input_suffix: "\n", prompt: "A=", n_indent: 0, input_extra: [] };
  rec.onSuggest({ id: "1", doc: env, offset: 2, cached: false, request, completions: ["1"], shown: ["1"] });
  rec.onAccept({ id: "1", doc: env, kind: "full", index: 0, text: "1" });
  rec.dispose();
  assert.deepStrictEqual(read().map((e) => e.type), ["session"]);
});
