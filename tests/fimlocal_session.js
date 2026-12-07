// Drives the real FIM Local completion provider and recorder (extension/) through
// a short session with a fake llama-server; used by test_fimdata.py.
//   node fimlocal_session.js <log-dir>
// 1. Tab accepts "return a + b;" on an indent-only line.
// 2. "return a * b;" is shown, you type "return a / b;" instead (cached suggestions on the way).
// 3. A two-line suggestion: Shift+Tab takes its first line, then you type a different second line.
"use strict";
const path = require("path");
const ext = path.join(__dirname, "..", "extension");
const { createRecorder } = require(path.join(ext, "recorder.js"));
const { createCompletion } = require(path.join(ext, "completion.js"));

class Position { constructor(l, c) { this.line = l; this.character = c; } }
class Range { constructor(a, b) { this.start = a; this.end = b; } }
class InlineCompletionItem { constructor(t, r) { this.insertText = t; this.range = r; } }

const doc = {
  text: "const s = '😀';\nfunction add(a, b) {\n  \n}\nfunction mul(a, b) {\n  \n}\nfunction sq(x) {\n  \n}\n",
  uri: { scheme: "file", fsPath: "/Users/me/proj/src/app.ts" },
  fileName: "/Users/me/proj/src/app.ts",
  languageId: "typescript",
  isDirty: true,
  get lines() { return this.text.split("\n"); },
  get lineCount() { return this.lines.length; },
  lineAt(i) { return { text: this.lines[i] }; },
  offsetAt(p) { return this.lines.slice(0, p.line).reduce((n, l) => n + l.length + 1, 0) + p.character; },
  positionAt(o) { const before = this.text.slice(0, o).split("\n"); return new Position(before.length - 1, before[before.length - 1].length); },
  getText() { return this.text; },
};
const vscode = { InlineCompletionItem, Range, Position, InlineCompletionTriggerKind: { Invoke: 0, Automatic: 1 }, window: {}, workspace: { textDocuments: [doc] } };

let t = 1_700_000_000_000;
const rec = createRecorder(vscode, { outputDirectory: process.argv[2], exclude: [], now: () => t });
const answers = { add: "  return a + b;\n", mul: "  return a * b;", sq: "  const y = x * x;\n  return y;" };
let fn = "add";
const server = { async getFIMCompletion(p, s, prompt) { return prompt === "" ? { content: answers[fn] } : { content: "" }; }, updateExtraContext() {} };
const cfg = { auto: true, debounce_ms: 0, n_prefix: 256, n_suffix: 64, max_line_suffix: 8, max_cache_keys: 250, ring_n_chunks: 0, ring_chunk_size: 64, ring_scope: 1024 };
const c = createCompletion(vscode, { getCfg: () => cfg, server, recorder: rec, isEnabled: () => true });
const live = { isCancellationRequested: false };
let cur = 0;

function edit(text) {
  rec.onChange({ document: doc, contentChanges: [{ rangeOffset: cur, rangeLength: 0, text }] });
  doc.text = doc.text.slice(0, cur) + text + doc.text.slice(cur);
  cur += text.length;
  t += 80;
  rec.onSelection({ textEditor: { document: doc }, selections: [{ start: cur, end: cur }] });
}
const suggest = () => c.provideInlineCompletionItems(doc, doc.positionAt(cur), { triggerKind: 1 }, live);
const settle = async () => { await new Promise((r) => setTimeout(r, 10)); t += 60000; rec.onSelection({ textEditor: { document: doc }, selections: [{ start: 0, end: 0 }] }); };

(async () => {
  // 1. Tab
  cur = doc.text.indexOf("{\n  \n") + 4;
  let items = await suggest();
  t += 300;
  edit(items[0].insertText);
  c.accepted(...items[0].command.arguments);
  await settle();
  // 2. typed something else
  fn = "mul";
  cur = doc.text.indexOf("mul(a, b) {\n  \n") + 14;
  await suggest();
  for (const ch of "return a / b;") { edit(ch); await suggest(); }
  await settle();
  // 3. first line, then a different second line
  fn = "sq";
  cur = doc.text.indexOf("sq(x) {\n  \n") + 10;
  await suggest();
  const editor = { document: doc, selection: { get active() { return doc.positionAt(cur); } },
    async edit(f) { let ins; f({ insert: (p, s) => (ins = s) }); edit(ins); return true; } };
  await c.insertFirstLine(editor);
  edit("\n  return y + 0;");
  await settle();
  rec.dispose();
})().catch((e) => { console.error(e); process.exit(1); });
