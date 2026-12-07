// activate() against a fake vscode module: every API it touches exists and the
// registered provider, listeners and commands work together end to end.
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const http = require("http");
const Module = require("module");

function fakeVscode(settings) {
  const reg = { commands: {}, listeners: {}, providers: [] };
  const on = (name) => (fn) => ((reg.listeners[name] = fn), { dispose() {} });
  class Position { constructor(l, c) { this.line = l; this.character = c; } }
  class Range { constructor(a, b) { this.start = a; this.end = b; } }
  class InlineCompletionItem { constructor(t, r) { this.insertText = t; this.range = r; } }
  const vscode = {
    version: "1.99.0",
    Position, Range, InlineCompletionItem,
    InlineCompletionTriggerKind: { Invoke: 0, Automatic: 1 },
    StatusBarAlignment: { Left: 1, Right: 2 },
    ConfigurationTarget: { Global: 1 },
    Uri: { file: (p) => ({ fsPath: p, scheme: "file" }) },
    env: { openExternal: async () => true },
    workspace: {
      textDocuments: [],
      getConfiguration: () => ({ get: (k) => settings[k], update: async (k, v) => (settings[k] = v) }),
      onDidOpenTextDocument: on("open"),
      onDidChangeTextDocument: on("change"),
      onDidSaveTextDocument: on("save"),
      onDidCloseTextDocument: on("close"),
      onDidChangeConfiguration: on("config"),
    },
    window: {
      activeTextEditor: undefined,
      createStatusBarItem: () => ({ show() {}, dispose() {} }),
      showErrorMessage: (m) => reg.errors.push(m),
      showWarningMessage: (m) => reg.errors.push(m),
      showInformationMessage: () => {},
      showQuickPick: async () => undefined,
      onDidChangeTextEditorSelection: on("selection"),
      onDidChangeActiveTextEditor: on("focus"),
    },
    languages: { registerInlineCompletionItemProvider: (sel, p) => (reg.providers.push(p), { dispose() {} }) },
    commands: {
      registerCommand: (id, fn) => ((reg.commands[id] = fn), { dispose() {} }),
      executeCommand: async (id, ...a) => (reg.commands[id] ? reg.commands[id](...a) : undefined),
    },
  };
  reg.errors = [];
  return { vscode, reg };
}

function loadExtension(vscode) {
  const orig = Module._load;
  Module._load = function (req, ...rest) {
    return req === "vscode" ? vscode : orig.call(this, req, ...rest);
  };
  try {
    delete require.cache[require.resolve("../extension.js")];
    return require("../extension.js");
  } finally {
    Module._load = orig;
  }
}

