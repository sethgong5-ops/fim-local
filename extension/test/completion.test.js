"use strict";
const test = require("node:test");
const assert = require("node:assert");
const { createCompletion, LRUCache, jaccardSimilarity, getConfidentCompletions } = require("../completion.js");

class Position {
  constructor(line, character) {
    this.line = line;
    this.character = character;
  }
}
class Range {
  constructor(a, b) {
    this.start = a;
    this.end = b;
  }
}
class InlineCompletionItem {
  constructor(insertText, range) {
    this.insertText = insertText;
    this.range = range;
  }
}
const vscode = { InlineCompletionItem, Range, Position, InlineCompletionTriggerKind: { Invoke: 0, Automatic: 1 }, window: {} };

function doc(text, fsPath = "/p/a.ts") {
  return {
    text,
    uri: { scheme: "file", fsPath },
    fileName: fsPath,
    languageId: "typescript",
    isDirty: false,
    get lines() {
      return this.text.split("\n");
    },
    get lineCount() {
      return this.lines.length;
    },
    lineAt(i) {
      if (i < 0 || i >= this.lineCount) throw new Error("line out of range " + i);
      return { text: this.lines[i] };
    },
    offsetAt(p) {
      return this.lines.slice(0, p.line).reduce((n, l) => n + l.length + 1, 0) + p.character;
    },
    getText() {
      return this.text;
    },
  };
}

const CFG = {
  auto: true, debounce_ms: 0, n_prefix: 256, n_suffix: 64, n_predict: 128, max_line_suffix: 8,
  max_parallel_completions: 3, max_cache_keys: 250, ring_n_chunks: 16, ring_chunk_size: 64, ring_scope: 1024,
};

function setup(answer, cfg = CFG) {
  const calls = [];
  const events = [];
  const errors = [];
  const server = {
    async getFIMCompletion(inputPrefix, inputSuffix, prompt, chunks, nindent) {
      calls.push({ inputPrefix, inputSuffix, prompt, nindent });
      const a = typeof answer === "function" ? answer(prompt, calls.length) : answer;
      if (a instanceof Error) throw a;
      return a;
    },
    updateExtraContext() {},
  };
  const recorder = {
    onSuggest: (s) => events.push({ type: "suggest", ...s }),
    onAccept: (a) => events.push({ type: "accept", ...a }),
  };
  const c = createCompletion(vscode, { getCfg: () => cfg, server, recorder, isEnabled: () => true, onError: (e) => errors.push(e) });
  return { c, calls, events, errors };
}

const auto = { triggerKind: 1 };
const live = () => ({ isCancellationRequested: false });
const settle = () => new Promise((r) => setTimeout(r, 20));

test("asks the server, shows the suggestion and records it and the Tab accept", async () => {
  const d = doc("function f() {\n  ret\n}\n");
  const { c, calls, events } = setup((prompt) => (prompt === "  ret" ? [{ content: "urn 1;\n\n" }, { content: "urn 2;" }] : { content: "" }));
  const items = await c.provideInlineCompletionItems(d, new Position(1, 5), auto, live());
  assert.deepStrictEqual(items.map((i) => i.insertText), ["urn 1;", "urn 2;"]);
  assert.deepStrictEqual(calls[0], { inputPrefix: "function f() {\n", inputSuffix: "\n}\n\n", prompt: "  ret", nindent: 2 });
  const s = events[0];
  assert.strictEqual(s.type, "suggest");
  assert.strictEqual(s.offset, 20);
  assert.strictEqual(s.cached, false);
  assert.deepStrictEqual(s.request, { input_prefix: "function f() {\n", input_suffix: "\n}\n\n", prompt: "  ret", n_indent: 2, input_extra: [] });
  assert.deepStrictEqual(s.completions, ["urn 1;", "urn 2;"]);
  assert.deepStrictEqual(s.shown, ["urn 1;", "urn 2;"]);
  assert.deepStrictEqual(items[1].command.arguments, [s.id, 1]);
  assert.strictEqual(items[1].command.command, "fimLocal.accepted");
  c.accepted(s.id, 1);
  assert.deepStrictEqual(events[1], { type: "accept", id: s.id, doc: d, kind: "full", index: 1, text: "urn 2;" });
  await settle();
});

