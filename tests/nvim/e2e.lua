-- Driven by tests/test_nvim.py: nvim --headless -l tests/nvim/e2e.lua <log dir> <endpoint> <file>
local log_dir, endpoint, file = arg[1], arg[2], arg[3]
local here = debug.getinfo(1, "S").source:sub(2):match("(.*)/tests/nvim/") or "."
vim.opt.rtp:prepend(vim.fn.fnamemodify(here, ":p"))
local fim = require("fim_local")
fim.setup({ endpoint = endpoint, auto = false, record = { output_directory = log_dir } })
local api = vim.api

vim.cmd.edit(vim.fn.fnameescape(file))
-- An edit with characters that take 2 and 4 UTF-8 bytes / 1 and 2 UTF-16 units.
api.nvim_buf_set_text(0, 0, 0, 0, 0, { "# 中文😀 " })
api.nvim_win_set_cursor(0, { 2, 0 })
api.nvim_feedkeys("A", "nx!", false) -- insert mode at the end of "    "
assert(api.nvim_get_mode().mode:sub(1, 1) == "i", "not in insert mode: " .. api.nvim_get_mode().mode)

fim.trigger(true)
assert(vim.wait(5000, fim.visible, 20), "no suggestion shown")
assert(fim.accept("full"), "accept failed")
api.nvim_feedkeys(api.nvim_replace_termcodes("<Esc>", true, false, true), "nx", false)
-- One more edit after the accept, across the multibyte text.
api.nvim_buf_set_text(0, 0, 2, 0, 8, { "x" }) -- "中文" is bytes 2 to 7
-- A line added at the very end (the log reads only the changed text, newline included),
-- then `.` on it: the accept went in through nvim_paste, so it repeats with the "A".
api.nvim_buf_set_lines(0, -1, -1, false, { "    " })
api.nvim_win_set_cursor(0, { 3, 0 })
api.nvim_feedkeys(".", "nx", false)
vim.cmd.write()
vim.cmd("bwipeout")
print("e2e done")
