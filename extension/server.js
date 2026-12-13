// Talks to llama-server on this machine. Only plain http to a loopback address is
// allowed (localhost, 127.x.x.x, ::1), so your code never leaves the computer.
// Request payloads follow llama.vscode's LlamaServer.createRequestPayload (MIT, see NOTICE).
"use strict";

const http = require("http");
const net = require("net");

function isLoopbackHost(host) {
  const h = host.replace(/^\[|\]$/g, "").toLowerCase();
  if (h === "localhost") return true;
  if (net.isIPv4(h)) return h.split(".")[0] === "127";
  if (net.isIPv6(h)) return h === "::1" || h === "0:0:0:0:0:0:0:1";
  return false;
}

// Returns a URL object, or throws with a message for the user.
function checkEndpoint(endpoint) {
  let u;
  try {
    u = new URL(endpoint);
  } catch (_) {
    throw new Error(`fimLocal.endpoint is not a URL: ${endpoint}`);
  }
  if (u.protocol !== "http:") throw new Error("fimLocal.endpoint must start with http://");
  if (!isLoopbackHost(u.hostname))
    throw new Error(`fimLocal.endpoint must be on this computer (localhost or 127.0.0.1), not ${u.hostname}`);
  if (u.username || u.password) throw new Error("fimLocal.endpoint must not contain a user name or password");
  return u;
}

const DEFAULT_PARAMS = { top_k: 40, top_p: 0.99, stream: false, samplers: ["top_k", "top_p", "infill"], cache_prompt: true };

function requestPayload(cfg, noPredict, inputPrefix, inputSuffix, chunks, prompt, nindent) {
  if (noPredict) {
    return {
      id_slot: 0,
      input_prefix: inputPrefix,
      input_suffix: inputSuffix,
      input_extra: chunks,
      prompt,
      n_predict: 0,
      samplers: [],
      cache_prompt: true,
      t_max_prompt_ms: cfg.t_max_prompt_ms,
      t_max_predict_ms: 1,
    };
  }
  const p = {
    id_slot: 0,
    input_prefix: inputPrefix,
    input_suffix: inputSuffix,
    input_extra: chunks,
    prompt,
    n_predict: cfg.n_predict,
    n_cmpl: cfg.max_parallel_completions,
    n_probs: 1, // each token's probability, so unsure lines can be left out
    ...DEFAULT_PARAMS,
    t_max_prompt_ms: cfg.t_max_prompt_ms,
    t_max_predict_ms: cfg.t_max_predict_ms,
  };
  if (nindent) p.n_indent = nindent;
  return p;
}

function postJson(url, body, timeoutMs) {
  return new Promise((resolve, reject) => {
    const data = Buffer.from(JSON.stringify(body), "utf8");
    const req = http.request(
      url,
      { method: "POST", headers: { "Content-Type": "application/json", "Content-Length": data.length }, timeout: timeoutMs },
      (res) => {
        const parts = [];
        res.on("data", (c) => parts.push(c));
        res.on("end", () => {
          const text = Buffer.concat(parts).toString("utf8");
          let json;
          try {
            json = JSON.parse(text);
          } catch (_) {
            json = undefined;
          }
          if (res.statusCode !== 200) {
            const msg = json && json.error && json.error.message ? json.error.message : text.slice(0, 200);
            reject(new Error(`llama-server answered ${res.statusCode}: ${msg}`));
          } else resolve(json);
        });
      }
    );
    req.on("timeout", () => req.destroy(new Error("llama-server did not answer in time")));
    req.on("error", reject);
    req.end(data);
  });
}

function createServer(getCfg) {
  function infillUrl() {
    const u = checkEndpoint(getCfg().endpoint);
    return new URL(u.pathname.replace(/\/+$/, "") + "/infill", u);
  }
  return {
    // The parsed /infill response (one object, or an array when n_cmpl > 1).
    getFIMCompletion(inputPrefix, inputSuffix, prompt, chunks, nindent) {
      const cfg = getCfg();
      return postJson(infillUrl(), requestPayload(cfg, false, inputPrefix, inputSuffix, chunks, prompt, nindent), 30000);
    },
    // Warm llama-server's cache with the extra context; nothing is generated.
    updateExtraContext(chunks) {
      const cfg = getCfg();
      let url;
      try {
        url = infillUrl();
      } catch (_) {
        return;
      }
      postJson(url, requestPayload(cfg, true, "", "", chunks, "", undefined), 30000).catch(() => {});
    },
  };
}

module.exports = { createServer, checkEndpoint, isLoopbackHost, requestPayload, postJson };
