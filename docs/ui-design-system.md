# OmniGrab UI 设计系统 v3（V01+）· P0

> 状态：P0 设计定稿 + 令牌层落地。配套效果图见仓库外 `_ui-rebuild/shots/final-*.png`（下载 / 抓取 / 内容库三张关键页定稿）。
> 适用：v0.53 起的新外壳。**核心约束：`gui/theme.py` 的 47 个核心令牌、`SEMANTIC_COLORS`、`STATUS_ROLE`、`RADIUS/SPACE/TYPE` 一律冻结不改**（契约测试 SHA + 计数钉死）；V01+ 的扩展令牌放在独立的 `gui/ui/tokens.py`。

---

## 1. 形态：V01+

以「V01 指挥台」为下载页默认形态，按页面吸收其余方向：

| 区域 | 采用 | 说明 |
|---|---|---|
| 顶栏 CommandBar | V01 | Logo · 全局粘贴+识别 · 开始下载 · 连接状态 · 通知 · 账户 |
| 左侧导航 232px | V01 | 五工作区（Alt+1~5）+ 内容组（内容库/目录/回收站）+ 存储卡 + 设置/维护 |
| 下载页默认 | V01 分组表格 | 需处理→下载中→排队→已完成；独立速度/剩余列；行内操作；表头排序 |
| 下载页可选视图 | V02 看板 | 同一 model，工具行切换；任务多时仍用表格 |
| 右侧检查器 320px | V01 + V08 | 详情 / 分片 / 日志三标签，随选中切换；可折叠 |
| 抓取页 | V07 输入优先 | 类型分段（平台/网盘/嗅探）+ 识别卡 + 下载选项行 + 异常条 |
| 内容库 | V05 画廊 | 网格/列表双视图 + 详情抽屉 + 底部下载坞 |
| 底部 StatusBar | V01 | 调度器 · 进行中 · 需处理 · 速度 · 磁盘 · 下次自动更新 |

**不做**：毛玻璃/大面积模糊（V10）、衬线主界面（V09）、无边框窗口/自绘标题栏。理由见 §6。

---

## 2. 令牌

### 2.1 冻结的核心令牌（`gui/theme.py`，不改）

暗 / 亮两套，各 47 个核心角色 + 注册表平台色。关键值：

| role | dark | light |
|---|---|---|
| bg | `#09090b` | `#fafafa` |
| surface | `#18181b` | `#ffffff` |
| surface2 | `#27272a` | `#f4f4f5` |
| text | `#fafafa` | `#18181b` |
| muted | `#a1a1aa` | `#71717a` |
| accent | `#2563eb` | `#2563eb` |
| accent_text | `#60a5fa` | `#2563eb` |
| ok / warn / error | `#4ade80 / #fbbf24 / #f87171` | `#15803d / #b45309 / #dc2626` |
| sel / sel_line | `#172554 / #3b82f6` | `#eff6ff / #2563eb` |

尺寸：`RADIUS {small:4, control:6, card:8}`、`SPACE (4,8,12,16,24)`、`TYPE {caption:9, body:10.5, title:13, display:18}pt`、`ROW_H {compact:28, standard:32}`、`BAR_H 6`、`PILL_H 20`。

### 2.2 扩展令牌（`gui/ui/tokens.py`，新增，双主题）

V01+ 需要而核心 47 里没有的角色，**只在这里定义**，通过 `ext_hex(role, theme)` 访问；未命中时回落到 `theme.token_hex`。

| role | dark | light | 用途 | 对比度要求 |
|---|---|---|---|---|
| `surface3` | `#1f1f26` | `#e9e9ee` | 第三级底（芯片选中/分组头/卡片 hover） | text 在其上 ≥4.5 |
| `cyan` | `#22d3ee` | `#0e7490` | 进度渐变端点 / 图表数据色 | 对 bg ≥3:1（图形） |
| `overlay` | `#00000099` | `#18181b33` | 抽屉/浮层遮罩（含 alpha） | — |

派生：`chart_palette(theme)` = `[accent_text, cyan, ok, muted]`（吞吐图/环形图数据色）。
布局补充常量（不动 `theme.RADIUS`）：`CARD_RADIUS = 10`（仅大卡片/封面），控件仍用 `theme.RADIUS`。

