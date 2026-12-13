// Recorder: write every text edit, and every suggestion shown and accepted, to a local
// JSONL file for fim-data. No network: only the `fs` module writes anything.
//
// One file per VS Code window session: <outputDirectory>/edits-<time>-<id>.jsonl
// Each line is one event, `t` = milliseconds since 1970 (Date.now()):
//   {"type":"session","t","version":2,"vscode"}
//   {"type":"open","t","file","lang","text"}            full text when a file is first seen
//   {"type":"change","t","file","reason","changes":[{"offset","length","text"}]}
//        offset/length in UTF-16 code units of the text before the change (VS Code's
//        rangeOffset/rangeLength); reason is "undo", "redo" or null
//   {"type":"cursor","t","file","offset","length"}        primary selection start and length
//   {"type":"focus","t","file"}                           active editor switched
//   {"type":"save","t","file"} / {"type":"close","t","file"}
//   {"type":"pause","t"} / {"type":"resume","t"}
// Version 2 adds what the completion provider showed and what you accepted:
//   {"type":"chunk","t","id","file","text"}               an extra-context chunk, logged once
//   {"type":"suggest","t","file","id","offset","cached",
//        "request":{"input_prefix","input_suffix","prompt","n_indent","extra":[chunk ids]},
//        "same":[keys of request left out because they equal this file's previous suggest],
//        "completions":[suggestions after llama.vscode's trimming, indentation as the model wrote it],
//        "shown":[the inline items offered: completions without the indentation already on the line],
//        "hidden":true when nothing was shown because the model was unsure (completions = what it wrote),
//        "confidence":[lowest token probability on each completion's first line]}
//        offset = cursor in UTF-16 code units, in the text as it is at this point in the log
//   {"type":"accept","t","file","id","kind","index","text"}
//        kind "full" (Tab), "line" or "word"; index into shown; text = what was inserted
"use strict";

const fs = require("fs");
const os = require("os");
const path = require("path");
const crypto = require("crypto");

function expandHome(p) {
  if (p === "~") return os.homedir();
  if (p.startsWith("~/") || p.startsWith("~\\")) return path.join(os.homedir(), p.slice(2));
  return p;
}

function globToRegExp(glob) {
  let re = "";
  for (const ch of glob) {
    if (ch === "*") re += ".*";
    else if (ch === "?") re += ".";
    else re += ch.replace(/[.+^${}()|[\]\\]/g, "\\$&");
  }
  return new RegExp("^" + re + "$", "i");
}

function makeExcluder(patterns) {
  const res = (patterns || []).map(globToRegExp);
  return (fsPath) => res.some((re) => re.test(path.basename(fsPath)));
}

