-- Recorder: every edit, and every suggestion shown and accepted, to a local JSONL file,
-- in the same format as the VS Code extension (see extension/recorder.js), so
-- `./fim collect` reads both. Offsets count UTF-16 code units, as there.
-- Nothing here touches the network.
local core = require("fim_local.core")
local uv = vim.uv or vim.loop
local api = vim.api

local M = {}

-- Wall-clock milliseconds since 1970, as Date.now() in the VS Code extension.
local function now()
  if uv.gettimeofday then
    local s, us = uv.gettimeofday()
    return s * 1000 + math.floor(us / 1000)
  end
  return os.time() * 1000
end
M.now = now

-- UTF-16 length of s up to byte idx (default: all of it). Neovim's C counter reads the
-- string in place; the plain-Lua one in core.lua copies it, which adds up on big files.
local c_utfindex = vim._str_utfindex or (vim.fn.has("nvim-0.11") == 0 and vim.str_utfindex) or nil
local function u16(s, idx)
  idx = idx or #s
  if c_utfindex then
    local _, n = c_utfindex(s, idx)
    if n then return n end
  end
  return core.utf16_len(s:sub(1, idx))
end
M.u16 = u16

local CURSOR_REST_MS = 300

function M.create(opts)
  local self = {}
  local out_dir = vim.fn.expand(opts.output_directory)
  local exclude = opts.exclude or {}
  local max_bytes = opts.max_file_bytes or 1000000
  vim.fn.mkdir(out_dir, "p")
  local stamp = os.date("!%Y%m%dT%H%M%S")
  local rand = string.format("%06x", math.random(0, 0xffffff))
  local file = out_dir .. "/edits-" .. stamp .. "-" .. rand .. ".jsonl"
  local fd = assert(uv.fs_open(file, "a", 384)) -- 0600
  local paused = false
  local docs = {} -- bufnr -> {file, text} for buffers whose full text is in the log
  local skipped = {} -- file -> true when too large
  local chunk_ids = {}
  local last_request = {} -- file -> request fields of its previous suggest
  local pending_cursor = nil -- {buf, file, byte, t}: logged once the cursor rests
  local cursor_timer = uv.new_timer()
  self.file = file

  local function raw_write(ev)
    uv.fs_write(fd, core.encode(ev) .. "\n", -1)
  end

  -- The cursor's last position, logged before anything else so the order stays right.
  local function flush_cursor()
    local p = pending_cursor
    if not p then return end
    pending_cursor = nil
    cursor_timer:stop()
    local d = docs[p.buf]
    if paused or not d or d.file ~= p.file or p.byte > #d.text then return end
    raw_write({ type = "cursor", t = p.t, file = p.file, offset = u16(d.text, p.byte), length = 0 })
  end

  local function write(ev)
    flush_cursor()
    raw_write(ev)
  end

  -- The buffer's text as the log sees it: lines joined by "\n", ending in "\n",
  -- so Neovim's byte offsets (each line plus its newline) index it directly.
  local function buf_text(buf)
    return table.concat(api.nvim_buf_get_lines(buf, 0, -1, false), "\n") .. "\n"
  end

  local function path_of(buf)
    if not api.nvim_buf_is_valid(buf) then return nil end
    if vim.bo[buf].buftype ~= "" then return nil end
    local name = api.nvim_buf_get_name(buf)
    if name == "" then return nil end
    return vim.fn.fnamemodify(name, ":p")
  end

  function self.tracked(buf)
    local f = path_of(buf)
    if not f or core.excluded(exclude, f) or skipped[f] then return nil end
    return f
  end

  function self.excluded(path) return core.excluded(exclude, path) end

  -- Make sure the log has this buffer's full text before any edit to it.
  local function ensure_open(buf)
    local f = self.tracked(buf)
    if not f then return nil end
    local d = docs[buf]
    if d and d.file == f then return d end
    local text = buf_text(buf)
    if #text > max_bytes then
      skipped[f] = true
      return nil
    end
    write({ type = "open", t = now(), file = f, lang = vim.bo[buf].filetype, text = text })
    d = { file = f, text = text }
    docs[buf] = d
    last_request[f] = nil
    return d
  end
  self.ensure_open = ensure_open

  -- UTF-16 offset of byte offset b in the buffer's logged text.
  function self.offset16(buf, b)
    local d = docs[buf]
    if not d then return 0 end
    return u16(d.text, math.min(b, #d.text))
  end

  -- Byte offset of (row 0-based, col bytes) in the buffer.
  local function byte_offset(buf, row, col)
    local ok, b = pcall(api.nvim_buf_get_offset, buf, row)
    if not ok or b < 0 then return 0 end
    return b + col
  end
  self.byte_offset = byte_offset

  -- Size of the buffer as the log counts it: every line ends in "\n", the last one too.
  local function text_size(buf)
    local n = api.nvim_buf_get_offset(buf, api.nvim_buf_line_count(buf))
    -- nvim_buf_get_offset leaves out the last newline when it would not be written.
    if (not vim.bo[buf].fixeol or vim.bo[buf].binary) and not vim.bo[buf].eol then n = n + 1 end
    return n
  end

  -- The new text of a change: rows and columns from on_bytes, end exclusive.
  local function changed_text(buf, row, col, end_row, end_col, len)
    if len == 0 then return "" end
    local last = api.nvim_buf_line_count(buf) - 1
    local tail = ""
    if end_row > last then -- the change runs to the end, newline included
      end_row = last
      end_col = #(api.nvim_buf_get_lines(buf, last, last + 1, true)[1])
      tail = "\n"
    end
    return table.concat(api.nvim_buf_get_text(buf, row, col, end_row, end_col, {}), "\n") .. tail
  end

  -- One change from nvim_buf_attach's on_bytes. Only the changed part is read from the
  -- buffer; if the logged text and the buffer ever disagree in size, read it all again.
  function self.on_bytes(buf, row, col, start, old_len, new_rows, new_cols, new_len)
    if paused then return end
    local d = docs[buf]
    if not d or d.file ~= self.tracked(buf) then
      -- First sight of this file is an edit: log the text after it as the start.
      docs[buf] = nil
      ensure_open(buf)
      return
    end
    local end_row = row + new_rows
    local end_col = new_rows == 0 and col + new_cols or new_cols
    local ok, new = pcall(changed_text, buf, row, col, end_row, end_col, new_len)
    local text
    if ok and #new == new_len then
      text = d.text:sub(1, start) .. new .. d.text:sub(start + old_len + 1)
      if #text ~= text_size(buf) then text = nil end
    end
    if not text then
      text = buf_text(buf)
      new = text:sub(start + 1, start + new_len)
    end
    write({ type = "change", t = now(), file = d.file, reason = core.null,
            changes = core.array({ { offset = u16(d.text, start),
                                     length = u16(d.text:sub(start + 1, start + old_len)), text = new } }) })
    d.text = text
  end

  -- The file was read again from disk (:e!): log its full text again.
  function self.forget(buf)
    local d = docs[buf]
    if not d then return end
    docs[buf] = nil
    last_request[d.file] = nil
    vim.schedule(function()
      if not paused and api.nvim_buf_is_valid(buf) and api.nvim_buf_is_loaded(buf) then ensure_open(buf) end
    end)
  end

  -- Cursor moves are many (every key, every j), and nothing reads them yet: keep the
  -- latest one and log it when the cursor has rested, or before the next other event.
  function self.on_cursor(buf, row, col)
    if paused or not ensure_open(buf) then return end
    pending_cursor = { buf = buf, file = docs[buf].file, byte = byte_offset(buf, row, col), t = now() }
    cursor_timer:stop()
    cursor_timer:start(CURSOR_REST_MS, 0, vim.schedule_wrap(flush_cursor))
  end

  function self.on_focus(buf)
    if paused or not ensure_open(buf) then return end
    write({ type = "focus", t = now(), file = docs[buf].file })
  end

  function self.on_save(buf)
    local d = docs[buf]
    if paused or not d then return end
    -- :w may rename (`:saveas`): log the new name as a fresh open.
    if d.file ~= self.tracked(buf) then
      docs[buf] = nil
      ensure_open(buf)
      return
    end
    write({ type = "save", t = now(), file = d.file })
  end

  function self.on_close(buf)
    local d = docs[buf]
    if not d then return end
    docs[buf] = nil -- reopened later: log its full text again
    last_request[d.file] = nil
    if not paused then write({ type = "close", t = now(), file = d.file }) end
  end

  -- s: {id, buf, offset (utf-16), cached, request={input_prefix,input_suffix,prompt,n_indent,input_extra},
  --     completions, shown, hidden, confidence}
  function self.on_suggest(s)
    if paused or not ensure_open(s.buf) then return end
    local f = docs[s.buf].file
    local extra = core.array({})
    for _, ch in ipairs(s.request.input_extra or {}) do
      local id = vim.fn.sha256((ch.filename or "") .. "\1" .. ch.text):sub(1, 16)
      if not chunk_ids[id] then
        chunk_ids[id] = true
        write({ type = "chunk", t = now(), id = id, file = ch.filename or "", text = ch.text })
      end
      extra[#extra + 1] = id
    end
    local req = { input_prefix = s.request.input_prefix, input_suffix = s.request.input_suffix,
                  prompt = s.request.prompt, n_indent = s.request.n_indent or 0, extra = extra }
    local prev = last_request[f]
    local same = core.array({})
    local out = { prompt = req.prompt, n_indent = req.n_indent, extra = extra }
    for _, k in ipairs({ "input_prefix", "input_suffix" }) do
      if prev and prev[k] == req[k] then same[#same + 1] = k else out[k] = req[k] end
    end
    last_request[f] = req
    local ev = { type = "suggest", t = now(), file = f, id = s.id, offset = s.offset, cached = s.cached and true or false,
                 request = out, completions = core.array(s.completions), shown = core.array(s.shown) }
    if #same > 0 then ev.same = same end
    if s.hidden then ev.hidden = true end
    if s.confidence then
      for _, c in ipairs(s.confidence) do
        if c ~= core.null then ev.confidence = core.array(s.confidence) break end
      end
    end
    write(ev)
  end

  -- a: {id, buf, kind = "full"|"line"|"word", index (0-based), text}
  function self.on_accept(a)
    local d = docs[a.buf]
    if paused or not d then return end
    write({ type = "accept", t = now(), file = d.file, id = a.id, kind = a.kind, index = a.index, text = a.text })
  end

  function self.set_paused(p)
    if p == paused then return end
    flush_cursor()
    paused = p
    if p then
      docs = {} -- edits made while paused are unknown: log full text again on resume
      last_request = {}
    end
    write({ type = p and "pause" or "resume", t = now() })
    if not p then
      for _, b in ipairs(api.nvim_list_bufs()) do
        if api.nvim_buf_is_loaded(b) then ensure_open(b) end
      end
    end
  end

  function self.is_paused() return paused end

  function self.close()
    flush_cursor()
    if not cursor_timer:is_closing() then cursor_timer:close() end
    pcall(uv.fs_close, fd)
  end

  local v = vim.version()
  write({ type = "session", t = now(), version = 2, vscode = core.null, editor = "neovim",
          nvim = string.format("%d.%d.%d", v.major, v.minor, v.patch) })
  return self
end

return M
