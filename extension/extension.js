// FIM Local: inline code completion from llama-server on this computer, plus a local
// recording of your edits and of every suggestion shown and accepted, for fine-tuning.
// Nothing here reaches the network except llama-server on a loopback address.
"use strict";

const fs = require("fs");
const path = require("path");
const vscode = require("vscode");
const { createRecorder } = require("./recorder");
const { createServer, checkEndpoint } = require("./server");
const { createCompletion } = require("./completion");

const SECTION = "fimLocal";

function readConfig() {
  const c = vscode.workspace.getConfiguration(SECTION);
  return {
    endpoint: c.get("endpoint") || "http://127.0.0.1:8012",
    completionsEnabled: c.get("completions.enabled") !== false,
    languages: c.get("completions.languages") || {},
    auto: c.get("completions.auto") !== false,
    debounce_ms: Number(c.get("completions.debounceMs") || 0),
    n_prefix: Number(c.get("completions.prefixLines") ?? 256),
    n_suffix: Number(c.get("completions.suffixLines") ?? 64),
    n_predict: Number(c.get("completions.maxTokens") ?? 128),
    t_max_prompt_ms: Number(c.get("completions.maxPromptMs") ?? 500),
    t_max_predict_ms: Number(c.get("completions.maxPredictMs") ?? 500),
    max_line_suffix: Number(c.get("completions.maxLineSuffix") ?? 8),
    max_parallel_completions: Number(c.get("completions.parallel") ?? 3),
    max_cache_keys: Number(c.get("completions.cacheSize") ?? 250),
    min_confidence: Number(c.get("completions.minConfidence") ?? 0.4),
    ring_n_chunks: Number(c.get("context.chunks") ?? 16),
    ring_chunk_size: Number(c.get("context.chunkLines") ?? 64),
    ring_scope: Number(c.get("context.scopeLines") ?? 1024),
    ring_update_ms: Number(c.get("context.updateMs") ?? 1000),
    outputDirectory: c.get("record.outputDirectory") || "~/fim-edit-logs",
    exclude: c.get("record.exclude") || [],
    maxFileBytes: c.get("record.maxFileBytes"),
  };
}