test("typing ahead reuses the cached suggestion and records it as cached", async () => {
  const d = doc("function f() {\n  ret\n}\n");
  const { c, calls, events } = setup((prompt) => (prompt === "  ret" ? { content: "urn 1;" } : { content: "" }));
  await c.provideInlineCompletionItems(d, new Position(1, 5), auto, live());
  await settle();
  const n = calls.length;
  d.text = "function f() {\n  retu\n}\n";
  const items = await c.provideInlineCompletionItems(d, new Position(1, 6), auto, live());
  assert.deepStrictEqual(items.map((i) => i.insertText), ["rn 1;"]);
  assert.strictEqual(calls.length, n);
  assert.strictEqual(events[1].cached, true);
  assert.strictEqual(events[1].request.prompt, "  retu");
  await settle();
});

test("on an indent-only line the prompt is empty and the indent is not repeated", async () => {
  const d = doc("if (a) {\n    \n}\n");
  const { c, calls, events } = setup({ content: "    b();" });
  const items = await c.provideInlineCompletionItems(d, new Position(1, 4), auto, live());
  assert.strictEqual(calls[0].prompt, "");
  assert.deepStrictEqual(items.map((i) => i.insertText), ["b();"]);
  assert.deepStrictEqual(events[0].shown, ["b();"]);
  assert.deepStrictEqual(events[0].completions, ["    b();"]);
  await settle();
});

test("a suggestion that repeats the next line is dropped and not recorded", async () => {
  const d = doc("a\n\nconst x = 1;\nmore\n");
  const { c, events } = setup({ content: "const x = 1;" });
  const items = await c.provideInlineCompletionItems(d, new Position(1, 0), auto, live());
  assert.deepStrictEqual(items, []);
  assert.strictEqual(events.length, 0);
});

test("a long line suffix stops automatic suggestions; mid-line keeps only the first line", async () => {
  const d = doc("foo(bar, bazquux);\n");
  const { c, calls } = setup({ content: "x" });
  assert.strictEqual(await c.provideInlineCompletionItems(d, new Position(0, 4), auto, live()), null);
  assert.strictEqual(calls.length, 0);
  const d2 = doc("f(a, );\nnext\n");
  const r = setup({ content: "b\nzzz" });
  const items = await r.c.provideInlineCompletionItems(d2, new Position(0, 5), auto, live());
  assert.deepStrictEqual(items.map((i) => i.insertText), ["b"]);
  await settle();
});

test("a cancelled request is not recorded as shown", async () => {
  const d = doc("x = \n");
  const tok = { isCancellationRequested: false };
  const { c, events } = setup(() => {
    tok.isCancellationRequested = true;
    return { content: "1" };
  });
  await c.provideInlineCompletionItems(d, new Position(0, 4), auto, tok);
  assert.strictEqual(events.length, 0);
});

test("server errors are reported and give no suggestion", async () => {
  const { c, errors, events } = setup(new Error("connect ECONNREFUSED"));
  const items = await c.provideInlineCompletionItems(doc("x\n"), new Position(0, 1), auto, live());
  assert.deepStrictEqual(items, []);
  assert.strictEqual(errors.length, 1);
  assert.strictEqual(events.length, 0);
});

test("accept first line and first word insert and record the part", async () => {
  const d = doc("function f() {\n  \n}\n");
  const { c, events } = setup({ content: "  let a = 1;\n  return a;" });
  await c.provideInlineCompletionItems(d, new Position(1, 2), auto, live());
  const inserted = [];
  const editor = { document: d, selection: { active: new Position(1, 2) }, edit: async (fn) => (fn({ insert: (p, t) => inserted.push(t) }), true) };
  await c.insertFirstLine(editor);
  await c.insertNextWord(editor);
  assert.deepStrictEqual(inserted, ["let a = 1;", "let"]);
  const id = events[0].id;
  assert.deepStrictEqual(events.slice(1).map((e) => [e.type, e.id, e.kind, e.index, e.text]), [
    ["accept", id, "line", 0, "let a = 1;"],
    ["accept", id, "word", 0, "let"],
  ]);
  await settle();
});