function createRecorder(vscode, opts) {
  const now = opts.now || Date.now;
  const outDir = expandHome(opts.outputDirectory);
  const excluded = makeExcluder(opts.exclude);
  const maxBytes = opts.maxFileBytes || 1000000;
  fs.mkdirSync(outDir, { recursive: true });
  const stamp = new Date(now()).toISOString().replace(/[-:]/g, "").replace(/\..*/, "");
  const file = path.join(outDir, `edits-${stamp}-${crypto.randomBytes(3).toString("hex")}.jsonl`);
  const fd = fs.openSync(file, "a", 0o600);
  const seen = new Set(); // files whose full text is in this log
  const skipped = new Set();
  const chunkIds = new Set(); // extra-context chunks already written
  const lastRequest = new Map(); // file -> request fields of its previous suggest
  let paused = false;

  function write(ev) {
    fs.writeSync(fd, JSON.stringify(ev) + "\n");
  }

  function tracked(doc) {
    if (!doc || !doc.uri || doc.uri.scheme !== "file") return false;
    if (excluded(doc.uri.fsPath)) return false;
    if (skipped.has(doc.uri.fsPath)) return false;
    return true;
  }

  // Make sure the log has this file's full text before any edit to it.
  function ensureOpen(doc) {
    if (!tracked(doc)) return false;
    const f = doc.uri.fsPath;
    if (seen.has(f)) return true;
    const text = doc.getText();
    if (Buffer.byteLength(text, "utf8") > maxBytes) {
      skipped.add(f);
      return false;
    }
    write({ type: "open", t: now(), file: f, lang: doc.languageId, text });
    seen.add(f);
    lastRequest.delete(f);
    return true;
  }

  function chunkId(ch) {
    return crypto.createHash("sha256").update((ch.filename || "") + "\0" + ch.text).digest("hex").slice(0, 16);
  }

  const reasonName = (r) =>
    r === undefined || r === null ? null : r === 1 ? "undo" : r === 2 ? "redo" : String(r);

  const handlers = {
    onOpen(doc) {
      if (!paused) ensureOpen(doc);
    },
    onChange(e) {
      if (paused || !e.contentChanges || e.contentChanges.length === 0) return;
      if (!tracked(e.document)) return;
      const f = e.document.uri.fsPath;
      if (!seen.has(f)) {
        // First sight of this file is an edit: the text before it is unknown,
        // so log the text after it as the starting point instead.
        ensureOpen(e.document);
        return;
      }
      write({
        type: "change",
        t: now(),
        file: f,
        reason: reasonName(e.reason),
        changes: e.contentChanges.map((c) => ({ offset: c.rangeOffset, length: c.rangeLength, text: c.text })),
      });
    },
    onSelection(e) {
      if (paused || !e.textEditor || !ensureOpen(e.textEditor.document)) return;
      const doc = e.textEditor.document;
      const sel = e.selections && e.selections[0];
      if (!sel) return;
      const start = doc.offsetAt(sel.start);
      write({ type: "cursor", t: now(), file: doc.uri.fsPath, offset: start, length: doc.offsetAt(sel.end) - start });
    },
    onFocus(editor) {
      if (paused || !editor || !ensureOpen(editor.document)) return;
      write({ type: "focus", t: now(), file: editor.document.uri.fsPath });
    },
    onSave(doc) {
      if (!paused && tracked(doc) && seen.has(doc.uri.fsPath)) write({ type: "save", t: now(), file: doc.uri.fsPath });
    },
    onClose(doc) {
      if (!tracked(doc) || !seen.has(doc.uri.fsPath)) return;
      seen.delete(doc.uri.fsPath); // reopened later: log its full text again
      lastRequest.delete(doc.uri.fsPath);
      if (!paused) write({ type: "close", t: now(), file: doc.uri.fsPath });
    },
    // A suggestion the completion provider is about to show.
    // s: {id, doc, offset, cached, request:{input_prefix,input_suffix,prompt,n_indent,input_extra}, completions, shown}
    onSuggest(s) {
      if (paused || !ensureOpen(s.doc)) return;
      const f = s.doc.uri.fsPath;
      const extra = [];
      for (const ch of s.request.input_extra || []) {
        const id = chunkId(ch);
        if (!chunkIds.has(id)) {
          chunkIds.add(id);
          write({ type: "chunk", t: now(), id, file: ch.filename || "", text: ch.text });
        }
        extra.push(id);
      }
      const req = {
        input_prefix: s.request.input_prefix,
        input_suffix: s.request.input_suffix,
        prompt: s.request.prompt,
        n_indent: s.request.n_indent || 0,
        extra,
      };
      const prev = lastRequest.get(f);
      const same = [];
      const out = { ...req };
      for (const k of ["input_prefix", "input_suffix"]) {
        if (prev && prev[k] === req[k]) {
          delete out[k];
          same.push(k);
        }
      }
      lastRequest.set(f, req);
      const ev = { type: "suggest", t: now(), file: f, id: s.id, offset: s.offset, cached: !!s.cached, request: out };
      if (same.length) ev.same = same;
      ev.completions = s.completions;
      ev.shown = s.shown;
      if (s.hidden) ev.hidden = true;
      if (Array.isArray(s.confidence) && s.confidence.some((c) => c !== null)) ev.confidence = s.confidence;
      write(ev);
    },
    // a: {id, doc, kind: "full"|"line"|"word", index, text}
    onAccept(a) {
      if (paused || !a.doc || !tracked(a.doc) || !seen.has(a.doc.uri.fsPath)) return;
      write({ type: "accept", t: now(), file: a.doc.uri.fsPath, id: a.id, kind: a.kind, index: a.index, text: a.text });
    },
    setPaused(p) {
      if (p === paused) return;
      paused = p;
      if (p) {
        seen.clear(); // edits made while paused are unknown: resend full text on resume
        lastRequest.clear();
      }
      write({ type: p ? "pause" : "resume", t: now() });
      if (!p) vscode.workspace.textDocuments.forEach(ensureOpen);
    },
    isPaused: () => paused,
    excluded,
    file,
    dispose() {
      try { fs.closeSync(fd); } catch (_) { /* already closed */ }
    },
  };

  write({ type: "session", t: now(), version: 2, vscode: vscode.version || null });
  vscode.workspace.textDocuments.forEach(ensureOpen);
  return handlers;
}

module.exports = { createRecorder, globToRegExp, makeExcluder, expandHome };
