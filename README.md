# fim-data

Local Tab completion in VS Code or Neovim that learns from how **you** write code.

[中文说明](README.zh-CN.md)

Two models, both on your own Mac:

- **Qwen3-Coder-30B-A3B completes your code** day to day, as it comes, without fine-tuning. The FIM Local extension shows its suggestions and records each one, whether you accepted it, and what you ended up writing there.
- **Qwen2.5-Coder 7B learns from those records.** `./fim tidy`, run by hand once your code has settled, has a larger local model drop the ones you later rewrote in another style; `./fim auto` turns the rest into training samples, fine-tunes the 7B with MLX, keeps a new 7B only if it beats the best one so far, and tells you how it compares with the 30B on code you wrote yourself. Run it by hand or every night.

Switching to the fine-tuned 7B is your call: `./fim serve use 7b`, and back with `./fim serve use 30b`.

Nothing leaves the machine. Every server listens on 127.0.0.1 only, the extension refuses any other address, and the recording and pairing code uses only the Python standard library and Node's built-in modules, so you can read all of it first. FIM Local's completion code is ported from [llama.vscode](https://github.com/ggml-org/llama.vscode) (MIT).

> **Status: experimental.** Each piece is tested on its own and end to end with fake servers and a tiny model, but the whole loop has not yet run on a real Mac with real coding sessions.

## How it works

```
VS Code ── FIM Local ──► llama-server on 127.0.0.1:8012 (out/current.gguf: the 30B)
              │
              └──► ~/fim-edit-logs/edits-*.jsonl   every edit, every suggestion shown, every accept

./fim tidy:  collect ─► judge what changed later ─► judge misses     (by hand, once your code has settled)
./fim auto:  tidied records ─► export ─► train 7B ─► compare ─► keep the better 7B, report vs the 30B
```

1. **Record.** FIM Local asks the 30B for suggestions the way llama.vscode does (same prompt, cache and other files' code as context) and logs one file per window: each text change, each suggestion with the exact request sent to the model, and each accept (Tab, first line, first word).
2. **Collect.** Replays your edits to the moment each suggestion was shown, follows that spot until you stop editing it, and records what you wrote there and whether you accepted the suggestion.
3. **Tidy and judge (`./fim tidy`, by hand).** Run it once your code has settled, for example after a push. The logs hold every edit, so they also give each file's newest text. A record whose answer (the suggestion you kept, or what you wrote) is still there is kept; spaces and line breaks don't count. Where it is gone, a larger local model, Qwen4-35B-A3B, compares the answer with the file now. Code changes for many reasons (a TODO done and removed, the feature changed, a refactor, an agent), and those keep the record; it is dropped for good only when the same code was rewritten to do the same thing another way, a style fix or a correction. Then the same model looks at every suggestion you didn't keep and marks the ones whose answer could not be guessed from what the model saw. Those are left out of training, so the model isn't taught to guess. It never rewrites your code.
4. **Export.** The newest 10% of samples are held out for the comparison; the rest is training data.
5. **Train.** LoRA on the 7B base model with loss only on the part you wrote, fused and converted to GGUF. Each prompt is rebuilt token for token the way llama-server's `/infill` builds it, so training sees what a model sees while you code. Where you kept a 30B suggestion, that suggestion is what the 7B learns: you approved it.
6. **Compare.** The new 7B, the best 7B so far (the untrained base the first time) and the 30B complete every held-out sample. Where an answer differs from what you wrote, the judge model says whether it does the same thing written differently (`!a.length` for `a.length === 0`); those count as right. The new 7B becomes `out/finetuned.gguf` only if it is at least as often exactly right and closer on average than the best 7B so far; otherwise it is deleted.
7. **Report.** The report says whether the best 7B or the 30B is closer to what you wrote yourself. That comparison uses only the places where you wrote something other than the suggestion: where you kept a 30B suggestion, the right answer is the 30B's own words, so it would win those for free.

## Requirements

- A Mac with Apple Silicon and 64 GB of memory. Only one model is loaded at a time: while you code, the 30B (about 36 GB with its cache); during `./fim auto` the completion server is stopped, then the judge model (about 32 GB), 7B training (about 32 GB) and each model in the comparison take turns.
- About 130 GB of disk: the 30B 32.5 GB, the 7B base model 15 GB, the judge model 54 GB, 7B GGUF files 8 GB each (the base, the best and the previous fine-tuned 7B).
- Python 3.10 to 3.13 (or [uv](https://github.com/astral-sh/uv)), git, and VS Code 1.75 or later.
- llama-server from [llama.cpp](https://github.com/ggml-org/llama.cpp) v1.1.1 or later. Setup builds it if you have cmake, or use `brew install llama.cpp`.

## Start to finish

### 1. Set up, once

```
sh scripts/setup.sh
```

Everything goes inside this folder: `.venv` (training), `.venv-convert` (GGUF conversion), llama.cpp's converter at a pinned version, `bin/llama-server` if it builds one, and in `models/` the 30B (`ggml-org/Qwen3-Coder-30B-A3B-Instruct-Q8_0-GGUF`, the file behind llama.cpp's `--fim-qwen-30b-default`), the 7B base model `Qwen/Qwen2.5-Coder-7B` and the judge model. `out/current.gguf` points to the 30B.

- Have the 30B GGUF already: `--completion-gguf /path/to/qwen3-coder-30b-a3b-instruct-q8_0.gguf`. Skip it: `--no-completion` (the 7B then completes your code).
- Have the 7B base model already: `--model-dir /path/to/Qwen2.5-Coder-7B` (the Hugging Face folder).
- Have the judge model already: `--judge-dir /path/to/Qwen4-35B-A3B-GGUF`. Skip it: `--no-judge` (rounds then train on every sample).
- Less memory: `JUDGE_QUANT=UD-Q3_K_XL sh scripts/setup.sh`.
- No internet on this Mac: on a Mac that has it, run `sh scripts/make-offline-bundle.sh ~/fim-bundle`, copy that folder over, and run `sh scripts/setup.sh --offline ~/fim-bundle`. Both need the same Python minor version (3.12 by default).

### 2. Install FIM Local

```
python3 scripts/build-vsix.py
```

This writes `out/fim-local-0.2.0.vsix` with Python alone (no npm, no download). In VS Code run "Extensions: Install from VSIX..." and pick it. Disable llama.vscode or Continue's autocomplete if you have them, or you get two sets of suggestions.

Or download a ready-made one: every push to `main` is released, so the latest release has `fim-local-<version>.vsix` under Assets. The patch number goes up by one each time; for a bigger step, change major.minor in `extension/package.json` (to 0.3.0, say).

**Neovim (0.10 or newer, with curl):** this repository is also a Neovim plugin. With lazy.nvim, point it at your clone, so the plugin and `./fim` are the same version:

```lua
{ dir = "~/fim-local", main = "fim_local", opts = {} }
```

Without lazy.nvim, add the folder to `runtimepath` and call `require("fim_local").setup({})`. Requests, the confidence bar and the log format are the same as in VS Code, and logs go to `~/fim-edit-logs` too, so `./fim collect` reads both. Settings go in `opts`; the names are at the top of `lua/fim_local/init.lua`, for example `min_confidence = 0.4`, `record = { exclude = { "*.env" } }`, `filetypes = { markdown = false }`.

In insert mode, while a suggestion shows: **Tab** accepts it, **Shift+Tab** its first line, **Ctrl+Right** its first word, **Alt+]** and **Alt+[** switch, **Ctrl+L** asks for one; with no suggestion the keys do what they did before. `:FimLocal off` / `on` turns completions off and on, `:FimLocal pause` / `resume` pauses recording, `:FimLocal log` shows the log file. For a status line, use `require("fim_local").status()`. While the completion menu is open, Tab and Shift+Tab stay with the menu. nvim-cmp and blink.cmp map Tab in the buffer, so they see it first: if their Tab falls back when their menu is closed (`fallback()` in nvim-cmp, `"fallback"` in blink.cmp), Tab then accepts the suggestion; if not, pick other keys in `opts.keymaps`. `:verbose imap <Tab>` shows who has Tab.

### 3. Start the completion server

```
./fim serve start
```

It runs llama-server in the background on 127.0.0.1:8012 with `out/current.gguf`, the 30B unless you chose another. `./fim serve status` and `./fim serve stop` do what they say. Start it again after the Mac restarts.

### 4. Code

With the VS Code Neovim extension these keys work in insert mode only; in normal and visual mode Tab, Ctrl+L and the rest stay Neovim's. While the language server's suggestion list is open, Tab and Shift+Tab belong to the list; close it, or use Ctrl+Right (Cmd+Right) to take the gray text word by word.

Keys while a suggestion shows: **Tab** accepts it, **Shift+Tab** its first line, **Ctrl+Right** (Cmd+Right on a Mac) its first word, **Alt+]** and **Alt+[** switch suggestions, **Ctrl+L** asks for one. The status bar item turns completions off, pauses recording or opens the log folder.

Only what the model is sure of is shown. A line is cut, with everything after it, when any of its tokens had a probability below `fimLocal.completions.minConfidence` (default 0.4); an unsure first line means no suggestion at all (0 shows everything). Held-back suggestions are still recorded, as `hidden`: `./fim collect` counts how often you then wrote exactly what was held back (`hidden_typed_same`). If that's often, lower the setting.

Not recorded and never sent to the model: `.env`, key files, names with "secret" or "credential" (`fimLocal.record.exclude`). Terminals and files over 1 MB aren't recorded.

### 5. Fine-tune

```
./fim tidy
./fim auto
```

Once your code has settled (after a push, say), tidy first: `./fim tidy`, or in VS Code "FIM Local: Tidy Records" (it asks for this folder the first time). Rounds, the nightly one too, train only on records the last tidy kept; records that came in since then wait for the next tidy, so nothing is trained until you tidy. While the judge model runs, the completion server is stopped and started again. Without the judge model (`--no-judge`), changed records wait for a tidy with it.

`./fim auto` runs one full round as described above. It does nothing until at least 200 new samples have come in since the last round (`--min-new`, or `--force`). While the judge and training need memory it stops the completion server and starts it again at the end, also if something fails. Each round leaves `out/auto/<time>/report.json` and a line in `out/auto/history.jsonl`; its `advice` says whether the fine-tuned 7B or the 30B is closer to your own code (once there are 20 such places in the held-out samples).

Which model completes your code:

```
./fim serve use 7b     # the fine-tuned 7B; each better 7B from ./fim auto is used from then on
./fim serve use 30b    # back to the 30B
```

To run it every night at 03:00:

```
./fim schedule install
```

This adds a launchd job for your user (`~/Library/LaunchAgents/local.fim-data.auto-finetune.plist`); `./fim schedule uninstall` removes it. A Mac asleep at that time runs it on waking, and stays awake during the round. Other times: `--at 02:00`; Sundays only: `--weekday 0`; options for the round go after `--` (for example `-- --no-judge`). If this folder is in Documents, Desktop or Downloads, macOS may block the job: move the folder, or allow `/bin/sh` in Full Disk Access.

To try an earlier 7B: `./fim serve use out/auto/<time>/model/qwen2.5-coder-7b-fim-q8_0.gguf` (the best and the previous fine-tuned 7B are kept; the untrained one is `out/models/qwen2.5-coder-7b-base-q8_0.gguf`).

## Running the steps by hand

```
./fim collect                           # ~/fim-edit-logs -> out/records.jsonl, prints counts
./fim judge --serve                     # -> out/records.judged.jsonl
./fim export out/records.judged.jsonl --require-inferable   # -> out/train/
./fim train                             # -> out/model/qwen2.5-coder-7b-fim-q8_0.gguf
./fim evaluate out/current.gguf out/model/qwen2.5-coder-7b-fim-q8_0.gguf   # all samples, and "own"; letter for letter only
./fim serve use out/model/qwen2.5-coder-7b-fim-q8_0.gguf
```

`./fim <command> --help` lists each command's options. Options `train` doesn't know go to `mlx_lm.lora`, for example `--iters 1200` or `--batch-size 1`; `./fim auto` passes them on too.

Each record has an `outcome`: `accepted_kept`, `accepted_edited` (also partial accepts), `rejected_but_typed_same` or `rejected_typed_other`. A spot counts as final after 30 seconds without a change there (`--settle`), when you edit the text around it, when the file reloads or when the log ends, and after 10 minutes at most (`--max-age`). Suggestions shown again while you type over one are counted once, unless accepted (`--keep-all` keeps them).

## Privacy

- Logs, samples and models stay in `~/fim-edit-logs` and this folder, in files only you can read.
- Samples that look like secrets (private keys, AWS and GitHub tokens, `sk-` keys, JWTs, URLs with passwords, `password = "..."`, long random strings) are dropped whole, not masked.
- `out/`, `models/` and `*.gguf` are in `.gitignore`. Keep them out of any repository.

## Troubleshooting

- **No suggestions:** `./fim serve status`; the server log is `out/run/completion.log`. "Field 'n_cmpl' ... must be between" means setting `fimLocal.completions.parallel` to 1.
- **`./fim collect` finds no logs:** check that FIM Local is installed and recording (status bar), and that `fimLocal.record.outputDirectory` is `~/fim-edit-logs`, or pass `--edits-dir`.
- **The judge model doesn't start:** `./fim judge-server` shows llama-server's errors. "unknown model architecture" means a llama-server older than v1.1.1 was found (`brew upgrade llama.cpp`, or remove it from PATH and run setup again to build one in `bin/`). Out of memory: `JUDGE_QUANT=UD-Q3_K_XL`.
- **A round kept the old 7B:** `out/auto/<time>/report.json` has every model's scores. Early on the base model often wins; more samples help.
- **The 30B uses too much memory:** it needs about 36 GB while you code. `./fim serve use 7b` (once you have a fine-tuned 7B) needs about 9 GB. `./fim auto --keep-completion` with the 30B needs more than 64 GB.
- **`permission denied: ./fim`:** run `sh scripts/setup.sh` again (it restores the executable bit), or use `sh fim ...`.

Known limits: VS Code's own partial-accept buttons (in the hover toolbar) don't tell the extension, so use the keys above. Files with Windows line endings (CRLF) aren't paired. FIM Local only does completion, not llama.vscode's chat or agent.

## Layout

```
fim                   the one command (./fim --help)
fimdata/              the Python behind it (standard library only, except training)
extension/            FIM Local: completion.js (from llama.vscode), recorder.js, server.js, extension.js
lua/fim_local/        the Neovim version: init.lua, core.lua, recorder.lua
scripts/              setup.sh, make-offline-bundle.sh, build-vsix.py
.github/workflows/    build.yml: tests, builds the .vsix, releases every push to main
requirements/         pinned packages for training and for GGUF conversion
tests/
```

## Tests

```
python3 -m unittest discover -s tests
cd extension && node --test
```

With Neovim 0.10 or newer installed, the Python tests also run the Neovim tests in `tests/nvim/`: headless Neovim against a fake llama-server shows and accepts a suggestion, and the log, replayed with collect's code, must give exactly the saved file.

With Node installed, the Python tests also drive the real extension code through a short session and pair its log. With mlx-lm installed (`.venv/bin/python -m unittest discover -s tests`), they also build a tiny model and check that loss covers only the middle and that training runs. Tested with mlx-lm 0.32.2 and llama.cpp v1.1.1; the setup scripts so far on Linux only, and the 30B not yet loaded anywhere.

## License

MIT. `extension/completion.js` and the request format in `extension/server.js` are ported from llama.vscode, MIT, Copyright (c) 2025 The llama.vscode contributors; see [NOTICE](NOTICE).