test("helpers", () => {
  const lru = new LRUCache(2);
  lru.put("a", ["1"]);
  lru.put("b", ["2"]);
  lru.get("a");
  lru.put("c", ["3"]);
  assert.strictEqual(lru.get("b"), undefined);
  assert.deepStrictEqual(lru.get("a"), ["1"]);
  assert.strictEqual(jaccardSimilarity(["a", "b"], ["a", "b"]), 1);
  assert.strictEqual(jaccardSimilarity(["a"], ["b"]), 0);
  assert.deepStrictEqual(getConfidentCompletions({ content: "x" }).texts, ["x"]);
  assert.deepStrictEqual(getConfidentCompletions([{ content: "x" }, { content: "x" }, { content: "y" }]).texts, ["x", "y"]);
});

// One token per entry: [text, probability], as llama-server sends with n_probs.
const answer = (...toks) => ({
  content: toks.map((t) => t[0]).join(""),
  completion_probabilities: toks.map(([token, p]) => ({ token, logprob: Math.log(p) })),
});

test("only the lines the model is sure of are kept", () => {
  const sure = answer(["a", 0.9], ["();", 0.8], ["\n", 0.9], ["b", 0.2], ["();", 0.9], ["\n", 0.9], ["c", 0.9]);
  assert.deepStrictEqual(getConfidentCompletions(sure, 0.4), { texts: ["a();"], raw: ["a();\nb();\nc"], confidence: [0.8] });
  assert.deepStrictEqual(getConfidentCompletions(sure, 0.1).texts, ["a();\nb();\nc"]);
  assert.deepStrictEqual(getConfidentCompletions(sure, 0).texts, ["a();\nb();\nc"]); // 0: everything
  const unsureEnd = answer(["x", 0.9], [";", 0.9], ["\n", 0.3], ["y", 0.9]); // unsure where the line ends
  assert.deepStrictEqual(getConfidentCompletions(unsureEnd, 0.4).texts, []);
  const stop = { ...answer(["x", 0.9]), completion_probabilities: [{ token: "x", logprob: Math.log(0.9) }, { token: "", logprob: Math.log(0.01) }] };
  assert.deepStrictEqual(getConfidentCompletions(stop, 0.4).texts, ["x"]); // the stop token after the text
  // "中" split over two tokens: the server sends the first one's text cut to "", its bytes whole
  const zh = { content: "// 中\nz", completion_probabilities: [
    { token: "// ", bytes: [47, 47, 32], logprob: Math.log(0.9) }, { token: "", bytes: [228, 184], logprob: Math.log(0.9) },
    { token: "中", bytes: [173], logprob: Math.log(0.9) }, { token: "\n", bytes: [10], logprob: Math.log(0.9) },
    { token: "z", bytes: [122], logprob: Math.log(0.9) }, { token: "", bytes: [], logprob: Math.log(0.01) }] };
  assert.deepStrictEqual(getConfidentCompletions(zh, 0.4).texts, ["// 中\nz"]);
  assert.deepStrictEqual(getConfidentCompletions({ content: "x" }, 0.4), { texts: ["x"], raw: ["x"], confidence: [null] }); // no probabilities
  const post = { content: "q", completion_probabilities: [{ token: "q", prob: 0.3 }] }; // post_sampling_probs form
  assert.deepStrictEqual(getConfidentCompletions(post, 0.4).texts, []);
});

test("an unsure suggestion is not shown but is recorded as hidden", async () => {
  const d = doc("function f() {\n  ret\n}\n");
  const { c, events } = setup(answer(["urn", 0.2], [" 1;", 0.9]), { ...CFG, min_confidence: 0.4 });
  const items = await c.provideInlineCompletionItems(d, new Position(1, 5), auto, live());
  assert.deepStrictEqual(items, []);
  assert.strictEqual(events.length, 1);
  assert.deepStrictEqual([events[0].hidden, events[0].shown, events[0].completions, events[0].confidence], [true, [], ["urn 1;"], [0.2]]);
  await settle();
});
