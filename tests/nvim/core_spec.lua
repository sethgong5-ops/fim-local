-- Tests for the pure parts: nvim -l tests/nvim/core_spec.lua (from the repo root)
local here = debug.getinfo(1, "S").source:sub(2):match("(.*)/tests/nvim/") or "."
package.path = here .. "/lua/?.lua;" .. here .. "/lua/?/init.lua;" .. package.path
local core = require("fim_local.core")

local failed, passed = 0, 0
local function eq(a, b, msg)
  if a ~= b then error((msg or "") .. ": expected " .. tostring(b) .. ", got " .. tostring(a), 2) end
end
local function test(name, fn)
  local ok, err = pcall(fn)
  if ok then passed = passed + 1 else failed = failed + 1; print("FAIL " .. name .. ": " .. tostring(err)) end
end

test("json keeps empty arrays as arrays", function()
  eq(core.encode({ a = core.array({}), b = {} }), '{"a":[],"b":{}}')
  eq(core.encode({ 1, "x", true, core.null }), '[1,"x",true,null]')
  eq(core.encode("a\"b\\c\n\1"), '"a\\"b\\\\c\\n\\u0001"')
  eq(core.encode("中文"), '"中文"')
  eq(core.encode(0.25), "0.25")
end)

test("utf-16 length", function()
  eq(core.utf16_len("abc"), 3)
  eq(core.utf16_len("é"), 1)
  eq(core.utf16_len("中文"), 2)
  eq(core.utf16_len("😀"), 2)
  eq(core.utf16_len("a😀中"), 4)
end)

test("endpoint must be loopback", function()
  eq(core.infill_url("http://127.0.0.1:8012"), "http://127.0.0.1:8012/infill")
  eq(core.infill_url("http://localhost:8012/"), "http://localhost:8012/infill")
  eq(core.infill_url("http://[::1]:8012"), "http://[::1]:8012/infill")
  eq(core.infill_url("http://127.0.0.1:8012/v1/"), "http://127.0.0.1:8012/v1/infill")
  eq(core.infill_url("http://192.168.1.2:8012"), nil)
  eq(core.infill_url("https://127.0.0.1:8012"), nil)
  eq(core.infill_url("http://user:pw@127.0.0.1:8012"), nil)
  eq(core.infill_url("http://example.com"), nil)
end)

local function tok(t, p) return { token = t, logprob = math.log(p) } end

test("confidence cuts at the first unsure line", function()
  local item = { content = "a = 1\nb = 2\nc = 3", completion_probabilities = {
    tok("a = 1", 0.9), tok("\n", 0.9), tok("b = 2", 0.3), tok("\n", 0.9), tok("c = 3", 0.9) } }
  local text, conf = core.confident_part(item, 0.4)
  eq(text, "a = 1")
  eq(conf, 0.9)
end)

test("unsure first line shows nothing", function()
  local text = core.confident_part({ content = "x\ny", completion_probabilities = { tok("x", 0.1), tok("\ny", 0.9) } }, 0.4)
  eq(text, "")
end)

test("a token ending a line counts for that line", function()
  local text = core.confident_part({ content = "x\ny", completion_probabilities = { tok("x", 0.9), tok("\n", 0.2), tok("y", 0.9) } }, 0.4)
  eq(text, "")
end)

test("stop token after the text is ignored", function()
  local text = core.confident_part({ content = "x", completion_probabilities = { tok("x", 0.9), tok("<eot>", 0.01) } }, 0.4)
  eq(text, "x")
end)

test("no probabilities: nothing is cut", function()
  local text, conf = core.confident_part({ content = "x\ny" }, 0.4)
  eq(text, "x\ny")
  eq(conf, nil)
end)

test("gate off at 0", function()
  eq(core.confident_part({ content = "x", completion_probabilities = { tok("x", 0.01) } }, 0), "x")
end)

test("post-sampling prob form", function()
  eq(core.confident_part({ content = "x\ny", probs = { { token = "x\n", prob = 0.9 }, { token = "y", prob = 0.1 } } }, 0.4), "x")
end)

test("a Chinese character split over tokens counts by bytes", function()
  -- "中" is 3 bytes; the server cuts token text where it splits a character.
  local item = { content = "中\nb", completion_probabilities = {
    { token = "", bytes = { 228, 184 }, prob = 0.9 }, { token = "中", bytes = { 173 }, prob = 0.9 },
    { token = "\n", prob = 0.9 }, { token = "b", prob = 0.1 } } }
  eq(core.confident_part(item, 0.4), "中")
end)

test("completions: repeats dropped, raw kept", function()
  local texts, raw, conf = core.confident_completions({
    { content = "a", completion_probabilities = { tok("a", 0.9) } },
    { content = "a", completion_probabilities = { tok("a", 0.9) } },
    { content = "b", completion_probabilities = { tok("b", 0.1) } } }, 0.4)
  eq(#texts, 1); eq(texts[1], "a"); eq(#raw, 2); eq(conf[2], 0.1)
end)

test("discard a suggestion that repeats the next line", function()
  local doc = { "if x:", "    return 1", "" }
  eq(core.should_discard({ "return 1" }, doc, 1, "", ""), false)
  eq(core.should_discard({ "return 1" }, doc, 1, "    ", ""), true)
  eq(core.should_discard({ "    return 1" }, { "def f():", "", "    return 1", "" }, 2, "", ""), true)
  eq(core.should_discard({ "" }, doc, 1, "", ""), true)
end)

test("update suggestion with text after the cursor", function()
  eq(core.update_suggestion({ "foo)" }, ")"), "foo")
  eq(core.update_suggestion({ "foo", "bar" }, ")"), "foo")
  eq(core.update_suggestion({ "foo", "bar" }, ""), "foo\nbar")
end)

test("accept line and word", function()
  eq(core.first_part("  foo bar\nbaz", "line"), "  foo bar")
  eq(core.first_part("  foo bar\nbaz", "word"), "  foo")
  eq(core.first_part("\n  next one", "line"), "\n  next one")
  eq(core.first_part("\n  next one", "word"), "\n  next")
end)

test("leading spaces removed up to n", function()
  eq(core.remove_leading_spaces("    x", 2), "  x")
  eq(core.remove_leading_spaces("\tx", 4), "x")
end)

test("cache serves what was typed since", function()
  local c = core.lru(2)
  c.put("P|S|fo", { "obar()" })
  local hit = core.cached_completion(c, "P", "S", "foob")
  eq(hit and hit[1], "ar()")
  eq(core.cached_completion(c, "P", "S", "fox"), nil)
  c.put("k2", { 1 }); c.put("k3", { 1 })
  eq(c.get("P|S|fo"), nil, "evicted")
end)

test("payload asks for probabilities and keeps arrays", function()
  local p = core.request_payload({ n_predict = 128, max_parallel_completions = 3, t_max_prompt_ms = 500, t_max_predict_ms = 500 },
    false, "pre\n", "\n", {}, "x", 4)
  eq(p.n_probs, 1); eq(p.n_indent, 4)
  local s = core.encode(p)
  assert(s:find('"input_extra":%[%]'), s)
  assert(s:find('"samplers":%["top_k","top_p","infill"%]'), s)
end)

test("exclude globs", function()
  eq(core.excluded({ "*.env", ".env*" }, "/a/b/.env.local"), true)
  eq(core.excluded({ "*.env" }, "/a/b/main.lua"), false)
  eq(core.excluded({ "secret?.txt" }, "/x/Secret1.txt"), true)
end)

print(string.format("%d passed, %d failed", passed, failed))
if failed > 0 then os.exit(1) end
