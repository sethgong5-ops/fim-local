-- FIM Local for Neovim: inline code completion from llama-server on this computer, plus
-- a local recording of your edits and of every suggestion shown and accepted, for
-- fine-tuning with ./fim. Same requests, confidence gate and log format as the VS Code
-- extension in extension/. Nothing reaches the network except llama-server on a
-- loopback address. Needs Neovim 0.10 or newer and curl.
local core = require("fim_local.core")
local recorder = require("fim_local.recorder")
local api = vim.api
local uv = vim.uv or vim.loop

local M = {}

local defaults = {
  endpoint = "http://127.0.0.1:8012",
  enabled = true, -- completions; recording has its own switch
  auto = true, -- suggest while you type; otherwise only on keymaps.trigger
  debounce_ms = 80,
  filetypes = {}, -- e.g. { markdown = false } to turn completions off there
  prefix_lines = 256,
  suffix_lines = 64,
  max_tokens = 128,
  max_prompt_ms = 500,
  max_predict_ms = 500,
  max_line_suffix = 8, -- no automatic suggestion with more than this after the cursor
  parallel = 3,
  cache_size = 250,
  min_confidence = 0.4, -- show only lines whose every token had this probability; 0 shows all
  context = { chunks = 16, chunk_lines = 64, scope_lines = 1024, update_ms = 1000 },
  record = { enabled = true, output_directory = "~/fim-edit-logs", exclude = {}, max_file_bytes = 1000000 },
  keymaps = {
    accept = "<Tab>",
    accept_line = "<S-Tab>",
    accept_word = "<C-Right>",
    next = "<M-]>",
    prev = "<M-[>",
    trigger = "<C-l>",
  },
}

local cfg
local rec -- recorder, or nil when recording is off
local ns = api.nvim_create_namespace("fim_local")
local cache
local state = "" -- "…" while asking, "C" from cache, "!" after an error
local gen = 0 -- bumps on every new request; late answers to older ones are dropped
local job -- the request in flight
local prefetching = false
local force_new = false
local next_id = 1
local shown -- {id, buf, row, col, items, index} while a suggestion is on screen
local last_error = 0
local timer = uv.new_timer()
local attached = {}

-- ------------------------------------------------------------------ helpers ---

local function now_ms()
  return recorder.now()
end

local function notify_error(msg)
  state = "!"
  if now_ms() - last_error > 60000 then
    last_error = now_ms()
    vim.notify("FIM Local: " .. msg .. ". Is llama-server running at " .. cfg.endpoint .. "?", vim.log.levels.WARN)
  end
end

local function server_cfg()
  return { n_predict = cfg.max_tokens, max_parallel_completions = cfg.parallel,
           t_max_prompt_ms = cfg.max_prompt_ms, t_max_predict_ms = cfg.max_predict_ms }
end

-- POST a JSON body to llama-server with curl; cb(err, decoded) runs on the main loop.
local function post(body, cb)
  local url, err = core.infill_url(cfg.endpoint)
  if not url then
    if cb then vim.schedule(function() cb(err) end) end
    return nil
  end
  local ok, obj = pcall(vim.system,
    -- --disable must come first: it keeps ~/.curlrc from changing what curl prints.
    { "curl", "--disable", "-sS", "--noproxy", "*", "--max-time", "30", "-H", "Content-Type: application/json",
      "--data-binary", "@-", "-w", "\n%{http_code}", url },
    { stdin = core.encode(body), text = true },
    function(res)
      if not cb then return end
      vim.schedule(function()
        if res.signal and res.signal ~= 0 then return cb("cancelled") end
        if res.code ~= 0 then return cb(vim.trim(res.stderr or "curl failed")) end
        local out = res.stdout or ""
        local text, status = out:match("^(.*)\n(%d+)$")
        local okj, data = pcall(vim.json.decode, text or "")
        if status ~= "200" then
          local msg = okj and type(data) == "table" and type(data.error) == "table" and data.error.message
          return cb("llama-server answered " .. tostring(status) .. ": " .. (msg or (text or ""):sub(1, 200)))
        end
        if not okj then return cb("llama-server sent something that isn't JSON") end
        cb(nil, data)
      end)
    end)
  if not ok then
    if cb then vim.schedule(function() cb(tostring(obj)) end) end
    return nil
  end
  return obj
