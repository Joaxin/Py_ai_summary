# AI Project Summary

平时把代码丢给网页版 AI（ChatGPT / Claude / DeepSeek / Gemini 等，非 Agent 场景）时，自己写来凑上下文的一个小工具。

功能很简单：扫一下项目目录，生成一个带目录树和文件路径注释的文本文件，顺便去掉点没用的东西，省点 Token。能用就行，按自己平时习惯写的，顺手传上来备忘，如果正好也帮到你就太好了。

## 简单说明

- 主脚本 `summarize_text_forAI.py` 只用 Python 标准库，单文件就能跑。
- 随手配了个 `ai-summary-gui.pyw` 界面（用的 `tkinter`），不想敲命令时点一点也能用。
- 改写前会顺手留个 `.bak` 备份，尽量不覆盖源文件，也会扫一下常见的密钥格式做脱敏（只是基础正则，不能当专业安全工具用）。

## 快速使用

需要 Python 3.7+（Linux 用 GUI 的话得装 `python3-tk`）。

两个可选依赖，不装也不影响生成文件：

```bash
pip install pyperclip tiktoken
```

- 没装 `pyperclip`：跳过自动复制剪贴板（`--clipboard-only` 模式需要它）。
- 没装 `tiktoken`：Token 数退回粗略估算。

### 命令行

```bash
# 扫当前目录，结果写到 ./summary.txt
python summarize_text_forAI.py

# 指定项目目录
python summarize_text_forAI.py -d /path/to/project
```

### 图形界面

- **Windows**：双击 `ai-summary-gui.pyw`。如果没关联 `.pyw`，双击 `ai-summary-gui.bat` 也行。
- **macOS / Linux**：`python3 ai-summary-gui.pyw`

界面里把平时常用的都放进去了：最近用过的目录、日/夜间切换（也可设 `AI_SUMMARY_THEME=dark|light`）、勾选排除目录、只读预览文件列表（可放大点选）、仅复制到剪贴板、查看 `.ai-summary.json` 覆盖了哪些项等。其中「预设…」里放了 30 个常见 AI Agent 全局配置目录，按需追加，不影响默认规则。

### 挂到全局（可选）

- **Windows**：把 `summarize_text_forAI.py`、`ai-summary.bat`、`ai-summary-gui.bat`、`ai-summary-gui.pyw` 放同一个目录加进 `PATH`，之后在任意目录敲 `ai-summary` 就行；也可以直接把文件夹拖到 `ai-summary.bat` 上。
- **macOS / Linux**：
  ```bash
  chmod +x summarize_text_forAI.py
  sudo ln -s "$(pwd)/summarize_text_forAI.py" /usr/local/bin/ai-summary
  ```

## 平时常用的几条命令

```bash
# 排除常见前端干扰项
ai-summary -x "node_modules/, dist/, *.min.js, *.min.css, *.svg"

# 只看指定后缀
ai-summary -e "py, md"

# 只留函数/类签名，省 Token
ai-summary --simplify skeleton

# 模板目录只留一份样例正文
ai-summary --template-dirs "templates/, prompts/"

# 只看相对 HEAD 有改动的文件，顺带附 diff 和最近 5 条提交
ai-summary --changed-only --include-diff --include-log 5

# 不写文件，直接进剪贴板
ai-summary -d ./repo --clipboard-only

# 禁用剪贴板和颜色（重定向日志时用）
ai-summary -d ./repo --no-clipboard --no-color > run.log 2>&1

# 保存 / 复用配置
ai-summary -x "venv/, logs/" -e "py" --save-config project.json
ai-summary --load-config project.json
```

## 顺手记几点行为

- 默认会读根目录的 `.gitignore` 和 `.ai-summaryignore`（支持 `!` 取反和 `/dist` 根锚定）；不需要的话加 `--no-gitignore` / `--no-ai-summaryignore`。
- 排除项在 Windows / macOS 下忽略大小写，Linux 下区分大小写（`--case-insensitive-exclude` 可改）。`/.claude/` 这种带开头的 `/` 只匹配根目录。
- 默认限制正文最多 `400` 个文件、`8MB`、深度 `12`（设 `0` 不限），超出的按重要性截断并在树里标出原因。
- 结果小于 `50KB` 时默认顺手复制到剪贴板并提示；不需要的话加 `--no-clipboard`。
- 项目根目录放了 `.ai-summary.json` 会自动加载，优先级是：命令行/GUI > `--load-config` > `.ai-summary.json` > 默认值。
- 读取依次尝试 `utf-8-sig` → `gb18030` / `gbk` / `big5` / `latin-1`，写出统一 UTF-8 + LF。
- 常见退出码：`0` 正常；`1` 写入失败或程序异常；`2` 参数/配置错误、环境或 Git 读取失败、拒绝覆盖源文件；`3` 超出 `--token-budget`（文件照样生成）；Ctrl+C 中断为 `130`。

## 配置文件示例

键名和参数一致（去掉 `--`，`-` 换 `_`）。`--save-config` 里的 `directory` 会尽量存成相对路径，方便拷到别处用：

```json
{
  "directory": ".",
  "extensions": "py,js,ts,vue,json,md,html,css",
  "exclude": ".git/,venv/,node_modules/,dist/,build/,*.min.js,*.map",
  "output": "summary.txt",
  "metadata": true,
  "template_dirs": "templates/,prompts/",
  "similarity_threshold": 0.9,
  "simplify": "none",
  "secret_action": "redact",
  "max_files": 400,
  "max_total_size": 8388608,
  "max_depth": 12
}
```

