# FIM Local

Inline code completion from llama-server on your own computer, plus a local record of what you write and which suggestions you accept, for fine-tuning with fim-data.

- **Completion** is ported from [llama.vscode](https://github.com/ggml-org/llama.vscode) v0.0.80 (MIT, see ../NOTICE): same prompt, cache, prefetch of the next suggestion and chunks of other code as context. Its chat, agent, model management and other features are not included.
- **Only local.** It talks to `fimLocal.endpoint` (default `http://127.0.0.1:8012`) and refuses any address that isn't localhost, 127.x.x.x or [::1]. No dependencies; Node's `http`, `fs` and `crypto` only. Read the four files before installing.
- **Recorded** to `fimLocal.record.outputDirectory` (default `~/fim-edit-logs`), one `edits-*.jsonl` per window, readable only by you: full text of a file when first seen, every edit (offset, length, inserted text, undo/redo), cursor, editor switches, saves, every suggestion shown with the request sent to the model, and every accept (Tab, first line, first word). Field list at the top of `recorder.js`.
- **Never recorded or sent to the model:** files matching `fimLocal.record.exclude` (`.env`, keys, names with "secret" or "credential"…). Terminals, output panels and files over `fimLocal.record.maxFileBytes` are not recorded.

Keys while a suggestion shows: Tab accepts it, Shift+Tab its first line, Ctrl+Right (Cmd+Right on a Mac) its first word, Alt+] / Alt+[ switch suggestions. Ctrl+L asks for one, Ctrl+Shift+L skips the cache. Click the status bar item to turn completions off, pause recording or open the log folder.

Build: `python3 scripts/build-vsix.py` from the project folder. Test: `node --test` in this folder.
