# 验收计划 —— AI 项目摘要 GUI 主题与布局改造

> 说明：本文件在 13:12 首次创建后被移出项目目录（`docs/`、`AGENTS.md`、
> `DESIGN_v2_2026-12-11.md` 同时消失，去向未知，本地回收站无记录），此为重建版，
> 内容已按 13:50 的**运行时 + 截图**实测结果修正，不是原始版的复制。

对应用户提出的验收项：§1 深色主题 / §2 硬编码色值 / §3 布局层级与伸展 /
§4 折叠卡间距 / §5 主题可切换 / §6 整体观感。

**前提：本机必须用 `D:\Program Files\python314\python.exe` 运行 GUI。**
PATH 里默认的 `python`（`D:\Program Files\python`，Accio 预装精简构建）**没有 tkinter**，
跑 `.pyw` 会直接失败；`external-tools` 与 `python-portable` 两个 3.12 同样没有。

## 已验证（运行时 + 截图）

### §1 深色主题真实生效
用 `AI_SUMMARY_THEME=dark` 完整构建 `SummaryGUI` 并截图：

```
THEME dark   PARENT_BG #17181d   卡片 #1f2027   输入框 #141519   分隔 #2e303a
```

- 界面为深炭灰，无突兀白块，文字对比可读，启动不崩溃；
- 深色值取自项目内已上线的两款 tkinter 工具（`ai-toolkit.pyw` / `json-formatter.pyw`）。

### §2 硬编码色值清零
静态扫描全部 `style.configure` / `style.map` / `root.*.configure` / `bg=` / `fg=` 行，
匹配 `'#[0-9a-fA-F]{6}'` → **NONE**，样式层已无裸色值，全部走主题语义键。

### §3 布局层级与伸展（运行时 `grid_info()`，非读码推断）
```
scan_section row=1   tabs row=2 (sticky=nesw)   options_section row=4
weights = [0, 0, 1, 0, 0, 0]      ← 仅 tabs 所在行伸展
```
四个区块（0 project / 1 scan / 2 tabs / 3 action_bar / 4 options）不再撞行，
预览区是唯一纵向伸展目标，符合期望。

### §5 主题可切换
`AI_SUMMARY_THEME` 取 dark / light 时 `THEME_NAME` 正确跟随，控件底色分别为
`#17181d` / `#eef2f7`，两主题均可完整构建、均截图核对。

### §6 视觉验收（窗口级截图）
两主题各截一张并逐项核对布局、标签主次、按钮行、底部提示。见交付截图。

## 截图才发现的问题（静态分析全部漏掉）

1. **标签页主次颠倒（已修）**：`TNotebook.Tab` 原写
   `background=[("selected", CARD)]`、未选中 `HEADING_ACTIVE`，深色下选中 `#1f2027`
   反而比未选中 `#26272f` **更暗**，选中态被弱化。
   修复：新增 `TAB_BG` / `TAB_ACTIVE_BG` / `TAB_HOVER` 三个语义键 ——
   深色 `#1a1b21` → `#2f3140`（选中更亮，层次正确）；
   浅色沿用改造前原值 `#e2e8f0` → `#ffffff`（观感零变化）。
2. **浅色下 hover 语义偏差（已随上条一并修）**：原先 `("active", BTN_SOFT_HOVER)`
   会让 hover 变成柔和蓝；现改用 `TAB_HOVER`（浅 `#eef2f7` / 深 `#24252d`）。
3. **表述更正**：曾报告"两处 Text 控件白底已改"。实际浅色 `FIELD_BG` 就是 `#ffffff`，
   所以**浅色毫无变化**（符合浅色零回归），只有深色变成 `#141519`。上轮说法过头。

## 第三轮改造（14:00，用户反馈"顶部占位太大 + 日间按钮在哪儿"）

1. **顶部常驻区压缩**：删掉与两处悬停提示重复的"提示：项目目录支持历史下拉…"整行，
   说明文字改为鼠标悬停显示（新增 `_ToolTip` 类，零依赖）；常驻区内边距 12→9、行距 4→3。
   **A/B 实测**（同一台机器分别加载 13:11 备份与当前版本量 `winfo_height`）：
   顶部卡片 **162px → 130px，省 32px**。