function activate(context) {
  let cfg = readConfig();
  const getCfg = () => cfg;

  const rec = createRecorder(vscode, {
    outputDirectory: cfg.outputDirectory,
    exclude: cfg.exclude,
    maxFileBytes: cfg.maxFileBytes,
  });

  const isEnabled = (doc) => {
    if (!cfg.completionsEnabled || !doc) return false;
    if (cfg.languages[doc.languageId] === false) return false;
    if (doc.uri && doc.uri.scheme === "file" && rec.excluded(doc.uri.fsPath)) return false; // never send these to the model
    return true;
  };

  const status = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 0);
  let state = "";
  const show = () => {
    const recIcon = rec.isPaused() ? "$(debug-pause)" : "$(record)";
    const complIcon = cfg.completionsEnabled ? "$(sparkle)" : "$(circle-slash)";
    status.text = `${complIcon}${state ? " " + state : ""} ${recIcon}`;
    status.tooltip =
      `Completions ${cfg.completionsEnabled ? "on" : "off"} (${cfg.endpoint})\n` +
      (rec.isPaused() ? "Recording paused" : "Recording to " + rec.file) +
      "\nClick for options";
  };
  status.command = "fimLocal.menu";
  show();
  status.show();

  let lastErrorShown = 0;
  const onError = (err) => {
    state = "!";
    show();
    if (Date.now() - lastErrorShown > 60000) {
      lastErrorShown = Date.now();
      vscode.window.showWarningMessage(`FIM Local: ${err.message}. Is llama-server running at ${cfg.endpoint}?`);
    }
  };

  try {
    checkEndpoint(cfg.endpoint);
  } catch (e) {
    vscode.window.showErrorMessage("FIM Local: " + e.message);
  }

  const server = createServer(getCfg);
  const completion = createCompletion(vscode, {
    getCfg,
    server,
    recorder: rec,
    isEnabled,
    onError,
    status: {
      thinking() {
        state = "…";
        show();
      },
      done(cached) {
        state = cached ? "C" : "";
        show();
      },
    },
  });
  const extra = completion.extra;

  let ring = setInterval(() => extra.periodicRingBufferUpdate(), cfg.ring_update_ms);

  const cmd = (id, fn) => vscode.commands.registerCommand(id, fn);
  const withEditor = (fn) => () => {
    const ed = vscode.window.activeTextEditor;
    if (ed) return fn(ed);
  };

  context.subscriptions.push(
    status,
    { dispose: () => clearInterval(ring) },
    vscode.languages.registerInlineCompletionItemProvider({ pattern: "**" }, completion),
    vscode.workspace.onDidOpenTextDocument(rec.onOpen),
    vscode.workspace.onDidChangeTextDocument(rec.onChange),
    vscode.workspace.onDidSaveTextDocument((doc) => {
      rec.onSave(doc);
      extra.handleDocumentSave(doc);
    }),
    vscode.workspace.onDidCloseTextDocument(rec.onClose),
    vscode.window.onDidChangeTextEditorSelection(rec.onSelection),
    vscode.window.onDidChangeActiveTextEditor((editor) => {
      rec.onFocus(editor);
      if (!editor || !editor.document || !isEnabled(editor.document)) return;
      setTimeout(() => extra.pickChunkAroundCursor(editor.selection.active.line, editor.document), 0);
    }),
    vscode.workspace.onDidChangeConfiguration((e) => {
      if (!e.affectsConfiguration(SECTION)) return;
      const before = cfg;
      cfg = readConfig();
      try {
        checkEndpoint(cfg.endpoint);
      } catch (err) {
        vscode.window.showErrorMessage("FIM Local: " + err.message);
      }
      if (before.ring_update_ms !== cfg.ring_update_ms) {
        clearInterval(ring);
        ring = setInterval(() => extra.periodicRingBufferUpdate(), cfg.ring_update_ms);
      }
      if (before.outputDirectory !== cfg.outputDirectory || JSON.stringify(before.exclude) !== JSON.stringify(cfg.exclude))
        vscode.window.showInformationMessage("FIM Local: recording settings apply after you reload the window.");
      show();
    }),
    cmd("fimLocal.accepted", (id, index) => completion.accepted(id, index)),
    cmd("fimLocal.acceptFirstLine", withEditor((ed) => completion.insertFirstLine(ed))),
    cmd("fimLocal.acceptFirstWord", withEditor((ed) => completion.insertNextWord(ed))),
    cmd("fimLocal.nextSuggestion", async () => {
      await vscode.commands.executeCommand("editor.action.inlineSuggest.showNext");
      completion.nextSuggestion();
    }),
    cmd("fimLocal.previousSuggestion", async () => {
      await vscode.commands.executeCommand("editor.action.inlineSuggest.showPrevious");
      completion.previousSuggestion();
    }),
    cmd("fimLocal.trigger", () => vscode.commands.executeCommand("editor.action.inlineSuggest.trigger")),
    cmd("fimLocal.triggerNoCache", async () => {
      await vscode.commands.executeCommand("editor.action.inlineSuggest.hide");
      await new Promise((r) => setTimeout(r, 50));
      completion.forceNewRequest();
      vscode.commands.executeCommand("editor.action.inlineSuggest.trigger");
    }),
    cmd("fimLocal.toggleCompletions", () =>
      vscode.workspace.getConfiguration(SECTION).update("completions.enabled", !cfg.completionsEnabled, vscode.ConfigurationTarget.Global)
    ),
    cmd("fimLocal.toggleRecording", () => {
      rec.setPaused(!rec.isPaused());
      show();
    }),
    cmd("fimLocal.openFolder", () => vscode.env.openExternal(vscode.Uri.file(path.dirname(rec.file)))),
    cmd("fimLocal.tidy", async () => {
      // Runs `./fim tidy` in a terminal, in the fim-data folder (asked once, then remembered).
      const conf = vscode.workspace.getConfiguration(SECTION);
      let folder = conf.get("fimDataFolder") || "";
      const isFimData = (f) => !!f && fs.existsSync(path.join(f, "fim"));
      if (!isFimData(folder)) {
        const picked = await vscode.window.showOpenDialog({ canSelectFolders: true, canSelectFiles: false,
                                                            openLabel: "Use this fim-data folder" });
        if (!picked || !picked.length) return;
        folder = picked[0].fsPath;
        if (!isFimData(folder)) {
          vscode.window.showErrorMessage("FIM Local: that folder has no fim script. Pick the fim-data folder.");
          return;
        }
        await conf.update("fimDataFolder", folder, vscode.ConfigurationTarget.Global);
      }
      const term = vscode.window.createTerminal({ name: "FIM Local: tidy", cwd: folder });
      term.show();
      term.sendText("sh fim tidy");
    }),
    cmd("fimLocal.menu", async () => {
      const items = [
        { label: cfg.completionsEnabled ? "Turn completions off" : "Turn completions on", id: "fimLocal.toggleCompletions" },
        { label: rec.isPaused() ? "Resume recording" : "Pause recording", id: "fimLocal.toggleRecording" },
        { label: "Open log folder", id: "fimLocal.openFolder" },
        { label: "Tidy records (once your code has settled)", id: "fimLocal.tidy" },
      ];
      const pick = await vscode.window.showQuickPick(items, { placeHolder: "FIM Local" });
      if (pick) vscode.commands.executeCommand(pick.id);
    }),
    { dispose: rec.dispose }
  );
}

function deactivate() {}

module.exports = { activate, deactivate, readConfig };