<details>
<summary>全部参数备忘（展开查看）</summary>

| 参数 | 简写 | 说明 | 默认值 |
| --- | --- | --- | --- |
| `--load-config` | `-lc` | 加载 JSON 配置 | — |
| `--save-config` | | 保存当前参数为 JSON | — |
| `--directory` | `-d` | 扫描根目录 | 当前目录 |
| `--extensions` | `-e` | 纳入的扩展名，逗号分隔 | 约 100 种常见后缀 |
| `--exclude` | `-x` | 排除目录/文件/通配符，逗号分隔 | `.git/,.svn/,.hg/,venv/,env/,__pycache__/` 等 |
| `--output` | `-o` | 输出文件名或相对路径 | `summary.txt` |
| `--force-overwrite-source` | | 允许覆盖将被扫描的源文件 | `False` |
| `--metadata` | | 显示大小、修改时间、编码 | `False` |
| `--template-dirs` | | 模板目录，逗号分隔（每组只留一份正文） | 空 |
| `--similarity-threshold` | | 相似度阈值 | `0.9`（90%） |
| `--max-sim-size` | | 参与相似度检测的单文件上限（字节） | `1048576`（1MB） |
| `--max-read-size` | | 单文件最大读取大小（`0` 不限） | `0` |
| `--simplify` | | 精简模式（如 `none`、`skeleton` 等，见 `--help`） | `none` |
| `--clipboard` | `-c` | 强制复制剪贴板 | `False` |
| `--no-auto-clipboard` | | 关闭小文件自动复制 | `False` |
| `--no-clipboard` | | 彻底禁止写剪贴板 | `False` |
| `--clipboard-only` | | 仅复制剪贴板，不写文件 | `False` |
| `--verbose` | | 逐文件明细及完整报错堆栈 | `False` |
| `--case-insensitive-exclude` | | Linux 下也忽略排除项大小写 | `False` |
| `--no-color` | | 关闭终端颜色 | `False` |
| `--no-gitignore` | | 不读根目录 `.gitignore` | `False` |
| `--no-ai-summaryignore` | | 不读根目录 `.ai-summaryignore` | `False` |
| `--no-project-config` | | 不自动读 `.ai-summary.json` | `False` |
| `--secret-action` | | 疑似密钥处理：`warn` / `redact` / `exclude` | `redact` |
| `--no-secret-check` | | 关闭密钥扫描 | `False` |
| `--token-budget` | | Token 上限（`0` 不限，超限退出码 `3`） | `0` |
| `--token-encoding` | | `tiktoken` 编码名 | `cl100k_base` |
| `--format` | | 输出格式：`markdown` / `xml` / `json` | `markdown` |
| `--instruction-file` | | 从文件读取任务说明 | — |
| `--instruction-text` | | 直接传任务说明（与上面互斥） | — |
| `--content-rules` | | 按路径控制级别 `pattern=level`：`full` / `comments` / `bulky` / `skeleton` / `all` / `placeholder` / `exclude`（别名 `none` / `omit`） | 空 |
| `--line-numbers` | | 给正文加行号 | `False` |
| `--split-size` | | 按大小分卷（如 `500kb`，仅 Markdown 写文件） | `0` |
| `--max-total-size` | | 正文总大小上限（`0` 不限） | `8388608`（8MB） |
| `--max-files` | | 正文最多文件数（`0` 不限） | `400` |
| `--max-depth` | | 最大相对路径深度（`0` 不限） | `12` |
| `--no-importance-order` | | 关闭重要性排序 | `False` |
| `--changed-only [BASE]` | | 只写相对 `BASE`（默认 `HEAD`）变更/未跟踪的文件 | — |
| `--include-diff` | | 附带 `git diff`（超 2 MiB 会截断） | `False` |
| `--git-base` | | `git diff` 基准 ref | — |
| `--include-log` | | 附带最近 N 条 `git log --oneline` | `0` |
| `--files-from` | | 只处理列表里的路径（`-` 表示 stdin） | — |
| `--watch` | | 监听变化自动重跑（不会写进配置） | `False` |
| `--watch-interval` | | `--watch` 轮询间隔（秒） | `1.0` |

> 环境变量：`NO_COLOR`、`FORCE_COLOR=1`、`SUMMARIZE_TEXT_VERBOSE=1`、`AI_SUMMARY_THEME=dark|light`。

</details>

## 输出大概长这样

`````markdown
# AI Project Summary

## Project Context
- Generated: `2026-09-25 10:12:33`
- Root directory: `D:\demo_proj`
- Output: `summary.txt`
- Simplify mode: `none`

## 1. Project Tree
````text
demo_proj/
├── docs/readme/
│   ├── en.json*
│   └── fr.json  [TEMPLATE-SKIP]
└── src/
    ├── main.py*
    └── util.py*
````

## 2. Scan Statistics
| Metric | Value |
|---|---:|
| Text files selected | 3 |
| Similar file pairs | 1 |
| Estimated tokens | 858 |

## 3. File Contents
<!-- FILE: src/main.py -->
<!-- EXTENSION: .py -->
````text
def main():
    return "hello"
````
`````

## 说明

个人自用小脚本，边用边补，难免有考虑不周的地方。如果遇到 bug 或奇怪的边缘情况，欢迎提 issue 或自己按需改。

## License

MIT
