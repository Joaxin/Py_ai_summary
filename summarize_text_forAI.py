#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
AI Project Summary Tool

功能：
1. 遍历目录及子目录，汇总指定扩展名的文本文件。
2. 生成类似 tree 的项目目录结构（动态围栏，防反引号冲突）。
3. 每个文件正文前写入相对路径注释，帮助 AI 定位文件。
4. 检测高度相似文件，并支持“文件 A 是文件 B 主要内容”的包含关系检测（防小文件误报）。
5. --template-dirs 指定模板目录后，自动识别根路径或任意子层级中的模板目录，
   每个模板目录只读取排序后的第一个匹配文件作为样例，其余文件显示 [TEMPLATE-SKIP]
   以极大减少 Token 消耗。
6. 支持 JSON 配置文件，-lc 等价于 --load-config。
7. --exclude 支持 .ext 后缀（.env 等隐藏文件名按精确文件处理）、任意深度目录、
   相对路径精确匹配与通配符，不会按 basename 跨目录误杀。
8. 保护 Python 多行字符串（''' 与 \"\"\" 原样保留），正文代码块自适应避让反引号冲突。
9. 显示 summary 文件大小、字符数、预估 Token、相似文件数量等信息。
10. 写出前若目标 summary 已存在，先自动备份为 `<输出名>.bak`（仅保留最近一份）再覆盖；
    实际写入走同目录临时文件 + os.replace，避免中途失败留下残缺文件。
11. 扫描/读取/相似度各阶段都有心跳式进度：终端下行内刷新，重定向到日志时只在阶段
    起止各打一行，既不"看起来卡死"也不刷屏；颜色按 isatty 自动降级，日志中无 ANSI 转义。

可选依赖（核心链路零必装依赖，缺失只降级不报错）：
  · pyperclip：剪贴板复制用；缺失时打印安装提示并跳过复制，summary 文件照常生成
    （仅 --clipboard-only 模式因唯一输出就是剪贴板，会直接报错退出）。
  · tiktoken：Token 预估用；缺失时按"CJK 1.6 / ASCII 0.25"的启发式估算（标注 estimate）。

行为开关：
  · --verbose：恢复逐文件读取明细行，并在异常时打印完整 traceback
    （也可用环境变量 SUMMARIZE_TEXT_VERBOSE=1 在不改参数的情况下开启）。
  · --no-clipboard：任何情况下都不写剪贴板（含 -c 与自动复制）。
  · --clipboard-only：只把 summary 复制到剪贴板，不写文件、不备份路径也不动旧文件；
    强制复制且不受大小限制，不能与 --no-clipboard 同时使用。
"""

import io
import os
import re
import sys
import json
import math
import time
import shutil
import fnmatch
import hashlib
import argparse
import subprocess
import tempfile
import tokenize
import traceback
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# Windows GBK 控制台/管道下打印特殊符号会 UnicodeEncodeError: 强制 UTF-8 输出
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

try:
    import pyperclip

    HAS_PYPERCLIP = True
except ImportError:
    HAS_PYPERCLIP = False

# summary 小于该字节数时默认顺手写进剪贴板（可用 --no-auto-clipboard / --no-clipboard 关闭）
AUTO_CLIPBOARD_BYTES = 50 * 1024

# ---------------------------------------------------------------------------
# 总量护栏默认值
# ---------------------------------------------------------------------------
# 这三个上限原先默认全是 0（不限），于是任何大仓库都会全量收录 + 两两比对，
# "超大项目不因单个大文件卡死"这条验收标准实际落不了地。改成有限默认值后，
# 0 仍然表示"不限"，作为显式关闭护栏的出口；超出部分会带原因记入跳过清单。
DEFAULT_MAX_DEPTH = 12
DEFAULT_MAX_FILES = 400
DEFAULT_MAX_TOTAL_SIZE = 8 * 1024 * 1024

# ---------------------------------------------------------------------------
# 项目栈识别（纯文件名/内容标志匹配，零依赖、零网络、零云端 AI）
# ---------------------------------------------------------------------------
# 目的不是"猜框架名好看"，而是决定哪些文件对 AI 理解项目最有价值：
# 认出 Django 就该优先 settings/urls/models，认出 Vite 就该优先 vite.config 与入口。
# 注意：识别到 package.json 不等于 React，必须读依赖键，避免过度推断。
_STACK_MARKERS = (
    # (栈名, 标志文件名集合)
    ("Python", {"pyproject.toml", "setup.py", "setup.cfg", "pipfile", "manage.py", "poetry.lock", "uv.lock"}),
    ("Node.js", {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb", "deno.json"}),
    ("Java", {"pom.xml", "build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"}),
    ("Kotlin", {"build.gradle.kts", "settings.gradle.kts"}),
    ("C/C++", {"cmakelists.txt", "meson.build", "makefile", "gnumakefile", "conanfile.txt", "vcpkg.json"}),
    ("Rust", {"cargo.toml", "cargo.lock"}),
    ("Go", {"go.mod", "go.sum"}),
    ("PHP", {"composer.json", "composer.lock"}),
    (".NET", {"global.json", "directory.build.props"}),
    ("Ruby", {"gemfile", "rakefile", "gemfile.lock"}),
    ("Flutter", {"pubspec.yaml"}),
    ("R", {"renv.lock", ".rprofile"}),
)
# 只有"存在标志文件"还不够算栈的语言：需要真实源码后缀佐证，否则易误判
_STACK_NEEDS_SOURCE = {
    "C/C++": {".c", ".h", ".cpp", ".cc", ".cxx", ".hpp", ".hh", ".m"},
    "Java": {".java"},
    "Kotlin": {".kt", ".kts"},
    ".NET": {".cs", ".fs", ".vb"},
    "Rust": {".rs"},
    "Go": {".go"},
    "R": {".r", ".rd"},
}
# 无扩展名的知名文件：按扩展名匹配的机制对它们天然失效，而它们恰恰是栈信号
# （Dockerfile / Makefile / Gemfile 读不到，就识别不出容器化与构建方式）
_EXTENSIONLESS_FLAGS = {
    "dockerfile", "containerfile", "makefile", "gnumakefile", "gemfile", "rakefile",
    "procfile", "vagrantfile", "justfile", "doxyfile", "tfvars", "rust-toolchain",
    # 文档类（README / LICENSE / NOTICE …）不放这里：留在这张表里会被抬进 manifest 档，
    # 优先级高于业务源码；它们统一由 _AUX_NAME_HINTS 归到 aux。
}
# 从 package.json 依赖里读框架名：比"有 package.json 就说 React"可靠
_FRAMEWORK_DEP_KEYS = {
    "react": "React", "next": "Next.js", "nuxt": "Nuxt", "vue": "Vue",
    "svelte": "Svelte", "@sveltejs/kit": "SvelteKit", "astro": "Astro",
    "@angular/core": "Angular", "@nestjs/core": "NestJS", "express": "Express",
    "solid-js": "SolidJS", "@remix-run/react": "Remix", "gatsby": "Gatsby",
    "vite": "Vite", "webpack": "Webpack", "rollup": "Rollup", "esbuild": "esbuild",
    "electron": "Electron", "docusaurus": "Docusaurus",
}
# Python 侧同理：从 requirements/pyproject/Dockerfile 文本里找框架线索
_PYTHON_FRAMEWORK_KEYS = {
    "django": "Django", "fastapi": "FastAPI", "flask": "Flask",
    "starlette": "Starlette", "tornado": "Tornado", "quart": "Quart",
    "pytest": "pytest", "robotframework": "Robot Framework", "celery": "Celery",
    "numpy": "NumPy", "pandas": "pandas", "torch": "PyTorch",
    "tensorflow": "TensorFlow", "scikit-learn": "scikit-learn",
    "transformers": "Transformers", "polars": "Polars",
    "streamlit": "Streamlit", "gradio": "Gradio", "typer": "Typer",
    "click==": "click", "click>": "click", "selenium": "Selenium",
}

# ---------------------------------------------------------------------------
# 文件重要性四档分桶
# ---------------------------------------------------------------------------
# 刻意不做加权评分表：没测过的权重是假精度，而且在界面上"88 分"比"入口文件"
# 更难解释。四档处置 + 档内稳定排序，配合贪心预算，足够表达"谁先占预算"。
_IMPORTANCE_BUCKETS = ("entry", "manifest", "core", "aux", "other")
_BUCKET_RANK = {name: i for i, name in enumerate(_IMPORTANCE_BUCKETS)}
_BUCKET_LABELS = {
    "entry": "入口文件",
    "manifest": "配置与依赖清单",
    "core": "核心源码",
    "aux": "测试与文档",
    "other": "其他文件",
}
_ENTRY_NAMES = {
    # Python
    "main.py", "app.py", "wsgi.py", "asgi.py", "urls.py", "server.py",
    "cli.py", "run.py", "manage.py", "__main__.py",
    # JS/TS
    "index.js", "index.jsx", "index.ts", "index.tsx", "index.mjs", "index.cjs",
    "module.js", "module.ts", "main.js", "main.ts", "main.tsx", "browser.js",
    "entry.js", "entry-client.js", "entry-server.js",
    "app.js", "app.ts", "app.tsx", "app.jsx", "app.vue", "app.svelte", "app.swift",
    "server.js", "server.ts", "next.config.js", "next.config.mjs",
    # 其他语言入口
    "main.go", "main.rs", "lib.rs", "mod.rs", "main.java", "main.kt", "main.c",
    "main.cpp", "main.cc", "program.cs", "main.dart", "main.zig", "main.swift",
    "application.py", "index.php", "index.html",
}
# 匹配键一律是小写 basename（见 _norm_rel_key），所以以点开头的文件必须写成
# ".eslintrc.js" 这种带点的形式——"eslintrc.js" 永远匹配不上。
_MANIFEST_NAMES = {
    # JS/TS 清单与构建配置
    "package.json",
    "tsconfig.json", "jsconfig.json", "deno.json",
    "vite.config.js", "vite.config.ts", "vite.config.mts", "vitest.config.ts",
    "webpack.config.js", "rollup.config.js", "babel.config.js",
    ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml",
    ".prettierrc", ".editorconfig", "biome.json", "tailwind.config.js",
    "postcss.config.js", "nest-cli.json", "angular.json",
    # Python 清单
    "pyproject.toml", "requirements.txt", "setup.py", "setup.cfg",
    "requirements-dev.txt", "pipfile",
    "ruff.toml", "mypy.ini", "pytest.ini", "tox.ini", "noxfile.py", "conftest.py",
    # 其他语言/生态
    "go.mod", "go.work", "cargo.toml", "pom.xml",
    "build.gradle", "build.gradle.kts", "settings.gradle", "build.sbt",
    "composer.json", "gemfile", "pubspec.yaml", "mix.exs",
    "cmakelists.txt", "meson.build", "directory.build.props", "global.json",
    # 容器 / CI / 构建
    "dockerfile", "containerfile", "docker-compose.yml", "docker-compose.yaml",
    "compose.yml", "compose.yaml", "makefile", "gnumakefile", "justfile",
    "vagrantfile", "procfile", "jenkinsfile", ".gitlab-ci.yml",
    ".travis.yml", "azure-pipelines.yml",
    # 版本控制与元信息
    ".gitignore", ".gitattributes", ".gitmodules", ".dockerignore",
    ".nvmrc", ".node-version", ".python-version", ".tool-versions",
    "manifest.json",
}
# 锁文件体量大、信息密度低：降到 other 档，避免截断时挤掉业务源码
_LOCKFILE_NAMES = {
    "package-lock.json", "yarn.lock", "pnpm-lock.yaml", "bun.lockb",
    "pipfile.lock", "poetry.lock", "uv.lock", "cargo.lock",
    "composer.lock", "gemfile.lock", "go.sum", "renv.lock",
}
_CORE_DIR_HINTS = (
    "src/", "app/", "lib/", "pkg/", "internal/", "cmd/", "api/", "apis/",
    "models/", "schemas/", "serializers/", "routes/", "views/", "controllers/",
    "handlers/", "services/", "service/", "domain/", "entities/", "entity/",
    "repository/", "repositories/", "store/", "stores/", "state/", "reducers/",
    "components/", "composables/", "hooks/", "pages/", "layouts/", "middleware/",
    "db/", "database/", "core/", "common/", "shared/", "logic/",
)
_AUX_DIR_HINTS = (
    "tests/", "test/", "__tests__/", "spec/", "docs/", "doc/", "examples/",
    "example/", "samples/", "fixtures/", "mocks/", "mock/",
    "benchmarks/", "scripts/", "ci/", ".github/workflows/", "locales/",
    "assets/", "static/", "public/", "migrations/", "dist/", "coverage/",
)
_AUX_NAME_HINTS = (
    "readme", "changelog", "contributing", "license", "notice", "authors",
    "todo", "code of conduct", "security",
)


def _norm_rel_key(rel_path):
    """相对路径的匹配键：统一小写、正斜杠，供标志表比对。"""
    return str(rel_path).replace("\\", "/").lower().strip("/")


def detect_project_stack(root_dir, rel_paths, max_read=12):
    """
    仅凭文件名与少量标志文件内容判断技术栈，返回 dict：
      stacks     识别到的语言/运行时（有序去重）
      frameworks 识别到的框架与构建工具（有序去重）
      build      构建/包管理方式
      has_git / has_container / has_ci 等布尔线索
    全程本地、零依赖；读不到的文件直接跳过，不抛异常。
    """
    keys = [_norm_rel_key(p) for p in rel_paths]
    basenames = {k.rsplit("/", 1)[-1] for k in keys}
    exts = {Path(k).suffix.lower() for k in keys if Path(k).suffix}

    stacks = []
    for name, markers in _STACK_MARKERS:
        hit = basenames & {m.lower() for m in markers}
        if not hit:
            continue
        needed = _STACK_NEEDS_SOURCE.get(name)
        if needed and not (exts & needed):
            # 只有标志文件、没有对应源码：不足以断言这是该栈的项目
            continue
        stacks.append(name)
    if "Python" not in stacks and (exts & {".py", ".pyw", ".pyi"}):
        stacks.insert(0, "Python")
    if "Node.js" not in stacks and (exts & {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte"}):
        stacks.append("Node.js")

    frameworks = []
    build = None
    def _shallowest(filename):
        """同名标志文件可能散落多层：取最浅的一个，避免 a/package.json 劫持根目录配置。"""
        matches = [k for k in keys if k.rsplit("/", 1)[-1] == filename]
        if not matches:
            return None
        return min(matches, key=lambda item: (item.count("/"), item))

    # package.json 的依赖键才是框架的真实证据
    pj = _shallowest("package.json")
    if pj:
        data = _read_json_safely(Path(root_dir) / pj, max_bytes=256 * 1024)
        if isinstance(data, dict):
            deps = {}
            for field_name in ("dependencies", "devDependencies", "peerDependencies"):
                block = data.get(field_name)
                if isinstance(block, dict):
                    deps.update(block)
            for dep, label in _FRAMEWORK_DEP_KEYS.items():
                if dep in deps and label not in frameworks:
                    frameworks.append(label)
            scripts = data.get("scripts")
            if isinstance(scripts, dict) and scripts:
                build = "npm/yarn/pnpm scripts"
    # Python 框架线索：requirements.txt / pyproject.toml / manage.py
    py_hint_text = ""
    for base in ("requirements.txt", "pyproject.toml", "pipfile", "setup.py"):
        hit = _shallowest(base)
        if hit:
            py_hint_text += _read_text_safely(Path(root_dir) / hit, max_bytes=64 * 1024)
    if "manage.py" in basenames:
        py_hint_text += "\ndjango"
    low = py_hint_text.lower()
    for dep, label in _PYTHON_FRAMEWORK_KEYS.items():
        if dep in low and label not in frameworks:
            frameworks.append(label)
    if "django" in low:
        if "Python" not in stacks:
            stacks.insert(0, "Python")
        if not build:
            build = "python -m django manage.py"
    if not build:
        # 必须先有 package.json / lockfile 才敢报 npm：纯 Python 项目里一个 static/app.js
        # 也会让 stacks 带上 Node.js，按旧顺序会把 build 报成 npm/yarn/pnpm。
        if pj and "Node.js" in stacks:
            build = "npm/yarn/pnpm"
        elif "Python" in stacks:
            # 只有真的存在对应清单文件才敢报构建方式：纯 .py 项目说 "pyproject" 是编造
            if "pyproject.toml" in basenames:
                build = "pyproject.toml"
            elif "requirements.txt" in basenames:
                build = "requirements.txt / pip"
            elif "pipfile" in basenames:
                build = "Pipfile / pipenv"
            else:
                build = "Python (no dependency manifest found)"
        elif "Rust" in stacks:
            build = "cargo"
        elif "Go" in stacks:
            build = "go build"

    return {
        "stacks": stacks or ["unknown"],
        "frameworks": frameworks,
        "build": build or "unknown",
        "has_container": bool(basenames & {"dockerfile", "containerfile", "compose.yml", "compose.yaml", "docker-compose.yml"}),
        "has_ci": any(k.startswith(".github/workflows/") or k.startswith(".gitlab-ci.yml") or k.startswith("azure-pipelines.yml") for k in keys),
    }


def _read_json_safely(path, max_bytes=64 * 1024):
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return None
        with io.open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            return json.load(fh)
    except Exception:
        return None


def _read_text_safely(path, max_bytes=16 * 1024):
    try:
        if not path.is_file() or path.stat().st_size > max_bytes:
            return ""
        with io.open(str(path), "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except Exception:
        return ""


# 文档型扩展名：只有"文档扩展名 + 文档型文件名"才降级到 aux
_DOC_EXTS = {"", ".md", ".markdown", ".rst", ".txt", ".adoc"}
# 测试文件名形如 foo.test.ts / bar_test.go：标记出现在中间，判定不能只看结尾
_TEST_MARKERS = (".test.", ".spec.", ".specs.", "_test.", ".stories.")
# 参与"是源码就归 core"判定的后缀；必须覆盖 default_extensions 里的语言集，
# 否则 .pyw / .hpp 这类文件会被降到 other（最低档），在 max-files 截断时最先被丢弃。
_SOURCE_EXTS = {
    ".py", ".pyw", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".tsx", ".jsx",
    ".go", ".rs", ".java", ".kt", ".kts", ".scala", ".groovy", ".zig", ".dart", ".lua",
    ".vue", ".svelte", ".astro", ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".m",
    ".cs", ".fs", ".php", ".rb", ".swift", ".sol", ".tf", ".sh", ".bash", ".ps1", ".psm1",
    ".sql", ".r", ".jl", ".ex", ".exs", ".erl", ".hs", ".clj", ".ml", ".tex",
}


def classify_file_bucket(rel_path):
    """把文件归入四档重要性之一，返回 (bucket, rank)。档号越小越该先占预算。"""
    key = _norm_rel_key(rel_path)
    base = key.rsplit("/", 1)[-1]
    stem, ext = os.path.splitext(base)
    stem = stem.lower()
    ext = ext.lower()
    depth = key.count("/") + 1
    # 包标记不当入口：__init__.py 在 Python 项目里几乎每个目录一个，
    # 归进入口档会把第一档淹没，反而挤掉真正的主干文件。
    if base == "__init__.py":
        return "core", _BUCKET_RANK["core"]
    if base in _LOCKFILE_NAMES:
        return "other", _BUCKET_RANK["other"]
    if base in _ENTRY_NAMES:
        # components/Button/index.ts 这类 barrel 文件只是再导出，深层的不该和真正的入口同档
        if stem == "index" and depth > 2:
            return "core", _BUCKET_RANK["core"]
        return "entry", _BUCKET_RANK["entry"]
    if base in _MANIFEST_NAMES or base in _EXTENSIONLESS_FLAGS:
        return "manifest", _BUCKET_RANK["manifest"]
    if base.startswith(("requirements-", "docker-compose-", "tsconfig-")):
        return "manifest", _BUCKET_RANK["manifest"]
    if any(marker in base for marker in _TEST_MARKERS) or base.endswith(".d.ts"):
        return "aux", _BUCKET_RANK["aux"]
    # 只认"文档扩展名 + 文档型文件名"：security.py / todo_service.py 是业务代码，不能被误杀
    if ext in _DOC_EXTS and stem in _AUX_NAME_HINTS:
        return "aux", _BUCKET_RANK["aux"]
    if any(key.startswith(h) or ("/" + h) in ("/" + key) for h in _AUX_DIR_HINTS):
        # tests/docs/examples 里的源码值得留，但优先级低于真正的业务代码
        return "aux", _BUCKET_RANK["aux"]
    if any(key.startswith(h) or ("/" + h) in ("/" + key) for h in _CORE_DIR_HINTS):
        return "core", _BUCKET_RANK["core"]
    if ext in _SOURCE_EXTS:
        return "core", _BUCKET_RANK["core"]
    return "other", _BUCKET_RANK["other"]


def _stat_info(file_path, stat_cache=None):
    """os.stat 的可选缓存版本：同一路径在一次扫描中只 stat 一次。"""
    if stat_cache is None:
        return os.stat(file_path)
    key = os.path.normcase(os.path.abspath(file_path))
    cached = stat_cache.get(key)
    if cached is None:
        try:
            cached = os.stat(file_path)
        except OSError:
            cached = False
        stat_cache[key] = cached
    if cached is False:
        raise OSError(f"无法读取文件状态：{file_path}")
    return cached


def sort_by_importance(rel_paths, root_dir=None, stat_cache=None):
    """
    按 (档号, 路径深度, 大小档, 路径) 稳定排序。
    深度越浅越靠近项目根，越可能是主干；大小只作为同深度内的次要 tie-break，
    避免"一个大文件把同档小文件全挤掉"。排序纯本地、可复现。
    """
    def key_fn(item):
        idx, rel = item
        bucket, rank = classify_file_bucket(rel)
        depth = _norm_rel_key(rel).count("/") + 1
        size_hint = 0
        if root_dir is not None:
            try:
                size_hint = _stat_info(
                    os.path.join(str(root_dir), rel.replace("/", os.sep)),
                    stat_cache,
                ).st_size
            except Exception:
                size_hint = 0
        # 同档、同深度内先按文件大小升序（大文件不该挤掉同级小文件），
        # 最后才用路径字典序兜底，保证结果不依赖磁盘状态、完全可复现
        return (rank, depth, size_hint, _norm_rel_key(rel))

    return [rel for _, rel in sorted(enumerate(rel_paths), key=key_fn)]



class Colors:
    HEADER = "\033[95m"
    BLUE = "\033[94m"
    CYAN = "\033[96m"
    GREEN = "\033[92m"
    YELLOW = "\033[93m"
    RED = "\033[91m"
    WHITE = "\033[97m"
    GRAY = "\033[90m"
    BOLD = "\033[1m"
    ENDC = "\033[0m"


# 快照默认 ANSI 常量：disable_colors() 会把它们清空，同一进程多次调用 main()
# 时需要能恢复，否则第二次运行即使 FORCE_COLOR=1 也只剩无色文本。
_DEFAULT_COLORS = {
    name: getattr(Colors, name) for name in dir(Colors) if name.isupper()
}


# ---------------------------------------------------------------------------
# 终端能力检测：颜色 / 进度 / 详细模式
# ---------------------------------------------------------------------------

_COLOR_ENABLED = None
_EXCLUDE_CASE_INSENSITIVE = None
_VERBOSE = False
_ACTIVE_PROGRESS = None
# 普通模式下日志走 stdout；`-o -` 时 summary 独占 stdout，日志改走 stderr
_LOG_STREAM = None


def _log_stream():
    return _LOG_STREAM if _LOG_STREAM is not None else sys.stdout


def reset_terminal_state():
    """恢复模块级终端状态，使同一进程内重复调用 main() 保持幂等。"""
    global _COLOR_ENABLED, _EXCLUDE_CASE_INSENSITIVE, _VERBOSE, _ACTIVE_PROGRESS, _LOG_STREAM
    for name, value in _DEFAULT_COLORS.items():
        setattr(Colors, name, value)
    _COLOR_ENABLED = None
    _EXCLUDE_CASE_INSENSITIVE = None
    _VERBOSE = False
    _ACTIVE_PROGRESS = None
    _LOG_STREAM = None


def _stream_is_tty(stream=None):
    if stream is None:
        stream = _log_stream()
    try:
        return bool(stream.isatty())
    except Exception:
        return False


def colors_enabled():
    """是否输出 ANSI 颜色：默认跟随 isatty，NO_COLOR 关闭、FORCE_COLOR 强制打开"""
    global _COLOR_ENABLED
    if _COLOR_ENABLED is None:
        if os.environ.get("FORCE_COLOR"):
            _COLOR_ENABLED = True
        elif os.environ.get("NO_COLOR"):
            _COLOR_ENABLED = False
        else:
            _COLOR_ENABLED = _stream_is_tty()
    return _COLOR_ENABLED


def set_colors_enabled(flag):
    global _COLOR_ENABLED
    _COLOR_ENABLED = bool(flag)


def disable_colors():
    """--no-color / 非 tty：既关掉 cprint 的包装，也把颜色常量本身清空"""
    for name in dir(Colors):
        if name.isupper():
            setattr(Colors, name, "")
    set_colors_enabled(False)


def verbose_enabled():
    return bool(_VERBOSE) or os.environ.get("SUMMARIZE_TEXT_VERBOSE", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def set_verbose(flag):
    global _VERBOSE
    _VERBOSE = bool(flag)


def exclude_case_insensitive():
    """
    排除项匹配的大小写策略（审查项 6）：

    · Windows：文件系统本身大小写不敏感、normcase 会小写化，忽略大小写匹配是必须的。
    · macOS：默认 APFS/HFS+ 文件系统同样大小写不敏感，但 posixpath.normcase 不会
      小写化，因此显式按 sys.platform == "darwin" 纳入忽略大小写分支，与平台惯例一致。
    · Linux：按用户书写的大小写精确匹配。旧实现无条件 .lower()，在大小写敏感的系统上
      -x "logs/" 会把同级 Logs/ 也无声跳过（漏文件比多文件更危险）。
    · --case-insensitive-exclude：任何平台上强制恢复旧的忽略大小写行为（opt-in）。
    · 扩展名匹配与 --template-dirs 匹配仍固定忽略大小写（normalize_extensions /
      match_template_category），那是用户明确期望的语义。
    """
    global _EXCLUDE_CASE_INSENSITIVE
    if _EXCLUDE_CASE_INSENSITIVE is None:
        _EXCLUDE_CASE_INSENSITIVE = os.path.normcase("Aa") == "aa" or sys.platform == "darwin"
    return _EXCLUDE_CASE_INSENSITIVE


def set_exclude_case_insensitive(flag):
    global _EXCLUDE_CASE_INSENSITIVE
    _EXCLUDE_CASE_INSENSITIVE = bool(flag)


def prescan_terminal_flags(argv):
    """
    在 argparse 之前先把 --no-color / --verbose / --case-insensitive-exclude 落到全局。

    原因：参数解析阶段本身就会打印（配置非法值报错、未知键警告、directory 解析提示），
    等 parse_args 返回再设置开关就晚了——日志里会混进 ANSI，排除规则的大小写策略也会
    在解析期被用到。这里只做粗扫（不校验参数），完整解析仍在 main 里进行。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    names = {a.split("=", 1)[0] for a in argv if a.startswith("--")}

    if "--verbose" in names:
        set_verbose(True)
    if "--case-insensitive-exclude" in names:
        set_exclude_case_insensitive(True)
    if "--no-color" in names or (
        not _stream_is_tty() and not os.environ.get("FORCE_COLOR")
    ):
        disable_colors()


def fold(text):
    """按当前大小写策略做匹配前的归一化"""
    return text.lower() if exclude_case_insensitive() else text


def cprint(text="", color=""):
    stream = _log_stream()
    if color and colors_enabled():
        print(f"{color}{text}{Colors.ENDC}", file=stream)
    else:
        print(text, file=stream)


def argv_requests_stdout_output(argv):
    """粗扫 argv 是否要求 `-o -` / `--output -`；用于在解析期日志之前切到 stderr。"""
    if argv is None:
        return False
    tokens = list(argv)
    for index, token in enumerate(tokens):
        if token in ("-o", "--output"):
            if index + 1 < len(tokens) and tokens[index + 1] == "-":
                return True
        elif token.startswith("--output="):
            if token.split("=", 1)[1] == "-":
                return True
        elif token.startswith("-o") and token != "-o":
            if token[2:] == "-":
                return True
    return False


def clear_active_progress():
    """Ctrl+C / 异常退出前把行内进度那一行收掉，避免留下半截文本"""
    progress = _ACTIVE_PROGRESS
    if progress is not None:
        progress.abort()


class ProgressReporter:
    """
    心跳式进度输出（审查项 3 / 4）：

    · tty：单行原地刷新（\\r），触发条件是"距上次刷新 >= interval 秒"或"新增 >= every 项"；
      阶段结束或中止时把该行收掉，不累积行数。
    · 非 tty（重定向到文件 / CI 日志）：只在阶段开始与结束各打一行；nontty_every > 0 时
      额外每 nontty_every 项补一行计数，保证长任务在日志里仍可观测。
    · enabled=False 时全部方法为 no-op。
    """

    def __init__(
        self,
        label="",
        total=0,
        enabled=True,
        interval=0.5,
        every=0,
        nontty_every=0,
        color="",
        indent="      ",
    ):
        self.label = label
        self.total = int(total or 0)
        self.enabled = bool(enabled)
        self.interval = interval
        self.every = int(every or 0)
        self.nontty_every = int(nontty_every or 0)
        self.color = color
        self.indent = indent
        self.tty = _stream_is_tty()
        self.current = 0
        self.stage_open = False
        self.stage_started = time.monotonic()
        self.last_render_at = time.monotonic()
        self.last_render_current = 0
        self.drawn_width = 0
        self.line_dirty = False
        if self.enabled:
            global _ACTIVE_PROGRESS
            _ACTIVE_PROGRESS = self
            if label:
                self.set_stage(label, self.total)

    # ---------------- 内部 ----------------

    def _text(self, current=None):
        current = self.current if current is None else current
        if self.total:
            pct = 100.0 * min(current, self.total) / self.total
            return f"{self.label}: {current:,}/{self.total:,} ({pct:.0f}%)"
        return f"{self.label}: {current:,}"

    def _clear_line(self):
        if self.tty and self.line_dirty:
            stream = _log_stream()
            stream.write("\r" + " " * self.drawn_width + "\r")
            stream.flush()
        self.line_dirty = False
        self.drawn_width = 0

    def _draw_line(self, text):
        if not self.tty:
            return
        text = self.indent + text
        pad = max(0, self.drawn_width - len(text))
        stream = _log_stream()
        stream.write("\r" + text + " " * pad)
        stream.flush()
        self.drawn_width = len(text)
        self.line_dirty = True

    def _print_line(self, text, color=""):
        stream = _log_stream()
        if color and colors_enabled():
            print(f"{self.indent}{color}{text}{Colors.ENDC}", file=stream)
        else:
            print(f"{self.indent}{text}", file=stream)

    def _reset_render_state(self):
        self.current = 0
        self.last_render_current = 0
        now = time.monotonic()
        self.last_render_at = now
        self.stage_started = now

    def _close_stage(self, final=None):
        elapsed = time.monotonic() - self.stage_started
        if final is None:
            final = f"{self.label}: 完成 {self.current:,} 项，用时 {elapsed:.1f}s"
        self._clear_line()
        self._print_line(final)
        self.stage_open = False

    # ---------------- 对外 ----------------

    def set_stage(self, label, total=0):
        if not self.enabled:
            return
        if self.stage_open:
            self._close_stage()
        self.label = label
        self.total = int(total or 0)
        self.stage_open = True
        self._reset_render_state()
        if self.tty:
            self._draw_line(self._text(0))
        elif self.total:
            self._print_line(f"{self.label}: 开始（共 {self.total:,} 项）", self.color or Colors.GRAY)
        else:
            self._print_line(f"{self.label}: 开始", self.color or Colors.GRAY)

    def tick(self, n=1):
        if not self.enabled or not self.stage_open:
            return
        self.current += n
        self._maybe_render()

    def set(self, current):
        if not self.enabled or not self.stage_open:
            return
        self.current = current
        self._maybe_render()

    def _maybe_render(self):
        now = time.monotonic()
        if self.tty:
            time_hit = (now - self.last_render_at) >= self.interval
            count_hit = bool(self.every) and (self.current - self.last_render_current) >= self.every
            if time_hit or count_hit:
                self.last_render_at = now
                self.last_render_current = self.current
                self._draw_line(self._text())
        elif self.nontty_every and (self.current - self.last_render_current) >= self.nontty_every:
            self.last_render_current = self.current
            self._print_line(self._text(), self.color or Colors.GRAY)

    def message(self, text, color=""):
        """进度进行中需要插入一行提示（如读取失败）：先收掉行内进度再打印"""
        if not self.enabled:
            return
        self._clear_line()
        self._print_line(text, color)
        if self.tty and self.stage_open:
            self._draw_line(self._text())

    def done(self, final=None):
        if not self.enabled:
            return
        if self.stage_open:
            self._close_stage(final)
        self._forget()

    def abort(self):
        if not self.enabled:
            return
        if self.stage_open:
            self._close_stage(f"{self.label}: 已中止")
        else:
            self._clear_line()
        self._forget()

    def _forget(self):
        global _ACTIVE_PROGRESS
        if _ACTIVE_PROGRESS is self:
            _ACTIVE_PROGRESS = None


def normalize_rel(path):
    """标准化相对路径为统一的正斜杠格式"""
    return os.path.normpath(path).replace("\\", "/")


def human_size(size):
    size = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{size:.2f} {unit}"
        size /= 1024
    return f"{size:.2f} TB"


def format_number(value):
    return f"{value:,}"


def normalize_extensions(value):
    """标准化扩展名，保证以 '.' 开头且全小写"""
    if value is None:
        return []

    items = value if isinstance(value, list) else str(value).split(",")
    result = set()

    for item in items:
        item = str(item).strip().lower()
        if item:
            result.add(item if item.startswith(".") else "." + item)

    return sorted(result)


def parse_csv_values(value):
    """解析 CSV 形式的参数或列表"""
    if not value:
        return []

    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]

    return [x.strip() for x in str(value).split(",") if x.strip()]


# 这些以 "." 开头的是隐藏文件名而不是扩展名：-x ".env" 应精确排除该文件，
# 不能改写成 "*.env" 把 prod.env 之类的文件一并误杀。
_HIDDEN_FILENAMES = {
    ".env",
    ".gitignore",
    ".gitattributes",
    ".gitmodules",
    ".editorconfig",
    ".dockerignore",
    ".npmrc",
    ".yarnrc",
    ".prettierrc",
    ".eslintrc",
    ".babelrc",
    ".htaccess",
    ".ds_store",
}


def parse_exclude(value):
    """
    解析排除项，优化支持：
    1. .ext 自动转为 *.ext（如 .json -> *.json, .pyc -> *.pyc）；
       .env 等隐藏文件名仍按精确文件排除
    2. dir/ 形式的目录排除，默认匹配任意层级的同名目录；以 "/" 开头的条目
       （如 "/.claude/"）为根锚定规则，只匹配项目根目录下的该路径
    3. 带路径的排除（如 src/config.json）只匹配该相对路径，不按 basename 跨目录误杀
    4. 通配符与单个文件排除；前导 "./" 与 "/" 会被剔除以对齐 rel_path
       （根锚定 "/xxx*" 除外，保留前导 "/" 交给 is_excluded 处理）
    """
    exclude_dirs = set()
    exclude_files = set()
    exclude_patterns = set()

    for item in parse_csv_values(value):
        item = item.replace("\\", "/").strip()

        if not item:
            continue

        trailing_slash = item.endswith("/")
        root_anchor = item.startswith("/")
        # 去掉前导 "./"："./dist/" 归一化为目录 "dist"，与 rel_path 口径一致；
        # 前导 "/" 表示根锚定，从目录/通配符条目中保留。
        while item.startswith("./"):
            item = item[2:]
        item = item.lstrip("/")
        if trailing_slash:
            item = item.rstrip("/")
        if not item:
            continue

        # 1. 包含通配符
        # 字符类通配（log[0-9].txt）也要走 glob，否则会被当成精确文件名而永不命中
        if "*" in item or "?" in item or "[" in item:
            exclude_patterns.add(fold("/" + item if root_anchor else item))

        # 2. 纯目录排除，如 venv/, node_modules/；根锚定如 /.claude/
        elif trailing_slash:
            exclude_dirs.add(fold("/" + item if root_anchor else item))

        # 3. 常见写法优化：如用户输入 .json, .pyc，自动转为 *.json, *.pyc；
        #    隐藏文件名（.env/.gitignore 等）走精确文件排除
        elif (
            item.startswith(".")
            and "/" not in item
            and item.lower() not in _HIDDEN_FILENAMES
        ):
            exclude_patterns.add(fold(f"/*{item}" if root_anchor else f"*{item}"))

        # 4. 精确指定文件
        else:
            item_norm = fold(normalize_rel(item))
            if root_anchor:
                # 根锚定文件与根锚定目录用同一套约定：存成 "/xxx"，匹配时比 "/"+rel_path。
                # 否则 -x "/.env" 会被当成 basename，连 sub/.env 一起排掉。
                exclude_files.add("/" + item_norm)
            else:
                exclude_files.add(item_norm)
                # 只有不带目录段的纯文件名才追加 basename 以便任意层级匹配；
                # 带路径的条目仅按 rel_path 精确排除，避免连带跳过其他目录的同名文件
                if "/" not in item_norm:
                    exclude_files.add(fold(os.path.basename(item_norm)))

    return exclude_dirs, exclude_files, exclude_patterns


def parse_template_dirs(value):
    """
    标准化模板目录配置。

    返回按优先级排序的 list（而不是无序遍历的 set）：较长的具体路径优先，
    同长度按字典序，保证重叠前缀（如 docs 与 docs/readme）的匹配结果稳定可预期。
    """
    result = set()
    for item in parse_csv_values(value):
        item = item.replace("\\", "/").strip().strip("/")
        if item:
            result.add(normalize_rel(item).lower())
    return sorted(result, key=lambda p: (-len(p), p))


_SIZE_UNITS = {
    "": 1,
    "b": 1,
    "k": 1024,
    "kb": 1024,
    "kib": 1024,
    "m": 1024 ** 2,
    "mb": 1024 ** 2,
    "mib": 1024 ** 2,
    "g": 1024 ** 3,
    "gb": 1024 ** 3,
    "gib": 1024 ** 3,
    "t": 1024 ** 4,
    "tb": 1024 ** 4,
    "tib": 1024 ** 4,
}


def parse_size_arg(value):
    """解析字节数：支持纯数字或 500kb / 2mb / 1.5gb（按 1024 进制）。"""
    if isinstance(value, bool) or value is None:
        raise argparse.ArgumentTypeError(f"无法解析大小：{value!r}")
    if isinstance(value, int):
        if value < 0:
            raise argparse.ArgumentTypeError("大小不能为负数")
        return value
    match = re.fullmatch(
        r"\s*(\d+(?:\.\d+)?)\s*([a-z]*)\s*", str(value).lower()
    )
    if not match:
        raise argparse.ArgumentTypeError(
            f"无法解析大小：{value!r}（示例：500kb、2mb、1048576）"
        )
    number, unit = match.groups()
    if unit not in _SIZE_UNITS:
        raise argparse.ArgumentTypeError(
            f"未知大小单位：{unit!r}（支持 b/kb/mb/gb/tb）"
        )
    size = int(float(number) * _SIZE_UNITS[unit])
    if size < 0:
        raise argparse.ArgumentTypeError("大小不能为负数")
    return size


# ---------------------------------------------------------------------------
# 按路径设置内容级别（--content-rules）
# ---------------------------------------------------------------------------
CONTENT_RULE_LEVELS = (
    "full",
    "comments",
    "bulky",
    "skeleton",
    "all",
    "placeholder",
    "exclude",
)
_CONTENT_RULE_ALIASES = {"none": "full", "omit": "exclude"}


def _glob_to_regex(pattern):
    """把 glob 转为正则：* 不跨 /，** 跨目录，**/ 可匹配零层目录。"""
    parts = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    parts.append("(?:.*/)?")
                    i += 3
                else:
                    parts.append(".*")
                    i += 2
            else:
                parts.append("[^/]*")
                i += 1
        elif ch == "?":
            parts.append("[^/]")
            i += 1
        elif ch == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                parts.append(re.escape(ch))
                i += 1
            else:
                stuff = pattern[i + 1:end]
                if stuff.startswith("!"):
                    stuff = "^" + stuff[1:]
                if not stuff:
                    parts.append(re.escape(ch))
                else:
                    parts.append("[" + stuff + "]")
                i = end + 1
        else:
            parts.append(re.escape(ch))
            i += 1
    return "^" + "".join(parts) + "$"


def _compile_glob(pattern):
    try:
        return re.compile(_glob_to_regex(pattern))
    except re.error:
        return re.compile("^" + re.escape(pattern) + "$")


def parse_content_rules(value):
    """
    解析 --content-rules：逗号分隔的 `pattern=level`，首条命中生效。

    level:
      full / none            保持原文（覆盖全局 --simplify）
      comments/bulky/skeleton/all  覆盖全局 --simplify
      placeholder            保留目录树与占位说明，但不写正文
      exclude / omit         从扫描中排除（不出现在目录树与正文）
    pattern 支持 * ? [] 与 **，相对项目根目录，匹配时忽略大小写。
    """
    rules = []
    for item in parse_csv_values(value):
        if "=" not in item:
            raise ValueError(
                f"内容规则格式应为 pattern=level：{item!r}（合法 level："
                + ", ".join(CONTENT_RULE_LEVELS)
                + "）"
            )
        pattern, level = item.rsplit("=", 1)
        pattern = pattern.strip().replace("\\", "/")
        level = level.strip().lower()
        level = _CONTENT_RULE_ALIASES.get(level, level)
        while pattern.startswith("./"):
            pattern = pattern[2:]
        pattern = pattern.strip("/")
        if not pattern:
            raise ValueError(f"内容规则缺少路径模式：{item!r}")
        if level not in CONTENT_RULE_LEVELS:
            raise ValueError(
                f"内容规则 {item!r} 的 level 非法（合法值："
                + ", ".join(CONTENT_RULE_LEVELS)
                + "，别名 none/omit）"
            )
        folded = pattern.casefold()
        has_slash = "/" in folded
        regex = _compile_glob(folded)
        dir_regex = None
        if has_slash and folded.endswith("/**") and len(folded) > 3:
            dir_regex = _compile_glob(folded[:-3])
        rules.append(
            {
                "pattern": pattern,
                "level": level,
                "has_slash": has_slash,
                "regex": regex,
                "dir_regex": dir_regex,
            }
        )
    return rules


def format_content_rules(rules):
    return ", ".join(f"{rule['pattern']}={rule['level']}" for rule in rules)


def _content_rule_matches_path(rel_path, rule):
    rel = normalize_rel(rel_path).casefold()
    if rule["has_slash"]:
        return bool(rule["regex"].fullmatch(rel))
    return any(rule["regex"].fullmatch(part) for part in rel.split("/"))


def _content_rule_matches_dir(rel_dir, rule):
    rel = normalize_rel(rel_dir).casefold()
    if rule["has_slash"]:
        if rule["regex"].fullmatch(rel):
            return True
        if rule["dir_regex"] is not None and rule["dir_regex"].fullmatch(rel):
            return True
        return False
    return any(rule["regex"].fullmatch(part) for part in rel.split("/"))


def content_rule_excludes_dir(rel_dir, rules):
    return any(
        rule["level"] == "exclude" and _content_rule_matches_dir(rel_dir, rule)
        for rule in rules or ()
    )


def content_rule_excludes_file(rel_path, rules):
    return any(
        rule["level"] == "exclude" and _content_rule_matches_path(rel_path, rule)
        for rule in rules or ()
    )


def resolve_content_level(rel_path, rules):
    """返回首条命中的 (pattern, level)；未命中返回 (None, None)。"""
    for rule in rules or ():
        if _content_rule_matches_path(rel_path, rule):
            return rule["pattern"], rule["level"]
    return None, None



def parse_ignore_rules(path):
    """
    解析 .gitignore / .ai-summaryignore 为有序规则列表，支持：
      - `#` 注释与空行
      - `!` 取反（末条命中生效；先排除后放回）
      - 尾部 `/` 仅匹配目录；前导或中间 `/` 相对项目根目录
      - 无斜杠模式匹配任意层级；`*` 不跨目录、`**` 跨目录、`**/` 可匹配零层
    说明：只能取反同一忽略文件（或合并后的 .gitignore + .ai-summaryignore）里
    先前的忽略规则，不能把 `-x/--exclude` 排除掉的文件重新放回；
    若父目录整体被忽略，无法仅用 `!` 放回其中的单个文件（与 git 语义一致）。
    """
    rules = []
    try:
        with open(path, "r", encoding="utf-8-sig", errors="replace") as handle:
            raw_lines = handle.readlines()
    except OSError:
        return rules

    for raw in raw_lines:
        line = raw.rstrip("\r\n").rstrip()
        if not line:
            continue
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        if stripped.startswith("\\#") or stripped.startswith("\\!"):
            stripped = stripped[1:]
        negated = False
        if stripped.startswith("!"):
            negated = True
            stripped = stripped[1:]
        stripped = stripped.replace("\\", "/").strip()
        if not stripped:
            continue
        dir_only = stripped.endswith("/")
        if dir_only:
            stripped = stripped.rstrip("/")
        anchored = stripped.startswith("/")
        stripped = stripped.lstrip("/")
        if not stripped:
            continue
        pattern = fold(stripped)
        basename_only = "/" not in pattern and not anchored
        rules.append(
            {
                "pattern": pattern,
                "negated": negated,
                "dir_only": dir_only,
                "basename_only": basename_only,
                "regex": _compile_glob(pattern),
            }
        )
    return rules


def _ignore_rule_matches(rel_path, is_dir, rule):
    rel = fold(normalize_rel(rel_path))
    parts = rel.split("/")
    if rule["basename_only"]:
        if rule["dir_only"]:
            # 检查文件路径时也要看父目录：os.walk 遍历到 foo/ 会整棵剪枝，
            # 但 is_output_source_file() 这类直接查 foo/bar.txt 的调用方不能漏判。
            dir_parts = parts if is_dir else parts[:-1]
            return any(rule["regex"].fullmatch(part) for part in dir_parts)
        # 无斜杠且非目录限定：任意层级的文件或目录名命中均视为忽略；
        # 目录命中后其子树会通过遍历剪枝一起忽略。
        return any(rule["regex"].fullmatch(part) for part in parts)
    if rule["dir_only"]:
        if is_dir and rule["regex"].fullmatch(rel):
            return True
        # 根锚定目录规则（如 /dist 或 dist/）：同样要检查祖先目录
        if not is_dir:
            for idx in range(1, len(parts)):
                if rule["regex"].fullmatch("/".join(parts[:idx])):
                    return True
        return False
    return bool(rule["regex"].fullmatch(rel))


def is_excluded_ordered(rel_path, is_dir, rules):
    """按顺序求值有序忽略规则：末条命中的规则决定是否忽略。"""
    if not rules:
        return False
    ignored = False
    for rule in rules:
        if _ignore_rule_matches(rel_path, is_dir, rule):
            ignored = not rule["negated"]
    return ignored


def path_is_under(path_rel, parent_rel):
    """判断 path_rel 是否是 parent_rel 或其子目录（不区分大小写）。

    保留供外部调用/测试兼容；当前主流程未使用（模板归类已改为按目录路径分组）。
    """
    path_rel = normalize_rel(path_rel).lower()
    parent_rel = normalize_rel(parent_rel).lower()
    return path_rel == parent_rel or path_rel.startswith(parent_rel + "/")


def match_template_category(rel_path, template_dirs):
    """
    智能匹配文件是否属于某个模板目录。
    支持：
    1. 根相对路径：如配置 "templates"，匹配 "templates/..."
    2. 任意深度的目录名：如配置 "templates"，匹配 "src/templates/..."、"app/views/templates/..."
    3. 通配符：如配置 "*/templates"，按实际命中的祖先目录路径分组
       （app1/templates 与 app2/templates 是两个不同的 key，不会混为一组）
    返回该模板目录的具体归属 Key，用于分组保留首个文件。未命中返回 None。
    """
    if not template_dirs:
        return None

    rel_norm = normalize_rel(rel_path).lower()
    parts = rel_norm.split("/")
    dir_parts = parts[:-1]
    if not dir_parts:
        return None
    # 由浅到深的祖先目录相对路径，如 a/b/c/file -> ["a", "a/b", "a/b/c"]
    dir_paths = ["/".join(dir_parts[: i + 1]) for i in range(len(dir_parts))]

    for t_dir in template_dirs:
        t_norm = t_dir.replace("\\", "/").strip("/").lower()
        if not t_norm:
            continue

        has_wild = any(c in t_norm for c in "*?[")
        if has_wild:
            # 通配符按实际命中的目录路径作为分组 key
            for depth, dpath in enumerate(dir_paths):
                if fnmatch.fnmatch(dpath, t_norm) or (
                    "/" not in t_norm and fnmatch.fnmatch(dir_parts[depth], t_norm)
                ):
                    return dpath
            continue

        # 模式 1：单纯目录名（如 "templates"），匹配路径中任何一层同名目录
        if "/" not in t_norm:
            if t_norm in dir_parts:
                idx = dir_parts.index(t_norm)
                return "/".join(parts[: idx + 1])
            continue

        # 模式 2：指定了相对路径前缀（根相对或任意深度出现均可）
        for dpath in dir_paths:
            if dpath == t_norm or dpath.endswith("/" + t_norm):
                return dpath

    return None


def is_excluded(
    path,
    is_dir,
    root_dir,
    exclude_dirs,
    exclude_files,
    exclude_patterns,
):
    """
    综合检测文件或目录是否应被排除（支持任意层级目录匹配）

    大小写策略见 fold()：Windows/macOS（平台惯例）忽略大小写，Linux 精确匹配。
    以 "/" 开头的 pattern / dir 条目表示"根锚定"（来自 .gitignore 的 /dist 规则），
    只从 rel_path 根开始匹配，不参与 basename / 任意层级目录匹配。
    """
    rel_path = fold(normalize_rel(os.path.relpath(path, root_dir)))
    basename = fold(os.path.basename(path))
    rel_parts = rel_path.split("/")

    # 1. 检查通配符模式
    for pattern in exclude_patterns:
        if pattern.startswith("/"):
            target = pattern[1:]
            if "/" in target:
                if fnmatch.fnmatch(rel_path, target) or rel_path.startswith(target + "/"):
                    return True
            elif rel_parts and fnmatch.fnmatch(rel_parts[0], target):
                # 根锚定且不含 "/"：只匹配根目录的第一段，命中目录时其子树一并排除
                return True
            continue
        if fnmatch.fnmatch(basename, pattern) or fnmatch.fnmatch(rel_path, pattern):
            return True

    # 2. 检查特定文件匹配
    if not is_dir:
        if (
            rel_path in exclude_files
            or basename in exclude_files
            or ("/" + rel_path) in exclude_files  # 根锚定文件（-x "/.env"）只匹配根目录
        ):
            return True

    # 3. 检查任意层级目录排除（例如 node_modules/ 无论在根目录还是 src/ 下均排除）
    #    文件只能匹配它所在的目录层级：文件 a/b（b 是文件名）不能被目录规则 "a/b/"
    #    或根锚定 "/a/b" 误杀；只有目录本身或目录内的文件才参与目录规则匹配。
    dir_parts = rel_path.split("/") if is_dir else rel_path.split("/")[:-1]
    for part in dir_parts:
        if part in exclude_dirs:
            return True

    dir_rel = rel_path if is_dir else "/".join(dir_parts)
    if dir_rel:
        for ed in exclude_dirs:
            if ed.startswith("/"):
                target = ed[1:]
                if dir_rel == target or dir_rel.startswith(target + "/"):
                    return True
            elif "/" in ed and (
                dir_rel == ed
                or dir_rel.startswith(ed + "/")
                or f"/{ed}/" in f"/{dir_rel}/"
            ):
                return True

    return False


def is_binary_content(data, threshold=0.30):
    if not data:
        return False

    if b"\x00" in data:
        return True

    text_chars = bytearray({7, 8, 9, 10, 12, 13, 27} | set(range(0x20, 0x100)) - {0x7F})
    non_text = data.translate(None, text_chars)

    return len(non_text) / max(1, len(data)) > threshold


def decode_bytes(data):
    # utf-8-sig 兼容"无 BOM 的 UTF-8"，故放在首位；旧写法先试 utf-8，带 BOM 的文件会
    # 解码成功并把 \ufeff 留在正文首字符（AI 读到不可见字符），导致 utf-8-sig 分支永不命中。
    for encoding in (
        "utf-8-sig",
        "gb18030",
        "gbk",
        "big5",
        "latin-1",
    ):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue

        if encoding == "utf-8-sig" and not data.startswith(b"\xef\xbb\xbf"):
            encoding = "utf-8"  # 只有真带 BOM 才标注 utf-8-sig，避免元数据误导
        # 兜底：双重 BOM、或以 gb18030 等解码后仍残留 \ufeff 的情况，都不让它进正文
        if text.startswith("\ufeff"):
            text = text.lstrip("\ufeff")
        return text, encoding

    return None, None


def read_text_file(file_path, max_read_size=0, return_digest=False):
    """
    读取并解码文本文件。

    return_digest=True 时额外返回原始字节的 SHA-256，供相似度阶段复用，
    避免为了判重再对同一批文件做一轮磁盘读取；默认仍保持原三元组返回值。
    """

    def result(content, encoding, status, digest=None):
        if return_digest:
            return content, encoding, status, digest
        return content, encoding, status

    try:
        file_size = os.path.getsize(file_path)

        if max_read_size and file_size > max_read_size:
            return result(
                None,
                None,
                f"文件 {human_size(file_size)} 超过 --max-read-size",
            )

        with open(file_path, "rb") as f:
            head = f.read(8192)
            if is_binary_content(head):
                return result(None, None, "检测到二进制内容")
            rest = f.read()

    except Exception as exc:
        return result(None, None, f"读取失败：{exc}")

    raw = head + rest if rest else head
    digest = hashlib.sha256(raw).hexdigest() if return_digest else None

    content, encoding = decode_bytes(raw)

    if content is None:
        return result(None, None, "无法识别文件编码", digest)

    return result(content, encoding, "ok", digest)


# ---------------------------------------------------------------------------
# 敏感信息扫描（启发式，仅标准库；只报告规则名与行号，绝不回显密钥原文）
# ---------------------------------------------------------------------------
SECRET_ACTIONS = ("warn", "redact", "exclude")

_SECRET_PLACEHOLDER_RE = re.compile(
    # 短词必须成词出现，且代词只认 "my_secret" / "your_api_key" 这类成对写法：
    # 否则随机生成的密钥里恰好含 my / todo / fake 就会被当成占位符静默放行（漏报真实密钥）。
    r"(?i)(?:"
    r"(?<![a-z0-9])(?:my|your)[-_ ]?(?:secret|secrets|password|passwd|pass|pwd|token|"
    r"key|apikey|api[-_ ]?key|credential|credentials|value|placeholder|here)(?![a-z0-9])|"
    r"(?<![a-z0-9])(?:example|sample|dummy|fake|placeholder|changeme|change[_-]?me|"
    r"replace|todo|not[_-]?a[_-]?real|redacted)(?![a-z0-9])|"
    r"(?<![a-z0-9])x{4,}(?![a-z0-9])|\*{3,}|<[^>]*>|"
    r"\[SECRET:[^\]]*\]|"
    r"\$\{[^}]*\}|\{\{[^}]*\}\})"
)
_WEAK_SECRET_VALUES = {
    "password",
    "passwd",
    "secret",
    "supersecret",
    "changeme",
    "12345678",
    "123456789",
    "qwerty",
    "letmein",
    "testing",
    "token",
    "apikey",
    "api_key",
    "none",
    "null",
    "true",
    "false",
    "undefined",
    "default",
}


def shannon_entropy(text):
    if not text:
        return 0.0
    counts = defaultdict(int)
    for ch in text:
        counts[ch] += 1
    length = len(text)
    return -sum(
        (count / length) * math.log2(count / length) for count in counts.values()
    )


def _is_placeholder_secret(value):
    value = value.strip()
    return bool(_SECRET_PLACEHOLDER_RE.search(value)) or value.lower() in _WEAK_SECRET_VALUES


def _looks_like_generic_secret(value):
    value = value.strip()
    if len(value) < 8:
        return False
    if _is_placeholder_secret(value):
        return False
    if len(set(value)) < 3:
        return False
    if value.isdigit() and len(value) < 16:
        return False
    return shannon_entropy(value) >= 2.5


def _is_code_call_expr(value):
    """识别纯小写标识符开头的函数调用/下标/属性链表达式（支持嵌套括号）。

    支持嵌套括号与链式访问；括号必须配平，且整个表达式必须由调用/下标/属性链
    构成（如 `sum(tokens.values())`），避免把源码赋值误当成 .env 密钥。
    前缀含数字且唯一括号内仅数字（如 `ab12cd34(56)`）时仍按疑似密码处理。
    """
    ident_re = re.compile(r"[a-z_][a-z0-9_]*")
    m = ident_re.match(value)
    if not m:
        return False
    prefix = m.group(0)
    pairs = {"(": ")", "[": "]", "{": "}"}

    def skip_balanced(pos):
        stack = []
        inner_start = pos + 1
        while pos < len(value):
            ch = value[pos]
            if ch in pairs:
                stack.append(pairs[ch])
            elif ch in ")]}":
                if not stack or stack[-1] != ch:
                    return -1, ""
                stack.pop()
                if not stack:
                    return pos + 1, value[inner_start:pos]
            pos += 1
        return -1, ""

    pos = m.end()
    saw_group = False
    first_group_end = -1
    first_group_inner = ""
    while pos < len(value):
        ch = value[pos]
        if ch == ".":
            m2 = ident_re.match(value, pos + 1)
            if not m2:
                return False
            pos = m2.end()
        elif ch in "([{":
            end, inner = skip_balanced(pos)
            if end < 0:
                return False
            if not saw_group:
                first_group_end = end
                first_group_inner = inner
            saw_group = True
            pos = end
        else:
            return False
    if not saw_group:
        return False
    if (
        first_group_end == len(value)
        and any(c.isdigit() for c in prefix)
        and first_group_inner.isdigit()
    ):
        return False
    return True


def _looks_like_unquoted_env_secret(value):
    """未加引号的 .env 值：纯 snake_case 标识符 / 代码表达式不当作密钥。

    带引号的字面量不走这里——引号里不会出现“变量名”，纯小写也可能就是真实密码，
    所以引号规则仍交给 _looks_like_generic_secret 走熵判断。

    未加引号的值现在允许包含 `()[]{};` 等字符（真实密码常见），因此额外排除
    `get_password()` / `config[0]` / 嵌套调用等代码表达式，以及源码里跨行调用、
    容器开头或关键字参数尾逗号等未闭合片段，避免误脱敏。
    """
    value = value.strip()
    if re.fullmatch(r"[a-z_]+", value):
        return False
    if value.endswith(("(", "[", "{", ",")):
        return False
    expr = value[:-1] if value.endswith(";") else value
    if re.fullmatch(r"[a-z_][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", expr):
        return False
    if _is_code_call_expr(expr):
        return False
    return _looks_like_generic_secret(value)


def _looks_like_bearer_token(value):
    value = value.strip()
    if len(value) < 16:
        return False
    if _is_placeholder_secret(value):
        return False
    if len(set(value)) < 4:
        return False
    return shannon_entropy(value) >= 2.5


def _looks_like_connection_string(url):
    if "://" not in url:
        return False
    rest = url.split("://", 1)[1].split("/", 1)[0]
    if "@" not in rest:
        return False
    creds = rest.rsplit("@", 1)[0]
    if ":" not in creds:
        return False
    user, password = creds.split(":", 1)
    if not user or not password:
        return False
    if _is_placeholder_secret(password):
        return False
    return len(password) >= 4 and len(set(password)) >= 2


# (规则名, 正则, 需要脱敏/报告的分组编号, 可选校验函数)
_SECRET_RULES = (
    (
        "private-key",
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?"
            r"-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        0,
        None,
    ),
    (
        "connection-string",
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|redis|rediss|"
            r"amqp|amqps|mssql|sqlserver)://[^\s\"'<>`]+",
            re.IGNORECASE,
        ),
        0,
        _looks_like_connection_string,
    ),
    (
        "aws-access-key-id",
        re.compile(r"\b(?:AKIA|ASIA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b"),
        0,
        None,
    ),
    (
        "github-token",
        re.compile(
            r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|"
            r"\bgithub_pat_[A-Za-z0-9_]{60,}\b"
        ),
        0,
        None,
    ),
    ("gitlab-token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), 0, None),
    ("slack-token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"), 0, None),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"), 0, None),
    (
        "anthropic-api-key",
        re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b"),
        0,
        None,
    ),
    (
        "openai-api-key",
        re.compile(r"\bsk-(?:proj-|svcacct-)?[A-Za-z0-9_-]{32,}\b"),
        0,
        None,
    ),
    (
        "stripe-api-key",
        re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{20,}\b"),
        0,
        None,
    ),
    (
        "jwt",
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"
        ),
        0,
        None,
    ),
    (
        "bearer-token",
        re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/-]{16,}=*)"),
        1,
        _looks_like_bearer_token,
    ),
    (
        # 带前缀的变量名（DB_PASSWORD / STRIPE_SECRET_KEY）。
        # 这一节"前缀"不能省：省掉后 tokens = list(argv) 这类普通赋值会被当成密钥刷屏。
        "env-secret",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?"
            r"([A-Za-z_][A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|"
            r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CLIENT[_-]?SECRET)[A-Za-z0-9_]*)"
            r"[ \t]*[=:][ \t]*([^\s#'\"]{8,})[ \t]*(?:#.*)?$"
        ),
        2,
        _looks_like_unquoted_env_secret,
    ),
    (
        # 带前缀 + 引号值：引号内允许空格与 #，否则值里含这两者时整条漏掉。
        "env-secret-quoted",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?"
            r"([A-Za-z_][A-Za-z0-9_]*(?:PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|"
            r"ACCESS[_-]?KEY|PRIVATE[_-]?KEY|CLIENT[_-]?SECRET)[A-Za-z0-9_]*)"
            r"[ \t]*[=:][ \t]*(['\"])([^'\"\n]{8,})\2[ \t]*(?:#.*)?$"
        ),
        3,
        _looks_like_generic_secret,
    ),
    (
        # 名字本身就是关键词（.env 里的 API_KEY= / SECRET=）：只认精确名字，不再吃 tokens/secret_x
        # 这类以关键词开头的普通变量；裸值要求 >=12 字符，避免 SECRET=abc 被误判。
        "env-secret-bare",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?"
            r"(PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|"
            r"CLIENT[_-]?SECRET)[ \t]*[=:][ \t]*([^\s#'\"]{12,})[ \t]*(?:#.*)?$"
        ),
        2,
        _looks_like_unquoted_env_secret,
    ),
    (
        # 裸名字 + 引号值（API_KEY="..."）：同样允许引号内的空格与 #。
        "env-secret-bare-quoted",
        re.compile(
            r"(?im)^[ \t]*(?:export[ \t]+)?"
            r"(PASSWORD|PASSWD|SECRET|TOKEN|API[_-]?KEY|ACCESS[_-]?KEY|PRIVATE[_-]?KEY|"
            r"CLIENT[_-]?SECRET)[ \t]*[=:][ \t]*(['\"])([^'\"\n]{8,})\2[ \t]*(?:#.*)?$"
        ),
        3,
        _looks_like_generic_secret,
    ),
    (
        "generic-secret",
        re.compile(
            # 同时覆盖 JSON/字典引号键（"api_key": "..."）与普通赋值（password = "..."）
            r"""(?i)(?:(["'])[a-z0-9_-]*(?:password|passwd|pwd|secret|token|"""
            r"""api[_-]?key|apikey|access[_-]?key|auth[_-]?token|client[_-]?secret)\1"""
            r"""|(?<![a-z0-9])(?:password|passwd|pwd|secret|token|api[_-]?key|apikey|"""
            r"""access[_-]?key|auth[_-]?token|client[_-]?secret)(?![a-z0-9]))"""
            r"""\s*[:=]\s*(["'])([^"'\n]{8,})\2"""
        ),
        3,
        _looks_like_generic_secret,
    ),
)


def scan_text_for_secrets(text):
    """
    扫描文本中的高置信度密钥/凭据。

    返回 (redacted_text, findings)：
      · redacted_text：所有命中内容替换为 `[SECRET:规则名]`
      · findings：[(行号, 规则名), ...]，按出现顺序；不含任何密钥原文
    高优先级规则（私钥块、连接串、平台 token）先占位，低优先级通用赋值规则
    不再重复报告重叠区域。仅为启发式防护，不能保证 100% 检出。
    """
    if not text:
        return text, []
    spans = []
    occupied = []
    for rule_name, regex, group, validator in _SECRET_RULES:
        for match in regex.finditer(text):
            value = match.group(group)
            if validator is not None and not validator(value):
                continue
            start, end = match.span(group)
            if start < 0 or end <= start:
                continue
            if any(start < used_end and used_start < end for used_start, used_end in occupied):
                continue
            occupied.append((start, end))
            line = text.count("\n", 0, start) + 1
            spans.append((start, end, rule_name, line))

    spans.sort(key=lambda item: item[0])
    if not spans:
        return text, []

    parts = []
    cursor = 0
    for start, end, rule_name, _line in spans:
        parts.append(text[cursor:start])
        parts.append(f"[SECRET:{rule_name}]")
        cursor = end
    parts.append(text[cursor:])
    redacted = "".join(parts)
    findings = [(line, rule_name) for _start, _end, rule_name, line in spans]
    return redacted, findings


def sanitize_external_text(text, label, args, extra_findings):
    """
    对任务说明 / Git diff / Git log 等“非源文件”文本统一做敏感信息扫描。

    返回处理后的文本（可能为 None 表示按 exclude 语义丢弃该段）：
      · redact（默认）/ exclude：替换命中内容为 [SECRET:规则名]（exclude 额外丢弃整段）
      · warn：原文保留，仅记录命中，由调用方明确警告用户
    命中摘要追加到 extra_findings: [(label, line, rule), ...]
    """
    if text is None or getattr(args, "no_secret_check", False):
        return text
    redacted, findings = scan_text_for_secrets(text)
    if not findings:
        return text
    for line_no, rule_name in findings:
        extra_findings.append((label, line_no, rule_name))
    action = getattr(args, "secret_action", "redact")
    if action == "warn":
        return text
    if action == "exclude":
        return None
    return redacted


def _strip_python_comments(content):
    """
    用标准库 tokenize 精确移除 Python 的 COMMENT token。

    相比逐行 `line.strip().startswith("#")`，词法分析天然知道当前是否位于
    '''...''' / \"\"\"...\"\"\" 或 f-string 内部，因此多行 Prompt/SQL 中以 # 开头的行
    不会被误删。无法完整词法分析的片段（语法不完整等）原样返回，宁可少删也不误删。
    """
    try:
        tokens = list(tokenize.generate_tokens(io.StringIO(content).readline))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        return content

    lines = content.splitlines(keepends=True)
    drop_rows = set()
    replacements = {}

    for tok in tokens:
        if tok.type != tokenize.COMMENT:
            continue
        row = tok.start[0]
        if not (1 <= row <= len(lines)) or row in drop_rows:
            continue
        line = lines[row - 1]
        prefix = line[: tok.start[1]]
        suffix = line[tok.end[1]:]
        if not prefix.strip():
            drop_rows.add(row)          # 独立注释行：整行移除
        else:
            # 行尾注释：只删注释本身，并去掉 # 前用于对齐的空格
            replacements[row] = prefix.rstrip(" \t") + suffix

    kept = [
        replacements.get(index, line)
        for index, line in enumerate(lines, 1)
        if index not in drop_rows
    ]
    return "".join(kept)


# 先匹配 JS/TS 字符串与模板字符串，再匹配注释：避免把 "http://..." 或正则里的
# // 当成行注释截断。无法覆盖所有正则字面量边界，但已远好于裸 `//.*`。
_JS_STRING_OR_COMMENT_RE = re.compile(
    r"""(?P<string>"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`)"""
    r"""|(?P<comment>/\*[\s\S]*?\*/|(?<!:)//[^\n]*)"""
)


def _strip_c_style_comments(content):
    return _JS_STRING_OR_COMMENT_RE.sub(
        lambda match: match.group("string") or "",
        content,
    )


def _strip_vue_comments(content):
    """只清理 <script>/<style> 内的 C 族注释，避免 <template> 文案里的撇号导致错位。"""
    return re.sub(
        r"(?is)(<(?:script|style)\b[^>]*>)([\s\S]*?)(</(?:script|style)>)",
        lambda m: m.group(1) + _strip_c_style_comments(m.group(2)) + m.group(3),
        content,
    )


def simplify_content(content, mode, ext):
    """
    内容精简：
    针对 Python 文件，严格原样保留多行字符串（'''...''' 与 \"\"\"...\"\"\"），
    用 tokenize 仅移除真正的 # 注释；JS/TS 等 C 族语言先保护字符串再清注释。
    """
    if mode == "none":
        return content

    if mode in {"comments", "all"}:
        if ext in {".html", ".vue", ".xml", ".svg"}:
            content = re.sub(r"<!--[\s\S]*?-->", "", content)

        if ext in {
            ".js",
            ".jsx",
            ".ts",
            ".tsx",
            ".css",
            ".scss",
            ".java",
            ".c",
            ".cpp",
            ".h",
            ".hpp",
        }:
            content = _strip_c_style_comments(content)
        elif ext == ".vue":
            content = _strip_vue_comments(content)

        if ext == ".py":
            content = _strip_python_comments(content)

    if mode in {"bulky", "all"}:
        content = re.sub(r'd="[^"]{50,}"', 'd="[PATH_DATA_SIMPLIFIED]"', content)
        content = re.sub(
            r'data:image/[^;]+;base64,[^"\'\s)]+',
            "data:image/[BASE64_SIMPLIFIED]",
            content,
        )
        content = re.sub(r"[a-fA-F0-9]{64,}", "[LONG_HEX_SKIPPED]", content)
        content = re.sub(r"\n\s*\n\s*\n+", "\n\n", content)

    if mode == "skeleton":
        patterns = [
            r"^\s*(async\s+)?def\s+",
            r"^\s*(export\s+(default\s+)?)?(abstract\s+)?class\s+",
            r"^\s*(export\s+(default\s+)?)?(async\s+)?function\s+",
            r"^\s*(export\s+)?((const|let|var)\s+)?[\w$]+\s*=\s*(async\s*)?(?:\([^)]*\)|[\w$]+)\s*=>",
            r"^\s*(public|private|protected|static|export|default)?\s*(class|interface|enum|type)\s+",
            r"^\s*func\s+",
            r"^\s*(pub(?:\([^)]*\))?\s+)?(async\s+)?(unsafe\s+)?(const\s+)?fn\s+",
            r"^\s*(if|elif|else|for|while|switch|try|except|finally|return)\b",
        ]

        kept = [
            line
            for line in content.splitlines()
            if any(re.search(pattern, line) for pattern in patterns)
        ]

        if kept:
            content = "\n".join(kept).rstrip() + "\n"
        else:
            content = "[skeleton 模式：未提取到明显结构]\n"

    return content


def tokenize_for_similarity(text):
    text = re.sub(r"\s+", " ", text.lower())
    return re.findall(
        r"[a-z_][a-z0-9_]*|\d+(?:\.\d+)?|[\u4e00-\u9fff]+|https?://\S+",
        text,
    )


def build_shingles(tokens, n=5):
    if not tokens:
        return set()
    if len(tokens) <= n:
        return {" ".join(tokens)}
    return {" ".join(tokens[i : i + n]) for i in range(len(tokens) - n + 1)}


# 64 位滚动指纹参数（奇数乘子；对 2^64 取模）
_SHINGLE_FP_MASK = (1 << 64) - 1
_SHINGLE_FP_BASE = 0x9E3779B97F4A7C15
_SHINGLE_FP_POWERS = {}


def build_shingle_fingerprints(tokens, n=5):
    """为 n-gram 生成 64 位滚动指纹集合，替代完整 shingle 字符串集合。

    只用于内部相似度比较：两段文本的指纹集合交集/并集与字符串集合口径一致，
    但避免了为每个 5-gram 分配一个长字符串；碰撞概率按 64 位空间可忽略。
    """
    if not tokens:
        return set()
    if n <= 0:
        n = 1
    token_hashes = [hash(token) & _SHINGLE_FP_MASK for token in tokens]
    if len(token_hashes) <= n:
        value = 0
        for token_hash in token_hashes:
            value = (value * _SHINGLE_FP_BASE + token_hash) & _SHINGLE_FP_MASK
        return {value}
    power = _SHINGLE_FP_POWERS.get(n)
    if power is None:
        power = pow(_SHINGLE_FP_BASE, n, 1 << 64)
        _SHINGLE_FP_POWERS[n] = power
    value = 0
    for token_hash in token_hashes[:n]:
        value = (value * _SHINGLE_FP_BASE + token_hash) & _SHINGLE_FP_MASK
    result = {value}
    for index in range(n, len(token_hashes)):
        value = (
            value * _SHINGLE_FP_BASE
            + token_hashes[index]
            - token_hashes[index - n] * power
        ) & _SHINGLE_FP_MASK
        result.add(value)
    return result


def similarity_metrics(text_a, text_b, max_tokens=120000):
    """保留供外部调用/测试兼容；主流程已改用 _prep_for_similarity + _metrics_from_prep。"""
    tokens_a = tokenize_for_similarity(text_a)[:max_tokens]
    tokens_b = tokenize_for_similarity(text_b)[:max_tokens]

    if not tokens_a or not tokens_b:
        return {"containment": 0.0, "jaccard": 0.0, "score": 0.0}

    shorter = tokens_a if len(tokens_a) <= len(tokens_b) else tokens_b
    longer = tokens_b if len(tokens_a) <= len(tokens_b) else tokens_a

    short_text = " ".join(shorter)
    long_text = " ".join(longer)

    n = min(5, len(tokens_a), len(tokens_b))
    set_a = build_shingles(tokens_a, n)
    set_b = build_shingles(tokens_b, n)

    intersection = len(set_a & set_b)
    union = len(set_a | set_b)
    smaller = min(len(set_a), len(set_b))

    # 防误报机制：只有当较短文本自身的 shingles 数量达到阈值（>=15）时，才触发包含度计算，
    # 彻底杜绝 2~3 行简单 import 或通用代码片段引发虚假包含（Containment 100%）。
    if smaller >= 15:
        substring_containment = 1.0 if short_text and short_text in long_text else 0.0
        containment = intersection / smaller if smaller else 0.0
        containment = max(containment, substring_containment)
    else:
        containment = 0.0

    jaccard = intersection / union if union else 0.0

    return {
        "containment": containment,
        "jaccard": jaccard,
        "score": max(containment, jaccard),
    }


def sha256_file(file_path):
    digest = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _prep_for_similarity(text, max_tokens=120000):
    """一次性计算 token / shingle 集合 / 拼接串，供成对比较复用（避免 O(n^2) 重复分词）"""
    tokens = tokenize_for_similarity(text)[:max_tokens]
    if not tokens:
        return None
    n = len(tokens)
    set5 = build_shingle_fingerprints(tokens, 5)
    # joined 仅在较短一方 shingle 数 >= 15 时才用于子串包含检查；不足 15 时永不读取
    joined = " ".join(tokens) if len(set5) >= 15 else None
    return {
        "tokens": tokens,
        "set5": set5,
        "joined": joined,
        "n": n,
    }


def _metrics_from_prep(pa, pb):
    """基于预计算结果复现 similarity_metrics 的语义（n 随较短文件收缩）"""
    if pa["n"] >= 5 and pb["n"] >= 5:
        set_a, set_b = pa["set5"], pb["set5"]
    else:
        n = min(5, pa["n"], pb["n"])
        set_a = (
            pa["short_sets"][n]
            if "short_sets" in pa
            else build_shingle_fingerprints(pa["tokens"], n)
        )
        set_b = (
            pb["short_sets"][n]
            if "short_sets" in pb
            else build_shingle_fingerprints(pb["tokens"], n)
        )

    # isdisjoint 在 C 层短路：没有任何公共 shingle 时 containment / jaccard 必为 0，
    # 省掉交集与并集集合分配；完整子串包含要求所有 shingle 都被共享，不可能 disjoint。
    if set_a.isdisjoint(set_b):
        return {"containment": 0.0, "jaccard": 0.0, "score": 0.0}

    intersection = len(set_a & set_b)
    # |A ∪ B| = |A| + |B| - |A ∩ B|，避免为每对文件额外分配并集 set
    union = len(set_a) + len(set_b) - intersection
    smaller = min(len(set_a), len(set_b))

    if smaller >= 15:
        containment = intersection / smaller
        # 只有交集尚未覆盖较小集合时才需要拼接字符串扫描；已全覆盖时 containment=1.0
        if containment < 1.0:
            shorter, longer = (pa, pb) if pa["n"] <= pb["n"] else (pb, pa)
            if shorter["joined"] in longer["joined"]:
                containment = 1.0
    else:
        containment = 0.0

    jaccard = intersection / union if union else 0.0
    return {
        "containment": containment,
        "jaccard": jaccard,
        "score": max(containment, jaccard),
    }


def find_similar_files(
    contents,
    threshold=0.90,
    max_file_size=1024 * 1024,
    progress=None,
    raw_hashes=None,
):
    candidates = []
    for path in contents:
        try:
            size = os.path.getsize(path)
            # 0 字节文件（空的 __init__.py 之类）让"包含度"恒为 100%：几十个空文件能刷出
            # 成百上千对"完全相同"，还会把正常文件也判成 100% 包含，直接淹没相似度报告。
            if 0 < size <= max_file_size:
                candidates.append(path)
        except OSError:
            pass

    pairs = []
    hash_groups = defaultdict(list)
    unhashed = []

    if progress is not None:
        progress.set_stage("相似度·哈希", len(candidates))

    for path in candidates:
        try:
            # 刻意对原始字节做 SHA-256（而不是已解码文本）：BOM/换行/编码不同的文件
            # 不应被误判为“完全相同”。读取阶段已算好的 digest 直接复用；
            # 仅当调用方没提供时（外部单独调用本函数）才回退到磁盘读取。
            digest = raw_hashes.get(path) if raw_hashes else None
            if digest is None:
                digest = sha256_file(path)
            hash_groups[digest].append(path)
        except OSError:
            unhashed.append(path)
        if progress is not None:
            progress.tick()

    # 1. 完全哈希相同文件；同时为第 2 步收敛成“每组仅留 1 个代表”
    rep_groups = []
    for group in hash_groups.values():
        rep_groups.append(group)
        if len(group) < 2:
            continue
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                pairs.append(
                    (
                        group[i],
                        group[j],
                        {
                            "containment": 1.0,
                            "jaccard": 1.0,
                            "score": 1.0,
                            "exact": True,
                        },
                    )
                )
    for path in unhashed:
        rep_groups.append([path])

    # 2. 普通相似度与包含度检测（仅对每组代表分词/建 shingle，命中后再展开回全组成员）
    if progress is not None:
        progress.set_stage("相似度·分词", len(rep_groups))

    prep = []
    for group in rep_groups:
        p = _prep_for_similarity(contents[group[0]])
        if p is not None:
            prep.append((group, p))
        if progress is not None:
            progress.tick()

    # 若存在 n < 5 的极短文件，只预计算对应的 k-gram 指纹（至多 4 个 k），随后释放全部 tokens
    small_ns = sorted({p["n"] for _group, p in prep if p["n"] < 5})
    if small_ns:
        for _group, p in prep:
            p["short_sets"] = {
                k: build_shingle_fingerprints(p["tokens"], k)
                for k in small_ns
                if p["n"] >= k
            }
            p["tokens"] = None
    else:
        for _group, p in prep:
            p["tokens"] = None

    total_pairs = len(prep) * (len(prep) - 1) // 2
    if progress is not None:
        progress.set_stage("相似度比对", total_pairs)

    compared = 0
    for i in range(len(prep)):
        group_a, pa = prep[i]
        for j in range(i + 1, len(prep)):
            compared += 1
            # 心跳开销敏感：热循环里每 64 对才回调一次，其余仅做整数自增
            if progress is not None and not compared % 64:
                progress.set(compared)

            group_b, pb = prep[j]
            metrics = _metrics_from_prep(pa, pb)
            if metrics["score"] >= threshold:
                for path_a in group_a:
                    for path_b in group_b:
                        pairs.append((path_a, path_b, metrics))

    if progress is not None:
        progress.set(compared)

    pairs.sort(key=lambda x: x[2]["score"], reverse=True)
    return pairs


def _same_file(path_a, path_b):
    """os.path.samefile 的静默版：任一路径不存在或无权限时退回 normcase+abspath 比较"""
    try:
        return os.path.samefile(path_a, path_b)
    except OSError:
        return os.path.normcase(os.path.abspath(path_a)) == os.path.normcase(os.path.abspath(path_b))


class GitContextError(RuntimeError):
    pass


def _run_git(root_dir, git_args):
    cmd = ["git", "-C", root_dir, *git_args]
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        raise GitContextError("未找到 git 命令；请安装 git 或去掉 Git 相关参数")
    except OSError as exc:
        raise GitContextError(f"无法执行 git：{exc}")
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        detail = stderr.splitlines()[-1] if stderr else f"退出码 {proc.returncode}"
        raise GitContextError(detail)
    return proc.stdout.decode("utf-8", errors="replace")


def git_changed_files(root_dir, base):
    """返回相对 root_dir 的已变更（含未跟踪）文件路径集合（归一化正斜杠）。"""
    output = _run_git(
        root_dir,
        ["diff", "--name-only", "-z", "--relative", base, "--"],
    )
    untracked = _run_git(
        root_dir,
        ["ls-files", "--others", "--exclude-standard", "-z"],
    )
    changed = set()
    for chunk in (output, untracked):
        for item in chunk.split("\0"):
            item = item.strip()
            if item:
                changed.add(normalize_rel(item))
    return changed


MAX_GIT_DIFF_BYTES = 2 * 1024 * 1024
GIT_DIFF_TRUNCATION_MARKER = "[TRUNCATED: git diff 超过 2 MiB 上限]"


def git_diff_text(root_dir, base, max_bytes=MAX_GIT_DIFF_BYTES):
    text = _run_git(
        root_dir,
        ["diff", "--no-color", "--relative", base, "--"],
    )
    if max_bytes and len(text.encode("utf-8", errors="replace")) > max_bytes:
        encoded = text.encode("utf-8", errors="replace")[:max_bytes]
        text = encoded.decode("utf-8", errors="ignore")
        text += (
            "\n... "
            + GIT_DIFF_TRUNCATION_MARKER
            + "，完整差异请在本地运行 git diff 查看。\n"
        )
    return text


def git_log_text(root_dir, count):
    return _run_git(
        root_dir,
        ["log", f"-n{int(count)}", "--oneline", "--no-color", "--decorate=short"],
    )


def read_files_from(spec, root_dir):
    """
    读取 --files-from 列表（每行一个路径，忽略空行与 # 注释；`-` 读 stdin）。
    相对路径按项目根目录解析；返回 (归一化绝对路径集合, 条目数)。
    """
    if spec == "-":
        content = sys.stdin.read()
    else:
        try:
            with open(os.path.expanduser(spec), "r", encoding="utf-8-sig") as handle:
                content = handle.read()
        except OSError as exc:
            raise ValueError(f"无法读取文件列表 {spec}：{exc}")

    keys = set()
    entries = 0
    for raw in content.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        entries += 1
        normalized = line.replace("\\", "/")
        if os.path.isabs(normalized):
            abs_path = os.path.abspath(normalized)
        else:
            abs_path = os.path.abspath(
                os.path.join(root_dir, normalized.lstrip("/"))
            )
        keys.add(os.path.normcase(abs_path))
    return keys, entries


def apply_scan_limits(
    included_files,
    root_dir,
    max_depth=0,
    max_files=0,
    max_total_size=0,
    stat_cache=None,
):
    """
    对已选文件应用总量护栏（按稳定排序后的顺序贪心保留）：
      · max_depth：相对路径段数上限（根目录文件深度为 1；0 不限）
      · max_files：最多保留的文件数（0 不限）
      · max_total_size：保留文件原始大小累计上限（字节；0 不限）
    返回 (保留文件, [(被跳过文件, 原因标签), ...])，原因标签用于目录树与汇总说明。
    """
    kept = []
    skipped = []
    used_bytes = 0
    root_dir = os.path.abspath(root_dir)
    for file_path in included_files:
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        depth = len([part for part in rel.split("/") if part])
        if max_depth and depth > max_depth:
            skipped.append((file_path, "max-depth"))
            continue
        if max_files and len(kept) >= max_files:
            skipped.append((file_path, "max-files"))
            continue
        try:
            size = _stat_info(file_path, stat_cache).st_size
        except OSError:
            size = 0
        if max_total_size and used_bytes + size > max_total_size:
            skipped.append((file_path, "max-total-size"))
            continue
        used_bytes += size
        kept.append(file_path)
    return kept, skipped


def filter_included_by_allowed(included_files, allowed_keys, tag):
    """按允许的绝对路径集合过滤已选文件，返回 (保留, [(被跳过文件, tag), ...])。"""
    kept = []
    skipped = []
    for file_path in included_files:
        if os.path.normcase(os.path.abspath(file_path)) in allowed_keys:
            kept.append(file_path)
        else:
            skipped.append((file_path, tag))
    return kept, skipped


def collect_project_files(
    root_dir,
    extensions,
    exclude_dirs,
    exclude_files,
    exclude_patterns,
    template_dirs,
    output_path=None,
    output_keys=None,
    ordered_ignore_rules=None,
    content_rules=None,
    defer_template_sampling=False,
):
    """
    扫描并收集文件，根据模板配置进行分组抽样压缩

    defer_template_sampling：启用 --changed-only / --files-from 时为 True，把模板抽样推迟到
    筛选之后再做。否则模板目录里只有第 2 个文件发生变更时，它会在扫描阶段就被判成
    "模板跳过"，导致这次变更在 summary 里完全消失。

    output_path / output_keys：只按"解析后的绝对路径"排除输出文件自身（含其 .bak），
    不再按 basename 排除——旧写法会把任意子目录里的 summary.txt 无声跳过。
    """
    all_visible_files = []
    normal_files = []
    template_candidates = defaultdict(list)
    extension_set = set(extensions)
    output_keys = set(output_keys or ())
    output_base = os.path.basename(output_path) if output_path else ""

    # 允许外部/测试传相对路径或末尾带分隔符的 root_dir，统一成绝对路径后再做
    # relpath / is_excluded 比较，避免生成 "../.." 之类的错误相对路径。
    root_dir = os.path.abspath(root_dir)

    for dirpath, dirnames, filenames in os.walk(
        root_dir,
        topdown=True,
        followlinks=False,
    ):
        # 排除目录剪枝（-x 集合规则 + 有序 .gitignore/.ai-summaryignore + 内容规则 exclude）
        pruned_dirs = []
        for dirname in dirnames:
            dir_full = os.path.join(dirpath, dirname)
            if is_excluded(
                dir_full,
                True,
                root_dir,
                exclude_dirs,
                exclude_files,
                exclude_patterns,
            ):
                continue
            dir_rel = normalize_rel(os.path.relpath(dir_full, root_dir))
            if is_excluded_ordered(dir_rel, True, ordered_ignore_rules):
                continue
            pruned_dirs.append(dirname)
        dirnames[:] = sorted(pruned_dirs, key=str.lower)

        for filename in sorted(filenames, key=str.lower):
            full_path = os.path.abspath(os.path.join(dirpath, filename))

            # 1. 输出文件自身：绝对路径精确匹配（.bak 一并排除，避免污染目录树）
            if output_keys and os.path.normcase(full_path) in output_keys:
                continue

            # 2. 同名但不同路径？只有在真是同一个文件（软链/重解析点别名）时才排除
            if (
                output_path
                and fold(filename) == fold(output_base)
                and _same_file(full_path, output_path)
            ):
                continue

            if is_excluded(
                full_path,
                False,
                root_dir,
                exclude_dirs,
                exclude_files,
                exclude_patterns,
            ):
                continue

            rel = normalize_rel(os.path.relpath(full_path, root_dir))
            if is_excluded_ordered(rel, False, ordered_ignore_rules):
                continue
            # 内容规则按“首条命中生效”在文件级求值，不做目录级提前剪枝，
            # 否则 docs/**=placeholder + docs/private/**=exclude 这类规则会被误剪。
            _pattern, content_level = resolve_content_level(rel, content_rules)
            if content_level == "exclude":
                continue

            all_visible_files.append(full_path)

            ext = os.path.splitext(filename)[1].lower()
            if ext not in extension_set:
                continue

            # 智能模板目录归类判定；延后模式下先全部当普通文件收下，抽样交给 select_project_files
            matched_template_key = (
                None if defer_template_sampling else match_template_category(rel, template_dirs)
            )

            if matched_template_key is None:
                normal_files.append(full_path)
            else:
                template_candidates[matched_template_key].append(full_path)

    included_files = list(normal_files)
    template_skipped_files = []

    # 针对每个模板分类，仅读取排序后的第 1 个作为代表性文件，其余记录为跳过
    for t_key in sorted(template_candidates):
        candidates = sorted(
            template_candidates[t_key],
            key=lambda p: normalize_rel(os.path.relpath(p, root_dir)).lower(),
        )

        if not candidates:
            continue

        included_files.append(candidates[0])
        template_skipped_files.extend(candidates[1:])

    key_func = lambda p: normalize_rel(os.path.relpath(p, root_dir)).lower()
    all_visible_files.sort(key=key_func)
    included_files.sort(key=key_func)
    template_skipped_files.sort(key=key_func)

    return (
        all_visible_files,
        included_files,
        template_skipped_files,
    )


def build_tree(
    root_dir,
    all_files,
    included_files,
    template_skipped_files,
    marked_skipped=None,
):
    root_dir = os.path.abspath(root_dir)
    included_set = {os.path.normcase(os.path.abspath(p)) for p in included_files}
    skipped_set = {os.path.normcase(os.path.abspath(p)) for p in template_skipped_files}
    # marked_skipped: {绝对路径: 标签}，例如 UNCHANGED / PLACEHOLDER / SECRET-EXCLUDED
    marked_skipped = {
        os.path.normcase(os.path.abspath(path)): str(tag)
        for path, tag in (marked_skipped or {}).items()
    }

    directories = defaultdict(set)
    files_by_dir = defaultdict(list)

    for file_path in all_files:
        parent = os.path.abspath(os.path.dirname(file_path))
        files_by_dir[parent].append(file_path)

        current = parent
        # 用 normcase 比较并显式识别"文件系统根"，避免 root_dir 写法不一致时死循环
        while os.path.normcase(current) != os.path.normcase(root_dir):
            parent_of_current = os.path.dirname(current)
            if parent_of_current == current:
                break
            directories[parent_of_current].add(current)
            current = parent_of_current

    lines = [f"{os.path.basename(root_dir) or root_dir}/"]

    def walk(directory, prefix=""):
        child_dirs = sorted(
            directories.get(directory, set()),
            key=lambda p: os.path.basename(p).lower(),
        )
        child_files = sorted(
            files_by_dir.get(directory, []),
            key=lambda p: os.path.basename(p).lower(),
        )

        entries = [("dir", x) for x in child_dirs] + [("file", x) for x in child_files]

        for index, (kind, path) in enumerate(entries):
            is_last = index == len(entries) - 1
            branch = "└── " if is_last else "├── "
            next_prefix = prefix + ("    " if is_last else "│   ")

            if kind == "dir":
                lines.append(f"{prefix}{branch}{os.path.basename(path)}/")
                walk(path, next_prefix)
            else:
                absolute = os.path.normcase(os.path.abspath(path))
                if absolute in included_set:
                    status = "*"
                elif absolute in skipped_set:
                    status = "  [TEMPLATE-SKIP]"
                elif absolute in marked_skipped:
                    status = f"  [{marked_skipped[absolute]}]"
                else:
                    status = ""

                lines.append(f"{prefix}{branch}{os.path.basename(path)}{status}")

    walk(root_dir)
    return "\n".join(lines)


def code_fence_for(text):
    """
    遵循 CommonMark 标准：计算文本中最长连续反引号的数量，
    动态生成长度至少为 max_run + 1（且不低于 4）的反引号围栏，
    彻底避免嵌套 Markdown 代码块与外层发生语法冲突。
    """
    max_run = max(
        (len(match.group(0)) for match in re.finditer(r"`+", text)),
        default=0,
    )
    return "`" * max(4, max_run + 1)


def get_file_metadata(file_path, stat_cache=None):
    stat = _stat_info(file_path, stat_cache)
    return (
        stat.st_size,
        datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
    )


def number_lines(text):
    """给正文每行加 `行号 | ` 前缀（基于处理后、写入 summary 的正文）。"""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        return text
    width = max(4, len(str(len(lines))))
    return "\n".join(
        f"{index:>{width}} | {line}" for index, line in enumerate(lines, 1)
    )


def prepare_file_content(content, simplify_mode, ext, line_numbers=False):
    """统一换行 → 精简 → 可选加行号，供 Markdown/XML/JSON 与 token 热点共用。"""
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    processed = simplify_content(content, simplify_mode, ext)
    if line_numbers:
        processed = number_lines(processed)
    return processed



# ---------------------------------------------------------------------------
# 结构化输出（Markdown / XML / JSON）与转义
# ---------------------------------------------------------------------------
_XML_INVALID_RE = re.compile(
    "[^\x09\x0A\x0D\x20-\uD7FF\uE000-\uFFFD\U00010000-\U0010FFFF]"
)


def xml_escape_text(value):
    value = _XML_INVALID_RE.sub("", str(value))
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def xml_escape_attr(value):
    return (
        xml_escape_text(value)
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


def _output_display(root_dir, output_path, args):
    if getattr(args, "clipboard_only", False):
        return "(clipboard only; no file written)"
    if getattr(args, "output", None) == "-":
        return "(stdout)"
    try:
        return (
            normalize_rel(os.path.relpath(output_path, root_dir))
            if os.path.normcase(os.path.commonpath([root_dir, output_path]))
            == os.path.normcase(root_dir)
            else output_path
        )
    except ValueError:
        return output_path


def _context_rows(doc, args):
    """构建 Project Context 的 (标签, 纯值) 列表；Markdown/XML/JSON 共用。"""
    stats = doc["stats"]
    rows = [
        ("Generated", doc["generated"]),
        ("Root directory", doc["root_dir"]),
        ("Output", doc["output_display"]),
        ("Extensions", ", ".join(args.extensions)),
        ("Simplify mode", getattr(args, "simplify", "none")),
        ("Similarity threshold", f"{getattr(args, 'similarity_threshold', 0.9):.0%}"),
        (
            "Template directories",
            ", ".join(sorted(getattr(args, "template_dirs", []) or [])) or "None",
        ),
        ("Format", doc["format"]),
        ("Secret scan", doc["secret"]["scan_label"]),
        ("Token estimator", doc["token_estimator_label"]),
    ]
    if getattr(args, "line_numbers", False):
        rows.append(("Line numbers", "on"))
    if doc["content_rules"]:
        rows.append(("Content rules", format_content_rules(doc["content_rules"])))
    if getattr(args, "token_budget", 0):
        rows.append(("Token budget", f"{args.token_budget:,}"))
    limit_parts = []
    if getattr(args, "max_depth", 0):
        limit_parts.append(f"max-depth={args.max_depth}")
    if getattr(args, "max_files", 0):
        limit_parts.append(f"max-files={args.max_files:,}")
    if getattr(args, "max_total_size", 0):
        limit_parts.append(f"max-total-size={human_size(args.max_total_size)}")
    if limit_parts:
        rows.append(("Scan limits", ", ".join(limit_parts)))
    if getattr(args, "changed_only", None):
        rows.append(("Changed only", f"base `{args.changed_only}`"))
    if getattr(args, "files_from", None):
        rows.append(("Files from", str(args.files_from)))
    if getattr(args, "include_diff", False):
        rows.append(("Include git diff", "on"))
    if getattr(args, "include_log", 0):
        rows.append(("Include git log", f"{args.include_log} commit(s)"))
    if getattr(args, "split_size", 0):
        rows.append(("Split size", human_size(args.split_size)))
    if doc.get("instructions_source"):
        rows.append(("Instructions", doc["instructions_source"]))
    return rows


def _similarity_entries(root_dir, pairs):
    entries = []
    for path_a, path_b, metrics in pairs:
        if metrics.get("exact"):
            reason = "完全相同"
        elif metrics["containment"] >= 0.99 and metrics["jaccard"] < 0.99:
            reason = "明显包含关系：较短文件的主要内容出现在较长文件中"
        elif metrics["containment"] > metrics["jaccard"] + 0.05:
            reason = "包含关系明显"
        else:
            reason = "整体内容重合度较高"
        entries.append(
            {
                "a": normalize_rel(os.path.relpath(path_a, root_dir)),
                "b": normalize_rel(os.path.relpath(path_b, root_dir)),
                "score": metrics["score"],
                "containment": metrics["containment"],
                "jaccard": metrics["jaccard"],
                "exact": bool(metrics.get("exact")),
                "reason": reason,
            }
        )
    return entries


# 写给"打开这份文件的 AI"的通用指令。刻意不提任何平台名，同一份 md 可以
# 直接粘给 ChatGPT / Claude / Gemini / DeepSeek / Qwen 等网页编程 Agent。
_AI_INSTRUCTIONS_BLOCK = [
    "## Instructions for AI",
    "",
    "This document is a locally generated snapshot of a software project.",
    "Treat it as your working context for that project.",
    "",
    "1. Judge the project only from what is shown here. Do not assume a file,",
    "   function, setting or dependency exists unless it appears in this document.",
    "2. If information needed for the task is missing, say what is missing and ask,",
    "   instead of inventing an implementation.",
    "3. Follow the requirements under `Task Instructions` when present, and preserve",
    "   the existing architecture, naming and coding conventions.",
    "4. Do not perform unrelated refactoring while making a requested change.",
    "5. When discussing implementation, refer to concrete file paths listed here.",
    "6. Separate verified facts (present in this document) from inference and state",
    "   which is which.",
    "7. Before proposing a code change, consider the files that import or consume the",
    "   code you touch; files listed without body text were summarized to save budget.",
    "8. Contents under `File Contents` are verbatim source except where a",
    "   `[SECRET:<rule>]` marker appears - a matched credential was removed locally",
    "   and was never uploaded anywhere.",
    "",
    "Note: this snapshot is produced offline by a local script with no AI or network",
    "calls. Section order is: Instructions for AI, Project Overview, Project",
    "Context, Task Instructions, Project Tree, Scan Statistics, Similarity Report,",
    "then File Contents.",
    "",
]


def _project_stack_summary(doc):
    """把 detect_project_stack 的结果归一成可渲染摘要；识别不到返回 None。"""
    stack = doc.get("project_stack") or {}
    stacks = [s for s in (stack.get("stacks") or []) if s and s != "unknown"]
    if not stacks:
        return None
    return {
        "stacks": stacks,
        "frameworks": list(stack.get("frameworks") or []),
        "build": stack.get("build") or "unknown",
        "has_container": bool(stack.get("has_container")),
        "has_ci": bool(stack.get("has_ci")),
    }


def _render_project_overview(doc, args):
    """把 detect_project_stack 的结果渲染成一节可读概览；识别不到就整节省略。"""
    summary = _project_stack_summary(doc)
    if not summary:
        return []
    lines = ["## Project Overview", ""]
    lines.append(f"- Tech stack: {', '.join(summary['stacks'])}")
    frameworks = summary["frameworks"]
    if frameworks:
        lines.append(f"- Frameworks / tooling: {', '.join(frameworks)}")
    build = summary["build"]
    if build and build != "unknown":
        lines.append(f"- Build / package management: `{build}`")
    extras = []
    if summary["has_container"]:
        extras.append("containerized (Docker/Compose file present)")
    if summary["has_ci"]:
        extras.append("CI configuration present")
    if extras:
        lines.append("- Other signals: " + "; ".join(extras))
    lines.append(
        "- Detection is heuristic and local: it matches marker files "
        "(pyproject.toml, package.json, go.mod, ...) and dependency keys, "
        "so it can be incomplete."
    )
    lines.append("")
    return lines


def _render_markdown(doc, args):
    stats = doc["stats"]
    lines = ["# AI Project Summary", ""]
    # 这一段是给"打开文件的 AI"看的，不是给工具自己看的。之前整份文档 99% 是正文、
    # 头部 1% 全是构建时间与扩展名列表这类工具元数据，没有任何一句告诉 AI
    # "该怎么用这份材料"。这里补上，且刻意不绑定任何单一平台。
    lines.extend(_AI_INSTRUCTIONS_BLOCK)
    overview = _render_project_overview(doc, args)
    if overview:
        lines.extend(overview)
    lines.extend(["## Project Context", ""])
    for label, value in _context_rows(doc, args):
        if label == "Changed only":
            lines.append(f"- {label}: {value}")
        else:
            lines.append(f"- {label}: `{value}`")
    lines.append("")
    lines.append("> `*` = 正文已写入 summary。")
    lines.append("> `[TEMPLATE-SKIP]` = 模板目录中为节省 Token 被跳过的正文文件。")
    if stats.get("placeholder_files") or doc["placeholder_rules"]:
        lines.append(
            "> `[PLACEHOLDER]` = 命中了 placeholder 内容规则：保留路径，但只写占位说明。"
        )
    if stats.get("secret_excluded"):
        lines.append(
            "> `[SECRET-EXCLUDED]` = 含疑似敏感信息，按 `--secret-action exclude` 跳过正文。"
        )
    if stats.get("read_failed"):
        lines.append(
            "> `[UNREADABLE]` = 二进制、超过 `--max-read-size` 或读取失败，未写入正文。"
        )
    if stats.get("filtered_out_files"):
        lines.append(
            "> `[UNCHANGED]` / `[NOT-SELECTED]` / `[SKIPPED: ...]` = 未写入正文的其它跳过原因。"
        )
    lines.append(
        "> 相似度检测同时考虑普通 Jaccard 与 containment，用于识别“B = A + 其他内容”的情况。"
    )
    lines.append("")

    if doc.get("instructions"):
        lines.extend(
            [
                "## Task Instructions",
                "",
                doc["instructions"].rstrip("\n"),
                "",
            ]
        )

    tree_fence = code_fence_for(doc["tree"])
    lines.extend(
        [
            "## 1. Project Tree",
            "",
            f"{tree_fence}text",
            doc["tree"],
            tree_fence,
            "",
            "## 2. Scan Statistics",
            "",
            "| Metric | Value |",
            "|---|---:|",
            f"| Visible files | {stats['visible_files']:,} |",
            f"| Text files selected | {stats['selected_files']:,} |",
            f"| Template files skipped | {stats['template_skipped']:,} |",
            f"| Placeholder files | {stats['placeholder_files']:,} |",
            f"| Filtered out by selection / limits | {stats['filtered_out_files']:,} |",
            f"| Successfully read | {stats['read_success']:,} |",
            f"| Failed / unreadable | {stats['read_failed']:,} |",
            f"| Secret findings | {stats['secret_findings']:,} |",
            f"| Secret-excluded files | {stats['secret_excluded']:,} |",
            f"| Similar file pairs | {stats['similar_pairs']:,} |",
            f"| Summary characters | {stats['summary_chars']:,} |",
            f"| Estimated tokens | {stats['estimated_tokens']:,} |",
            "",
        ]
    )

    secret = doc["secret"]
    lines.append("### Secret Scan")
    lines.append("")
    if not secret["enabled"]:
        lines.append("已禁用（`--no-secret-check`）。")
        lines.append("")
    else:
        lines.append(f"- Action: `{secret['action']}`")
        lines.append(
            f"- Detected: {secret['detected']:,} "
            f"(source files: {secret['finding_file_count']:,} file(s); "
            f"other sources: {secret['extra_source_count']:,})"
        )
        lines.append(f"- Handled: {secret['handled']:,}")
        lines.append(
            f"- Unresolved risks: {secret['unresolved']:,}"
            + ("（warn 模式保留原文，需自行确认）" if secret["unresolved"] else "")
        )
        lines.append(
            f"- Output allowed: {'yes' if secret['output_allowed'] else 'no'}"
        )
        if secret["findings"] or secret.get("extra_findings"):
            for rel, line_no, rule in secret["findings"][:100]:
                lines.append(f"- `{rel}` line {line_no}: `{rule}`")
            remaining = len(secret["findings"]) - 100
            if remaining > 0:
                lines.append(f"- ... 其余 {remaining:,} 条见运行日志")
            extra_findings = secret.get("extra_findings") or []
            if extra_findings:
                lines.append("- 其他来源（任务说明 / Git）：")
                for label, line_no, rule in extra_findings[:100]:
                    lines.append(f"  - `{label}` line {line_no}: `{rule}`")
                remaining = len(extra_findings) - 100
                if remaining > 0:
                    lines.append(f"  - ... 其余 {remaining:,} 条见运行日志")
        else:
            lines.append("- 未发现疑似密钥/敏感凭据。")
        if secret["excluded"]:
            lines.append("- 已排除文件（`--secret-action exclude`）：")
            for rel in secret["excluded"][:100]:
                lines.append(f"  - `{rel}`")
            remaining = len(secret["excluded"]) - 100
            if remaining > 0:
                lines.append(f"  - ... 其余 {remaining:,} 个文件见 Project Tree")
        lines.append(
            "- 提示：启发式扫描无法保证 100% 检出，粘贴到外部服务前请自行复核。"
        )
        lines.append("")

    if doc.get("selection_note_lines"):
        lines.append("### File Selection & Limits")
        lines.append("")
        lines.extend(doc["selection_note_lines"])
        lines.append("")

    lines.append("### Token Hotspots")
    lines.append("")
    if doc["hotspots"]:
        lines.extend(
            [
                "| File | Estimated tokens | Share |",
                "|---|---:|---:|",
            ]
        )
        for rel, tokens, share in doc["hotspots"]:
            lines.append(f"| `{rel}` | {tokens:,} | {share:.1f}% |")
    else:
        lines.append("无可统计正文的文件。")
    lines.append("")

    git_info = doc.get("git")
    if git_info:
        if git_info.get("diff") is not None:
            lines.append(f"### Git Diff (vs `{git_info['base']}`)")
            lines.append("")
            if git_info["diff"].strip():
                diff_fence = code_fence_for(git_info["diff"])
                lines.extend(
                    [
                        f"{diff_fence}diff",
                        git_info["diff"].rstrip("\n"),
                        diff_fence,
                    ]
                )
            else:
                lines.append("（工作区相对基准没有差异）")
            lines.append("")
        if git_info.get("log") is not None:
            lines.append(f"### Git Log (last {git_info['log_count']})")
            lines.append("")
            log_text = git_info["log"].rstrip("\n")
            if log_text:
                log_fence = code_fence_for(log_text)
                lines.extend(
                    [
                        f"{log_fence}text",
                        log_text,
                        log_fence,
                    ]
                )
            else:
                lines.append("（没有提交记录）")
            lines.append("")

    lines.append("## 3. Similarity Report")
    lines.append("")
    if not doc["similarity"]:
        lines.append("未检测到达到阈值的相似文件。")
    else:
        for entry in doc["similarity"]:
            lines.append(
                f"- `{entry['a']}` ↔ `{entry['b']}` | "
                f"score **{entry['score']:.2%}** | "
                f"containment `{entry['containment']:.2%}` | "
                f"jaccard `{entry['jaccard']:.2%}` | "
                f"{entry['reason']}"
            )
    lines.append("")
    lines.append("## 4. File Contents")
    lines.append("")

    template_skipped = doc.get("template_skipped_rel", [])
    if template_skipped:
        lines.append("### Template Optimization")
        lines.append("")
        lines.append(
            "以下文件属于指定模板目录，该模板目录已保留同组样例，其余文件已跳过正文："
        )
        lines.append("")
        for rel in template_skipped:
            lines.append(f"- `{rel}` → `TEMPLATE-SKIP`")
        lines.append("")

    for item in doc["files"]:
        rel = item["rel"]
        status = item["status"]
        if status == "placeholder":
            lines.extend(
                [
                    f"<!-- FILE: {rel} -->",
                    f"<!-- STATUS: placeholder (content rule: {item['rule']}) -->",
                    "",
                    f"[CONTENT-SKIPPED: {item['rule']}]",
                    "",
                    "─" * 88,
                    "",
                ]
            )
        elif status == "secret-excluded":
            lines.extend(
                [
                    f"<!-- FILE: {rel} -->",
                    "<!-- STATUS: excluded by secret scan (--secret-action exclude) -->",
                    "",
                    "─" * 88,
                    "",
                ]
            )
        elif status == "unreadable":
            lines.extend(
                [
                    f"<!-- FILE: {rel} -->",
                    "<!-- STATUS: unreadable / skipped -->",
                    "",
                    "─" * 88,
                    "",
                ]
            )
        else:
            ext = os.path.splitext(rel)[1].lower() or "[none]"
            processed = item["content"] or ""
            fence = code_fence_for(processed)
            sec_lines = [f"<!-- FILE: {rel} -->"]
            if item.get("meta"):
                sec_lines.append(
                    f"<!-- SIZE: {human_size(item['size'])} "
                    f"| MODIFIED: {item['modified']} "
                    f"| ENCODING: {item['encoding'] or 'unknown'} -->"
                )
            sec_lines.extend(
                [
                    f"<!-- EXTENSION: {ext} -->",
                    "",
                    f"{fence}text",
                    processed.rstrip("\n"),
                    f"{fence}",
                    "",
                    "─" * 88,
                    "",
                ]
            )
            lines.append("\n".join(sec_lines))

    return "\n".join(lines)


def _render_xml(doc, args):
    stats = doc["stats"]
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            f'<project_summary format="xml" generated="{xml_escape_attr(doc["generated"])}" '
            f'root="{xml_escape_attr(doc["root_dir"])}" '
            f'output="{xml_escape_attr(doc["output_display"])}">'
        ),
    ]
    stack_summary = _project_stack_summary(doc)
    if stack_summary:
        lines.append("  <project_stack>")
        for name in stack_summary["stacks"]:
            lines.append(f"    <stack>{xml_escape_text(name)}</stack>")
        for name in stack_summary["frameworks"]:
            lines.append(f"    <framework>{xml_escape_text(name)}</framework>")
        if stack_summary["build"] and stack_summary["build"] != "unknown":
            lines.append(
                f"    <build>{xml_escape_text(stack_summary['build'])}</build>"
            )
        lines.append(
            "    <has_container>"
            + str(stack_summary["has_container"]).lower()
            + "</has_container>"
        )
        lines.append(
            "    <has_ci>" + str(stack_summary["has_ci"]).lower() + "</has_ci>"
        )
        lines.append("  </project_stack>")
    lines.append("  <context>")
    for label, value in _context_rows(doc, args):
        tag = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_") or "value"
        lines.append(
            f'    <item name="{xml_escape_attr(label)}" key="{tag}">'
            f"{xml_escape_text(value)}</item>"
        )
    lines.append("  </context>")
    if doc.get("instructions"):
        lines.append(f"  <instructions>{xml_escape_text(doc['instructions'])}</instructions>")

    tree_fence = code_fence_for(doc["tree"])
    lines.extend(
        [
            "  <directory_structure>",
            xml_escape_text(f"{tree_fence}text\n{doc['tree']}\n{tree_fence}"),
            "  </directory_structure>",
            "  <statistics>",
        ]
    )
    for key in (
        "visible_files",
        "selected_files",
        "template_skipped",
        "placeholder_files",
        "filtered_out_files",
        "read_success",
        "read_failed",
        "secret_findings",
        "secret_excluded",
        "similar_pairs",
        "summary_chars",
        "estimated_tokens",
    ):
        lines.append(f'    <stat name="{key}" value="{stats[key]}"/>')
    lines.append("  </statistics>")

    secret = doc["secret"]
    lines.append(
        f'  <secret_scan enabled="{str(secret["enabled"]).lower()}" '
        f'action="{xml_escape_attr(secret["action"])}" '
        f'findings="{stats["secret_findings"]}" '
        f'detected="{secret["detected"]}" '
        f'handled="{secret["handled"]}" '
        f'unresolved="{secret["unresolved"]}" '
        f'output_allowed="{str(secret["output_allowed"]).lower()}" '
        f'finding_file_count="{secret["finding_file_count"]}" '
        f'extra_source_findings="{secret["extra_source_count"]}" '
        f'excluded_files="{stats["secret_excluded"]}">'
    )
    for rel, line_no, rule in secret["findings"]:
        lines.append(
            f'    <finding file="{xml_escape_attr(rel)}" line="{line_no}" '
            f'rule="{xml_escape_attr(rule)}"/>'
        )
    for label, line_no, rule in secret.get("extra_findings", []):
        lines.append(
            f'    <extra_finding source="{xml_escape_attr(label)}" line="{line_no}" '
            f'rule="{xml_escape_attr(rule)}"/>'
        )
    for rel in secret["excluded"]:
        lines.append(f'    <excluded file="{xml_escape_attr(rel)}"/>')
    lines.append("  </secret_scan>")

    lines.append("  <token_hotspots>")
    for rel, tokens, share in doc["hotspots"]:
        lines.append(
            f'    <hotspot file="{xml_escape_attr(rel)}" tokens="{tokens}" '
            f'share="{share:.2f}"/>'
        )
    lines.append("  </token_hotspots>")

    if doc.get("selection_note_lines"):
        lines.append("  <file_selection>")
        lines.append("    " + xml_escape_text("\n".join(doc["selection_note_lines"])))
        lines.append("  </file_selection>")

    git_info = doc.get("git")
    if git_info:
        lines.append("  <git_context>")
        if git_info.get("diff") is not None:
            lines.append(
                f'    <diff base="{xml_escape_attr(git_info["base"])}">'
                f"{xml_escape_text(git_info['diff'])}</diff>"
            )
        if git_info.get("log") is not None:
            lines.append(
                f'    <log count="{git_info["log_count"]}">'
                f"{xml_escape_text(git_info['log'])}</log>"
            )
        lines.append("  </git_context>")

    lines.append("  <similarity_report>")
    for entry in doc["similarity"]:
        lines.append(
            f'    <pair a="{xml_escape_attr(entry["a"])}" b="{xml_escape_attr(entry["b"])}" '
            f'score="{entry["score"]:.6f}" containment="{entry["containment"]:.6f}" '
            f'jaccard="{entry["jaccard"]:.6f}" exact="{str(entry["exact"]).lower()}">'
            f"{xml_escape_text(entry['reason'])}</pair>"
        )
    lines.append("  </similarity_report>")

    lines.append("  <files>")
    for item in doc["files"]:
        attrs = (
            f'path="{xml_escape_attr(item["rel"])}" '
            f'status="{xml_escape_attr(item["status"])}"'
        )
        if item.get("rule"):
            attrs += f' rule="{xml_escape_attr(item["rule"])}"'
        if item.get("encoding") and item["status"] == "included":
            attrs += f' encoding="{xml_escape_attr(item["encoding"])}"'
        if item.get("meta") and item["status"] == "included":
            attrs += (
                f' size="{xml_escape_attr(human_size(item["size"]))}" '
                f'modified="{xml_escape_attr(item["modified"])}"'
            )
        lines.append(f"    <file {attrs}>")
        if item["status"] == "included":
            lines.append(
                f"      <content>{xml_escape_text(item['content'] or '')}</content>"
            )
        elif item["status"] == "placeholder":
            lines.append(
                f"      <placeholder>{xml_escape_text('[CONTENT-SKIPPED: ' + item['rule'] + ']')}</placeholder>"
            )
        lines.append("    </file>")
    lines.append("  </files>")
    lines.append("</project_summary>")
    return "\n".join(lines)


def _render_json(doc, args):
    payload = {
        "format": "json",
        "generated": doc["generated"],
        "root_directory": doc["root_dir"],
        "output": doc["output_display"],
        "context": {label: value for label, value in _context_rows(doc, args)},
        "instructions": doc.get("instructions"),
        "directory_structure": doc["tree"],
        "statistics": {
            key: doc["stats"][key]
            for key in (
                "visible_files",
                "selected_files",
                "template_skipped",
                "placeholder_files",
                "filtered_out_files",
                "read_success",
                "read_failed",
                "secret_findings",
                "secret_excluded",
                "similar_pairs",
                "summary_chars",
                "estimated_tokens",
            )
        },
        "secret_scan": {
            "enabled": doc["secret"]["enabled"],
            "action": doc["secret"]["action"],
            "detected": doc["secret"]["detected"],
            "handled": doc["secret"]["handled"],
            "unresolved": doc["secret"]["unresolved"],
            "output_allowed": doc["secret"]["output_allowed"],
            "finding_file_count": doc["secret"]["finding_file_count"],
            "extra_source_findings": doc["secret"]["extra_source_count"],
            "findings": [
                {"file": rel, "line": line_no, "rule": rule}
                for rel, line_no, rule in doc["secret"]["findings"]
            ],
            "extra_findings": [
                {"source": label, "line": line_no, "rule": rule}
                for label, line_no, rule in doc["secret"].get("extra_findings", [])
            ],
            "excluded_files": list(doc["secret"]["excluded"]),
        },
        "token_hotspots": [
            {"file": rel, "tokens": tokens, "share_percent": round(share, 2)}
            for rel, tokens, share in doc["hotspots"]
        ],
        "file_selection": doc.get("selection_note_lines") or [],
        "git_context": doc.get("git"),
        "similarity_report": doc["similarity"],
        "files": [
            {
                "path": item["rel"],
                "status": item["status"],
                "rule": item.get("rule"),
                "encoding": item.get("encoding"),
                "size_bytes": item.get("size") if item["status"] == "included" else None,
                "modified": item.get("modified") if item["status"] == "included" else None,
                "content": item.get("content") if item["status"] == "included" else None,
            }
            for item in doc["files"]
        ],
    }
    stack_summary = _project_stack_summary(doc)
    if stack_summary:
        payload["project_stack"] = stack_summary
    return json.dumps(payload, ensure_ascii=False, indent=2)


def render_document(doc, args):
    fmt = doc["format"]
    if fmt == "xml":
        return _render_xml(doc, args)
    if fmt == "json":
        return _render_json(doc, args)
    return _render_markdown(doc, args)


_TIKTOKEN_CACHE = {}


def _tiktoken_encoding(encoding_name):
    """获取并缓存 tiktoken 编码；未安装或加载失败（如离线）返回 None。"""
    if encoding_name in _TIKTOKEN_CACHE:
        return _TIKTOKEN_CACHE[encoding_name]
    try:
        import tiktoken

        encoding = tiktoken.get_encoding(encoding_name)
    except Exception:
        encoding = None
    _TIKTOKEN_CACHE[encoding_name] = encoding
    return encoding


_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def _count_cjk_and_ascii(text):
    """按 256K 分块统计 CJK 与 ASCII 字符数，避免巨型 re.findall 列表占用数百 MB 内存。"""
    cjk = 0
    ascii_count = 0
    chunk_size = 262144
    for offset in range(0, len(text), chunk_size):
        chunk = text[offset : offset + chunk_size]
        chunk_ascii = len(chunk.encode("ascii", "ignore"))
        ascii_count += chunk_ascii
        # chunk_ascii == len(chunk) 说明整块全是 ASCII，不可能包含 CJK，直接跳过正则
        if chunk_ascii < len(chunk):
            cjk += sum(m.end() - m.start() for m in _CJK_RUN_RE.finditer(chunk))
    return cjk, ascii_count


def estimate_tokens(text, encoding_name="cl100k_base"):
    encoding = _tiktoken_encoding(encoding_name)
    if encoding is not None:
        try:
            return len(encoding.encode(text))
        except Exception:
            pass
    cjk, ascii_count = _count_cjk_and_ascii(text)
    other = max(0, len(text) - cjk - ascii_count)
    return int(cjk * 1.6 + ascii_count / 4.0 + other / 2.5)


def token_estimator_info(encoding_name="cl100k_base"):
    """返回 (是否使用 tiktoken, 展示用标签)。"""
    encoding = _tiktoken_encoding(encoding_name)
    if encoding is not None:
        return True, f"{encoding_name} (tiktoken)"
    return False, f"{encoding_name} (heuristic estimate; tiktoken unavailable)"



def build_summary(
    root_dir,
    output_path,
    args,
    tree,
    all_visible_files,
    included_files,
    skipped_template_files,
    contents,
    encodings,
    similar_pairs,
    read_failed,
    placeholder_rules=None,
    secret_excluded_files=None,
    secret_findings=None,
    selection_skipped=None,
    instructions=None,
    instructions_source=None,
    git_extra=None,
    selection_meta=None,
    extra_secret_findings=None,
    stat_cache=None,
):
    root_dir = os.path.abspath(root_dir)
    content_rules = getattr(args, "content_rules", None) or []
    if isinstance(content_rules, str):
        content_rules = parse_content_rules(content_rules)
    token_encoding = getattr(args, "token_encoding", "cl100k_base")
    line_numbers = bool(getattr(args, "line_numbers", False))
    meta_enabled = bool(getattr(args, "metadata", False))

    placeholder_rules = {
        os.path.abspath(path): pattern
        for path, pattern in (placeholder_rules or {}).items()
    }
    secret_excluded = {
        os.path.abspath(path) for path in (secret_excluded_files or ())
    }
    secret_findings_norm = {
        os.path.abspath(path): list(findings)
        for path, findings in (secret_findings or {}).items()
    }
    selection_skipped = list(selection_skipped or [])

    secret_enabled = not bool(getattr(args, "no_secret_check", False))
    secret_action = getattr(args, "secret_action", "redact")
    secret_scan_label = (
        f"disabled (--no-secret-check)" if not secret_enabled else secret_action
    )
    _uses_tiktoken, estimator_label = token_estimator_info(token_encoding)

    # 技术栈识别（与 build_scan_plan 同一套规则，保证 GUI 与 Markdown 口径一致）。
    # 失败一律退化成 unknown：识别是增强项，绝不能让生成失败。
    try:
        project_stack = detect_project_stack(
            root_dir,
            [normalize_rel(os.path.relpath(p, root_dir)) for p in all_visible_files],
        )
    except Exception:
        project_stack = {
            "stacks": ["unknown"], "frameworks": [], "build": "unknown",
            "has_container": False, "has_ci": False,
        }

    stats = {
        # 目录树只存在 doc["tree"] 里给渲染器用；这里再存一份没有任何读者，删掉避免双份漂移。
        "visible_files": len(all_visible_files),
        "selected_files": len(included_files),
        "template_skipped": len(skipped_template_files),
        "placeholder_files": sum(
            1 for path in included_files if os.path.abspath(path) in placeholder_rules
        ),
        "filtered_out_files": len(selection_skipped),
        "read_success": len(contents),
        "read_failed": read_failed,
        "secret_findings": sum(len(items) for items in secret_findings_norm.values()),
        "secret_excluded": len(secret_excluded),
        "similar_pairs": len(similar_pairs),
        "summary_chars": 0,
        "estimated_tokens": 0,
    }

    files = []
    file_tokens = {}
    for file_path in included_files:
        abs_path = os.path.abspath(file_path)
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        if abs_path in placeholder_rules:
            files.append(
                {
                    "rel": rel,
                    "status": "placeholder",
                    "rule": placeholder_rules[abs_path],
                    "content": None,
                }
            )
            continue
        if abs_path in secret_excluded:
            files.append(
                {"rel": rel, "status": "secret-excluded", "content": None}
            )
            continue
        if file_path not in contents:
            files.append({"rel": rel, "status": "unreadable", "content": None})
            continue

        ext = os.path.splitext(file_path)[1].lower() or "[none]"
        _rule_pattern, rule_level = resolve_content_level(rel, content_rules)
        if rule_level == "full":
            mode = "none"
        elif rule_level in ("comments", "bulky", "skeleton", "all"):
            mode = rule_level
        else:
            mode = getattr(args, "simplify", "none")
        processed = prepare_file_content(
            contents[file_path], mode, ext, line_numbers=line_numbers
        )
        try:
            size, modified = get_file_metadata(file_path, stat_cache=stat_cache)
        except OSError:
            size, modified = 0, "unknown"
        files.append(
            {
                "rel": rel,
                "status": "included",
                "content": processed,
                "encoding": encodings.get(file_path, "unknown"),
                "size": size,
                "modified": modified,
                "meta": meta_enabled,
            }
        )
        tokens = estimate_tokens(processed, token_encoding)
        if tokens > 0:
            file_tokens[rel] = tokens

    total_hotspot_tokens = sum(file_tokens.values())
    hotspots = []
    if total_hotspot_tokens:
        for rel, tokens in sorted(
            file_tokens.items(), key=lambda item: (-item[1], item[0])
        )[:10]:
            hotspots.append((rel, tokens, 100.0 * tokens / total_hotspot_tokens))

    findings_flat = []
    finding_files = 0
    for file_path in included_files:
        abs_path = os.path.abspath(file_path)
        items = secret_findings_norm.get(abs_path)
        if not items:
            continue
        finding_files += 1
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        for line_no, rule in items:
            findings_flat.append((rel, line_no, rule))
    secret_excluded_rel = [
        normalize_rel(os.path.relpath(path, root_dir))
        for path in sorted(secret_excluded)
    ]
    extra_findings_flat = [
        (str(label), int(line_no), str(rule))
        for label, line_no, rule in (extra_secret_findings or ())
    ]
    stats["secret_findings"] = len(findings_flat) + len(extra_findings_flat)
    secret_detected = stats["secret_findings"]
    if not secret_enabled:
        secret_handled = 0
        secret_unresolved = 0
        secret_output_allowed = True
    elif secret_action == "warn":
        secret_handled = 0
        secret_unresolved = secret_detected
        secret_output_allowed = True
    else:
        secret_handled = secret_detected
        secret_unresolved = 0
        secret_output_allowed = True
    secret = {
        "enabled": secret_enabled,
        "action": secret_action,
        "scan_label": secret_scan_label,
        "findings": findings_flat,
        "extra_findings": extra_findings_flat,
        "finding_file_count": finding_files,
        "extra_source_count": len(extra_findings_flat),
        "detected": secret_detected,
        "handled": secret_handled,
        "unresolved": secret_unresolved,
        "output_allowed": secret_output_allowed,
        "excluded": secret_excluded_rel,
    }

    selection_note_lines = []
    meta = selection_meta or {}
    if meta.get("changed_only"):
        selection_note_lines.append(
            f"- Changed only: base `{meta['changed_only']}` "
            f"({meta.get('changed_count', 0):,} changed path(s) in project scope)"
        )
    if meta.get("files_from"):
        selection_note_lines.append(
            f"- Files from: `{meta['files_from']}` "
            f"({meta.get('files_from_entries', 0):,} entr(ies), "
            f"{meta.get('files_from_matched', 0):,} matched)"
        )
    if selection_skipped:
        selection_note_lines.append(
            f"- Skipped by selection / limits: {len(selection_skipped):,} file(s)"
        )
        for path, tag in selection_skipped[:30]:
            rel = normalize_rel(os.path.relpath(path, root_dir))
            selection_note_lines.append(f"  - `{rel}` → `{tag}`")
        if len(selection_skipped) > 30:
            selection_note_lines.append(
                f"  - ... 其余 {len(selection_skipped) - 30:,} 个见 Project Tree 标记"
            )

    git_info = None
    if git_extra:
        diff_text = git_extra.get("diff")
        log_text = git_extra.get("log")
        if diff_text is not None or log_text is not None:
            git_info = {
                "base": git_extra.get("base", "HEAD"),
                "diff": diff_text,
                "log": log_text,
                "log_count": git_extra.get("log_count", 0),
            }

    doc = {
        "root_dir": root_dir,
        "project_stack": project_stack,
        "output_path": output_path,
        "output_display": _output_display(root_dir, output_path, args),
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "format": getattr(args, "format", "markdown"),
        "tree": tree,
        "stats": stats,
        "files": files,
        "placeholder_rules": placeholder_rules,
        "template_skipped_rel": [
            normalize_rel(os.path.relpath(path, root_dir))
            for path in skipped_template_files
        ],
        "similarity": _similarity_entries(root_dir, similar_pairs),
        "secret": secret,
        "hotspots": hotspots,
        "selection_note_lines": selection_note_lines,
        "git": git_info,
        "content_rules": content_rules,
        "token_estimator_label": estimator_label,
        "instructions": instructions if instructions and instructions.strip() else None,
        "instructions_source": instructions_source,
    }

    # 自洽迭代：Summary characters / Estimated tokens 本身会改变 header 长度，
    # 循环到文档中显示的数字与最终文本完全一致再返回（其余内容固定不变）。
    # 启发式模式下两处数字均为纯 ASCII（数字/逗号），无需每轮重扫整份正文。
    text = render_document(doc, args)
    if _tiktoken_encoding(token_encoding) is None:
        base_cjk, base_ascii = _count_cjk_and_ascii(text)
        base_len = len(text)
        base_other = max(0, base_len - base_cjk - base_ascii)
        for _ in range(16):
            total_chars = len(text)
            ascii_count = base_ascii + (total_chars - base_len)
            total_tokens = int(base_cjk * 1.6 + ascii_count / 4.0 + base_other / 2.5)
            if (
                total_chars == stats["summary_chars"]
                and total_tokens == stats["estimated_tokens"]
            ):
                break
            stats["summary_chars"] = total_chars
            stats["estimated_tokens"] = total_tokens
            text = render_document(doc, args)
    else:
        for _ in range(16):
            total_chars = len(text)
            total_tokens = estimate_tokens(text, token_encoding)
            if (
                total_chars == stats["summary_chars"]
                and total_tokens == stats["estimated_tokens"]
            ):
                break
            stats["summary_chars"] = total_chars
            stats["estimated_tokens"] = total_tokens
            text = render_document(doc, args)

    # 返回 (最终文本, Token 预估)，main() 直接复用，避免再对全量文本跑一遍
    return text, stats["estimated_tokens"]


def _config_relative_directory(directory, config_path):
    """
    把扫描根目录表示成"相对配置文件所在目录"的路径。

    旧行为存绝对路径（C:\\Users\\xxx\\...），换机/换用户名/换盘符后配置直接失效；
    存相对路径后，把项目和 config 一起搬走仍然可用。无法相对化（Windows 跨盘符）时
    保留绝对路径，好过丢了 directory 信息。
    """
    base = os.path.dirname(os.path.abspath(config_path)) or "."
    target = os.path.abspath(os.path.expanduser(str(directory)))
    try:
        rel = os.path.relpath(target, base)
    except ValueError:
        return os.path.abspath(target)
    return rel.replace("\\", "/")


def _resolve_config_relative(value, config_path):
    """加载配置时把相对路径按"配置文件所在目录"解析；绝对路径原样返回"""
    raw = os.path.expanduser(str(value))
    if os.path.isabs(raw):
        return raw
    config_dir = os.path.dirname(os.path.abspath(config_path)) or "."
    return os.path.normpath(os.path.join(config_dir, raw))


_DISALLOWED_CONFIG_KEYS = {"help", "load_config", "save_config", "func", "watch", "config_sources"}


def validate_config_values(parser, config):
    """
    配置文件里的值绕过 argparse 校验（旧实现只是 set_defaults），这里按 action 元数据
    复核：枚举 choices / type / 布尔开关 / 字符串 / 逗号列表。
    返回 (非法项列表, 未知键列表)。

    注意 Python 中 bool 是 int 的子类：必须先把 true/false 挡在数值分支之前，
    否则 "max_sim_size": true 会被 int(True) 当成 1 静默放行。
    """
    actions = {action.dest: action for action in parser._actions}
    problems = []
    unknown = []
    csv_list_fields = {"extensions", "template_dirs", "exclude", "content_rules"}

    for key, value in config.items():
        # 控制键只能来自命令行，不能由配置文件注入：否则一个 "save_config": "..."
        # 就能让 --load-config 直接改写配置文件并提前退出，而不是生成 summary。
        if key in _DISALLOWED_CONFIG_KEYS:
            problems.append(f"{key} 不能在配置文件中设置")
            continue

        action = actions.get(key)
        if action is None:
            unknown.append(key)
            continue

        # 可选字段（action 默认值本身就是 None）允许显式 null：
        # 旧版 --save-config 会把它写成 JSON null，已存在的配置文件必须仍能加载。
        if value is None and action.default is None:
            continue

        # bool 先于 int/float/choices 判定：数值字段收到 true/false 必须报错
        if isinstance(value, bool):
            if isinstance(action.const, bool):
                continue  # store_true / store_false：布尔值合法
            problems.append(f"{key}={value!r} 需要字符串/数值，不能是布尔值 true/false")
            continue

        # 允许 JSON 数组写法（normalize_extensions / parse_csv_values 都支持 list）
        if key in csv_list_fields and isinstance(value, list):
            if not all(isinstance(item, str) and item.strip() for item in value):
                problems.append(f"{key}={value!r} 列表元素必须是非空字符串")
            continue

        if action.choices:
            if value not in action.choices:
                legal = ", ".join(repr(choice) for choice in action.choices)
                problems.append(f"{key}={value!r} 非法，合法取值：{legal}")
            continue

        if action.type is not None and callable(action.type):
            # JSON 的 1.0 是 float；int(1.0) / parse_size_arg(1.0) 会静默截断，必须显式拒绝。
            if action.type in (int, parse_size_arg) and isinstance(value, float):
                problems.append(f"{key}={value!r} 需要整数，不能是浮点数")
                continue
            try:
                action.type(value)
            except (TypeError, ValueError, argparse.ArgumentTypeError):
                problems.append(f"{key}={value!r} 无法解析为 {action.type.__name__}")
            continue

        if isinstance(action, argparse._StoreAction) and not isinstance(value, str):
            problems.append(f"{key}={value!r} 需要字符串")

    return problems, unknown


def save_config_dict(args, config_path=None):
    # 值为 None 的可选参数（--instruction-file / --changed-only 等）不写进配置文件：
    # 落到 JSON 里会变成 null，加载时被校验层判成"需要字符串"而整份拒绝加载。
    config = {key: value for key, value in vars(args).items() if value is not None}
    config["extensions"] = ",".join(args.extensions)
    config["template_dirs"] = ",".join(sorted(args.template_dirs))
    content_rules = config.get("content_rules")
    if isinstance(content_rules, list):
        config["content_rules"] = format_content_rules(content_rules)
    for key in _DISALLOWED_CONFIG_KEYS:
        config.pop(key, None)
    for key in ("project_config_path", "project_config_auto", "config_sources"):
        config.pop(key, None)
    if config_path:
        config["directory"] = _config_relative_directory(args.directory, config_path)
        for path_key in ("instruction_file", "files_from"):
            value = config.get(path_key)
            if value and value != "-":
                config[path_key] = _config_relative_directory(value, config_path)
    return config


def build_parser():
    # 默认收录的文本扩展名。这张表曾经是静默丢文件的主要来源：
    # 汇总工具自己的目录时，4108 行的 GUI 入口 `ai-summary-gui.pyw` 因为表里没有
    # `pyw` 而整篇正文消失，且日志零解释（目录树里出现但无星号、
    # "Filtered out by selection / limits: 0"）。这里补齐常见生态，
    # 但**不加**图片/压缩包等二进制扩展名——它们在 default_exclude 里已排除。
    default_extensions = (
        "txt,md,markdown,rst,adoc,"
        "py,pyw,pyi,ipynb,r,jl,"
        "js,mjs,cjs,ts,mts,cts,jsx,tsx,vue,svelte,astro,"
        "html,htm,xhtml,css,scss,less,styl,"
        "json,jsonc,json5,xml,yml,yaml,toml,ini,cfg,conf,properties,"
        "sql,graphql,gql,proto,thrift,"
        "sh,bash,zsh,fish,bat,cmd,ps1,psm1,rb,"
        "c,h,cpp,cc,cxx,hh,mk,cmake,nix,"
        "rs,go,zig,m,java,kt,kts,scala,groovy,gradle,"
        "cs,fs,fsi,fsx,dart,lua,php,pl,pm,ex,eex,exs,erl,hrl,hs,clj,cljs,"
        "swift,ml,mli,v,sv,tf,hcl,sol,tex"
    )

    default_exclude = (
        ".git/,.svn/,.hg/,venv/,env/,__pycache__/,node_modules/,dist/,build/,"
        "*.pyc,*.pyo,*.min.js,*.min.css,*.map,*.svg,*.png,*.jpg,*.jpeg,"
        "*.gif,*.webp,*.exe,*.dll,*.so,*.dylib,*.bin,*.xlsx,*.xls,"
        "*.zip,*.rar,*.7z"
    )

    parser = argparse.ArgumentParser(
        description="AI 项目文本汇总工具：tree + 文件内容 + 相似度 + 模板压缩。",
        formatter_class=argparse.RawTextHelpFormatter,
        epilog=(
            "示例：\n"
            "  python summarize_text_forAI.py\n"
            "  python summarize_text_forAI.py -d ./my_project\n"
            "  python summarize_text_forAI.py -e py,json,md,csv\n"
            '  python summarize_text_forAI.py -x "venv/,.git/,*.min.js"\n'
            '  python summarize_text_forAI.py --template-dirs "templates/,prompts/"\n'
            "  python summarize_text_forAI.py -lc config.json -o latest_summary.txt\n"
            "  python summarize_text_forAI.py --no-clipboard     # 绝不改动剪贴板\n"
            "  python summarize_text_forAI.py --clipboard-only   # 只复制到剪贴板，不写文件\n"
            "  python summarize_text_forAI.py --verbose          # 逐文件明细 + 完整 traceback"
        ),
    )

    parser.add_argument(
        "-lc",
        "--load-config",
        help="加载 JSON 配置文件（其中的相对路径按配置文件所在目录解析）",
    )
    parser.add_argument(
        "--save-config",
        help="保存当前参数为 JSON 配置文件（directory 存为相对该配置文件的相对路径）",
    )
    parser.add_argument(
        "-d",
        "--directory",
        default=os.getcwd(),
        help="扫描根目录；默认当前工作目录（summary 也写在该目录下，而非脚本目录）",
    )
    parser.add_argument(
        "-e",
        "--extensions",
        default=default_extensions,
        help="需要汇总的文件扩展名，逗号分隔",
    )
    parser.add_argument(
        "-x",
        "--exclude",
        default=default_exclude,
        help="排除目录、文件或通配符，逗号分隔",
    )
    parser.add_argument(
        "-o",
        "--output",
        default="summary.txt",
        help="输出文件名或相对路径；相对路径按 -d 目录解析，已存在时先备份为 <名称>.bak",
    )
    parser.add_argument(
        "--force-overwrite-source",
        action="store_true",
        help="允许把输出写到已存在的源文件上（默认禁止，避免 -o main.py 覆盖源码）",
    )
    parser.add_argument(
        "--metadata",
        action="store_true",
        help="显示文件大小、修改时间、编码",
    )
    parser.add_argument(
        "--template-dirs",
        default="",
        help="模板目录列表，逗号分隔；每个目录仅保留一个采样文件写入正文",
    )
    parser.add_argument(
        "--similarity-threshold",
        type=float,
        default=0.90,
        help="相似度阈值，默认 90%%",
    )
    parser.add_argument(
        "--max-sim-size",
        type=int,
        default=1024 * 1024,
        help="参与相似度检测的最大单文件大小，默认 1MB",
    )
    parser.add_argument(
        "--max-read-size",
        type=int,
        default=0,
        help="单文件最大读取大小；0 表示不限",
    )
    parser.add_argument(
        "--simplify",
        choices=["none", "comments", "bulky", "skeleton", "all"],
        default="none",
        help="内容精简模式",
    )
    parser.add_argument(
        "-c",
        "--clipboard",
        action="store_true",
        help="强制复制 summary 到剪贴板",
    )
    parser.add_argument(
        "--no-auto-clipboard",
        action="store_true",
        help="关闭小 summary 自动复制",
    )
    parser.add_argument(
        "--no-clipboard",
        action="store_true",
        help="任何情况下都不写剪贴板（同时压过 -c 与自动复制；默认关闭，行为与旧版一致）",
    )
    parser.add_argument(
        "--clipboard-only",
        action="store_true",
        help=(
            "只把 summary 复制到剪贴板：不写文件、不备份、不改动已有 summary；\n"
            "强制复制且不受大小限制（需要 pyperclip；不能与 --no-clipboard 同用）"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="逐文件打印读取明细（替代聚合进度行），异常时输出完整 traceback",
    )
    parser.add_argument(
        "--case-insensitive-exclude",
        action="store_true",
        help="在大小写敏感平台（如 Linux）上仍按忽略大小写匹配排除项（旧行为）",
    )
    parser.add_argument(
        "--no-color",
        action="store_true",
        help="关闭终端颜色（非 tty/重定向时本来也会自动降级为纯文本）",
    )
    parser.add_argument(
        "--no-gitignore",
        action="store_true",
        help="不读取根目录 .gitignore（默认读取并将其规则合并到排除项，支持 ! 取反）",
    )
    parser.add_argument(
        "--no-ai-summaryignore",
        action="store_true",
        help="不读取根目录 .ai-summaryignore（默认读取；语法同 .gitignore，支持 ! 取反）",
    )
    parser.add_argument(
        "--no-project-config",
        action="store_true",
        help="不自动加载项目根目录的 .ai-summary.json",
    )

    # ---- 安全 / Token / 格式 ----
    parser.add_argument(
        "--secret-action",
        choices=list(SECRET_ACTIONS),
        default="redact",
        help=(
            "疑似密钥/凭据的处理方式：warn 仅警告 / redact 在 summary 中脱敏（默认）/ "
            "exclude 整文件跳过；日志只显示路径、行号、规则名"
        ),
    )
    parser.add_argument(
        "--no-secret-check",
        action="store_true",
        help="关闭疑似密钥/凭据扫描（默认开启）",
    )
    parser.add_argument(
        "--token-budget",
        type=int,
        default=0,
        help="Token 预算上限（0 不限）；超限时仍生成并复制 summary，但退出码为 3",
    )
    parser.add_argument(
        "--token-encoding",
        choices=["cl100k_base", "o200k_base", "p50k_base"],
        default="cl100k_base",
        help="Token 估算使用的 tiktoken 编码（未安装 tiktoken 时回退启发式估算）",
    )
    parser.add_argument(
        "--format",
        choices=["markdown", "xml", "json"],
        default="markdown",
        help="输出格式：markdown（默认）/ xml / json",
    )
    parser.add_argument(
        "--instruction-file",
        help="任务说明文件：内容写入 summary 的 Task Instructions 章节",
    )
    parser.add_argument(
        "--instruction-text",
        help="直接提供任务说明文本（不能与 --instruction-file 同用）",
    )

    # ---- 内容规则 / 大项目治理 ----
    parser.add_argument(
        "--content-rules",
        default="",
        help=(
            "按路径覆盖内容级别，逗号分隔 pattern=level，首条命中生效；level: "
            "full/comments/bulky/skeleton/all/placeholder/exclude（别名 none/omit）"
        ),
    )
    parser.add_argument(
        "--line-numbers",
        action="store_true",
        help="给写入 summary 的每个文件正文添加行号（默认关闭）",
    )
    parser.add_argument(
        "--split-size",
        type=parse_size_arg,
        default=0,
        help=(
            "按大小拆分输出（如 500kb），单个文件不切断；仅 markdown 且写文件时可用："
            "第 1 部分写到 -o，其余为 <名称>.part2.<后缀> ..."
        ),
    )
    # 三个总量护栏：原先默认全是 0（不限），结果任何大仓库都会全量收录并两两比对，
    # "超大项目不因单个大文件卡死"这条验收标准实际不成立。这里改成有限默认值，
    # 0 仍然表示"不限"，作为显式关闭护栏的出口。
    parser.add_argument(
        "--max-total-size",
        type=parse_size_arg,
        default=DEFAULT_MAX_TOTAL_SIZE,
        help=(
            "写入正文的文件原始大小累计上限（如 20mb；0 不限），超出部分标记跳过"
            f"；默认 {DEFAULT_MAX_TOTAL_SIZE} 字节"
        ),
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=(
            "写入正文的最多文件数（0 不限），超出部分标记跳过；"
            f"默认 {DEFAULT_MAX_FILES}，按文件重要性保留"
        ),
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=DEFAULT_MAX_DEPTH,
        help=(
            "写入正文的文件相对路径最大层数（根目录文件为 1；0 不限）"
            f"；默认 {DEFAULT_MAX_DEPTH}"
        ),
    )
    parser.add_argument(
        "--no-importance-order",
        action="store_true",
        help=(
            "关闭按重要性排序（入口 / 配置清单 / 核心源码 / 测试文档），"
            "回到旧的目录遍历顺序；护栏截断时保留的文件随之变回遍历顺序，"
            "仅用于新旧行为对照"
        ),
    )

    # ---- Git / 文件选择 ----
    parser.add_argument(
        "--changed-only",
        nargs="?",
        const="HEAD",
        default=None,
        metavar="BASE",
        help="仅写入相对 BASE（默认 HEAD）有变更/未跟踪的文件正文；其余文件仍在目录树标记 [UNCHANGED]",
    )
    parser.add_argument(
        "--include-diff",
        action="store_true",
        help="在 summary 中加入 git diff（基准为 --git-base，其次 --changed-only 的 BASE，否则 HEAD）",
    )
    parser.add_argument(
        "--git-base",
        default=None,
        metavar="REF",
        help="git diff 的基准 ref（默认取 --changed-only 的 BASE，否则 HEAD）",
    )
    parser.add_argument(
        "--include-log",
        type=int,
        default=0,
        metavar="N",
        help="在 summary 中加入最近 N 条 git log --oneline",
    )
    parser.add_argument(
        "--files-from",
        metavar="PATH",
        help="只写入列表中的文件（每行一个路径，相对项目根目录；- 表示 stdin）",
    )

    # ---- 监听 ----
    parser.add_argument(
        "--watch",
        action="store_true",
        help="监听项目文件变化并自动重新生成（Ctrl+C 停止；--watch 不会写入配置文件）",
    )
    parser.add_argument(
        "--watch-interval",
        type=float,
        default=1.0,
        help="--watch 的轮询间隔秒数，默认 1.0",
    )

    return parser


def _cli_provided_dests(argv):
    """探测命令行显式出现的参数 dest 集合，用于记录每个配置项的最终来源。"""
    probe = build_parser()
    for action in probe._actions:
        if action.dest == "help":
            continue
        action.default = argparse.SUPPRESS
    try:
        namespace, _unknown = probe.parse_known_args(list(argv))
    except SystemExit:
        return set()
    return set(vars(namespace).keys())


def _default_config_sources(parser):
    return {
        action.dest: "default"
        for action in parser._actions
        if action.dest != "help"
    }


class _ArgParseError(Exception):
    pass


def _emit_notice(message, color="", notices=None):
    if notices is not None:
        notices.append(message)
    else:
        cprint(message, color)


def parse_args(parser, argv, notices=None):
    argv = list(argv)
    preliminary, _ = parser.parse_known_args(argv)
    cli_dests = _cli_provided_dests(argv)
    sources = _default_config_sources(parser)

    config_path = None
    auto_discovered = False
    if preliminary.load_config:
        config_path = os.path.abspath(os.path.expanduser(preliminary.load_config))
        if not os.path.isfile(config_path):
            parser.error(f"配置文件不存在：{config_path}")
    elif not getattr(preliminary, "no_project_config", False):
        # 项目级配置自动发现：<扫描根目录>/.ai-summary.json（显式 --load-config 优先）
        base_dir = os.path.abspath(os.path.expanduser(preliminary.directory))
        candidate = os.path.join(base_dir, ".ai-summary.json")
        if os.path.isfile(candidate):
            config_path = candidate
            auto_discovered = True

    if config_path is None:
        result = parser.parse_args(argv)
        result.project_config_path = None
        result.project_config_auto = False
        for dest in cli_dests:
            if dest in sources:
                sources[dest] = "cli"
        result.config_sources = sources
        return result

    try:
        # utf-8-sig：某些编辑器会给 JSON 加上 BOM，纯 utf-8 读取会让 json 解析失败
        with open(config_path, "r", encoding="utf-8-sig") as f:
            config = json.load(f)
    except Exception as exc:
        parser.error(f"读取配置失败：{exc}")

    if not isinstance(config, dict):
        parser.error("配置文件必须是 JSON 对象")

    problems, unknown = validate_config_values(parser, config)

    # 配置里的 no_color 必须在任何解析期输出之前生效：否则下面的未知键警告、
    # 以及后面的 "配置 directory 解析为" 仍会带一次灰色 ANSI 转义码。
    if notices is None and config.get("no_color") is True:
        disable_colors()
    # 配置文件中把 output 设为 "-" 且命令行未覆盖时，在解析期日志之前就切到 stderr
    if (
        notices is None
        and config.get("output") == "-"
        and "output" not in cli_dests
    ):
        global _LOG_STREAM
        _LOG_STREAM = sys.stderr

    if unknown:
        _emit_notice(
            "! 配置中的未知键已忽略：" + ", ".join(sorted(unknown)),
            Colors.YELLOW,
            notices=notices,
        )

    if problems:
        parser.error(
            "配置文件存在非法值：\n  - " + "\n  - ".join(problems)
            + "\n（合法键与含义见 --help）"
        )

    valid_keys = {
        action.dest for action in parser._actions
    } - _DISALLOWED_CONFIG_KEYS
    defaults = {key: value for key, value in config.items() if key in valid_keys}

    # 配置里的目录 / 文件路径相对配置文件所在目录，换机/CWD 不同也能解析
    if defaults.get("directory"):
        resolved = _resolve_config_relative(defaults["directory"], config_path)
        defaults["directory"] = resolved
        if not os.path.isabs(str(config.get("directory"))):
            _emit_notice(
                f"  配置 directory 解析为：{resolved}",
                Colors.GRAY,
                notices=notices,
            )
    for path_key in ("instruction_file", "files_from"):
        value = defaults.get(path_key)
        if isinstance(value, str) and value and value != "-":
            defaults[path_key] = _resolve_config_relative(value, config_path)

    parser.set_defaults(**defaults)

    result = parser.parse_args(argv)
    result.project_config_path = config_path
    result.project_config_auto = auto_discovered
    config_source_name = "project_config" if auto_discovered else "config"
    for key in defaults:
        if key in sources:
            sources[key] = config_source_name
    for dest in cli_dests:
        if dest in sources:
            sources[dest] = "cli"
    result.config_sources = sources
    return result


def normalize_parsed_args(parser, args):
    """
    对 parse_args() 结果做规范化与合法性校验。

    CLI(main) 与 GUI 预览/「查看生效配置」共用这一份逻辑，保证两边看到的是
    同一份最终生效参数（默认值 / 项目 .ai-summary.json / --load-config / 命令行）。
    非法时通过 parser.error 报错（向上抛 SystemExit）。返回解析后的 root_dir。
    """
    args.extensions = normalize_extensions(args.extensions)
    args.template_dirs = parse_template_dirs(args.template_dirs)

    if not args.extensions:
        parser.error("--extensions 不能为空")

    if not (0 < args.similarity_threshold <= 1):
        parser.error("--similarity-threshold 必须在 0 和 1 之间")

    if args.max_sim_size < 0 or args.max_read_size < 0:
        parser.error("大小参数不能为负数")
    if args.token_budget < 0:
        parser.error("--token-budget 不能为负数")
    if args.max_files < 0 or args.max_depth < 0:
        parser.error("--max-files / --max-depth 不能为负数")
    if args.include_log < 0:
        parser.error("--include-log 不能为负数")
    if args.watch_interval <= 0:
        parser.error("--watch-interval 必须大于 0")

    try:
        args.content_rules = parse_content_rules(args.content_rules)
    except ValueError as exc:
        parser.error(str(exc))

    if args.instruction_file and args.instruction_text:
        parser.error("--instruction-file 与 --instruction-text 不能同时使用")
    if args.instruction_file:
        inst_path = os.path.abspath(os.path.expanduser(args.instruction_file))
        if not os.path.isfile(inst_path):
            parser.error(f"任务说明文件不存在：{inst_path}")
        args.instruction_file = inst_path
    if args.files_from and args.files_from != "-":
        list_path = os.path.abspath(os.path.expanduser(args.files_from))
        if not os.path.isfile(list_path):
            parser.error(f"文件列表不存在：{list_path}")
        args.files_from = list_path

    if args.no_clipboard and args.clipboard_only:
        parser.error("--clipboard-only 不能与 --no-clipboard 同时使用")
    if args.clipboard_only and not HAS_PYPERCLIP:
        parser.error(
            "--clipboard-only 需要 pyperclip（唯一输出是剪贴板，无法降级为写文件）："
            "pip install pyperclip"
        )
    if args.output == "-" and args.clipboard_only:
        parser.error("--output - 不能与 --clipboard-only 同时使用")
    if args.split_size:
        if args.format != "markdown":
            parser.error("--split-size 仅支持 --format markdown")
        if args.clipboard_only:
            parser.error("--split-size 不能与 --clipboard-only 同时使用")
        if args.output == "-":
            parser.error("--split-size 不能与 --output - 同时使用")
    if args.changed_only and args.files_from:
        parser.error("--changed-only 与 --files-from 不能同时使用")

    root_dir = os.path.abspath(os.path.expanduser(args.directory))
    if not os.path.isdir(root_dir):
        parser.error(f"目录不存在：{root_dir}")
    return root_dir


def resolve_effective_args(argv, parser=None):
    """
    不退出进程地执行与 CLI 完全相同的配置加载 + 规范化校验：
      parse_args()（含项目 .ai-summary.json 自动发现 / --load-config / 命令行覆盖）
      → normalize_parsed_args()

    GUI 预览、启动前检查、最终配置查看都调用它，从而与真实生成保持同一份参数。
    返回 (args, root_dir, notices)；参数或配置非法时抛 ValueError（消息可直接展示）。
    """
    if parser is None:
        parser = build_parser()
    notices = []
    orig_error = parser.error

    def _raise_error(message):
        raise _ArgParseError(message)

    parser.error = _raise_error
    try:
        args = parse_args(parser, list(argv), notices=notices)
        root_dir = normalize_parsed_args(parser, args)
    except _ArgParseError as exc:
        raise ValueError(str(exc) or "参数或配置无效")
    except SystemExit:
        raise ValueError("参数或配置无效")
    finally:
        parser.error = orig_error
    return args, root_dir, "\n".join(notices).strip()


EFFECTIVE_CONFIG_ORDER = (
    "directory",
    "output",
    "format",
    "token_budget",
    "max_read_size",
    "max_files",
    "max_total_size",
    "max_depth",
    "changed_only",
    "git_base",
    "include_diff",
    "include_log",
    "files_from",
    "secret_action",
    "no_secret_check",
    "simplify",
    "line_numbers",
    "metadata",
    "extensions",
    "exclude",
    "template_dirs",
    "content_rules",
    "split_size",
    "token_encoding",
    "similarity_threshold",
    "max_sim_size",
)

CONFIG_SOURCE_LABELS = {
    "default": "默认值",
    "project_config": "项目配置 .ai-summary.json",
    "config": "配置文件 --load-config",
    "cli": "命令行/界面",
    "derived": "推导值",
}


def build_effective_config(args, plan=None):
    """
    汇总最终生效配置及来源：{key: {"value": ..., "source": ..., "source_label": ...}}。
    plan 提供时用推导后的 git_base 覆盖裸参数值。
    """
    values = save_config_dict(args)
    sources = dict(getattr(args, "config_sources", {}) or {})
    if plan is not None:
        values["directory"] = plan.project_root
        values["output"] = plan.output_path or "-"
        values["git_base"] = plan.git_base
        git_source = sources.get("git_base", "default")
        if git_source == "default":
            if getattr(args, "changed_only", None):
                git_source = sources.get("changed_only", "derived")
            if git_source == "default":
                git_source = "derived"
        sources["git_base"] = git_source
    ordered_keys = [key for key in EFFECTIVE_CONFIG_ORDER if key in values]
    ordered_keys += sorted(key for key in values if key not in ordered_keys)
    snapshot = {}
    for key in ordered_keys:
        source = sources.get(key, "default")
        snapshot[key] = {
            "value": values[key],
            "source": source,
            "source_label": CONFIG_SOURCE_LABELS.get(source, source),
        }
    return snapshot


def format_effective_config_text(snapshot):
    """把 build_effective_config() 的快照格式化为可直接展示的文本。"""
    lines = []
    for key, item in snapshot.items():
        value = item["value"]
        if isinstance(value, str):
            shown = value
        else:
            try:
                shown = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                shown = repr(value)
        lines.append(f"{key} = {shown}    [{item['source_label']}]")
    return "\n".join(lines)


def output_related_keys(output_path):
    """返回输出文件自身、.bak 以及旧拆分 part 文件的绝对路径集合（normcase）。"""
    keys = {
        os.path.normcase(output_path),
        os.path.normcase(output_path + ".bak"),
    }
    directory = os.path.dirname(output_path) or "."
    base = os.path.basename(output_path)
    stem, ext = os.path.splitext(base)
    try:
        names = os.listdir(directory)
    except OSError:
        return keys
    for name in names:
        if not name.startswith(stem + ".part"):
            continue
        middle = name[len(stem):]
        if middle.endswith(".bak"):
            middle = middle[:-4]
        if ext and middle.endswith(ext):
            middle = middle[: -len(ext)]
        if re.fullmatch(r"\.part\d+", middle):
            keys.add(os.path.normcase(os.path.join(directory, name)))
    return keys


def _part_path(output_path, index):
    if index <= 1:
        return output_path
    directory = os.path.dirname(output_path) or "."
    stem, ext = os.path.splitext(os.path.basename(output_path))
    return os.path.join(directory, f"{stem}.part{index}{ext}")


def _looks_like_generated_summary(path):
    """粗判已有文件是否是本工具生成的 summary（markdown/xml/json 及分卷），用于允许正常覆盖。"""
    try:
        with open(path, "rb") as handle:
            head = handle.read(8192)
    except OSError:
        return False
    text = head.decode("utf-8-sig", errors="replace").lstrip()
    if not text:
        return False
    if text.startswith("# AI Project Summary"):
        return True
    if text.startswith("<?xml") and "<project_summary" in text:
        return True
    if text.startswith("{"):
        # 键名必须与 _render_json() 实际写出的 root_directory / statistics 一致：
        # 旧代码比对的是 root_dir / stats，永远认不出自己生成的 summary.json，
        # 二次运行会被 is_output_source_file() 当成"覆盖源文件"而拒绝。
        compact = re.sub(r"\s+", "", text)
        if '"root_directory"' in compact and '"statistics"' in compact:
            return True
    return False


def is_output_source_file(
    root_dir,
    output_path,
    extensions,
    exclude_dirs,
    exclude_files,
    exclude_patterns,
    ordered_ignore_rules=None,
    content_rules=None,
):
    """
    判断 -o 指向的已存在文件是否属于“会被扫描的源文件”。

    若是，默认禁止覆盖（除非 --force-overwrite-source），避免 `-o main.py`
    直接把项目源文件替换成 summary。已生成的 summary 自身（markdown/xml/json/分卷）
    仍允许正常覆盖。
    """
    if not output_path or not os.path.isfile(output_path):
        return False
    root_abs = os.path.abspath(root_dir)
    out_abs = os.path.abspath(output_path)
    try:
        rel = normalize_rel(os.path.relpath(out_abs, root_abs))
    except ValueError:
        return False
    if rel == ".." or rel.startswith("../"):
        return False
    if _looks_like_generated_summary(out_abs):
        return False
    ext_set = set(normalize_extensions(extensions))
    ext = os.path.splitext(out_abs)[1].lower()
    if ext not in ext_set:
        return False
    if is_excluded(
        out_abs, False, root_abs, exclude_dirs, exclude_files, exclude_patterns
    ):
        return False
    if is_excluded_ordered(rel, False, ordered_ignore_rules):
        return False
    _pattern, level = resolve_content_level(rel, content_rules or [])
    if level == "exclude":
        return False
    return True


def _stale_part_paths(output_path, count):
    directory = os.path.dirname(output_path) or "."
    stem, ext = os.path.splitext(os.path.basename(output_path))
    stale = []
    try:
        names = os.listdir(directory)
    except OSError:
        return stale
    regex = re.compile(
        "^" + re.escape(stem) + r"\.part(\d+)" + re.escape(ext) + "$"
    )
    for name in names:
        match = regex.match(name)
        if match and int(match.group(1)) > count:
            stale.append(os.path.join(directory, name))
    return sorted(stale)


def _write_text_atomic(path, text):
    """
    覆盖前把旧文件备份为 <path>.bak（仅保留最近一份），再经同目录临时文件 +
    fsync + os.replace 原子写入；返回备份路径（原先不存在则返回 None）。
    备份或写入失败时抛出异常，绝不留下半截输出。
    """
    out_dir = os.path.dirname(path) or "."
    os.makedirs(out_dir, exist_ok=True)
    backed_up_to = None
    if os.path.isfile(path):
        backed_up_to = path + ".bak"
        fd_bak, bak_tmp = tempfile.mkstemp(
            prefix="." + os.path.basename(backed_up_to) + ".",
            suffix=".tmp",
            dir=out_dir,
        )
        os.close(fd_bak)
        try:
            shutil.copy2(path, bak_tmp)
            os.replace(bak_tmp, backed_up_to)
            bak_tmp = None
        finally:
            if bak_tmp:
                try:
                    os.remove(bak_tmp)
                except OSError:
                    pass
    fd, tmp_path = tempfile.mkstemp(
        prefix="." + os.path.basename(path) + ".",
        suffix=".tmp",
        dir=out_dir,
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except OSError:
                pass
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass
    return backed_up_to


def split_markdown_summary(summary, output_path, split_size, root_dir, encoding_name="cl100k_base"):
    """
    把已渲染的 Markdown 按文件正文段落切分（单段不切断）成若干 parts。
    第 1 部分包含完整 header/目录树/统计/报告，后续部分带精简延续头。
    返回 (parts, total_tokens)；parts[0] 写到 output_path，其余写到 <stem>.partN<suffix>。
    """
    marker = "## 4. File Contents\n\n"
    if marker not in summary:
        return [summary], estimate_tokens(summary, encoding_name)
    prefix, body = summary.split(marker, 1)
    fence_len = 0
    pos = 0
    starts = []
    for line in body.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence_len == 0:
            if stripped.startswith("<!-- FILE: "):
                starts.append(pos)
            else:
                m_open = re.match(r"^(`{3,})[^`]*$", stripped)
                if m_open:
                    fence_len = len(m_open.group(1))
        else:
            if re.match(rf"^`{{{fence_len},}}[ \t]*$", stripped):
                fence_len = 0
        pos += len(line)
    if not starts:
        return [summary], estimate_tokens(summary, encoding_name)
    if starts[0] != 0:
        # 模板列表等说明块留在第 1 部分的 prefix 里
        prefix = prefix + marker + body[: starts[0]]
    else:
        prefix = prefix + marker
    segments = [
        body[starts[i] : starts[i + 1] if i + 1 < len(starts) else len(body)]
        for i in range(len(starts))
    ]

    generated_match = re.search(r"- Generated: `([^`]+)`", prefix)
    generated = generated_match.group(1) if generated_match else datetime.now().strftime(
        "%Y-%m-%d %H:%M:%S"
    )

    def compact_header(index, total):
        return (
            f"# AI Project Summary (Part {index}/{total})\n\n"
            f"- Root directory: `{root_dir}`\n"
            f"- Generated: `{generated}`\n"
            f"- Part: {index} of {total} (files in sorted order; Part 1 has the full tree/stats/reports)\n\n"
            "## 4. File Contents (continued)\n\n"
        )

    first_prefix_bytes = len(prefix.encode("utf-8"))
    first_budget = max(1, split_size - first_prefix_bytes)
    rest_budget = max(1, split_size - 640)

    def pack(budget_first, budget_rest):
        chunks = []
        current = []
        current_bytes = 0
        budget = budget_first
        for segment in segments:
            seg_bytes = len(segment.encode("utf-8"))
            if current and current_bytes + seg_bytes > budget:
                chunks.append(current)
                current = []
                current_bytes = 0
                budget = budget_rest
            current.append(segment)
            current_bytes += seg_bytes
        if current:
            chunks.append(current)
        return chunks

    parts = [summary]
    for _attempt in range(12):
        chunks = pack(first_budget, rest_budget)
        total = len(chunks)
        if total == 1:
            return [prefix + "".join(chunks[0])], estimate_tokens(summary, encoding_name)
        parts = []
        for index, chunk in enumerate(chunks, 1):
            chunk_text = "".join(chunk)
            if index == 1:
                parts.append(prefix + chunk_text)
            else:
                parts.append(compact_header(index, total) + chunk_text)
        sizes = [len(part.encode("utf-8")) for part in parts]
        if max(sizes) <= split_size:
            break
        reducible = False
        new_first = first_budget
        new_rest = rest_budget
        for index, (size, chunk) in enumerate(zip(sizes, chunks)):
            if size > split_size and len(chunk) > 1:
                reducible = True
                overflow = size - split_size + 64
                if index == 0:
                    new_first = max(1, first_budget - overflow)
                else:
                    new_rest = max(1, rest_budget - overflow)
        if not reducible:
            break
        first_budget, rest_budget = new_first, new_rest

    if len(parts) == 1:
        return parts, estimate_tokens(parts[0], encoding_name)

    # 在 Part 1 的统计表里补一行拆分数量，并把总字符/总 token 更新为所有 parts 之和
    def replace_totals(text, chars, tokens, add_split_row):
        text = re.sub(
            r"(\| Summary characters \| )[\d,]+( \|)",
            lambda m: f"{m.group(1)}{chars:,}{m.group(2)}",
            text,
            count=1,
        )
        # 先改写 Estimated tokens，再插 Split parts。顺序反过来时，replace 拿的是新数字、
        # 正文里还是旧数字，第一次必然匹配失败（只有新旧恰好相等才插得进去）。
        text = re.sub(
            r"(\| Estimated tokens \| )[\d,]+( \|)",
            lambda m: f"{m.group(1)}{tokens:,}{m.group(2)}",
            text,
            count=1,
        )
        if add_split_row and "| Split parts |" not in text:
            text = re.sub(
                r"(\| Estimated tokens \| [\d,]+ \|)",
                lambda m: f"{m.group(1)}\n| Split parts | {len(parts)} |",
                text,
                count=1,
            )
        return text

    total_tokens = sum(estimate_tokens(part, encoding_name) for part in parts)
    for _ in range(8):
        total_chars = sum(len(part) for part in parts)
        total_tokens = sum(estimate_tokens(part, encoding_name) for part in parts)
        new_first = replace_totals(parts[0], total_chars, total_tokens, True)
        if new_first == parts[0]:
            break
        parts[0] = new_first
    total_tokens = sum(estimate_tokens(part, encoding_name) for part in parts)
    return parts, total_tokens


def _sync_summary_totals(summary, fmt, encoding_name="cl100k_base"):
    """最终安全兜底脱敏改动正文后，同步刷新文档内的字符数与 Token 估算。"""
    def _replace(text, chars, tokens):
        if fmt == "xml":
            text = re.sub(
                r'(<stat name="summary_chars" value=")\d+("/>)',
                lambda m: f"{m.group(1)}{chars}{m.group(2)}",
                text,
                count=1,
            )
            text = re.sub(
                r'(<stat name="estimated_tokens" value=")\d+("/>)',
                lambda m: f"{m.group(1)}{tokens}{m.group(2)}",
                text,
                count=1,
            )
            return text
        if fmt == "json":
            text = re.sub(
                r'("summary_chars"\s*:\s*)\d+',
                lambda m: f"{m.group(1)}{chars}",
                text,
                count=1,
            )
            text = re.sub(
                r'("estimated_tokens"\s*:\s*)\d+',
                lambda m: f"{m.group(1)}{tokens}",
                text,
                count=1,
            )
            return text
        text = re.sub(
            r"(\| Summary characters \| )[\d,]+( \|)",
            lambda m: f"{m.group(1)}{chars:,}{m.group(2)}",
            text,
            count=1,
        )
        text = re.sub(
            r"(\| Estimated tokens \| )[\d,]+( \|)",
            lambda m: f"{m.group(1)}{tokens:,}{m.group(2)}",
            text,
            count=1,
        )
        return text

    for _ in range(8):
        chars = len(summary)
        tokens = estimate_tokens(summary, encoding_name)
        updated = _replace(summary, chars, tokens)
        if updated == summary:
            break
        summary = updated
    return summary, estimate_tokens(summary, encoding_name)


def _project_snapshot(
    root_dir,
    exclude_dirs,
    exclude_files,
    exclude_patterns,
    ordered_rules,
    content_rules,
    output_keys,
    extra_paths,
):
    """--watch 使用的轻量快照：所有未排除文件的 (相对路径, mtime_ns, size)。"""
    root_abs = os.path.abspath(root_dir)
    items = []
    for dirpath, dirnames, filenames in os.walk(
        root_abs, topdown=True, followlinks=False
    ):
        pruned = []
        for dirname in dirnames:
            full = os.path.join(dirpath, dirname)
            if is_excluded(
                full, True, root_abs, exclude_dirs, exclude_files, exclude_patterns
            ):
                continue
            rel = normalize_rel(os.path.relpath(full, root_abs))
            if is_excluded_ordered(rel, True, ordered_rules):
                continue
            pruned.append(dirname)
        dirnames[:] = sorted(pruned, key=str.lower)

        for filename in sorted(filenames, key=str.lower):
            full = os.path.abspath(os.path.join(dirpath, filename))
            if output_keys and os.path.normcase(full) in output_keys:
                continue
            rel = normalize_rel(os.path.relpath(full, root_abs))
            if is_excluded(
                full, False, root_abs, exclude_dirs, exclude_files, exclude_patterns
            ):
                continue
            if is_excluded_ordered(rel, False, ordered_rules):
                continue
            _pattern, content_level = resolve_content_level(rel, content_rules)
            if content_level == "exclude":
                continue
            try:
                stat = os.stat(full)
            except OSError:
                continue
            items.append((rel, stat.st_mtime_ns, stat.st_size))

    for path in extra_paths or ():
        if not path:
            continue
        abs_path = os.path.abspath(path)
        try:
            stat = os.stat(abs_path)
            items.append((f"extra:{abs_path}", stat.st_mtime_ns, stat.st_size))
        except OSError:
            items.append((f"extra:{abs_path}", None, None))
    items.sort()
    return tuple(items)


def _watch_snapshot(args):
    root_dir = os.path.abspath(os.path.expanduser(args.directory))
    exclude_dirs, exclude_files, exclude_patterns = parse_exclude(args.exclude)
    rules = []
    if not args.no_gitignore:
        gi_path = os.path.join(root_dir, ".gitignore")
        if os.path.isfile(gi_path):
            rules.extend(parse_ignore_rules(gi_path))
    if not args.no_ai_summaryignore:
        ai_path = os.path.join(root_dir, ".ai-summaryignore")
        if os.path.isfile(ai_path):
            rules.extend(parse_ignore_rules(ai_path))
    output_keys = set()
    if args.output != "-":
        out = os.path.expanduser(args.output)
        if not os.path.isabs(out):
            out = os.path.join(root_dir, out)
        output_keys = output_related_keys(os.path.abspath(out))
    extra_paths = []
    for spec in (args.instruction_file, args.files_from):
        if spec and spec != "-":
            extra_paths.append(spec)
    if getattr(args, "project_config_path", None):
        extra_paths.append(args.project_config_path)
    file_snap = _project_snapshot(
        root_dir,
        exclude_dirs,
        exclude_files,
        exclude_patterns,
        rules,
        args.content_rules,
        output_keys,
        extra_paths,
    )
    git_sig = ""
    if args.changed_only or args.include_diff or args.include_log:
        try:
            git_sig = _run_git(root_dir, ["rev-parse", "HEAD"]).strip()
        except GitContextError:
            git_sig = ""
    return file_snap, git_sig


def _watch_loop(args):
    if not args.clipboard and not args.no_auto_clipboard:
        # 监听模式每次变化都重写剪贴板会干扰用户，默认只在显式 -c 时复制
        args.no_auto_clipboard = True
    cprint("👀 --watch 已开启：监听项目变化并自动重新生成（Ctrl+C 停止）", Colors.CYAN)
    try:
        baseline = _watch_snapshot(args)
        first = True
        while True:
            if first:
                rc = run_once(args)
                first = False
                if rc == 2:
                    return rc
            time.sleep(max(0.2, float(args.watch_interval or 1.0)))
            current = _watch_snapshot(args)
            if current == baseline:
                continue
            baseline = current
            cprint(
                f"\n↻ 检测到项目变化，重新生成…（{datetime.now().strftime('%H:%M:%S')}）",
                Colors.CYAN,
            )
            rc = run_once(args)
            if rc == 2:
                return rc
    except KeyboardInterrupt:
        cprint("\n  已停止监听（--watch）。", Colors.YELLOW)
        return 0


@dataclass
class ScanPlan:
    """
    统一扫描计划：GUI 预览与 CLI 正式生成都通过 build_scan_plan() 得到同一份结果，
    避免“界面显示会包含，实际输出却没有”的不一致。

    前半部分为稳定字段（配置摘要 + 最终生效配置与来源 + 纳入文件集合）；
    后半部分为详细运行状态，供生成流程与 GUI 预览共用。
    """

    project_root: str
    output_path: str = None
    project_type: str = "unknown"
    # detect_project_stack 的完整结果（stacks / frameworks / build / 容器与 CI 线索）。
    # 用 None 而不是 {} 作默认值：dataclass 的可变默认必须走 field(default_factory)。
    project_stack: dict = None
    include_dirs: list = field(default_factory=list)
    exclude_dirs: list = field(default_factory=list)
    selected_files: list = field(default_factory=list)
    token_budget: int = 0
    max_file_size: int = 0
    max_total_size: int = 0
    include_git_diff: bool = False
    git_base: str = "HEAD"
    secret_action: str = "redact"
    effective_config: dict = field(default_factory=dict)
    warnings: list = field(default_factory=list)

    # ---- 详细扫描状态 ----
    stdout_mode: bool = False
    output_keys: set = field(default_factory=set)
    exclude_dir_rules: set = field(default_factory=set)
    exclude_file_rules: set = field(default_factory=set)
    exclude_pattern_rules: set = field(default_factory=set)
    ordered_ignore_rules: list = field(default_factory=list)
    ignore_log: list = field(default_factory=list)
    all_visible_files: list = field(default_factory=list)
    collected_files: list = field(default_factory=list)
    skipped_template_files: list = field(default_factory=list)
    readable_files: list = field(default_factory=list)
    placeholder_rules: dict = field(default_factory=dict)
    selection_skipped: list = field(default_factory=list)
    selection_meta: dict = field(default_factory=dict)
    stat_cache: dict = field(default_factory=dict, repr=False)
    output_conflict: bool = False
    config_path: str = None
    config_auto: bool = False


def _prepare_scan_context(args):
    """解析扫描根目录、输出路径、排除规则与 ignore 规则（快速，不遍历项目）。"""
    root_dir = os.path.abspath(os.path.expanduser(args.directory))
    stdout_mode = args.output == "-"
    if stdout_mode:
        output_path = None
        output_keys = set()
    else:
        output_path = os.path.expanduser(args.output)
        if not os.path.isabs(output_path):
            output_path = os.path.join(root_dir, output_path)
        output_path = os.path.abspath(output_path)
        output_keys = output_related_keys(output_path)

    exclude_dirs, exclude_files, exclude_patterns = parse_exclude(args.exclude)
    if getattr(args, "project_config_auto", False) and getattr(
        args, "project_config_path", None
    ):
        try:
            rel_cfg = normalize_rel(
                os.path.relpath(args.project_config_path, root_dir)
            )
        except ValueError:
            rel_cfg = ""
        if rel_cfg and not rel_cfg.startswith("../"):
            exclude_files.add(fold(rel_cfg))

    ordered_ignore_rules = []
    ignore_log = []
    if not args.no_gitignore:
        gi_path = os.path.join(root_dir, ".gitignore")
        if os.path.isfile(gi_path):
            gi_rules = parse_ignore_rules(gi_path)
            ordered_ignore_rules.extend(gi_rules)
            ignore_log.append(
                (
                    ".gitignore",
                    len(gi_rules),
                    sum(1 for rule in gi_rules if rule["negated"]),
                )
            )
    if not args.no_ai_summaryignore:
        ai_path = os.path.join(root_dir, ".ai-summaryignore")
        if os.path.isfile(ai_path):
            ai_rules = parse_ignore_rules(ai_path)
            ordered_ignore_rules.extend(ai_rules)
            ignore_log.append(
                (
                    ".ai-summaryignore",
                    len(ai_rules),
                    sum(1 for rule in ai_rules if rule["negated"]),
                )
            )

    output_conflict = bool(
        output_path
        and is_output_source_file(
            root_dir,
            output_path,
            args.extensions,
            exclude_dirs,
            exclude_files,
            exclude_patterns,
            ordered_ignore_rules,
            args.content_rules,
        )
    )
    return {
        "root_dir": root_dir,
        "stdout_mode": stdout_mode,
        "output_path": output_path,
        "output_keys": output_keys,
        "exclude_dirs": exclude_dirs,
        "exclude_files": exclude_files,
        "exclude_patterns": exclude_patterns,
        "ordered_ignore_rules": ordered_ignore_rules,
        "ignore_log": ignore_log,
        "output_conflict": output_conflict,
    }


def output_source_conflict(args):
    """供 GUI 启动前确认：输出路径是否指向会被扫描的源文件。返回 (是否冲突, root, output)。"""
    ctx = _prepare_scan_context(args)
    return ctx["output_conflict"], ctx["root_dir"], ctx["output_path"]


def select_project_files(
    root_dir, included_files, args, changed_paths=None, apply_template_sampling=False
):
    """
    在 collect_project_files() 结果上应用统一的选择逻辑：
      --changed-only → --files-from → --content-rules(placeholder) →
      --max-depth / --max-files / --max-total-size。

    CLI 正式生成与 GUI 预览共用本函数，保证纳入集合、跳过原因完全一致。
    返回 dict：selected_files / readable_files / placeholder_rules /
              selection_skipped / selection_meta。
    """
    root_dir = os.path.abspath(root_dir)
    candidate = list(included_files)
    selection_skipped = []
    selection_meta = {}

    if args.changed_only:
        if changed_paths is None:
            changed_paths = git_changed_files(root_dir, args.changed_only)
        allowed_keys = {
            os.path.normcase(os.path.abspath(os.path.join(root_dir, rel)))
            for rel in changed_paths
        }
        candidate, skipped = filter_included_by_allowed(
            candidate, allowed_keys, "UNCHANGED"
        )
        selection_skipped.extend(skipped)
        selection_meta["changed_only"] = args.changed_only
        selection_meta["changed_count"] = len(changed_paths)

    if args.files_from:
        allowed_keys, entries = read_files_from(args.files_from, root_dir)
        before = len(candidate)
        candidate, skipped = filter_included_by_allowed(
            candidate, allowed_keys, "NOT-SELECTED"
        )
        selection_skipped.extend(skipped)
        matched = before - len(skipped)
        selection_meta["files_from"] = args.files_from
        selection_meta["files_from_entries"] = entries
        selection_meta["files_from_matched"] = matched

    # 延后抽样：此时 candidate 已过 --changed-only / --files-from 过滤，
    # 每个模板目录保留排序后的第一个文件，其余记为模板跳过（与扫描阶段抽样口径一致）。
    deferred_template_skipped = []
    if apply_template_sampling and args.template_dirs:
        root_abs = os.path.abspath(root_dir)
        key_func = lambda p: normalize_rel(os.path.relpath(p, root_abs)).lower()
        template_groups = {}
        non_template = []
        for file_path in candidate:
            rel = normalize_rel(os.path.relpath(file_path, root_abs))
            t_key = match_template_category(rel, args.template_dirs)
            if t_key is None:
                non_template.append(file_path)
            else:
                template_groups.setdefault(t_key, []).append(file_path)
        sampled = list(non_template)
        for t_key in sorted(template_groups):
            group = sorted(template_groups[t_key], key=key_func)
            sampled.append(group[0])
            deferred_template_skipped.extend(group[1:])
        sampled.sort(key=key_func)
        deferred_template_skipped.sort(key=key_func)
        candidate = sampled

    placeholder_rules = {}
    readable_before_limits = []
    for file_path in candidate:
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        pattern, level = resolve_content_level(rel, args.content_rules)
        if level == "placeholder":
            placeholder_rules[os.path.abspath(file_path)] = pattern
        else:
            readable_before_limits.append(file_path)

    # 重要性排序：apply_scan_limits 是"按传入顺序贪心保留"的，所以护栏真正丢掉的是
    # 排在后面的文件。原先传进去的是目录遍历顺序，等于让文件系统顺序决定 AI 看到什么；
    # 这里先按四档（入口 / 配置清单 / 核心源码 / 测试文档）重排，再交给护栏截断。
    # 用 getattr 兜底：GUI 自己拼的 args 命名空间可能没有这个属性，不能因此崩。
    stat_cache = {}
    if not getattr(args, "no_importance_order", False):
        rel_of = {}
        for fp in readable_before_limits:
            rel_of[fp] = normalize_rel(os.path.relpath(fp, root_dir))
        ordered_rel = sort_by_importance(
            list(rel_of.values()), root_dir, stat_cache=stat_cache
        )
        pos_of_rel = {rel: i for i, rel in enumerate(ordered_rel)}
        readable_before_limits = sorted(
            readable_before_limits, key=lambda fp: pos_of_rel.get(rel_of[fp], 1 << 30)
        )
        selection_meta["importance_order"] = True
    else:
        selection_meta["importance_order"] = False

    readable_files, limit_skipped = apply_scan_limits(
        readable_before_limits,
        root_dir,
        max_depth=args.max_depth,
        max_files=args.max_files,
        max_total_size=args.max_total_size,
        stat_cache=stat_cache,
    )
    for file_path, reason in limit_skipped:
        selection_skipped.append((file_path, f"SKIPPED: {reason}"))
    limit_skip_abs = {os.path.abspath(p) for p, _reason in limit_skipped}
    selected_files = [
        p for p in candidate if os.path.abspath(p) not in limit_skip_abs
    ]
    return {
        "selected_files": selected_files,
        "readable_files": readable_files,
        "placeholder_rules": placeholder_rules,
        "selection_skipped": selection_skipped,
        "selection_meta": selection_meta,
        "template_skipped_files": deferred_template_skipped,
        "stat_cache": stat_cache,
    }


def build_scan_plan(args, changed_paths=None, context=None):
    """
    构建统一 ScanPlan：GUI 预览与 CLI 生成都调用本函数。
    只做本地扫描/筛选，不读取文件正文，也不写任何文件。
    可能抛出 GitContextError（--changed-only 读取 Git 失败）。
    """
    ctx = _prepare_scan_context(args) if context is None else context
    root_dir = ctx["root_dir"]

    # 有 --changed-only / --files-from 时，模板抽样必须推迟到筛选之后：
    # 否则模板目录里只有第 2 个文件变更时，它在扫描阶段就被判"模板跳过"而丢失。
    defer_template = bool(
        getattr(args, "template_dirs", None)
        and (getattr(args, "changed_only", None) or getattr(args, "files_from", None))
    )
    (
        all_visible_files,
        collected_files,
        skipped_template_files,
    ) = collect_project_files(
        root_dir,
        args.extensions,
        ctx["exclude_dirs"],
        ctx["exclude_files"],
        ctx["exclude_patterns"],
        args.template_dirs,
        output_path=ctx["output_path"],
        output_keys=ctx["output_keys"],
        ordered_ignore_rules=ctx["ordered_ignore_rules"],
        content_rules=args.content_rules,
        defer_template_sampling=defer_template,
    )

    # 项目栈识别：只看已收集到的相对路径 + 少量标志文件内容，纯本地、零网络。
    # 放在 select_project_files 之前，因为 GUI 预览也要能立刻显示技术栈。
    try:
        rel_visible = [
            normalize_rel(os.path.relpath(p, root_dir)) for p in all_visible_files
        ]
        stack_info = detect_project_stack(root_dir, rel_visible)
    except Exception:
        # 识别失败绝不能影响主流程：退化成 unknown 继续生成
        stack_info = {
            "stacks": ["unknown"], "frameworks": [], "build": "unknown",
            "has_container": False, "has_ci": False,
        }

    selection = select_project_files(
        root_dir,
        collected_files,
        args,
        changed_paths=changed_paths,
        apply_template_sampling=defer_template,
    )
    if selection.get("template_skipped_files"):
        key_func = lambda p: normalize_rel(os.path.relpath(p, root_dir)).lower()
        skipped_template_files = sorted(
            list(skipped_template_files) + selection["template_skipped_files"],
            key=key_func,
        )

    git_base = getattr(args, "git_base", None) or args.changed_only or "HEAD"
    plan = ScanPlan(
        project_root=root_dir,
        output_path=ctx["output_path"],
        project_type=", ".join(stack_info.get("stacks") or ["unknown"]),
        project_stack=stack_info,
        token_budget=int(args.token_budget or 0),
        max_file_size=int(args.max_read_size or 0),
        max_total_size=int(args.max_total_size or 0),
        include_git_diff=bool(args.include_diff),
        git_base=git_base,
        secret_action=(
            "disabled" if args.no_secret_check else args.secret_action
        ),
        stdout_mode=ctx["stdout_mode"],
        output_keys=ctx["output_keys"],
        exclude_dir_rules=ctx["exclude_dirs"],
        exclude_file_rules=ctx["exclude_files"],
        exclude_pattern_rules=ctx["exclude_patterns"],
        ordered_ignore_rules=ctx["ordered_ignore_rules"],
        ignore_log=ctx["ignore_log"],
        all_visible_files=all_visible_files,
        collected_files=collected_files,
        skipped_template_files=skipped_template_files,
        readable_files=selection["readable_files"],
        placeholder_rules=selection["placeholder_rules"],
        selection_skipped=selection["selection_skipped"],
        selection_meta=selection["selection_meta"],
        stat_cache=selection.get("stat_cache") or {},
        selected_files=selection["selected_files"],
        output_conflict=ctx["output_conflict"],
        config_path=getattr(args, "project_config_path", None),
        config_auto=bool(getattr(args, "project_config_auto", False)),
    )

    # 展示用摘要：顶层目录、目录排除规则
    top_dirs = set()
    for file_path in all_visible_files:
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        if "/" in rel:
            top_dirs.add(rel.split("/")[0] + "/")
    plan.include_dirs = sorted(top_dirs)
    raw_dirs, _raw_files, _raw_patterns = parse_exclude(args.exclude)
    plan.exclude_dirs = sorted(raw_dirs)

    # 统一提示：写入计划阶段就能确定的问题（预览与正式生成都可展示）
    if ctx["output_conflict"]:
        plan.warnings.append(
            "输出路径指向会被扫描的源文件（默认拒绝覆盖；"
            "请更换 -o 或显式使用 --force-overwrite-source）。"
        )
    meta = plan.selection_meta
    if meta.get("files_from") and meta.get("files_from_entries", 0) > meta.get(
        "files_from_matched", 0
    ):
        plan.warnings.append(
            f"--files-from：列表 {meta['files_from_entries']:,} 项，"
            f"仅 {meta['files_from_matched']:,} 项命中当前扫描范围"
            "（其余可能不在项目内、被排除、扩展名不匹配或重复）。"
        )
    if args.changed_only:
        plan.warnings.append(
            f"仅变更文件：基准 {args.changed_only}，"
            f"变更路径 {meta.get('changed_count', 0):,} 个。"
        )

    plan.effective_config = build_effective_config(args, plan)
    return plan


def run_once(args):
    """执行一次完整的扫描 → 读取 → 相似度 → 构建 → 输出流程，返回退出码（2 表示环境/IO 错误）。"""
    run_started = time.monotonic()
    ctx = _prepare_scan_context(args)
    root_dir = ctx["root_dir"]
    stdout_mode = ctx["stdout_mode"]
    output_path = ctx["output_path"]
    output_keys = ctx["output_keys"]
    exclude_dirs = ctx["exclude_dirs"]
    exclude_files = ctx["exclude_files"]
    exclude_patterns = ctx["exclude_patterns"]
    ordered_ignore_rules = ctx["ordered_ignore_rules"]

    for name, rule_count, neg_count in ctx["ignore_log"]:
        prefix = (
            "  .gitignore  : "
            if name == ".gitignore"
            else f"  {name} : "
        )
        cprint(
            prefix
            + f"已加载 {rule_count} 条规则"
            + (f"（含 {neg_count} 条 ! 取反）" if neg_count else ""),
            Colors.GRAY,
        )

    if ctx["output_conflict"] and not getattr(
        args, "force_overwrite_source", False
    ):
        cprint(
            f"✗ 拒绝覆盖源文件：输出路径 {output_path} 指向会被扫描的源文件。",
            Colors.RED,
        )
        cprint(
            "  请更换 -o 输出路径（如 summary.txt）；确需强制覆盖请加 "
            "--force-overwrite-source（旧文件仍会先备份为 .bak）。",
            Colors.YELLOW,
        )
        return 2

    extra_secret_findings = []
    instructions = None
    instructions_source = None
    if args.instruction_file:
        inst_content, _inst_enc, inst_status = read_text_file(args.instruction_file, 0)
        if inst_content is None:
            cprint(
                f"✗ 无法读取任务说明文件 {args.instruction_file}：{inst_status}",
                Colors.RED,
            )
            return 2
        instructions = inst_content
        instructions_source = f"file `{args.instruction_file}`"
    elif args.instruction_text:
        instructions = args.instruction_text
        instructions_source = "inline (--instruction-text)"
    if instructions:
        instructions = sanitize_external_text(
            instructions, "(task instructions)", args, extra_secret_findings
        )
        if instructions is None:
            instructions_source = None

    git_base = getattr(args, "git_base", None) or args.changed_only or "HEAD"
    changed_paths = None
    git_extra = None
    try:
        if args.changed_only:
            changed_paths = git_changed_files(root_dir, args.changed_only)
        diff_text = None
        log_text = None
        if args.include_diff:
            diff_text = git_diff_text(root_dir, git_base)
            if GIT_DIFF_TRUNCATION_MARKER in diff_text:
                cprint(
                    f"! Git diff 超过 {human_size(MAX_GIT_DIFF_BYTES)} 上限，"
                    "已截断（完整差异请本地运行 git diff 查看）",
                    Colors.YELLOW,
                )
        if args.include_log:
            log_text = git_log_text(root_dir, args.include_log)
        if diff_text is not None:
            diff_text = sanitize_external_text(
                diff_text, "(git diff)", args, extra_secret_findings
            )
        if log_text is not None:
            log_text = sanitize_external_text(
                log_text, "(git log)", args, extra_secret_findings
            )
        if diff_text is not None or log_text is not None:
            git_extra = {
                "base": git_base,
                "diff": diff_text,
                "log": log_text,
                "log_count": args.include_log,
            }
    except GitContextError as exc:
        cprint(f"✗ Git 信息读取失败：{exc}", Colors.RED)
        return 2

    # ========================================================================
    # 启动信息
    # ========================================================================
    cprint("╭" + "─" * 78 + "╮", Colors.CYAN)
    cprint("│ AI PROJECT SUMMARY", Colors.CYAN + Colors.BOLD)
    cprint("╰" + "─" * 78 + "╯", Colors.CYAN)

    cprint(f"  Root        : {root_dir}", Colors.WHITE)
    if stdout_mode:
        output_label = "(stdout，不写文件)"
    elif args.clipboard_only:
        output_label = "(仅剪贴板，不写文件)"
    else:
        output_label = output_path
    cprint(f"  Output      : {output_label}", Colors.WHITE)
    if args.clipboard_only:
        clipboard_label = "仅剪贴板 (--clipboard-only，强制复制、不写文件)"
    elif args.no_clipboard:
        clipboard_label = "禁用 (--no-clipboard)"
    elif args.clipboard:
        clipboard_label = "强制 (-c/--clipboard)"
    elif args.no_auto_clipboard:
        clipboard_label = "不自动复制 (--no-auto-clipboard)"
    else:
        clipboard_label = f"小于 {human_size(AUTO_CLIPBOARD_BYTES)} 时自动复制"
    cprint(f"  Clipboard   : {clipboard_label}", Colors.WHITE)
    backup_label = (
        "跳过（不写文件）"
        if (args.clipboard_only or stdout_mode)
        else "覆盖前自动把旧文件备份为 <输出名>.bak"
    )
    cprint(f"  Backup      : {backup_label}", Colors.WHITE)
    cprint(f"  Extensions  : {', '.join(args.extensions)}", Colors.WHITE)
    cprint(
        "  Template    : "
        + (", ".join(sorted(args.template_dirs)) if args.template_dirs else "None"),
        Colors.WHITE,
    )
    cprint(f"  Similarity  : {args.similarity_threshold:.0%}", Colors.WHITE)
    cprint(f"  Simplify    : {args.simplify}", Colors.WHITE)
    if args.content_rules:
        cprint(
            "  ContentRules: " + format_content_rules(args.content_rules),
            Colors.WHITE,
        )
    secret_label = "disabled (--no-secret-check)" if args.no_secret_check else args.secret_action
    cprint(f"  Secret scan : {secret_label}", Colors.WHITE)
    _uses_tiktoken, estimator_label = token_estimator_info(args.token_encoding)
    cprint(
        "  Token est.  : "
        + estimator_label
        + (f" | budget {args.token_budget:,}" if args.token_budget else ""),
        Colors.WHITE,
    )
    if args.format != "markdown":
        cprint(f"  Format      : {args.format}", Colors.WHITE)
    if args.line_numbers:
        cprint("  Line numbers: on", Colors.WHITE)
    if args.changed_only:
        cprint(f"  Changed only: {args.changed_only}", Colors.WHITE)
    if args.files_from:
        cprint(f"  Files from  : {args.files_from}", Colors.WHITE)
    if args.include_diff:
        cprint(f"  Git diff    : on (base {git_base})", Colors.WHITE)
    if args.include_log:
        cprint(f"  Git log     : last {args.include_log}", Colors.WHITE)
    if args.split_size:
        cprint(f"  Split size  : {human_size(args.split_size)}", Colors.WHITE)
    if args.max_depth or args.max_files or args.max_total_size:
        limit_desc = []
        if args.max_depth:
            limit_desc.append(f"depth={args.max_depth}")
        if args.max_files:
            limit_desc.append(f"files={args.max_files:,}")
        if args.max_total_size:
            limit_desc.append(f"total={human_size(args.max_total_size)}")
        cprint("  Scan limits : " + ", ".join(limit_desc), Colors.WHITE)
    cprint()

    # ========================================================================
    # 1. Scan
    # ========================================================================
    cprint("[1/5] Scan", Colors.GREEN)
    scan_started = time.monotonic()
    cprint("      正在遍历目录树（大仓库可能需要几秒）…", Colors.GRAY)

    try:
        plan = build_scan_plan(args, changed_paths=changed_paths, context=ctx)
    except GitContextError as exc:
        cprint(f"✗ Git 信息读取失败：{exc}", Colors.RED)
        return 2
    except ValueError as exc:
        cprint(f"✗ {exc}", Colors.RED)
        return 2

    all_visible_files = plan.all_visible_files
    skipped_template_files = plan.skipped_template_files
    readable_files = plan.readable_files
    placeholder_rules = plan.placeholder_rules
    selection_skipped = plan.selection_skipped
    selection_meta = plan.selection_meta
    selected_files = plan.selected_files

    files_meta = plan.selection_meta
    if files_meta.get("files_from") and files_meta.get(
        "files_from_entries", 0
    ) > files_meta.get("files_from_matched", 0):
        cprint(
            f"! --files-from：列表 {files_meta['files_from_entries']:,} 项，"
            f"仅 {files_meta['files_from_matched']:,} 项命中当前扫描范围"
            "（其余可能不在项目内、被排除、扩展名不匹配或重复）",
            Colors.YELLOW,
        )

    cprint(
        f"      遍历完成，用时 {time.monotonic() - scan_started:.1f}s",
        Colors.GRAY,
    )
    cprint(
        "      Visible files           " + format_number(len(all_visible_files)),
        Colors.WHITE,
    )
    cprint(
        "      Selected text files     " + format_number(len(selected_files)),
        Colors.WHITE,
    )
    cprint(
        "      Template files skipped  "
        + format_number(len(skipped_template_files)),
        Colors.YELLOW if skipped_template_files else Colors.GRAY,
    )
    if placeholder_rules:
        cprint(
            "      Placeholder files       "
            + format_number(len(placeholder_rules)),
            Colors.WHITE,
        )
    if selection_skipped:
        cprint(
            "      Filtered out files      " + format_number(len(selection_skipped)),
            Colors.YELLOW,
        )

    # ========================================================================
    # 2. Read
    # ========================================================================
    cprint()
    cprint("[2/5] Read", Colors.GREEN)

    contents = {}
    encodings = {}
    raw_hashes = {}
    read_failed = 0
    secret_findings = {}
    secret_excluded_files = []
    secret_log_shown = 0
    secret_log_limit = 20
    total_to_read = len(readable_files)
    read_started = time.monotonic()
    skip_details_shown = 0
    skip_detail_limit = 20

    # 默认不再每文件刷一行灰字（2400 文件 = 2400 行）：
    # tty 每 200 个文件原地刷新一次计数，非 tty 每 500 个补一行；--verbose 恢复逐文件明细。
    read_progress = ProgressReporter(
        "读取文件",
        total=total_to_read,
        enabled=not args.verbose,
        interval=0.5,
        every=200,
        nontty_every=500,
    )

    for index, file_path in enumerate(readable_files, 1):
        rel = normalize_rel(os.path.relpath(file_path, root_dir))
        content, encoding, status, raw_digest = read_text_file(
            file_path, args.max_read_size, return_digest=True
        )

        if content is None:
            read_failed += 1
            if args.verbose:
                cprint(
                    f"      [{index}/{total_to_read}] SKIP  {rel} ({status})",
                    Colors.YELLOW,
                )
            elif skip_details_shown < skip_detail_limit:
                skip_details_shown += 1
                read_progress.message(
                    f"[{index}/{total_to_read}] SKIP  {rel} ({status})",
                    Colors.YELLOW,
                )
            read_progress.tick()
            continue

        if not args.no_secret_check:
            redacted_content, findings = scan_text_for_secrets(content)
            if findings:
                secret_findings[os.path.abspath(file_path)] = findings
                for line_no, rule in findings:
                    finding_msg = (
                        f"敏感信息: {rel}:{line_no} {rule}（{args.secret_action}）"
                    )
                    if args.verbose:
                        cprint(
                            f"      [{index}/{total_to_read}] ! {finding_msg}",
                            Colors.YELLOW,
                        )
                    elif secret_log_shown < secret_log_limit:
                        secret_log_shown += 1
                        read_progress.message(
                            f"[{index}/{total_to_read}] ! {finding_msg}",
                            Colors.YELLOW,
                        )
                if args.secret_action == "exclude":
                    if args.verbose:
                        cprint(
                            f"      [{index}/{total_to_read}] EXCLUDED  {rel}"
                            "（--secret-action exclude）",
                            Colors.YELLOW,
                        )
                    secret_excluded_files.append(file_path)
                    read_progress.tick()
                    continue
                if args.secret_action == "redact":
                    content = redacted_content

        contents[file_path] = content
        encodings[file_path] = encoding
        if raw_digest:
            raw_hashes[file_path] = raw_digest
        if args.verbose:
            cprint(
                f"      [{index}/{total_to_read}] READ  {rel}", Colors.GRAY
            )
        read_progress.tick()

    read_progress.done(
        f"读取文件: 成功 {len(contents):,} / 跳过 {read_failed:,}，"
        f"用时 {time.monotonic() - read_started:.1f}s"
    )
    if read_failed > skip_details_shown and not args.verbose:
        cprint(
            f"      另有 {read_failed - skip_details_shown:,} 条跳过原因未列出"
            "（--verbose 查看全部明细）",
            Colors.GRAY,
        )

    secret_finding_count = sum(len(items) for items in secret_findings.values())
    extra_secret_count = len(extra_secret_findings)
    if extra_secret_findings:
        cprint(
            f"      ! 其它来源（任务说明 / Git）敏感信息：{extra_secret_count:,} 处，"
            f"动作 {args.secret_action}",
            Colors.YELLOW,
        )
        for label, line_no, rule in extra_secret_findings[:20]:
            cprint(f"        {label} line {line_no}: {rule}", Colors.YELLOW)
        if len(extra_secret_findings) > 20:
            cprint(
                f"        ... 其余 {len(extra_secret_findings) - 20:,} 条见 summary 的 Secret Scan 报告",
                Colors.GRAY,
            )
    if (
        (secret_finding_count or extra_secret_count)
        and not args.no_secret_check
        and args.secret_action == "warn"
    ):
        cprint(
            "      ! 警告：--secret-action warn 只警告不脱敏，疑似密钥原文仍会写入 summary，"
            "请勿直接分享给外部服务。",
            Colors.RED,
        )
    if secret_finding_count:
        extra_note = ""
        if not args.verbose and secret_log_shown < secret_finding_count:
            extra_note = (
                f"（仅列出前 {secret_log_shown} 条，--verbose 查看全部）"
            )
        cprint(
            f"      ! 敏感信息扫描：{secret_finding_count:,} 处 / "
            f"{len(secret_findings):,} 个文件，动作 {args.secret_action}{extra_note}",
            Colors.YELLOW,
        )
    elif not args.no_secret_check:
        cprint("      敏感信息扫描：未发现疑似密钥/凭据", Colors.GRAY)
    if secret_excluded_files:
        cprint(
            f"      已按 --secret-action exclude 跳过 "
            f"{len(secret_excluded_files):,} 个文件的正文",
            Colors.YELLOW,
        )

    # ========================================================================
    # 3. Similarity
    # ========================================================================
    cprint()
    cprint("[3/5] Similarity", Colors.GREEN)
    cprint(
        f"      两两比对 {len(contents):,} 个文件（O(n²)，大项目可能需要几十秒）…",
        Colors.GRAY,
    )

    sim_started = time.monotonic()
    sim_progress = ProgressReporter(
        "",
        enabled=True,
        interval=0.5,          # tty：最多每 0.5 秒刷新一次百分比
        every=200000,          # tty：或每 20 万对刷新一次
        nontty_every=1000000,  # 非 tty：每 100 万对补一行
    )

    similar_pairs = find_similar_files(
        contents=contents,
        threshold=args.similarity_threshold,
        max_file_size=args.max_sim_size,
        progress=sim_progress,
        raw_hashes=raw_hashes,
    )
    sim_progress.done()

    cprint(
        f"      相似度阶段完成，用时 {time.monotonic() - sim_started:.1f}s",
        Colors.GRAY,
    )

    if similar_pairs:
        cprint(
            f"      Found {len(similar_pairs):,} similar pair(s)", Colors.YELLOW
        )
        for path_a, path_b, metrics in similar_pairs[:10]:
            rel_a = normalize_rel(os.path.relpath(path_a, root_dir))
            rel_b = normalize_rel(os.path.relpath(path_b, root_dir))
            cprint(
                f"      • {rel_a} ↔ {rel_b}  {metrics['score']:.1%}", Colors.GRAY
            )

        if len(similar_pairs) > 10:
            cprint("      • ... 其余结果见 summary 中的 Similarity Report", Colors.GRAY)
    else:
        cprint("      No pair reached the threshold", Colors.GRAY)

    # ========================================================================
    # 4. Build Summary
    # ========================================================================
    cprint()
    cprint("[4/5] Build summary", Colors.GREEN)
    build_started = time.monotonic()
    cprint("      正在拼接目录树 + 报告 + 文件正文…", Colors.GRAY)

    secret_excluded_abs = {os.path.abspath(p) for p in secret_excluded_files}
    hidden_abs = set(placeholder_rules) | secret_excluded_abs
    unreadable_abs = {
        os.path.abspath(p)
        for p in selected_files
        if p not in contents and os.path.abspath(p) not in hidden_abs
    }
    tree_included_files = [
        p
        for p in selected_files
        if os.path.abspath(p) not in hidden_abs
        and os.path.abspath(p) not in unreadable_abs
    ]
    marked_skipped = {}
    for path, tag in selection_skipped:
        marked_skipped[os.path.abspath(path)] = tag
    for path in placeholder_rules:
        marked_skipped[path] = "PLACEHOLDER"
    for path in secret_excluded_abs:
        marked_skipped[path] = "SECRET-EXCLUDED"
    for path in unreadable_abs:
        marked_skipped[path] = "UNREADABLE"

    tree = build_tree(
        root_dir,
        all_visible_files,
        tree_included_files,
        skipped_template_files,
        marked_skipped=marked_skipped,
    )

    summary_output_path = output_path or os.path.join(root_dir, "summary.txt")
    summary, estimated_tokens = build_summary(
        root_dir=root_dir,
        output_path=summary_output_path,
        args=args,
        tree=tree,
        all_visible_files=all_visible_files,
        included_files=selected_files,
        skipped_template_files=skipped_template_files,
        contents=contents,
        encodings=encodings,
        similar_pairs=similar_pairs,
        read_failed=read_failed,
        placeholder_rules=placeholder_rules,
        secret_excluded_files=secret_excluded_files,
        secret_findings=secret_findings,
        selection_skipped=selection_skipped,
        instructions=instructions,
        instructions_source=instructions_source,
        git_extra=git_extra,
        selection_meta=selection_meta,
        extra_secret_findings=extra_secret_findings,
        stat_cache=getattr(plan, "stat_cache", None),
    )

    if not args.no_secret_check:
        final_redacted, final_findings = scan_text_for_secrets(summary)
        if final_findings:
            if args.secret_action == "warn":
                cprint(
                    f"      ! 最终输出安全扫描：仍含疑似密钥 {len(final_findings):,} 处"
                    "（warn 模式保留原文）",
                    Colors.RED,
                )
            else:
                summary, estimated_tokens = _sync_summary_totals(
                    final_redacted,
                    getattr(args, "format", "markdown"),
                    args.token_encoding,
                )
                cprint(
                    f"      最终输出安全兜底：额外脱敏 {len(final_findings):,} 处",
                    Colors.YELLOW,
                )

    cprint(
        f"      拼接完成，用时 {time.monotonic() - build_started:.1f}s",
        Colors.GRAY,
    )

    backed_up_to = []
    split_paths = []
    split_count = 0
    clipboard_text = summary

    if stdout_mode:
        summary_size = len(summary.encode("utf-8"))
        cprint("      输出到 stdout：跳过写入文件与备份", Colors.GRAY)
    elif args.clipboard_only:
        # 仅剪贴板模式：不创建目录、不备份、不写任何文件
        summary_size = len(summary.encode("utf-8"))
        cprint("      仅剪贴板模式：跳过写入文件与备份", Colors.GRAY)
    else:
        try:
            if args.split_size:
                parts, split_tokens = split_markdown_summary(
                    summary,
                    output_path,
                    args.split_size,
                    root_dir,
                    args.token_encoding,
                )
                split_count = len(parts)
                if split_count > 1:
                    estimated_tokens = split_tokens
                    for part_index, part_text in enumerate(parts, 1):
                        part_path = _part_path(output_path, part_index)
                        backup = _write_text_atomic(part_path, part_text)
                        if backup:
                            backed_up_to.append(backup)
                            cprint(
                                f"      已存在同名输出 → 旧版备份为 {backup}"
                                "（只保留最近一份）",
                                Colors.YELLOW,
                            )
                        split_paths.append(part_path)
                        cprint(
                            f"      已写入 {part_path}"
                            f"（{human_size(os.path.getsize(part_path))}，"
                            f"Part {part_index}/{split_count}）",
                            Colors.GREEN,
                        )
                    stale_parts = _stale_part_paths(output_path, split_count)
                    if stale_parts:
                        cprint(
                            "! 发现上次生成、本次不再使用的旧拆分子文件"
                            "（未自动删除，请按需清理）："
                            + ", ".join(stale_parts),
                            Colors.YELLOW,
                        )
                else:
                    backup = _write_text_atomic(output_path, summary)
                    if backup:
                        backed_up_to.append(backup)
                        cprint(
                            f"      已存在同名输出 → 旧版备份为 {backup}"
                            "（只保留最近一份）",
                            Colors.YELLOW,
                        )
                    cprint(
                        f"      已写入 {output_path}"
                        f"（{human_size(os.path.getsize(output_path))}）",
                        Colors.GREEN,
                    )
                    stale_parts = _stale_part_paths(output_path, 1)
                    if stale_parts:
                        cprint(
                            "! 发现上次生成、本次不再使用的旧拆分子文件"
                            "（未自动删除，请按需清理）："
                            + ", ".join(stale_parts),
                            Colors.YELLOW,
                        )
            else:
                backup = _write_text_atomic(output_path, summary)
                if backup:
                    backed_up_to.append(backup)
                    cprint(
                        f"      已存在同名输出 → 旧版备份为 {backup}"
                        "（只保留最近一份）",
                        Colors.YELLOW,
                    )
                cprint(
                    f"      已写入 {output_path}"
                    f"（{human_size(os.path.getsize(output_path))}）",
                    Colors.GREEN,
                )
        except Exception as exc:
            cprint(f"✗ 写入失败：{exc}", Colors.RED)
            if args.verbose:
                traceback.print_exc()
            else:
                cprint(
                    "  加 --verbose（或设环境变量 SUMMARIZE_TEXT_VERBOSE=1）可查看完整 traceback",
                    Colors.GRAY,
                )
            return 1
        written = split_paths if split_count > 1 else [output_path]
        summary_size = sum(os.path.getsize(p) for p in written)

    # ========================================================================
    # 5. Done
    # ========================================================================
    cprint()
    cprint("[5/5] Done", Colors.GREEN)
    cprint("      汇总统计信息…", Colors.GRAY)

    summary_chars = len(summary)
    budget_exceeded = bool(
        args.token_budget and estimated_tokens > args.token_budget
    )

    cprint("╭" + "─" * 78 + "╮", Colors.CYAN)
    if stdout_mode:
        output_stat = "(stdout；未写文件)"
    elif args.clipboard_only:
        output_stat = "(未写文件；仅复制到剪贴板)"
    elif split_count > 1:
        output_stat = (
            f"{output_path} (+{split_count - 1} parts: "
            + ", ".join(os.path.basename(p) for p in split_paths[1:])
            + ")"
        )
    else:
        output_stat = output_path
    cprint(f"│ Output             : {output_stat}", Colors.WHITE)
    for backup_path in backed_up_to:
        cprint(f"│ Backup of previous : {backup_path}", Colors.YELLOW)
    cprint(f"│ Read successfully  : {len(contents):,}", Colors.WHITE)
    cprint(f"│ Read failed        : {read_failed:,}", Colors.WHITE)
    cprint(
        f"│ Template optimized : {len(skipped_template_files):,} files skipped",
        Colors.WHITE,
    )
    cprint(f"│ Placeholder files  : {len(placeholder_rules):,}", Colors.WHITE)
    cprint(f"│ Filtered out       : {len(selection_skipped):,}", Colors.WHITE)
    total_secret_findings = secret_finding_count + extra_secret_count
    cprint(
        f"│ Secret findings    : {total_secret_findings:,} "
        f"(excluded files: {len(secret_excluded_files):,})",
        Colors.YELLOW if total_secret_findings else Colors.WHITE,
    )
    cprint(f"│ Similar pairs      : {len(similar_pairs):,}", Colors.WHITE)
    if split_count > 1:
        cprint(f"│ Split parts        : {split_count}", Colors.WHITE)
    cprint(f"│ Summary size       : {human_size(summary_size)}", Colors.WHITE)
    cprint(f"│ Characters         : {summary_chars:,}", Colors.WHITE)

    token_color = (
        Colors.RED
        if budget_exceeded or estimated_tokens >= 100000
        else Colors.GREEN
        if estimated_tokens < 50000
        else Colors.YELLOW
    )
    token_suffix = (
        f"(tiktoken {args.token_encoding})"
        if _uses_tiktoken
        else "(estimate)"
    )
    cprint(
        f"│ Estimated tokens   : {estimated_tokens:,}  {token_suffix}",
        token_color,
    )
    if args.token_budget:
        budget_color = Colors.RED if budget_exceeded else Colors.GREEN
        cprint(
            f"│ Token budget       : {args.token_budget:,}  "
            + ("✗ EXCEEDED" if budget_exceeded else "✓ within budget"),
            budget_color,
        )

    if budget_exceeded:
        cprint(
            "│ Tip                : Token 预算超限（退出码 3）；仍已生成输出，"
            "可用 --simplify / --content-rules / --split-size 缩减。",
            Colors.YELLOW,
        )
    elif estimated_tokens >= 100000:
        cprint(
            "│ Tip                : 可尝试 --simplify skeleton / all，或增加 --template-dirs。",
            Colors.YELLOW,
        )
    elif estimated_tokens >= 50000:
        cprint(
            "│ Tip                : summary 已较大，可考虑拆分分析。",
            Colors.YELLOW,
        )
    else:
        cprint(
            "│ Status             : summary 规模较适合直接作为 AI 项目上下文。",
            Colors.GREEN,
        )
    cprint("╰" + "─" * 78 + "╯", Colors.CYAN)
    cprint(
        f"      结束：总耗时 {time.monotonic() - run_started:.1f}s", Colors.GRAY
    )

    # ========================================================================
    # Clipboard
    # ========================================================================
    if args.clipboard_only:
        # HAS_PYPERCLIP 已在入口校验；这里失败只可能是系统剪贴板不可用
        try:
            pyperclip.copy(clipboard_text)
        except Exception as exc:
            cprint(
                f"✗ 剪贴板复制失败：{exc}（未写文件；可去掉 --clipboard-only 生成 summary 文件）",
                Colors.RED,
            )
            return 1
        cprint(
            "✓ 已复制到剪贴板（--clipboard-only，强制复制；未写入任何文件）",
            Colors.BLUE,
        )
        return 3 if budget_exceeded else 0

    clipboard_size = len(clipboard_text.encode("utf-8"))
    should_copy = args.clipboard or (
        not args.no_auto_clipboard and clipboard_size < AUTO_CLIPBOARD_BYTES
    )

    if args.no_clipboard:
        if args.clipboard:
            cprint(
                "! 同时指定了 -c 与 --no-clipboard：以 --no-clipboard 为准，未写入剪贴板",
                Colors.YELLOW,
            )
        else:
            cprint("  剪贴板：按 --no-clipboard 跳过，原内容保持不变", Colors.GRAY)
    elif should_copy:
        if not HAS_PYPERCLIP:
            cprint(
                "! 未安装 pyperclip，跳过复制：pip install pyperclip"
                "（不安装只影响复制，summary 文件已正常生成）",
                Colors.YELLOW,
            )
        else:
            reason = (
                "-c 强制复制"
                if args.clipboard
                else f"summary 小于 {human_size(AUTO_CLIPBOARD_BYTES)} 自动复制"
            )
            try:
                pyperclip.copy(clipboard_text)
                cprint(
                    f"✓ 已复制到剪贴板（{reason}；剪贴板原内容已被替换）",
                    Colors.BLUE,
                )
                cprint(
                    "  如需禁止复制请加 --no-clipboard"
                    "（只关自动复制用 --no-auto-clipboard）",
                    Colors.GRAY,
                )
            except Exception as exc:
                cprint(f"! 剪贴板复制失败：{exc}", Colors.YELLOW)
    elif args.no_auto_clipboard:
        cprint(
            "  剪贴板：自动复制已由 --no-auto-clipboard 关闭，原内容保持不变",
            Colors.GRAY,
        )
    else:
        cprint(
            f"  未复制剪贴板：summary {human_size(clipboard_size)} ≥ "
            f"{human_size(AUTO_CLIPBOARD_BYTES)}；需要强制复制请加 -c",
            Colors.GRAY,
        )

    if budget_exceeded:
        cprint(
            f"✗ Token 预算超限：Estimated tokens {estimated_tokens:,} > "
            f"--token-budget {args.token_budget:,}（退出码 3）",
            Colors.RED,
        )

    if stdout_mode:
        try:
            sys.stdout.write(clipboard_text)
            if not clipboard_text.endswith("\n"):
                sys.stdout.write("\n")
            sys.stdout.flush()
        except Exception as exc:
            cprint(f"✗ 写入 stdout 失败：{exc}", Colors.RED)
            return 1

    return 3 if budget_exceeded else 0


def main(argv=None):
    # 同一进程里可能被 GUI/测试多次调用：先恢复颜色、verbose、排除大小写策略等
    # 全局状态，再让 prescan_terminal_flags() 根据本次参数重新设置。
    reset_terminal_state()

    # 中文 Windows 控制台默认 GBK，遇到 •✓✗ 等非 GBK 符号会抛 UnicodeEncodeError。
    # 保留控制台原生编码但把无法编码的字符替换为占位符，避免整程序崩溃。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError, OSError):
            pass

    parser = build_parser()

    # --- 输出行为开关：解析期就会打印，所以先于 parse_args 生效（审查项 5 / 6） ---
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    prescan_terminal_flags(raw_argv)
    # `-o -`：summary 独占 stdout；解析期日志（如自动加载项目配置）也必须走 stderr
    if argv_requests_stdout_output(raw_argv):
        global _LOG_STREAM
        _LOG_STREAM = sys.stderr
    args = parse_args(parser, raw_argv)

    # config 里也可以把 output 设成 "-"
    if args.output == "-":
        _LOG_STREAM = sys.stderr
    if getattr(args, "project_config_auto", False) and getattr(
        args, "project_config_path", None
    ):
        cprint(f"  已自动加载项目配置：{args.project_config_path}", Colors.GRAY)

    # --verbose 与 SUMMARIZE_TEXT_VERBOSE=1 合并到同一个 args.verbose：
    # 后续读取明细、跳过汇总、traceback 全部只读这一个数据源，避免环境变量只对异常生效。
    args.verbose = bool(args.verbose or verbose_enabled())
    set_verbose(args.verbose)
    if args.no_color:
        disable_colors()              # 显式关闭优先级最高
    elif not _stream_is_tty() and not os.environ.get("FORCE_COLOR"):
        disable_colors()              # 非 tty/重定向：日志里不再混入 \x1b 序列
    if args.case_insensitive_exclude:
        set_exclude_case_insensitive(True)

    root_dir = normalize_parsed_args(parser, args)

    if args.save_config:
        config_path = os.path.abspath(os.path.expanduser(args.save_config))
        os.makedirs(os.path.dirname(config_path) or ".", exist_ok=True)
        with open(config_path, "w", encoding="utf-8", newline="\n") as f:
            json.dump(save_config_dict(args, config_path), f, ensure_ascii=False, indent=2)
        cprint(f"✓ 配置已保存：{config_path}", Colors.GREEN)
        cprint(
            "  directory 以相对配置文件的路径记录（换机/换盘符后仍可用），"
            f"当前解析为：{root_dir}",
            Colors.GRAY,
        )
        return 0

    if args.watch:
        return _watch_loop(args)
    return run_once(args)

if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        clear_active_progress()
        cprint("\n! 已取消。", Colors.YELLOW)
        sys.exit(130)
    except Exception as exc:
        clear_active_progress()
        cprint(f"✗ 程序异常：{exc}", Colors.RED)
        if verbose_enabled():
            cprint(
                "  完整 traceback（--verbose 或 SUMMARIZE_TEXT_VERBOSE=1）：",
                Colors.RED,
            )
            traceback.print_exc()
        else:
            cprint(
                "  加 --verbose（或设环境变量 SUMMARIZE_TEXT_VERBOSE=1）可查看完整 traceback",
                Colors.GRAY,
            )
        sys.exit(1)