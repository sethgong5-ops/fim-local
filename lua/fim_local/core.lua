-- Pure Lua parts of FIM Local for Neovim: no editor calls, so they can be tested alone.
-- The completion logic is a port of extension/completion.js (itself from llama.vscode,
-- MIT, see NOTICE), so suggestions behave the same in both editors.
local M = {}

-- ------------------------------------------------------------------ json ---
-- A small encoder, so this file needs no editor and its tests run in plain Lua. An empty
-- Lua table could be an empty list or an empty object; M.array marks it as a list.

local ARRAY = {}
function M.array(t)
  return setmetatable(t or {}, ARRAY)
end

local escapes = { ['"'] = '\\"', ["\\"] = "\\\\", ["\b"] = "\\b", ["\f"] = "\\f",
                  ["\n"] = "\\n", ["\r"] = "\\r", ["\t"] = "\\t" }

local function enc_string(s)
  return '"' .. s:gsub('[%c"\\]', function(c)
    return escapes[c] or string.format("\\u%04x", c:byte())
  end) .. '"'
end

M.null = setmetatable({}, { __tostring = function() return "null" end })

local function encode(v)
  local t = type(v)
  if v == nil or v == M.null then return "null" end
  if t == "string" then return enc_string(v) end
  if t == "boolean" then return v and "true" or "false" end
  if t == "number" then
    if v ~= v or v == math.huge or v == -math.huge then return "null" end
    if v == math.floor(v) and math.abs(v) < 2 ^ 53 then return string.format("%d", v) end
    local s = string.format("%.15g", v)
    if tonumber(s) ~= v then s = string.format("%.17g", v) end
    return s
  end
  if t == "table" then
    if getmetatable(v) == ARRAY or #v > 0 then
      local out = {}
      for i = 1, #v do out[i] = encode(v[i]) end
      return "[" .. table.concat(out, ",") .. "]"
    end
    local keys = {}
    for k in pairs(v) do keys[#keys + 1] = k end
    table.sort(keys)
    local out = {}
    for _, k in ipairs(keys) do out[#out + 1] = enc_string(tostring(k)) .. ":" .. encode(v[k]) end
    return "{" .. table.concat(out, ",") .. "}"
  end
  error("cannot encode " .. t)
end
M.encode = encode

-- ---------------------------------------------------------------- utf-16 ---
-- The log counts offsets in UTF-16 code units, as VS Code does; Neovim counts bytes.

function M.utf16_len(s)
  if not s:find("[\128-\255]") then return #s end
  local cont = select(2, s:gsub("[\128-\191]", ""))
  local four = select(2, s:gsub("[\240-\247]", ""))
  return #s - cont + four
end

-- ---------------------------------------------------------- loopback url ---

-- Returns the /infill URL, or nil and a message for the user.
function M.infill_url(endpoint)
  local host, port, path = endpoint:match("^http://([^/:]+):?(%d*)(/?.*)$")
  local h6, p6, path6 = endpoint:match("^http://%[([^%]]+)%]:?(%d*)(/?.*)$")
  if h6 then host, port, path = "[" .. h6 .. "]", p6, path6 end
  if not host then return nil, "endpoint must start with http:// and name a host: " .. endpoint end
  if host:find("@") or endpoint:match("^http://[^/]*@") then
    return nil, "endpoint must not contain a user name or password"
  end
  local h = host:lower():gsub("^%[", ""):gsub("%]$", "")
  local ok = h == "localhost" or h == "::1" or h == "0:0:0:0:0:0:0:1"
  local a = h:match("^(%d+)%.%d+%.%d+%.%d+$")
  if a and tonumber(a) == 127 then ok = true end
  if not ok then return nil, "endpoint must be on this computer (localhost or 127.0.0.1), not " .. h end
  path = (path or ""):gsub("/+$", "")
  return "http://" .. host .. (port ~= "" and (":" .. port) or "") .. path .. "/infill"
end

-- --------------------------------------------------------------- payload ---

function M.request_payload(cfg, no_predict, input_prefix, input_suffix, chunks, prompt, nindent)
  local extra = M.array({})
  for i, c in ipairs(chunks or {}) do extra[i] = { text = c.text, time = c.time, filename = c.filename } end
  if no_predict then
    return { id_slot = 0, input_prefix = input_prefix, input_suffix = input_suffix, input_extra = extra,
             prompt = prompt, n_predict = 0, samplers = M.array({}), cache_prompt = true,
             t_max_prompt_ms = cfg.t_max_prompt_ms, t_max_predict_ms = 1 }
  end
  local p = { id_slot = 0, input_prefix = input_prefix, input_suffix = input_suffix, input_extra = extra,
              prompt = prompt, n_predict = cfg.n_predict, n_cmpl = cfg.max_parallel_completions,
              n_probs = 1, -- each token's probability, so unsure lines can be left out
              top_k = 40, top_p = 0.99, stream = false, samplers = M.array({ "top_k", "top_p", "infill" }),
              cache_prompt = true, t_max_prompt_ms = cfg.t_max_prompt_ms, t_max_predict_ms = cfg.t_max_predict_ms }
  if nindent and nindent > 0 then p.n_indent = nindent end
  return p
end

-- ------------------------------------------------------------ confidence ---

local function count_newlines(s)
  return select(2, s:gsub("\n", ""))
end

local function split_lines(s)
  local out = {}
  for line in (s .. "\n"):gmatch("(.-)\n") do out[#out + 1] = line end
  return out
end
M.split_lines = split_lines

-- The lines of one /infill result the model was sure of: every token on a line had at
-- least min_confidence probability; cut before the first line that didn't. confidence
-- is the lowest probability on the first line (nil without probabilities or gate).
function M.confident_part(item, min_confidence)
  local content = (type(item) == "table" and type(item.content) == "string") and item.content or ""
  local probs = type(item) == "table" and (item.completion_probabilities or item.probs) or nil
  if not (type(min_confidence) == "number" and min_confidence > 0) or type(probs) ~= "table" or #probs == 0 then
    return content, nil
  end
  local total = #content -- bytes, as llama-server's token bytes are
  local mins = { 1 }
  local line, seen = 1, 0
  for _, p in ipairs(probs) do
    if seen >= total then break end
    local tok = type(p.token) == "string" and p.token or ""
    local n = type(p.bytes) == "table" and #p.bytes or #tok
    if n > 0 then
      local prob = 1
      if type(p.prob) == "number" then prob = p.prob
      elseif type(p.logprob) == "number" then prob = math.exp(p.logprob) end
      mins[line] = math.min(mins[line] or 1, prob)
      seen = seen + n
      for _ = 1, count_newlines(tok) do
        line = line + 1
        mins[line] = 1
      end
    end
  end
  local lines = split_lines(content)
  local keep = 0
  while keep < #lines and (mins[keep + 1] or 1) >= min_confidence do keep = keep + 1 end
  local kept = {}
  for i = 1, keep do kept[i] = lines[i] end
  return table.concat(kept, "\n"), math.floor(mins[1] * 1000 + 0.5) / 1000
end

local function contains(t, v)
  for _, x in ipairs(t) do if x == v then return true end end
  return false
end

-- texts: suggestions to show; raw: every suggestion as written; confidence per raw.
function M.confident_completions(data, min_confidence)
  local items = {}
  if type(data) == "table" then
    if #data > 0 then items = data elseif data.content ~= nil then items = { data } end
  end
  local texts, raw, confidence = {}, {}, {}
  for _, it in ipairs(items) do
    local r = (type(it) == "table" and type(it.content) == "string") and it.content or ""
    if not contains(raw, r) then
      local text, conf = M.confident_part(it, min_confidence)
      raw[#raw + 1] = r
      confidence[#confidence + 1] = conf == nil and M.null or conf
      if text:match("%S") and not contains(texts, text) then texts[#texts + 1] = text end
    end
  end
  return texts, raw, confidence
end

-- ------------------------------------------------------------- trimming ---

function M.remove_trailing_new_lines(lines)
  while #lines > 0 and not lines[#lines]:match("%S") do table.remove(lines) end
  return lines
end

function M.remove_leading_spaces(s, n)
  local i = 0
  while i < #s and i < n do
    local c = s:sub(i + 1, i + 1)
    if c ~= " " and c ~= "\t" then break end
    i = i + 1
  end
  return s:sub(i + 1)
end

local function trim(s) return (s:gsub("^%s+", ""):gsub("%s+$", "")) end

-- doc_lines: every line of the buffer; row: cursor line, 1-based.
function M.should_discard(lines, doc_lines, row, line_prefix, line_suffix)
  local count = #doc_lines
  if #lines == 0 then return true end
  if #lines == 1 and trim(lines[1]) == "" then return true end
  if row == count then return false end
  local function rest_matches(from, start)
    for i = start, #lines do
      local r = from + (i - start)
      if r > count or lines[i] ~= doc_lines[r] then return false end
    end
    return true
  end
  if #lines > 1 and (trim(lines[1]) == "" or trim(lines[1]) == trim(line_suffix)) and rest_matches(row + 1, 2) then
    return true
  end
  if #lines == 1 and lines[1] == line_suffix then return true end
  local first = row + 1
  while first <= count and trim(doc_lines[first]) == "" do first = first + 1 end
  if first > count then return false end
  if line_prefix .. lines[1] == doc_lines[first] then
    if #lines == 1 then return true end
    if #lines == 2 and first + 1 <= count and lines[2] == doc_lines[first + 1]:sub(1, #lines[2]) then return true end
    if #lines > 2 and rest_matches(first + 1, 2) then return true end
  end
  return false
end

function M.update_suggestion(lines, line_suffix)
  if line_suffix:match("%S") then
    if #line_suffix > 0 and lines[1]:sub(-#line_suffix) == line_suffix then
      return lines[1]:sub(1, #lines[1] - #line_suffix)
    end
    if #lines > 1 then return lines[1] end
  end
  return table.concat(lines, "\n")
end

-- What accept-line and accept-word insert from suggestion s.
function M.first_part(s, kind)
  local lines = split_lines(s)
  if kind == "word" then
    local function word(l) return (l:match("^[ \t]*") or "") .. (l:gsub("^[ \t]+", ""):match("^[^ ]*") or "") end
    local w = word(lines[1])
    if w == "" and #lines > 1 then return "\n" .. word(lines[2]) end
    return w
  end
  local text = lines[1] or ""
  if not text:match("%S") and #lines > 1 then text = "\n" .. lines[2] end
  return text
end

-- -------------------------------------------------------------- lru cache ---

function M.lru(capacity)
  local self = { capacity = math.max(1, capacity), map = {}, order = {} }
  local function touch(k)
    for i, x in ipairs(self.order) do
      if x == k then table.remove(self.order, i) break end
    end
    self.order[#self.order + 1] = k
  end
  function self.get(k)
    local v = self.map[k]
    if v ~= nil then touch(k) end
    return v
  end
  function self.put(k, v)
    self.map[k] = v
    touch(k)
    while #self.order > self.capacity do self.map[table.remove(self.order, 1)] = nil end
  end
  return self
end

-- A cached suggestion for this prompt, or for a shorter prompt whose suggestion
-- starts with what was typed since (llama.vscode's getCachedCompletion).
function M.cached_completion(cache, input_prefix, input_suffix, prompt)
  local hit = cache.get(input_prefix .. "|" .. input_suffix .. "|" .. prompt)
  if hit ~= nil then return hit end
  for i = #prompt, 0, -1 do
    local result = cache.get(input_prefix .. "|" .. input_suffix .. "|" .. prompt:sub(1, i))
    if result ~= nil then
      local cut = prompt:sub(i + 1)
      local out = {}
      for _, c in ipairs(result) do
        if c:sub(1, #cut) == cut then out[#out + 1] = c:sub(#cut + 1) end
      end
      if #out > 0 then return out end
    end
  end
  return nil
end

-- ------------------------------------------------------------ extra chunks ---

function M.jaccard(a, b)
  if #a == 0 and #b == 0 then return 1 end
  local sa, sb, union, inter = {}, {}, {}, 0
  for _, x in ipairs(a) do sa[x] = true; union[x] = true end
  for _, x in ipairs(b) do sb[x] = true; union[x] = true end
  local n = 0
  for x in pairs(union) do
    n = n + 1
    if sa[x] and sb[x] then inter = inter + 1 end
  end
  return inter / n
end

-- ---------------------------------------------------------------- globs ---

function M.glob_to_pattern(glob)
  local p = glob:lower():gsub("[%^%$%(%)%%%.%[%]%+%-]", "%%%0"):gsub("%*", ".*"):gsub("%?", ".")
  return "^" .. p .. "$"
end

function M.excluded(patterns, path)
  local base = (path:match("[^/\\]+$") or path):lower()
  for _, g in ipairs(patterns or {}) do
    if base:match(M.glob_to_pattern(g)) then return true end
  end
  return false
end

return M
