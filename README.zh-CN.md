# fim-data

在 VS Code 或 Neovim 里用本地 Tab 补全，并让它从**你自己**的写法里学习。

[English](README.md)

两个模型，都在你自己的 Mac 上：

- **Qwen3-Coder-30B-A3B 负责日常补全**，直接用，不微调。FIM Local 插件显示它的建议，并记录每一条：你有没有采纳，最后在那里写了什么。
- **Qwen2.5-Coder 7B 从这些记录里学。** 代码定下来后手动跑 `./fim tidy`，让更大的本地模型丢掉你后来换了写法的；`./fim auto` 把剩下的做成训练样本，用 MLX 微调 7B；新的 7B 只有比目前最好的 7B 强才留下，并告诉你它在你自己写的代码上和 30B 比谁更准。可以手动跑，也可以每晚自动跑。

换成微调后的 7B 由你决定：`./fim serve use 7b`，换回来是 `./fim serve use 30b`。

数据不离开这台电脑。所有服务只监听 127.0.0.1，插件拒绝连接其他地址；记录和配对的代码只用 Python 标准库和 Node 自带模块，你可以先全部读一遍再运行。FIM Local 的补全代码移植自 [llama.vscode](https://github.com/ggml-org/llama.vscode)（MIT）。

> **状态：实验性。** 每个部分都单独测过，也用假服务器和一个很小的模型做过端到端测试，但整个流程还没在真实的 Mac 和真实的写代码过程中跑过。

## 原理

```
VS Code ── FIM Local ──► llama-server，127.0.0.1:8012（out/current.gguf：30B）
              │
              └──► ~/fim-edit-logs/edits-*.jsonl   每次编辑、每条显示过的建议、每次采纳

./fim tidy:  collect ─► 判断后来的改动 ─► judge          （手动，代码定下来之后）
./fim auto:  整理过的记录 ─► export ─► 训练 7B ─► 比较 ─► 留下更好的 7B，并和 30B 对比
```

1. **记录。** FIM Local 按 llama.vscode 的方式向 30B 要建议（同样的提示、缓存和其他文件的代码作上下文），每个窗口写一个日志：每次文本改动、每条建议（连同发给模型的完整请求）、每次采纳（Tab、采纳第一行、采纳第一个词）。
2. **配对（collect）。** 把你的编辑重放到每条建议出现的那一刻，跟踪那个位置直到你不再改它，记下你在那里写了什么、有没有采纳。
3. **整理和筛选（`./fim tidy`，手动）。** 代码定下来之后跑，比如 push 之后。日志记下了所有改动，所以也知道每个文件现在的样子。答案（你保留的建议，或你自己写的）还在的记录直接留下，空格和换行不算。不在了的，交给更大的本地模型 Qwen4-35B-A3B 对照文件现在的样子判断：代码会因为很多原因改动（TODO 做完删了、功能变了、重构、Agent 改的），这些都留下；只有同一段代码被改成另一种写法、做的事不变（改风格或改错），才永久丢掉。然后同一个模型查看每条你没保留的建议，标出那些从模型看到的上下文里根本猜不出来的。这些不进训练，免得教模型瞎猜。它不会改写你的代码。
4. **导出（export）。** 最新的 10% 样本留出来做比较，其余是训练数据。
5. **训练（train）。** 在 7B 基础模型上做 LoRA，损失只算你写的那部分，再合并、转成 GGUF。每条提示都按 llama-server 的 `/infill` 逐个 token 重建，所以训练时模型看到的和你写代码时一样。你保留了的 30B 建议，7B 就学那条建议，因为那是你认可的。
6. **比较（compare）。** 新 7B、目前最好的 7B（第一次是没训练过的基础模型）和 30B 都去补全每个留出的样本。补全和你写的不一样时，judge 模型判断它是不是写法不同、意思一样（比如 `!a.length` 和 `a.length === 0`），是的话算对。新 7B 完全猜对的比例不低于目前最好的、并且平均更接近你写的，才成为 `out/finetuned.gguf`；否则删掉。
7. **报告。** 报告会说最好的 7B 和 30B 谁更接近你自己写的代码。这个对比只用你写了和建议不一样内容的位置：你保留 30B 建议的地方，正确答案就是 30B 自己的话，它在那里白赢。

## 需要什么

- Apple Silicon 的 Mac，64 GB 内存。同一时间只加载一个模型：写代码时是 30B（连缓存约 36 GB）；`./fim auto` 期间先停掉补全服务，judge 模型（约 32 GB）、训练 7B（约 32 GB）、比较时的各个模型轮流用。
- 约 130 GB 磁盘：30B 32.5 GB，7B 基础模型 15 GB，judge 模型 54 GB，7B 的 GGUF 每个 8 GB（基础、最好的、上一个微调版）。
- Python 3.10 到 3.13（或 [uv](https://github.com/astral-sh/uv)）、git、VS Code 1.75 以上。
- [llama.cpp](https://github.com/ggml-org/llama.cpp) v1.1.1 以上的 llama-server。有 cmake 的话 setup 会自己编译一个，也可以 `brew install llama.cpp`。

## 从头到尾

### 1. 一次性安装

```
sh scripts/setup.sh
```

所有东西都放在这个文件夹里：`.venv`（训练）、`.venv-convert`（转 GGUF）、固定版本的 llama.cpp 转换脚本、需要时编译出的 `bin/llama-server`，以及 `models/` 里的 30B（`ggml-org/Qwen3-Coder-30B-A3B-Instruct-Q8_0-GGUF`，就是 llama.cpp `--fim-qwen-30b-default` 用的那个文件）、7B 基础模型 `Qwen/Qwen2.5-Coder-7B` 和 judge 模型。`out/current.gguf` 指向 30B。

- 已经有 30B 的 GGUF：`--completion-gguf /path/to/qwen3-coder-30b-a3b-instruct-q8_0.gguf`。不要它：`--no-completion`（那就由 7B 补全）。
- 已经有 7B 基础模型：`--model-dir /path/to/Qwen2.5-Coder-7B`（Hugging Face 格式的文件夹）。
- 已经有 judge 模型：`--judge-dir /path/to/Qwen4-35B-A3B-GGUF`。不要它：`--no-judge`（之后每轮用全部样本训练）。
- 内存紧：`JUDGE_QUANT=UD-Q3_K_XL sh scripts/setup.sh`。
- 这台 Mac 没有网络：在有网络的 Mac 上运行 `sh scripts/make-offline-bundle.sh ~/fim-bundle`，把这个文件夹拷过来，再运行 `sh scripts/setup.sh --offline ~/fim-bundle`。两台机器的 Python 小版本要一致（默认 3.12）。

### 2. 安装 FIM Local

```
python3 scripts/build-vsix.py
```

只用 Python 生成 `out/fim-local-0.2.0.vsix`（不需要 npm，不下载东西）。在 VS Code 里运行 "Extensions: Install from VSIX..." 选它。如果装了 llama.vscode 或 Continue 的自动补全，先停用，不然会出现两套建议。

也可以直接下载现成的：`main` 每次更新都会自动发版，最新 Release 的 Assets 里就有 `fim-local-<版本>.vsix`。每次补丁号加一；想升次版本号，就把 `extension/package.json` 里的版本改成比如 0.3.0。

**Neovim（0.10 以上，需要 curl）：** 这个仓库本身就是一个 Neovim 插件。用 lazy.nvim 的话，指向你 clone 下来的这个文件夹，插件和 `./fim` 就是同一版：

```lua
{ dir = "~/fim-local", main = "fim_local", opts = {} }
```

不用 lazy.nvim：把这个文件夹加进 `runtimepath`，再调用 `require("fim_local").setup({})`。请求、置信度门槛和日志格式都和 VS Code 版一样，日志也写到 `~/fim-edit-logs`，`./fim collect` 两边的一起读。设置写在 `opts` 里，名字见 `lua/fim_local/init.lua` 开头，比如 `min_confidence = 0.4`、`record = { exclude = { "*.env" } }`、`filetypes = { markdown = false }`。

插入模式下有建议时：**Tab** 全部采纳，**Shift+Tab** 采纳第一行，**Ctrl+→** 采纳第一个词，**Alt+]** / **Alt+[** 切换，**Ctrl+L** 主动要一条；没有建议时这些键照旧。`:FimLocal off`／`on` 开关补全，`:FimLocal pause`／`resume` 暂停记录，`:FimLocal log` 显示日志文件。状态栏可以放 `require("fim_local").status()`。补全菜单开着时，Tab 和 Shift+Tab 留给菜单。nvim-cmp、blink.cmp 在缓冲区里映射 Tab，按键先到它们那里：它们的 Tab 在菜单关着时交回（nvim-cmp 的 `fallback()`，blink.cmp 的 `"fallback"`），Tab 就会采纳建议；不交回的话，在 `opts.keymaps` 里换个键。`:verbose imap <Tab>` 可以看 Tab 归谁。

### 3. 启动补全服务

```
./fim serve start
```

在后台用 `out/current.gguf` 启动 llama-server，地址 127.0.0.1:8012，没换过的话就是 30B。`./fim serve status` 看状态，`./fim serve stop` 停止。Mac 重启后要再启动一次。

### 4. 写代码

装了 VS Code 的 Neovim 插件的话，这些键只在插入模式下归 FIM Local；普通模式和可视模式下，Tab、Ctrl+L 等仍归 Neovim。语言服务的候选列表开着时，Tab 和 Shift+Tab 归候选列表；关掉列表再按 Tab，或者用 Ctrl+→（Mac 上 Cmd+→）逐词收下灰字。

有建议时：**Tab** 全部采纳，**Shift+Tab** 采纳第一行，**Ctrl+→**（Mac 上 Cmd+→）采纳第一个词，**Alt+]** / **Alt+[** 切换建议，**Ctrl+L** 主动要一条。点状态栏可以关掉补全、暂停记录或打开日志文件夹。

只显示模型有把握的部分：一行里只要有一个 token 的概率低于 `fimLocal.completions.minConfidence`（默认 0.4），这一行和后面的都不显示；第一行就没把握，就什么都不显示（设成 0 全部显示）。没显示的建议照样记下，标为 `hidden`：`./fim collect` 会统计你后来写的和被藏掉的那条一字不差的次数（`hidden_typed_same`），次数多就把这个值调低。

不记录、也不发给模型的：`.env`、密钥文件、名字里有 "secret" 或 "credential" 的文件（`fimLocal.record.exclude`）。终端和超过 1 MB 的文件不记录。

### 5. 微调

```
./fim tidy
./fim auto
```

代码定下来之后（比如 push 之后）先整理：`./fim tidy`，或在 VS Code 里运行 "FIM Local: Tidy Records"（第一次会问这个文件夹在哪）。每一轮训练，包括每晚自动跑的，只用最近一次整理留下的记录；之后新来的记录等下次整理，所以不整理就不会训练。judge 模型运行时会先停掉补全服务，结束后再启动。不用 judge 模型（`--no-judge`）时，有改动的记录等下次带 judge 的整理。

`./fim auto` 按上面说的跑完整一轮。距上一轮新增样本不到 200 条时什么也不做（`--min-new`，或加 `--force` 强制）。judge 和训练需要内存时，它会先停掉补全服务，结束时再启动，出错也一样。每轮留下 `out/auto/<时间>/report.json`，并在 `out/auto/history.jsonl` 加一行；其中的 `advice` 说微调后的 7B 和 30B 谁更接近你自己的代码（留出样本里有 20 个这样的位置之后才比）。

用哪个模型补全：

```
./fim serve use 7b     # 微调后的 7B；之后 ./fim auto 每出一个更好的 7B 都会自动用上
./fim serve use 30b    # 换回 30B
```

每晚 03:00 自动跑：

```
./fim schedule install
```

这会为你的用户加一个 launchd 任务（`~/Library/LaunchAgents/local.fim-data.auto-finetune.plist`），`./fim schedule uninstall` 删除。到点时 Mac 在睡眠的话，醒来后补跑，跑的过程中不会睡眠。换时间：`--at 02:00`；只在周日：`--weekday 0`；给这一轮的参数放在 `--` 后面（比如 `-- --no-judge`）。如果这个文件夹在“文稿”“桌面”或“下载”里，macOS 可能拦住任务：把文件夹移出来，或者在“完全磁盘访问权限”里允许 `/bin/sh`。

试以前的 7B：`./fim serve use out/auto/<时间>/model/qwen2.5-coder-7b-fim-q8_0.gguf`（会保留最好的和上一个微调版；没训练过的是 `out/models/qwen2.5-coder-7b-base-q8_0.gguf`）。

## 手动一步步跑

```
./fim collect                           # ~/fim-edit-logs -> out/records.jsonl，并打印统计
./fim judge --serve                     # -> out/records.judged.jsonl
./fim export out/records.judged.jsonl --require-inferable   # -> out/train/
./fim train                             # -> out/model/qwen2.5-coder-7b-fim-q8_0.gguf
./fim evaluate out/current.gguf out/model/qwen2.5-coder-7b-fim-q8_0.gguf   # 全部样本，以及 "own" 部分；只逐字比对
./fim serve use out/model/qwen2.5-coder-7b-fim-q8_0.gguf
```

`./fim <命令> --help` 列出每个命令的参数。`train` 不认识的参数会交给 `mlx_lm.lora`，比如 `--iters 1200`、`--batch-size 1`；`./fim auto` 也会把它们传下去。

每条记录有一个 `outcome`：`accepted_kept`（采纳且没改）、`accepted_edited`（采纳后改了，含部分采纳）、`rejected_but_typed_same`（没采纳但自己打了一样的）、`rejected_typed_other`（没采纳，写了别的）。一个位置在 30 秒没变化（`--settle`）、你改了它周围的文字、文件重新加载或日志结束时算定稿，最长跟踪 10 分钟（`--max-age`）。你一边打字一边重复出现的同一条建议只算一次，采纳了的除外（`--keep-all` 全部保留）。

## 隐私

- 日志、样本和模型都在 `~/fim-edit-logs` 和这个文件夹里，文件只有你能读。
- 看起来像密钥的样本（私钥、AWS 和 GitHub 令牌、`sk-` 开头的 key、JWT、带密码的 URL、`password = "..."`、很长的随机串）整条丢掉，而不是打码。
- `out/`、`models/` 和 `*.gguf` 都在 `.gitignore` 里，不要放进任何仓库。

## 遇到问题

- **没有建议：** `./fim serve status`；服务日志在 `out/run/completion.log`。报 "Field 'n_cmpl' ... must be between" 的话，把 `fimLocal.completions.parallel` 设为 1。
- **`./fim collect` 找不到日志：** 看看 FIM Local 是否已安装并在记录（状态栏），`fimLocal.record.outputDirectory` 是否是 `~/fim-edit-logs`，或者用 `--edits-dir` 指定。
- **judge 模型起不来：** `./fim judge-server` 会显示 llama-server 的报错。"unknown model architecture" 说明找到的 llama-server 比 v1.1.1 旧（`brew upgrade llama.cpp`，或把它从 PATH 去掉，重新运行 setup 在 `bin/` 里编译一个）。内存不够：`JUDGE_QUANT=UD-Q3_K_XL`。
- **这一轮留下了旧的 7B：** `out/auto/<时间>/report.json` 里有每个模型的分数。一开始基础模型经常赢，样本多了会好。
- **30B 占内存太多：** 写代码时它要约 36 GB。`./fim serve use 7b`（有了微调版之后）约 9 GB。`./fim auto --keep-completion` 配 30B 要超过 64 GB。
- **`permission denied: ./fim`：** 重新运行 `sh scripts/setup.sh`（会恢复可执行权限），或者用 `sh fim ...`。

已知限制：VS Code 自带的部分采纳按钮（悬浮工具栏里的）不会通知插件，请用上面的快捷键。Windows 换行（CRLF）的文件配不上对。FIM Local 只做补全，没有 llama.vscode 的聊天和 agent。

## 目录

```
fim                   唯一的命令（./fim --help）
fimdata/              它背后的 Python（除训练外只用标准库）
extension/            FIM Local：completion.js（来自 llama.vscode）、recorder.js、server.js、extension.js
lua/fim_local/        Neovim 版：init.lua、core.lua、recorder.lua
scripts/              setup.sh、make-offline-bundle.sh、build-vsix.py
.github/workflows/    build.yml：跑测试、打包 .vsix，main 每次更新自动发版
requirements/         训练和 GGUF 转换用的固定版本依赖
tests/
```

## 测试

```
python3 -m unittest discover -s tests
cd extension && node --test
```

装了 Neovim 0.10 以上的话，Python 测试还会跑 `tests/nvim/` 里 Neovim 版的测试：在无界面的 Neovim 里接一个假的 llama-server，显示、采纳一条建议，再用 collect 的代码重放日志，检查和存下的文件一字不差。

装了 Node 的话，Python 测试还会用真实的插件代码跑一小段会话并配对它的日志。装了 mlx-lm 的话（`.venv/bin/python -m unittest discover -s tests`），还会建一个很小的模型，检查损失只算中间部分、训练能跑通。测试时用的是 mlx-lm 0.32.2 和 llama.cpp v1.1.1；安装脚本目前只在 Linux 上试过，30B 还没在任何地方实际加载过。

## 许可

MIT。`extension/completion.js` 和 `extension/server.js` 里的请求格式移植自 llama.vscode，MIT，Copyright (c) 2025 The llama.vscode contributors，见 [NOTICE](NOTICE)。