**访问约定**：新组件一律 `from ..ui import tokens`，颜色走 `tokens.ext_hex(...)` 或 `theme.token_hex(...)`；禁止硬编码 hex。

### 2.3 平台色与状态色（沿用，不另立）

- 22 组平台色来自注册表（`theme.token_hex("platform:<key>")`），十版效果图与 Qt 一致。
- 11 个显示状态 → 5 语义色（`theme.STATUS_ROLE`）：running/fetching=accent，queued/paused/canceled=muted，done=ok，incomplete/partial/need_login/need_verify=warn，failed=error。
- 「需处理」= need_login + need_verify + failed + incomplete/partial 的聚合计数。

---

## 3. 布局网格

- 窗口：最小 1000×640，默认 1280×800；主区 `导航 232 / 内容 1fr / 检查器 320`（检查器可折叠，宽度记忆 `ui_state.ini`）。
- 行：CommandBar 64 · 页头 56 · 工具行 48 · 状态条 28–32 · 表格行 32（紧凑 28）。
- 间距：区块 16 · 卡片内边距 12 · 组件间 8 · 发丝线 1px。
- 一层表面：`bg / surface / surface2 / surface3` 四级底 + 1px 线建立层级，禁止卡片套卡片。
- 数字：速度/大小/剩余/百分比 tabular、右对齐、单位分离。

---

## 4. 组件清单（`gui/ui/`，P0/P1 先做前 10）

| # | 组件 | 替换 | 关键点 |
|---|---|---|---|
| 1 | CommandBar | 顶部输入+开始 | 粘贴识别、↵、平台芯片 |
| 2 | WorkspaceShellV2 | workspace_shell | 统一页头 + 五工作区 + 滑轨 |
| 3 | FilterBar | facets + 各页筛选 | 状态/平台芯片、搜索、清除、计数、防抖 |
| 4 | DataTable | 3 类模型 + 12 处 QTableWidget | 排序、列宽、行内操作槽、空态、虚拟化 |
| 5 | TaskRowDelegate | task_model 绘制 | 状态胶囊/进度/次要行/悬浮动作 |
| 6 | TaskInspector | 详情弹窗/日志抽屉 | 详情/分片/日志三标签 |
| 7 | StatusBar | status_strip 三段 | 可点击路由 |
| 8 | NoticeCenter | notice_bar + 托盘气泡 | 等级/未读/历史/跳转 |
| 9 | EmptyState | 各板块空态 | 图标/标题/说明/主行动 |
| 10 | ConfirmDialog | 6 种确认写法 | 危险度分级、默认取消、测试钩子 |
| 11–18 | DetailDrawer / CoverThumb / PlayerBar / CredentialPanel / FormSection / PagerBar / ShortcutRegistry / SourceStateMap | 见审计 05 §九 | 后续阶段 |

P0 已落地：`tokens.py`（扩展令牌层）。其余组件按 P1–P4 逐个实现并接 `tests/visual` 快照。

---

## 5. 三个关键页规则（定稿）

### 下载页
列：平台 / 标题·文件 / 状态 / 进度 / 速度 / 剩余 / 操作。分组固定「需处理→下载中→排队→已完成」，组可折叠、组头计数+全选。行内悬浮：暂停/继续、重试、打开文件夹、更多。单击选中→检查器；双击打开文件夹。表头可排序。需处理行左 3px 语义条+原因短语。看板视图同 model 四列。日志收进检查器，不占主布局。

### 抓取页
首屏：类型分段（平台/网盘/嗅探）→ 输入区（Ctrl+Enter）→ 识别卡 → 下载选项行（画质/格式/音轨字幕/保存位置/命名/并发 6 项 + 更多→设置）→ 开始 → 异常条。网盘分段：链接+提取码。嗅探分段：两步说明+候选表；27 条能力做可搜索目录。保存位置默认可写校验。