test("activate wires completion and recording into one log", async () => {
  const srv = http.createServer((req, res) => {
    req.resume();
    req.on("end", () => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ content: "urn 1;" }));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fl-"));
  const { vscode, reg } = fakeVscode({
    endpoint: `http://127.0.0.1:${srv.address().port}`,
    "record.outputDirectory": dir,
    "record.exclude": [".env"],
  });
  const lines = () => d.text.split("\n");
  const d = {
    text: "function f() {\n  ret\n}\n",
    uri: { scheme: "file", fsPath: "/p/a.ts" },
    fileName: "/p/a.ts",
    languageId: "typescript",
    isDirty: true,
    get lineCount() { return lines().length; },
    lineAt(i) { return { text: lines()[i] }; },
    offsetAt(p) { return lines().slice(0, p.line).reduce((n, l) => n + l.length + 1, 0) + p.character; },
    getText() { return this.text; },
  };
  vscode.workspace.textDocuments.push(d);
  const ctx = { subscriptions: [] };
  try {
    loadExtension(vscode).activate(ctx);
    assert.deepStrictEqual(reg.errors, []);
    assert.strictEqual(reg.providers.length, 1);
    for (const id of ["fimLocal.accepted", "fimLocal.acceptFirstLine", "fimLocal.acceptFirstWord", "fimLocal.menu", "fimLocal.toggleRecording", "fimLocal.trigger"])
      assert.ok(reg.commands[id], id);
    const pkg = require("../package.json");
    for (const c of pkg.contributes.commands) assert.ok(reg.commands[c.command], c.command);
    for (const k of pkg.contributes.keybindings) assert.ok(k.command.startsWith("editor.") || reg.commands[k.command], k.command);
    // With the VS Code Neovim extension, our keys work in insert mode only, so Tab, Ctrl+L
    // and the rest stay Neovim's in normal and visual mode.
    for (const k of pkg.contributes.keybindings) assert.ok(k.when.includes("(!neovim.init || neovim.mode == insert)"), k.key);
    // While the language server's suggestion list is open, Tab and Shift+Tab stay the list's.
    for (const k of pkg.contributes.keybindings.filter((k) => /tab$/.test(k.key)))
      assert.ok(k.when.includes("!suggestWidgetVisible"), k.key);

    const items = await reg.providers[0].provideInlineCompletionItems(d, new vscode.Position(1, 5), { triggerKind: 1 }, { isCancellationRequested: false });
    assert.strictEqual(items[0].insertText, "urn 1;");
    // Tab: VS Code inserts the text, then runs the item's command.
    d.text = "function f() {\n  return 1;\n}\n";
    reg.listeners.change({ document: d, contentChanges: [{ rangeOffset: 20, rangeLength: 0, text: "urn 1;" }] });
    await vscode.commands.executeCommand(items[0].command.command, ...items[0].command.arguments);
    await new Promise((r) => setTimeout(r, 30));
  } finally {
    for (const s of ctx.subscriptions) s.dispose();
    srv.close();
  }
  const file = fs.readdirSync(dir).find((f) => f.startsWith("edits-"));
  const ev = fs.readFileSync(path.join(dir, file), "utf8").trim().split("\n").map(JSON.parse);
  assert.deepStrictEqual(ev.map((e) => e.type), ["session", "open", "suggest", "change", "accept"]);
  assert.strictEqual(ev[2].offset, 20);
  assert.deepStrictEqual([ev[4].kind, ev[4].text, ev[4].id], ["full", "urn 1;", ev[2].id]);
});

test("a remote endpoint is refused at start and never contacted", () => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "fl-"));
  const { vscode, reg } = fakeVscode({ endpoint: "http://203.0.113.5:8012", "record.outputDirectory": dir });
  const ctx = { subscriptions: [] };
  loadExtension(vscode).activate(ctx);
  for (const s of ctx.subscriptions) s.dispose();
  assert.match(reg.errors[0], /must be on this computer/);
});

test("Tidy Records asks for the fim-data folder once, then runs ./fim tidy there", async () => {
  const logs = fs.mkdtempSync(path.join(os.tmpdir(), "fl-"));
  const fimData = fs.mkdtempSync(path.join(os.tmpdir(), "fd-"));
  const other = fs.mkdtempSync(path.join(os.tmpdir(), "no-"));
  fs.writeFileSync(path.join(fimData, "fim"), "#!/bin/sh\n");
  const settings = { "record.outputDirectory": logs };
  const { vscode, reg } = fakeVscode(settings);
  const picks = [[{ fsPath: other }], [{ fsPath: fimData }]];
  const terms = [];
  vscode.window.showOpenDialog = async () => picks.shift();
  vscode.window.createTerminal = (o) => {
    const t = { ...o, sent: [], show() {}, sendText(s) { this.sent.push(s); } };
    terms.push(t);
    return t;
  };
  const ctx = { subscriptions: [] };
  loadExtension(vscode).activate(ctx);
  try {
    await reg.commands["fimLocal.tidy"]();  // a folder without the fim script
    assert.strictEqual(terms.length, 0);
    assert.match(reg.errors.join(" "), /no fim script/);
    await reg.commands["fimLocal.tidy"]();
    assert.strictEqual(settings.fimDataFolder, fimData);
    await reg.commands["fimLocal.tidy"]();  // remembered: no second question
    assert.strictEqual(picks.length, 0);
    assert.deepStrictEqual(terms.map((t) => [t.cwd, t.sent]), [[fimData, ["sh fim tidy"]], [fimData, ["sh fim tidy"]]]);
  } finally {
    for (const s of ctx.subscriptions) s.dispose && s.dispose();
  }
});