end

local function buf_path(buf)
  local name = api.nvim_buf_get_name(buf)
  return name ~= "" and vim.fn.fnamemodify(name, ":p") or ""
end

local function is_enabled(buf)
  if not cfg.enabled or not api.nvim_buf_is_valid(buf) then return false end
  if vim.bo[buf].buftype ~= "" or not vim.bo[buf].modifiable then return false end
  if cfg.filetypes[vim.bo[buf].filetype] == false then return false end
  local p = buf_path(buf)
  if p ~= "" and core.excluded(cfg.record.exclude, p) then return false end -- never send these to the model
  return true
end

-- The buffer's lines as VS Code counts them: a file ending in a newline has one more,
-- empty, last line. Keeps requests and logs the same in both editors.
local function doc_lines(buf)
  local lines = api.nvim_buf_get_lines(buf, 0, -1, false)
  if vim.bo[buf].eol or vim.bo[buf].fixeol then lines[#lines + 1] = "" end
  return lines
end

local function slice(t, i, j)
  local out = {}
  for k = math.max(1, i), math.min(#t, j) do out[#out + 1] = t[k] end
  return out
end

-- ------------------------------------------------------------ extra context ---
-- Chunks of recently seen code sent with each request (llama.vscode's ring buffer).

local extra = { chunks = {}, lines = {}, queued = {}, queued_lines = {}, last_start = 0, last_pick = -9999 }

local function pick_chunk(lines, no_mod, evict, buf)
  if no_mod and vim.bo[buf].modified then return end
  if cfg.context.chunks <= 0 or #lines < 3 then return end
  local size = cfg.context.chunk_lines
  local new
  if #lines + 1 < size then new = lines
  else
    local start = math.floor(math.random() * math.max(0, #lines - size / 2 + 1))
    local stop = math.min(start + size / 2, #lines)
    new = slice(lines, start + 1, stop)
  end
  local text = table.concat(new, "\n") .. "\n"
  if evict then
    for _, c in ipairs(extra.chunks) do if c.text == text then return end end
    for _, c in ipairs(extra.queued) do if c.text == text then return end end
    for i = #extra.chunks, 1, -1 do
      if core.jaccard(extra.lines[i], new) > 0.9 then
        table.remove(extra.chunks, i)
        table.remove(extra.lines, i)
      end
    end
    for i = #extra.queued, 1, -1 do
      if core.jaccard(extra.queued_lines[i], new) > 0.9 then
        table.remove(extra.queued, i)
        table.remove(extra.queued_lines, i)
      end
    end
  end
  if #extra.queued >= 16 then
    table.remove(extra.queued, 1)
    table.remove(extra.queued_lines, 1)
  end
  extra.queued[#extra.queued + 1] = { text = text, time = now_ms(), filename = buf_path(buf) }
  extra.queued_lines[#extra.queued_lines + 1] = new
end

local function pick_around_cursor(buf, row0)
  local half = cfg.context.chunk_lines / 2
  local n = api.nvim_buf_line_count(buf)
  pick_chunk(api.nvim_buf_get_lines(buf, math.max(0, row0 - half), math.min(row0 + half, n - 1) + 1, false), true, true, buf)
end

local function add_context_chunks(buf, row0)
  if math.abs(row0 - extra.last_pick) <= 32 then return end
  local n = api.nvim_buf_line_count(buf)
  local last = n - 1
  local function lines(a, b) return api.nvim_buf_get_lines(buf, a, b + 1, false) end
  pick_chunk(lines(math.max(0, row0 - cfg.context.scope_lines), math.max(0, row0 - cfg.prefix_lines)), false, false, buf)
  pick_chunk(lines(math.min(last, row0 + cfg.suffix_lines), math.min(last, row0 + cfg.suffix_lines + cfg.context.chunk_lines)),
             false, false, buf)
  extra.last_pick = row0
end

local function ring_update()
  local buf = api.nvim_get_current_buf()
  if not is_enabled(buf) then return end
  if #extra.queued == 0 or now_ms() - extra.last_start < 3000 then return end
  extra.chunks[#extra.chunks + 1] = table.remove(extra.queued, 1)
  extra.lines[#extra.lines + 1] = table.remove(extra.queued_lines, 1)
  while #extra.chunks > cfg.context.chunks do
    table.remove(extra.chunks, 1)
    table.remove(extra.lines, 1)
  end
  post(core.request_payload(server_cfg(), true, "", "", extra.chunks, "", nil), nil)
end

local save_timer = uv.new_timer()
local function on_save_context(buf)
  save_timer:stop()
  save_timer:start(1000, 0, vim.schedule_wrap(function()
    if not api.nvim_buf_is_valid(buf) or not is_enabled(buf) then return end
    if api.nvim_get_current_buf() == buf then
      pick_around_cursor(buf, api.nvim_win_get_cursor(0)[1] - 1)
    else
      pick_chunk(api.nvim_buf_get_lines(buf, 0, -1, false), true, true, buf)
    end
  end))
end

-- --------------------------------------------------------------------- view ---

local function hide()
  if shown and api.nvim_buf_is_valid(shown.buf) then api.nvim_buf_clear_namespace(shown.buf, ns, 0, -1) end
  shown = nil
end

-- Tabs in s as spaces, for text that starts at screen column w (0-based).
local function expand_tabs(s, w, ts)
  if not s:find("\t", 1, true) then return s end
  local out = {}
  for seg, tab in s:gmatch("([^\t]*)(\t?)") do
    out[#out + 1] = seg
    w = w + vim.fn.strdisplaywidth(seg, w)
    if tab ~= "" then
      local n = ts - w % ts
      out[#out + 1] = string.rep(" ", n)
      w = w + n
    end
  end
  return table.concat(out)
end

-- A line of chunks without empty ones. Since Neovim 0.13 an empty last chunk in a
-- virtual line stretches its highlight to the end of the screen line.
local function chunks(...)
  local out = {}
  for _, c in ipairs({ ... }) do
    if c[1] ~= "" then out[#out + 1] = c end
  end
  return out
end

local function render()
  if not shown then return end
  local buf = shown.buf
  api.nvim_buf_clear_namespace(buf, ns, 0, -1)
  local lines = core.split_lines(shown.items[shown.index])
  local info = #shown.items > 1 and string.format("  (%d/%d)", shown.index, #shown.items) or ""
  local hl, hl_info = "FimLocalSuggestion", "FimLocalInfo"
  local opts = { virt_text_pos = "inline", hl_mode = "combine" }
  -- Inline text is drawn as is, so line up its tabs here; virtual lines lay out tabs
  -- by 'tabstop' themselves.
  local cur = api.nvim_buf_get_lines(buf, shown.row - 1, shown.row, false)[1] or ""
  local first = expand_tabs(lines[1], vim.fn.strdisplaywidth(cur:sub(1, shown.col)), vim.bo[buf].tabstop)
  if #lines > 1 then
    opts.virt_text = chunks({ first, hl })
    local vl = {}
    for i = 2, #lines do vl[#vl + 1] = chunks({ lines[i], hl }) end
    vl[#vl] = chunks({ lines[#lines], hl }, { info, hl_info })
    opts.virt_lines = vl
  else
    opts.virt_text = chunks({ first, hl }, { info, hl_info })
  end
  if #opts.virt_text == 0 then opts.virt_text = nil end
  api.nvim_buf_set_extmark(buf, ns, shown.row - 1, shown.col, opts)
end

function M.visible()
  if not shown or shown.buf ~= api.nvim_get_current_buf() then return false end
  local c = api.nvim_win_get_cursor(0)
  return c[1] == shown.row and c[2] == shown.col
end

-- ------------------------------------------------------------------ request ---

local function cache_future(buf, input_prefix, input_suffix, prompt, lines)
  if prefetching then return end
  local f_prefix, f_prompt = input_prefix, prompt .. lines[1]
  if #lines > 1 then
    f_prefix = input_prefix .. prompt .. table.concat(slice(lines, 1, #lines - 1), "\n") .. "\n"
    f_prompt = lines[#lines]
    local pl = core.split_lines(f_prefix:sub(1, -2))
    if #pl > cfg.prefix_lines then f_prefix = table.concat(slice(pl, #pl - cfg.prefix_lines + 1, #pl), "\n") .. "\n" end
  end
  local key = f_prefix .. "|" .. input_suffix .. "|" .. f_prompt
  if cache.get(key) ~= nil then return end
  prefetching = true
  local indent = #(prompt:match("^%s*") or "")
  post(core.request_payload(server_cfg(), false, f_prefix, input_suffix, extra.chunks, f_prompt, indent), function(err, data)
    prefetching = false
    if err then return end
    local texts = core.confident_completions(data, cfg.min_confidence)
    local any = false
    for _, t in ipairs(texts) do if t:match("%S") then any = true end end
    if not any then return end
    local out = {}
    for i, t in ipairs(texts) do out[i] = table.concat(core.remove_trailing_new_lines(core.split_lines(t)), "\n") end
    cache.put(key, out)
  end)
end

local function cache_future_accept_line(input_prefix, input_suffix, prompt, lines)
  if #lines > 1 then
    local key = input_prefix .. prompt .. lines[1] .. "\n" .. "|" .. input_suffix .. "|" .. ""
    if cache.get(key) == nil then cache.put(key, { table.concat(slice(lines, 2, #lines), "\n") }) end
  end
end

-- The answer for request ctx arrived (or came from the cache): show it and log it.
local function finish(ctx, completions, fresh, cached)
  local buf = ctx.buf
  if ctx.gen ~= gen or not api.nvim_buf_is_valid(buf) or api.nvim_get_current_buf() ~= buf then return end
  if api.nvim_buf_get_changedtick(buf) ~= ctx.tick or api.nvim_get_mode().mode:sub(1, 1) ~= "i" then return end
  local c = api.nvim_win_get_cursor(0)
  if c[1] ~= ctx.row or c[2] ~= ctx.col then return end
  state = cached and "C" or ""

  local offset = 0
  if rec and rec.ensure_open(buf) then offset = rec.offset16(buf, rec.byte_offset(buf, ctx.row - 1, ctx.col)) end
  local request = { input_prefix = ctx.input_prefix, input_suffix = ctx.input_suffix, prompt = ctx.prompt,
                    n_indent = ctx.nindent, input_extra = ctx.chunks }

  if not completions or #completions == 0 then
    -- Held back as unsure: nothing shown, but logged, since what you write here is
    -- still a training example and tells whether the bar is set right.
    if fresh and rec then
      local raw, any = {}, false
      for i, r in ipairs(fresh.raw) do
        raw[i] = r:gsub("\n+$", "")
        if r:match("%S") then any = true end
      end
      if any then
        rec.on_suggest({ id = tostring(next_id), buf = buf, offset = offset, cached = false, request = request,
                         completions = raw, shown = {}, hidden = true, confidence = fresh.confidence })
        next_id = next_id + 1
      end
    end
    return
  end

  local doc = doc_lines(buf)
  local kept, first_lines = {}, nil
  for _, comp in ipairs(completions) do
    local lines = core.remove_trailing_new_lines(core.split_lines(comp))
    if not core.should_discard(lines, doc, ctx.row, ctx.line_prefix, ctx.line_suffix) then
      kept[#kept + 1] = core.update_suggestion(lines, ctx.line_suffix)
      first_lines = first_lines or lines
    end
  end
  if #kept == 0 then return end -- only repeats of the code around it: not a suggestion at all
  if not cached then cache.put(ctx.key, kept) end

  local id = tostring(next_id)
  next_id = next_id + 1
  local items = {}
  for i, k in ipairs(kept) do items[i] = core.remove_leading_spaces(k, ctx.spaces) end
  shown = { id = id, buf = buf, row = ctx.row, col = ctx.col, items = items, index = 1 }
  if rec then
    rec.on_suggest({ id = id, buf = buf, offset = offset, cached = cached, request = request, completions = kept,
                     shown = items, confidence = fresh and fresh.confidence or nil })
  end
  render()

  vim.schedule(function()
    if not ctx.line_suffix:match("%S") then
      cache_future(buf, ctx.input_prefix, ctx.input_suffix, ctx.prompt, first_lines)
      cache_future_accept_line(ctx.input_prefix, ctx.input_suffix, ctx.prompt, first_lines)
    end
    if api.nvim_buf_is_valid(buf) then add_context_chunks(buf, ctx.row - 1) end
  end)
end

function M.trigger(manual)
  hide()
  local buf = api.nvim_get_current_buf()
  if not is_enabled(buf) or api.nvim_get_mode().mode:sub(1, 1) ~= "i" then return end
  if job then pcall(function() job:kill(15) end) job = nil end
  gen = gen + 1
  extra.last_start = now_ms()

  local cur = api.nvim_win_get_cursor(0)
  local row, col = cur[1], cur[2]
  local doc = doc_lines(buf)
  local line = doc[row] or ""
  local line_prefix, line_suffix = line:sub(1, col), line:sub(col + 1)
  if not manual and #line_suffix > cfg.max_line_suffix then return end
  local prompt, spaces = line_prefix, 0
  if line_prefix:match("^[ \t]*$") then
    prompt = ""
    spaces = #line_prefix
  end
  local ctx = {
    gen = gen, buf = buf, row = row, col = col, tick = api.nvim_buf_get_changedtick(buf),
    line_prefix = line_prefix, line_suffix = line_suffix, prompt = prompt, spaces = spaces,
    nindent = #(line:match("^%s*") or ""),
    input_prefix = table.concat(slice(doc, row - cfg.prefix_lines, row - 1), "\n") .. "\n",
    input_suffix = line_suffix .. "\n" .. table.concat(slice(doc, row + 1, row + cfg.suffix_lines), "\n") .. "\n",
    chunks = vim.deepcopy(extra.chunks),
  }
  ctx.key = ctx.input_prefix .. "|" .. ctx.input_suffix .. "|" .. prompt

  local hit = core.cached_completion(cache, ctx.input_prefix, ctx.input_suffix, prompt)
  if not force_new and hit ~= nil then
    return finish(ctx, hit, nil, true)
  end
  force_new = false
  state = "…"
  job = post(core.request_payload(server_cfg(), false, ctx.input_prefix, ctx.input_suffix, ctx.chunks, prompt, ctx.nindent),
    function(err, data)
      if ctx.gen == gen then job = nil end
      if err then
        if err ~= "cancelled" and ctx.gen == gen then notify_error(err) end
        return
      end
      local texts, raw, confidence = core.confident_completions(data, cfg.min_confidence)
      finish(ctx, texts, { raw = raw, confidence = confidence }, false)
    end)
end

function M.trigger_no_cache()
  force_new = true
  M.trigger(true)
end

-- ------------------------------------------------------------------- accept ---

-- Insert text at the cursor. In Insert mode this goes through nvim_paste, which records
-- it for redo, so `.` repeats the accepted text with what you typed (as Neovim's own
-- inline completion does); elsewhere, or if the paste is refused, set the text directly.
local function insert_at(buf, row, col, text)
  if api.nvim_get_mode().mode:sub(1, 1) == "i" then
    local ok, done = pcall(api.nvim_paste, text, false, -1)
    if ok and done then return end
  end
  local lines = core.split_lines(text)
  api.nvim_buf_set_text(buf, row - 1, col, row - 1, col, lines)
  if #lines == 1 then
    api.nvim_win_set_cursor(0, { row, col + #lines[1] })
  else
    api.nvim_win_set_cursor(0, { row + #lines - 1, #lines[#lines] })
  end
end

-- kind: "full" (the whole suggestion), "line" or "word". Returns false when none is shown.
function M.accept(kind)
  if not M.visible() then return false end
  local s = shown
  local item = s.items[s.index]
  local text = kind == "full" and item or core.first_part(item, kind)
  hide()
  if text == "" then return true end
  insert_at(s.buf, s.row, s.col, text)
  if rec then rec.on_accept({ id = s.id, buf = s.buf, kind = kind, index = s.index - 1, text = text }) end
  return true
end

function M.cycle(step)
  if not M.visible() or #shown.items < 2 then return end
  shown.index = (shown.index - 1 + step) % #shown.items + 1
  render()
end

-- -------------------------------------------------------------------- keys ---

-- Map key in insert mode to fn; when fn does nothing, the key does what it did before.
local function map(key, fn, desc)
  if not key or key == "" then return end
  local prev = vim.fn.maparg(key, "i", false, true)
  local raw = api.nvim_replace_termcodes(key, true, false, true)
  vim.keymap.set("i", key, function()
    if fn() then return end
    if type(prev) == "table" and prev.lhs then
      if prev.callback then
        local r = prev.callback()
        if prev.expr == 1 and type(r) == "string" then
          api.nvim_feedkeys(prev.replace_keycodes == 1 and api.nvim_replace_termcodes(r, true, false, true) or r,
                            prev.noremap == 1 and "n" or "m", false)
        end
        return
      end
      if prev.rhs and prev.rhs ~= "" then
        local rhs = prev.rhs
        if prev.expr == 1 then rhs = api.nvim_eval(rhs) end
        api.nvim_feedkeys(api.nvim_replace_termcodes(rhs, true, false, true), prev.noremap == 1 and "n" or "m", false)
        return
      end
    end
    -- An unmapped Alt chord in Insert mode acts like <Esc> and a key, so it would leave
    -- Insert mode; with nothing to accept it does nothing instead.
    if key:match("^<[AaMm]%-") then return end
    api.nvim_feedkeys(raw, "n", false)
  end, { desc = desc, silent = true })
end

-- ------------------------------------------------------------------ buffers ---

local function attach(buf)
  if attached[buf] or not rec or not api.nvim_buf_is_loaded(buf) then return end
  attached[buf] = true
  api.nvim_buf_attach(buf, false, {
    on_bytes = function(_, b, _, row, col, start, _, _, old_len, new_rows, new_cols, new_len)
      if rec then rec.on_bytes(b, row, col, start, old_len, new_rows, new_cols, new_len) end
    end,
    on_reload = function(_, b)
      if rec then rec.forget(b) end
    end,
    on_detach = function(_, b)
      attached[b] = nil
    end,
  })
end

function M.status()
  local s = cfg and cfg.enabled and ("FIM" .. (state ~= "" and (" " .. state) or "")) or "FIM off"
  if not rec then return s end
  return s .. (rec.is_paused() and " ⏸" or " ●")
end

local function command(o)
  local a = o.fargs[1] or "status"
  if a == "on" or a == "off" or a == "toggle" then
    cfg.enabled = (a == "on") or (a == "toggle" and not cfg.enabled)
    if not cfg.enabled then hide() end
  elseif a == "pause" or a == "resume" then
    if rec then rec.set_paused(a == "pause") end
  elseif a == "log" then
    print(rec and rec.file or "recording is off")
    return
  elseif a ~= "status" then
    vim.notify("FIM Local: :FimLocal on|off|toggle|pause|resume|log|status", vim.log.levels.WARN)
    return
  end
  print("FIM Local: completions " .. (cfg.enabled and "on" or "off") .. " (" .. cfg.endpoint .. "), " ..
        (not rec and "recording off" or rec.is_paused() and "recording paused" or ("recording to " .. rec.file)))
end

function M.setup(opts)
  if cfg then return end
  -- vim.system and inline virtual text both arrived in 0.10.
  if vim.fn.has("nvim-0.10") == 0 then
    local v = vim.version()
    vim.notify(string.format("FIM Local needs Neovim 0.10 or newer (this is %d.%d)", v.major, v.minor),
               vim.log.levels.ERROR)
    return
  end
  cfg = vim.tbl_deep_extend("force", defaults, opts or {})
  local _, err = core.infill_url(cfg.endpoint)
  if err then vim.notify("FIM Local: " .. err, vim.log.levels.ERROR) end
  math.randomseed(os.time())
  cache = core.lru(cfg.cache_size)
  if cfg.record.enabled then
    rec = recorder.create({ output_directory = cfg.record.output_directory, exclude = cfg.record.exclude,
                            max_file_bytes = cfg.record.max_file_bytes })
  end
  api.nvim_set_hl(0, "FimLocalSuggestion", { link = "Comment", default = true })
  api.nvim_set_hl(0, "FimLocalInfo", { link = "NonText", default = true })

  local km = cfg.keymaps
  -- While the built-in completion menu is open, Tab and Shift+Tab stay with the menu, as in VS Code.
  -- nvim-cmp and blink.cmp map keys in the buffer, so they see the key first anyway.
  local menu_open = function() return vim.fn.pumvisible() == 1 end
  map(km.accept, function() return not menu_open() and M.accept("full") end, "FIM Local: accept suggestion")
  map(km.accept_line, function() return not menu_open() and M.accept("line") end, "FIM Local: accept first line")
  map(km.accept_word, function() return M.accept("word") end, "FIM Local: accept next word")
  map(km.next, function() if M.visible() then M.cycle(1) return true end end, "FIM Local: next suggestion")
  map(km.prev, function() if M.visible() then M.cycle(-1) return true end end, "FIM Local: previous suggestion")
  if km.trigger and km.trigger ~= "" then
    vim.keymap.set("i", km.trigger, function() M.trigger(true) end, { desc = "FIM Local: suggest now", silent = true })
  end

  local group = api.nvim_create_augroup("FimLocal", { clear = true })
  local au = function(ev, fn) api.nvim_create_autocmd(ev, { group = group, callback = fn }) end
  au({ "BufReadPost", "BufNewFile" }, function(a)
    attach(a.buf)
    if rec then rec.ensure_open(a.buf) end
  end)
  au("BufEnter", function(a)
    attach(a.buf)
    if rec then rec.on_focus(a.buf) end
    if is_enabled(a.buf) then
      vim.schedule(function()
        if api.nvim_buf_is_valid(a.buf) and api.nvim_get_current_buf() == a.buf then
          pick_around_cursor(a.buf, api.nvim_win_get_cursor(0)[1] - 1)
        end
      end)
    end
  end)
  au("BufWritePost", function(a)
    if rec then rec.on_save(a.buf) end
    on_save_context(a.buf)
  end)
  au("BufUnload", function(a)
    if rec then rec.on_close(a.buf) end
  end)
  au({ "CursorMoved", "CursorMovedI" }, function(a)
    if shown and not M.visible() then hide() end
    if rec then
      local c = api.nvim_win_get_cursor(0)
      rec.on_cursor(a.buf, c[1] - 1, c[2])
    end
  end)
  au({ "TextChangedI", "InsertEnter" }, function()
    hide()
    if not cfg.enabled or not cfg.auto then return end
    timer:stop()
    timer:start(cfg.debounce_ms, 0, vim.schedule_wrap(function() M.trigger(false) end))
  end)
  au({ "InsertLeave", "BufLeave" }, function()
    timer:stop()
    gen = gen + 1
    if job then pcall(function() job:kill(15) end) job = nil end
    hide()
  end)
  au("VimLeavePre", function()
    if rec then rec.close() end
  end)

  local ring = uv.new_timer()
  ring:start(cfg.context.update_ms, cfg.context.update_ms, vim.schedule_wrap(ring_update))

  api.nvim_create_user_command("FimLocal", command, {
    nargs = "?",
    complete = function() return { "on", "off", "toggle", "pause", "resume", "log", "status" } end,
  })

  -- Buffers already open when the plugin loads.
  for _, b in ipairs(api.nvim_list_bufs()) do
    if api.nvim_buf_is_loaded(b) then
      attach(b)
      if rec then rec.ensure_open(b) end
    end
  end
end

return M
