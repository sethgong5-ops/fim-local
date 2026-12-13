// Inline code completion from a local llama-server, with every suggestion shown and
// every accept handed to the recorder.
//
// Ported to plain JavaScript from llama.vscode v0.0.80 (src/completion.ts,
// src/extra-context.ts, src/lru-cache.ts, src/utils.ts; MIT, Copyright (c) 2025 The
// llama.vscode contributors, see NOTICE). The prompt, cache, ring context and
// suggestion trimming behave as there, so suggestions look the same as in llama.vscode.
// Changes: no axios, no chat/agent/model menus; suggestions and accepts are recorded.
"use strict";

const crypto = require("crypto");

const delay = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const getLeadingSpaces = (s) => (s.match(/^[ \t]*/) || [""])[0];
const isOnlySpacesOrTabs = (s) => /^[ \t]*$/.test(s);

function removeTrailingNewLines(lines) {
  while (lines.length > 0 && lines[lines.length - 1].trim() === "") lines.pop();
}

function removeLeadingSpaces(str, n) {
  let i = 0;
  while (i < str.length && i < n && (str[i] === " " || str[i] === "\t")) i++;
  return str.slice(i);
}

function getPrefixLines(document, position, nPrefix) {
  const startLine = Math.max(0, position.line - nPrefix);
  return Array.from({ length: position.line - startLine }, (_, i) => document.lineAt(startLine + i).text);
}

function getSuffixLines(document, position, nSuffix) {
  const endLine = Math.min(document.lineCount - 1, position.line + nSuffix);
  return Array.from({ length: endLine - position.line }, (_, i) => document.lineAt(position.line + 1 + i).text);
}

class LRUCache {
  constructor(capacity) {
    this.capacity = Math.max(1, capacity);
    this.map = new Map();
  }
  get(key) {
    if (!this.map.has(key)) return undefined;
    const v = this.map.get(key);
    this.map.delete(key);
    this.map.set(key, v);
    return v;
  }
  put(key, value) {
    if (this.map.has(key)) this.map.delete(key);
    this.map.set(key, value);
    if (this.map.size > this.capacity) this.map.delete(this.map.keys().next().value);
  }
  getHash(s) {
    return crypto.createHash("sha256").update(s).digest("hex");
  }
}

function jaccardSimilarity(lines0, lines1) {
  if (lines0.length === 0 && lines1.length === 0) return 1;
  const a = new Set(lines0);
  const b = new Set(lines1);
  let inter = 0;
  for (const x of a) if (b.has(x)) inter++;
  return inter / new Set([...a, ...b]).size;
}

const RING_UPDATE_MIN_TIME_LAST_COMPL = 3000;
const MAX_LAST_PICK_LINE_DISTANCE = 32;
const MAX_QUEUED_CHUNKS = 16;
const DELAY_BEFORE_COMPL_REQUEST = 150;

// Extra context: chunks of recently seen code sent along with each request.
class ExtraContext {
  constructor(getCfg, server, cache, isEnabled, activeEditor) {
    this.getCfg = getCfg;
    this.server = server;
    this.cache = cache;
    this.isEnabled = isEnabled;
    this.activeEditor = activeEditor;
    this.chunks = [];
    this.chunksLines = [];
    this.queuedChunks = [];
    this.queuedChunksLines = [];
    this.lastComplStartTime = Date.now();
    this.lastLinePick = -9999;
    this.fileSaveTimeout = undefined;
  }

  periodicRingBufferUpdate() {
    const editor = this.activeEditor();
    if (!editor || !editor.document || !this.isEnabled(editor.document)) return;
    if (this.queuedChunks.length === 0 || Date.now() - this.lastComplStartTime < RING_UPDATE_MIN_TIME_LAST_COMPL) return;
    const lines = this.queuedChunksLines.shift();
    if (lines !== undefined) {
      this.chunksLines.push(lines);
      this.chunks.push(this.queuedChunks.shift());
      while (this.chunks.length > this.getCfg().ring_n_chunks) {
        this.chunks.shift();
        this.chunksLines.shift();
      }
    }
    this.server.updateExtraContext(this.chunks);
  }