### 内容库
双视图（12 列列表 / 封面网格），选择与筛选共享；角标「新/收藏/文件数/▶视频」。右侧详情抽屉（封面/元信息/同批/校验/操作）。底部下载坞 3 条进行中+「全部 N」，内容区留 padding 不遮挡。分页 200+加载更多；5 万条异步缩略图+虚拟化。

---

## 6. Qt 实现约束（设计必须遵守）

1. 样式只用 QSS 支持子集；颜色/边框/圆角/内边距可换皮。
2. **不做** `box-shadow`/`backdrop-filter`/CSS 动画（QSS 忽略）；阴影仅浮层单层 `QGraphicsDropShadowEffect`，不放滚动/动画容器。
3. 渐变仅小面积（`qlineargradient`）；大面积渐变/光斑改预渲染位图（DPR 1/1.5/2）。
4. 表格/日志/批量列表用 `QAbstractItemView + delegate`，**禁止 widget-per-row**；行数上限：批量 100,000 / 资源 5,000 / 内容库 50,000。
5. 动效只走 FrameClock/MotionPolicy，≤140ms；减少动效/隐藏/最小化停表。
6. 交互边界 ≥3:1，文本 ≥4.5:1；主色 hover 白字 ≥4.5:1。
7. 字体沿用 `Segoe UI Variable Text / Segoe UI / Microsoft YaHei UI`；图标沿用系统字形（Segoe Fluent/MDL2），不新增字体依赖。
8. 不引入无边框窗口/自绘标题栏（零基础设施，单独立项）。
9. 新资产进 `OmniGrab.spec` 的 `datas` + `distribution.json` 哈希；`--native-probe` 等 worker 不得初始化 Qt。

---

## 7. 契约与测试

- **冻结**：`theme.TOKENS` 前 47 角色（SHA `5ffa270d…`）、`SEMANTIC_COLORS` 前 20、`STATUS_ROLE`、总数 `47 + 新平台数`。由 `tests/test_contracts_v017_k2_theme.py` 钉死。
- **扩展令牌不进 `theme.TOKENS`**，故不触发上述契约；`gui/ui/tokens.py` 自带对比度校验测试 `tests/test_ui_v053_tokens.py`。
- 改 UI 的固定重基线流程：改令牌→`scratch/theme_digest.py` 重算→更新契约 SHA（提交信息注明「有意重定基线」）→`tests/visual`→`check.ps1 -Shots` 两轮→重生成 `docs/screenshots`→全套离线区分既有环境敏感失败。
- 基线（本机 `F:\og-venv`，PySide6 6.12.0）：`test_contracts_v017_k2_theme.py + test_theme.py` = **20 passed**；新增 `test_ui_v053_tokens.py` 后合计 **27 passed**，`ruff` 全过。
- `tests/visual` = 113 passed / 2 failed；该 2 项（`test_main_delegates.py::test_selected_row_of_the_task_table_has_no_base_line[light/dark]`）为**既有环境敏感失败**（offscreen 整窗像素断言，`propagateSizeHints()` 告警）——已用「临时 stash 本次新增文件后在纯净树复跑仍同样失败」证实与本次改动无关。本次仅新增文件，未改任何被跟踪的产品/测试代码。

---

## 8. 双主题

扩展令牌与核心令牌均双主题；`tokens.ext_hex(role, theme)` 默认跟随 `theme.current()`（含「跟随系统」）。平台色在亮色下用注册表的亮色变体（注册表已含 dark/light 对）。效果图以深色为主，亮色令牌已定义，P1 起组件须同时过明/暗与 100%/125%/150% DPI。

---

## 9. 落地状态与下一步

- ✅ 三张关键页定稿（`_ui-rebuild/shots/final-downloads|capture|library.png`，1600×1000，布局自检无裁切/溢出）。
- ✅ `gui/ui/tokens.py` 扩展令牌层 + `tests/test_ui_v053_tokens.py`。
- ⏭ P1：WorkspaceShellV2 + 下载页（分组表格/行内操作/排序/检查器/看板切换/状态条），接 `tests/visual`。
- ⏭ 灰度：`OG_UI_V3=1` 启用新外壳，默认关闭；v0.53–v0.55 双壳并存，v0.57 默认开启并移除旧壳。