2. **日/夜间切换按钮**：窗口右下角新增「☀ 日间模式 / ☂ 夜间模式」按钮，复用底部那一行。
   注意**它并非零成本**：底部行由 19px 长到 29px（按钮比说明文字高），
   所以本轮净省 = 顶部 32px − 底部 10px ≈ **22px**。运行时就地换色，**不重建界面**：
   `apply_theme()` 换全局语义名 → 重跑 `_build_style()` 刷新 ttk → 遍历控件树按
   "旧色值→新色值"整表替换 tk 原生控件 → 重设 `tag_configure` 行内色。
   点击后写入 `AIProjectSummary/gui_theme.json`，下次启动沿用；环境变量 `AI_SUMMARY_THEME` 优先级最高。
3. **窗口高度避开任务栏**（修掉上一轮的"新发现"）：高度改为 `screen_h - 150`，
   并显式定位到偏上位置。实测窗口底边 **861 → 795**（屏高 900，任务栏留 48），
   遮挡 **-9px → 余量 57px**。
4. **Tab 焦点顺序修正**：先确认 `_build_tabs` / `_build_action_bar` / `_build_options_section`
   互不引用，再把创建顺序改为等于视觉顺序（project→scan→tabs→action_bar→options）。
   grid 的 row 全部写死，因此布局不变；实测 outer 子控件创建序对应 row 序列 `[0,1,2,3,4,5]` 单调。
5. **`_set_status(color=MUTED)` 隐患修正**：默认参数在模块导入期定型，切主题后会残留旧色；
   改为 `color=None` + 运行时取全局名。

### 切换主题踩到的两个真问题（都已修，均有实测）

- `_ToolTip._hide` 原为无参 classmethod，被绑到 `<Leave>` / `<Button-1>` 上时 Tk 必传 event
  → 真实鼠标点击直接 `TypeError: takes 1 positional argument but 2 were given`（异常打印在
  GUI 进程 stderr）。已加 `_event=None`。
- 浅色主题 `CARD` 与 `FIELD_BG` 同为 `#ffffff`（为保证浅色逐像素不变，不能改值），
  于是"一个旧色值对两个语义"：`tk.Text`（预览正文 / 日志正文）会被误映射成 `CARD`。
  已为 `tk.Text` 单独用一份 FIELD_BG 优先的映射表；往返切换后仍为 `#141519` / `#101116`。

### 回归结果

`runtime_check.py` 13 项断言全部 PASS：唯一伸缩行、创建顺序单调、切换改色、
Text 专用映射、按钮文案跟随、**切换保留树内容与展开状态**、往返颜色可逆、
悬停提示弹出/文字/关闭。样式层裸色值扫描命中 0；`py_compile` 通过。
按钮可点性另用 Win32 真实鼠标点击验证：偏好文件由 `dark` 被改写为 `light`，
且截图显示运行中的窗口当场变浅色（不是重启后的效果）。

## 已修复的真实缺陷（运行时发现）

- **启动崩溃**：`_build_style()` 引用模块级 `MUTED`，而该常量只存在于
  `apply_theme()` 内部 → `NameError: name 'MUTED' is not defined`（用户实报问题）。
  已把 `MUTED` 提升为 `THEMES` 语义键，两主题实测通过。
- **深色漏改**：`fieldbackground` 原绑 `FIELD_BG`（浅色=白）在深色下会刷成白底输入框；
  分隔线同理。已为两主题分别提供 `FIELD_BG` / `SEPARATOR`。

## 仍未验证（诚实清单）

- 生成主流程按钮（开始生成 / 浏览 / 另存为 / 刷新预览 / 复制 / 折叠）**未做功能点击测试**；
  本轮只验证了主题按钮的真实可点；
- 真实拖拽缩放窗口、大目录性能、高 DPI 物理尺寸（本 GUI 未设 `tk scaling`，
  同类工具 `ai-toolkit.pyw` 有该逻辑，字体在高分屏可能偏小 —— 既有行为，未动）；
- 悬停提示只在深色下截图核对过文字与配色，浅色下的观感未单独截图；
- 无自动化测试可回归（`runtime_check.py` 是一次性脚本，放在会话 scratchpad，未进项目）。

## 回滚点

- `archive/ai-summary-gui.20261221-140314.bak`：本轮改造**完成且验证通过后**的快照；
- `archive/ai-summary-gui.20261221-131141.bak`：主题重构**之前**的原版
  （回滚到它会连标签主次修复、压缩、主题按钮一起丢掉，粒度较粗）。


## 手动复现命令

```powershell
cd 'G:\OneDrive - assedu\OneDrive\collection\Git_P\Python_github\Python-Script-Toolbox\python-summarize-text'
$py = 'D:\Program Files\python314\python.exe'      # 带 tkinter，必须用这个

& $py ai-summary-gui.pyw                            # 深色
$env:AI_SUMMARY_THEME='light'; & $py ai-summary-gui.pyw   # 浅色
```