  addFimContextChunks(position, document) {
    const cfg = this.getCfg();
    if (Math.abs(position.line - this.lastLinePick) > MAX_LAST_PICK_LINE_DISTANCE) {
      const pre = this.getDocumentLines(Math.max(0, position.line - cfg.ring_scope), Math.max(0, position.line - cfg.n_prefix), document);
      this.pickChunk(pre, false, false, document);
      const last = document.lineCount - 1;
      const suf = this.getDocumentLines(Math.min(last, position.line + cfg.n_suffix), Math.min(last, position.line + cfg.n_suffix + cfg.ring_chunk_size), document);
      this.pickChunk(suf, false, false, document);
      this.lastLinePick = position.line;
    }
  }

  getDocumentLines(startLine, endLine, document) {
    return Array.from({ length: endLine - startLine + 1 }, (_, i) => document.lineAt(startLine + i).text);
  }

  pickChunk(lines, noMod, doEvict, doc) {
    const cfg = this.getCfg();
    if (noMod && doc.isDirty) return;
    if (cfg.ring_n_chunks <= 0) return;
    if (lines.length < 3) return;
    let newLines;
    if (lines.length + 1 < cfg.ring_chunk_size) newLines = lines;
    else {
      const start = Math.floor(Math.random() * Math.max(0, lines.length - cfg.ring_chunk_size / 2 + 1));
      const end = Math.min(start + cfg.ring_chunk_size / 2, lines.length);
      newLines = lines.slice(start, end);
    }
    const text = newLines.join("\n") + "\n";
    if (doEvict && (this.chunks.some((c) => c.text === text) || this.queuedChunks.some((c) => c.text === text))) return;
    if (doEvict) {
      for (let i = this.chunks.length - 1; i >= 0; i--) {
        if (jaccardSimilarity(this.chunksLines[i], newLines) > 0.9) {
          this.chunks.splice(i, 1);
          this.chunksLines.splice(i, 1);
        }
      }
      for (let i = this.queuedChunks.length - 1; i >= 0; i--) {
        if (jaccardSimilarity(this.queuedChunksLines[i], newLines) > 0.9) {
          this.queuedChunks.splice(i, 1);
          this.queuedChunksLines.splice(i, 1);
        }
      }
    }
    if (this.queuedChunks.length >= MAX_QUEUED_CHUNKS) {
      this.queuedChunks.splice(0, 1);
      this.queuedChunksLines.splice(0, 1);
    }
    this.queuedChunks.push({ text, time: Date.now(), filename: doc.fileName });
    this.queuedChunksLines.push(newLines);
  }

  pickChunkAroundCursor(cursorLine, document) {
    const half = this.getCfg().ring_chunk_size / 2;
    const lines = this.getDocumentLines(Math.max(0, cursorLine - half), Math.min(cursorLine + half, document.lineCount - 1), document);
    this.pickChunk(lines, true, true, document);
  }

  handleDocumentSave(document) {
    if (this.fileSaveTimeout) clearTimeout(this.fileSaveTimeout);
    this.fileSaveTimeout = setTimeout(() => {
      if (!this.isEnabled(document)) return;
      const editor = this.activeEditor();
      if (editor && editor.document === document) this.pickChunkAroundCursor(editor.selection.active.line, document);
      else this.pickChunk(document.getText().split(/\r?\n/), true, true, document);
    }, 1000);
  }
}

// The lines of one /infill result that the model was sure of. A line counts as sure
// when every token on it had at least `minConfidence` probability; the suggestion is
// cut before the first line that wasn't, so an unsure first line means no suggestion.
// confidence: the lowest token probability on the first line (null when the server
// sent no probabilities, or minConfidence is 0: then nothing is cut).
function confidentPart(item, minConfidence) {
  const content = (item && item.content) || "";
  const probs = item && (item.completion_probabilities || item.probs);
  if (!(minConfidence > 0) || !Array.isArray(probs) || probs.length === 0) return { text: content, confidence: null };
  // Counted in UTF-8 bytes: llama-server cuts a token's text where it splits a character.
  const total = Buffer.byteLength(content, "utf8");
  const mins = [1];
  let line = 0;
  let seen = 0;
  for (const p of probs) {
    if (seen >= total) break; // a stop token after the text
    const tok = typeof p.token === "string" ? p.token : "";
    const n = Array.isArray(p.bytes) ? p.bytes.length : Buffer.byteLength(tok, "utf8");
    if (n === 0) continue; // a token with no text (end of text)
    const prob = typeof p.prob === "number" ? p.prob : typeof p.logprob === "number" ? Math.exp(p.logprob) : 1;
    mins[line] = Math.min(mins[line], prob); // a token ending a line counts for that line
    seen += n;
    for (let k = tok.split("\n").length - 1; k > 0; k--) mins[++line] = 1;
  }
  const lines = content.split("\n");
  let keep = 0;
  while (keep < lines.length && (mins[keep] ?? 1) >= minConfidence) keep++;
  return { text: lines.slice(0, keep).join("\n"), confidence: Math.round(mins[0] * 1000) / 1000 };
}

