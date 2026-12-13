"use strict";
const test = require("node:test");
const assert = require("node:assert");
const http = require("http");
const { checkEndpoint, isLoopbackHost, createServer, requestPayload } = require("../server.js");

test("only loopback http endpoints are accepted", () => {
  for (const ok of ["http://127.0.0.1:8012", "http://localhost:8012/", "http://[::1]:8012", "http://127.8.9.10:1"]) checkEndpoint(ok);
  for (const bad of [
    "https://127.0.0.1:8012",
    "http://192.168.1.5:8012",
    "http://10.0.0.1",
    "http://example.com",
    "http://127.0.0.1.example.com",
    "http://localhost.evil.com",
    "http://user:pw@127.0.0.1:8012",
    "http://0.0.0.0:8012",
    "not a url",
  ])
    assert.throws(() => checkEndpoint(bad), undefined, bad);
  assert.ok(isLoopbackHost("[::1]"));
  assert.ok(!isLoopbackHost("::2"));
});

test("payload matches llama.vscode", () => {
  const cfg = { n_predict: 128, max_parallel_completions: 3, t_max_prompt_ms: 500, t_max_predict_ms: 500 };
  assert.deepStrictEqual(requestPayload(cfg, false, "P\n", "S\n", [], "x", 2), {
    id_slot: 0, input_prefix: "P\n", input_suffix: "S\n", input_extra: [], prompt: "x", n_predict: 128, n_cmpl: 3, n_probs: 1,
    top_k: 40, top_p: 0.99, stream: false, samplers: ["top_k", "top_p", "infill"], cache_prompt: true,
    t_max_prompt_ms: 500, t_max_predict_ms: 500, n_indent: 2,
  });
  const warm = requestPayload(cfg, true, "", "", [{ text: "a" }], "", undefined);
  assert.strictEqual(warm.n_predict, 0);
  assert.strictEqual(warm.t_max_predict_ms, 1);
  assert.ok(!("n_indent" in requestPayload(cfg, false, "", "", [], "", 0)));
});

test("posts to /infill on the local server and reports errors", async () => {
  const seen = [];
  const srv = http.createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => {
      seen.push({ url: req.url, body: JSON.parse(body) });
      if (seen.length === 2) {
        res.writeHead(400, { "Content-Type": "application/json" });
        return res.end(JSON.stringify({ error: { message: "bad n_cmpl" } }));
      }
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify([{ content: "a" }, { content: "b" }]));
    });
  });
  await new Promise((r) => srv.listen(0, "127.0.0.1", r));
  const cfg = { endpoint: `http://127.0.0.1:${srv.address().port}/`, n_predict: 8, max_parallel_completions: 2, t_max_prompt_ms: 1, t_max_predict_ms: 1 };
  const s = createServer(() => cfg);
  try {
    const data = await s.getFIMCompletion("p\n", "s\n", "x", [], 0);
    assert.deepStrictEqual(data, [{ content: "a" }, { content: "b" }]);
    assert.strictEqual(seen[0].url, "/infill");
    assert.strictEqual(seen[0].body.prompt, "x");
    await assert.rejects(s.getFIMCompletion("p\n", "s\n", "x", [], 0), /400: bad n_cmpl/);
    cfg.endpoint = "http://192.168.0.2:8012";
    await assert.rejects(async () => s.getFIMCompletion("", "", "", [], 0), /must be on this computer/);
    assert.strictEqual(seen.length, 2);
  } finally {
    srv.close();
  }
});