// The suggestions to show (cut to what the model was sure of, empty ones and repeats
// dropped), every suggestion as the model wrote it, and each one's confidence.
function getConfidentCompletions(data, minConfidence) {
  const items = Array.isArray(data) ? data : data && "content" in data ? [data] : [];
  const texts = [];
  const raw = [];
  const confidence = [];
  for (const it of items) {
    const r = (it && it.content) || "";
    if (raw.includes(r)) continue;
    const c = confidentPart(it, minConfidence);
    raw.push(r);
    confidence.push(c.confidence);
    if (c.text.trim() !== "" && !texts.includes(c.text)) texts.push(c.text);
  }
  return { texts, raw, confidence };
}

// opts: {getCfg, server, recorder, isEnabled(doc), status:{thinking(), done(cached)}, onError(err)}
function createCompletion(vscode, opts) {
  const { getCfg, server, recorder } = opts;
  const status = opts.status || { thinking() {}, done() {} };
  const cache = new LRUCache(getCfg().max_cache_keys);
  const isEnabled = opts.isEnabled;
  const extra = new ExtraContext(getCfg, server, cache, isEnabled, () => vscode.window.activeTextEditor);
  const recent = new Map(); // suggestion id -> {doc, shown}, for accept logging
  let nextId = 1;
  let isRequestInProgress = false;
  let isForcedNewRequest = false;
  let last = { id: null, doc: null, completions: [], complIndex: 0 };

  function remember(id, entry) {
    recent.set(id, entry);
    while (recent.size > 100) recent.delete(recent.keys().next().value);
  }

  function getCachedCompletion(hashKey, inputPrefix, inputSuffix, prompt) {
    const hit = cache.get(hashKey);
    if (hit !== undefined) return hit;
    for (let i = prompt.length; i >= 0; i--) {
      const newPrompt = prompt.slice(0, i);
      const promptCut = prompt.slice(i);
      const result = cache.get(cache.getHash(inputPrefix + "|" + inputSuffix + "|" + newPrompt));
      if (result === undefined) continue;
      const out = [];
      for (const c of result) if (c && promptCut === c.slice(0, promptCut.length)) out.push(c.slice(prompt.length - newPrompt.length));
      if (out.length > 0) return out;
    }
    return undefined;
  }

  function shouldDiscardSuggestion(lines, document, position, linePrefix, lineSuffix) {
    if (lines.length === 0) return true;
    if (lines.length === 1 && lines[0].trim() === "") return true;
    if (position.line === document.lineCount - 1) return false;
    if (
      lines.length > 1 &&
      (lines[0].trim() === "" || lines[0].trim() === lineSuffix.trim()) &&
      lines.slice(1).every((v, i) => position.line + 1 + i < document.lineCount && v === document.lineAt(position.line + 1 + i).text)
    )
      return true;
    if (lines.length === 1 && lines[0] === lineSuffix) return true;
    let first = position.line + 1;
    while (first < document.lineCount && document.lineAt(first).text.trim() === "") first++;
    if (first >= document.lineCount) return false;
    if (linePrefix + lines[0] === document.lineAt(first).text) {
      if (lines.length === 1) return true;
      if (lines.length === 2 && first + 1 < document.lineCount && lines[1] === document.lineAt(first + 1).text.slice(0, lines[1].length))
        return true;
      if (lines.length > 2 && lines.slice(1).every((v, i) => first + 1 + i < document.lineCount && v === document.lineAt(first + 1 + i).text))
        return true;
    }
    return false;
  }

  function updateSuggestion(lines, lineSuffix) {
    if (lineSuffix.trim() !== "") {
      if (lines[0].endsWith(lineSuffix)) return lines[0].slice(0, -lineSuffix.length);
      if (lines.length > 1) return lines[0];
    }
    return lines.join("\n");
  }

  async function cacheFutureSuggestion(inputPrefix, inputSuffix, prompt, lines) {
    const cfg = getCfg();
    let fPrefix = inputPrefix;
    let fPrompt = prompt + lines[0];
    if (lines.length > 1) {
      fPrefix = inputPrefix + prompt + lines.slice(0, -1).join("\n") + "\n";
      fPrompt = lines[lines.length - 1];
      const pl = fPrefix.slice(0, -1).split(/\r?\n/);
      if (pl.length > cfg.n_prefix) fPrefix = pl.slice(pl.length - cfg.n_prefix).join("\n") + "\n";
    }
    const key = cache.getHash(fPrefix + "|" + inputSuffix + "|" + fPrompt);
    if (cache.get(key) !== undefined) return;
    const data = await server.getFIMCompletion(fPrefix, inputSuffix, fPrompt, extra.chunks, prompt.length - prompt.trimStart().length);
    const comps = getConfidentCompletions(data, cfg.min_confidence).texts;
    if (!comps.some((c) => c.trim() !== "")) return;
    cache.put(key, comps.map((c) => {
      const l = c.split(/\r?\n/);
      removeTrailingNewLines(l);
      return l.join("\n");
    }));
  }

  function cacheFutureAcceptLineSuggestion(inputPrefix, inputSuffix, prompt, lines) {
    if (lines.length > 1) {
      const key = cache.getHash(inputPrefix + prompt + lines[0] + "\n" + "|" + inputSuffix + "|" + "");
      if (cache.get(key) === undefined) cache.put(key, [lines.slice(1).join("\n")]);
    }
  }

  async function provideInlineCompletionItems(document, position, context, token) {
    const cfg = getCfg();
    if (!isEnabled(document)) return undefined;
    const automatic = context.triggerKind === vscode.InlineCompletionTriggerKind.Automatic;
    if (!cfg.auto && automatic) return null;
    if (automatic && cfg.debounce_ms > 0) {
      await delay(cfg.debounce_ms);
      if (token.isCancellationRequested) return null;
    }
    while (isRequestInProgress) {
      await delay(DELAY_BEFORE_COMPL_REQUEST);
      if (token.isCancellationRequested) return null;
    }
    isRequestInProgress = true;
    try {
      extra.lastComplStartTime = Date.now();
      const prefixLines = getPrefixLines(document, position, cfg.n_prefix);
      const suffixLines = getSuffixLines(document, position, cfg.n_suffix);
      const lineText = document.lineAt(position.line).text;
      const linePrefix = lineText.slice(0, position.character);
      const lineSuffix = lineText.slice(position.character);
      const nindent = lineText.length - lineText.trimStart().length;
      if (automatic && lineSuffix.length > cfg.max_line_suffix) return null;
      let prompt = linePrefix;
      let spacesToRemove = 0;
      if (isOnlySpacesOrTabs(prompt)) {
        prompt = "";
        spacesToRemove = linePrefix.length;
      }
      const inputPrefix = prefixLines.join("\n") + "\n";
      const inputSuffix = lineSuffix + "\n" + suffixLines.join("\n") + "\n";
      const chunks = extra.chunks.slice();

      const hashKey = cache.getHash(inputPrefix + "|" + inputSuffix + "|" + prompt);
      let completions = getCachedCompletion(hashKey, inputPrefix, inputSuffix, prompt);
      const cached = !isForcedNewRequest && completions !== undefined;
      let fresh = null;
      if (!cached) {
        isForcedNewRequest = false;
        if (token.isCancellationRequested) return null;
        status.thinking();
        fresh = getConfidentCompletions(
          await server.getFIMCompletion(inputPrefix, inputSuffix, prompt, chunks, nindent), cfg.min_confidence);
        completions = fresh.texts;
      }
      const request = { input_prefix: inputPrefix, input_suffix: inputSuffix, prompt, n_indent: nindent, input_extra: chunks };
      // Held back as unsure: nothing shown, but logged, since what you write here
      // is still a training example and tells whether the bar is set right.
      const logHidden = () => {
        if (fresh && fresh.raw.some((r) => r.trim() !== "") && !token.isCancellationRequested)
          recorder.onSuggest({ id: String(nextId++), doc: document, offset: document.offsetAt(position), cached: false,
                               request, completions: fresh.raw.map((r) => r.replace(/\n+$/, "")), shown: [], hidden: true, confidence: fresh.confidence });
      };
      if (!completions || completions.length === 0) {
        status.done(cached);
        logHidden();
        return [];
      }

      const kept = [];
      let firstLines = [];
      for (const c of completions) {
        const lines = c.split(/\r?\n/);
        removeTrailingNewLines(lines);
        if (shouldDiscardSuggestion(lines, document, position, linePrefix, lineSuffix)) continue;
        kept.push(updateSuggestion(lines, lineSuffix));
        if (firstLines.length === 0) firstLines = lines;
      }
      status.done(cached);
      if (kept.length === 0) return []; // only repeats of the code around it: not a suggestion at all
      if (!cached) cache.put(hashKey, kept);

      const id = String(nextId++);
      const shown = kept.map((c) => removeLeadingSpaces(c, spacesToRemove));
      // llama.vscode keeps `kept` here, so accept-line/word on an indent-only line repeated
      // the indent; the text actually shown is used instead.
      last = { id, doc: document, completions: shown, complIndex: 0 };
      if (!token.isCancellationRequested) {
        remember(id, { doc: document, shown });
        recorder.onSuggest({
          id,
          doc: document,
          offset: document.offsetAt(position),
          cached,
          request,
          completions: kept,
          shown,
          confidence: fresh ? fresh.confidence : undefined,
        });
      }

      setTimeout(async () => {
        try {
          if (!token.isCancellationRequested && lineSuffix.trim() === "") {
            await cacheFutureSuggestion(inputPrefix, inputSuffix, prompt, firstLines);
            cacheFutureAcceptLineSuggestion(inputPrefix, inputSuffix, prompt, firstLines);
          }
          if (!token.isCancellationRequested) extra.addFimContextChunks(position, document);
        } catch (_) {
          /* a failed prefetch only means no cached next suggestion */
        }
      }, 0);

      return shown.map(
        (text, i) =>
          Object.assign(new vscode.InlineCompletionItem(text, new vscode.Range(position, position)), {
            command: { title: "accepted", command: "fimLocal.accepted", arguments: [id, i] },
          })
      );
    } catch (err) {
      status.done(false);
      if (opts.onError) opts.onError(err);
      return [];
    } finally {
      isRequestInProgress = false;
    }
  }

  // Runs after Tab accepted item `index` of suggestion `id` (VS Code calls item.command).
  function accepted(id, index) {
    const r = recent.get(id);
    if (!r) return;
    recorder.onAccept({ id, doc: r.doc, kind: "full", index, text: r.shown[index] });
  }

  async function insertPart(editor, kind) {
    const s = last.completions[last.complIndex];
    if (!s || !last.id) return;
    let text;
    if (kind === "word") {
      const lines = s.split(/\r?\n/);
      let firstWord = getLeadingSpaces(lines[0]) + lines[0].trimStart().split(" ")[0] || "";
      text = firstWord;
      if (firstWord === "" && lines.length > 1) {
        firstWord = getLeadingSpaces(lines[1]) + lines[1].trimStart().split(" ")[0] || "";
        text = "\n" + firstWord;
      }
    } else {
      const lines = s.split("\n");
      text = lines[0] || "";
      if (text.trim() === "" && lines.length > 1) text = "\n" + lines[1];
    }
    const doc = editor.document;
    const position = editor.selection.active;
    const ok = await editor.edit((b) => b.insert(position, text));
    if (ok && doc === last.doc) recorder.onAccept({ id: last.id, doc, kind, index: last.complIndex, text });
  }

  function cycle(step) {
    const n = last.completions.length;
    if (n > 0) last.complIndex = (last.complIndex + step + n) % n;
  }

  return {
    provideInlineCompletionItems,
    accepted,
    insertFirstLine: (editor) => insertPart(editor, "line"),
    insertNextWord: (editor) => insertPart(editor, "word"),
    nextSuggestion: () => cycle(1),
    previousSuggestion: () => cycle(-1),
    forceNewRequest: () => {
      isForcedNewRequest = true;
    },
    extra,
  };
}

module.exports = {
  createCompletion,
  LRUCache,
  ExtraContext,
  jaccardSimilarity,
  getConfidentCompletions,
  removeLeadingSpaces,
};
