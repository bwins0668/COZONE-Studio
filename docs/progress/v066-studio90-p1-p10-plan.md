# OmniGrab Studio 9.0 深度研发规划与交接文档（`v0.66.0` – `v0.70.0` / P1–P10）

- **交接日期**：2026-11-28
- **代码基线**：分支 `feat/studio-8.0`，最近提交 `3691661e`（`feat(studio-8.0): complete P10 split, retire legacy gui/ui, bump v0.65.0`），当前 `omnigrab/__init__.py` `__version__ = "0.65.0"`。
- **核心侧重**：
  1. **模块入口结构优化**：彻底梳理并消除多处功能/弹窗重复入口，确立“一件事一个明确主入口 + 按需上下文动作”，解决 UI 杂乱感；
  2. **UI 布局精修与观赏性**：消除三层套娃工具条、过宽按钮阵列与重复控件，升级 Surface 材质、音乐 Hi-Res 徽章与矢量空状态美学；
  3. **动效流畅性与微视效**：解决 `FadeSlideStack` 缺新页过渡、`NavRail` 折叠期布局重排抖动与临时 SVG 写盘，收拢全部动画到共享 QPC `FrameClock`；
  4. **资源来源拓展 & 功能拓展**：固化本轮已落地的 `CNHiFi (hires.cnhifi.net)` 防风控 VIP 音乐源模式，拓展音乐×网盘无损联动、站点会话安全托管框架与工作流闭环。

---

## 零、交接前已落地增量：`CNHiFi (hires.cnhifi.net)` 会员 Hi-Res 音乐源接入

本轮已率先完成 **`https://hires.cnhifi.net/user/?action=user`** 个人 VIP 音乐源接入与全套防风控、离线回归验证，代码已在当前工作区就位：

### 1. 已新增与改造的文件清单
- **会话与防风控核心**：[`omnigrab/core/cnhifi_account.py`](omnigrab/core/cnhifi_account.py)
- **目录与详情解析适配器**：[`omnigrab/core/cnhifi_music_provider.py`](omnigrab/core/cnhifi_music_provider.py)
- **会员登录与风控状态弹窗**：[`omnigrab/gui/cnhifi_login_dialog.py`](omnigrab/gui/cnhifi_login_dialog.py)
- **底层隔离与传输对接**：
  - [`omnigrab/core/media_transport.py`](omnigrab/core/media_transport.py)：`cnhifi_session` owned-worker 策略支持，捕获登录重定向并禁止对 CNHiFi 的 403/429 做重试；
  - [`omnigrab/core/public_source_session.py`](omnigrab/core/public_source_session.py)：转发 `cnhifi` 请求头与响应 Cookie 合并；
  - [`omnigrab/core/diagnostics.py`](omnigrab/core/diagnostics.py)：将 `cnhifi_account.bin`、`zlib_account.bin` 加入 `NEVER_NAMES`，严禁随诊断包导出；
  - [`omnigrab/core/aggregation_sources.py`](omnigrab/core/aggregation_sources.py)：将 `cnhifi_music` 追加注册到 `"music"` 内置源末尾（保留前 8 个内置音乐槽位顺序不变）。
- **Studio UI 与下载联动**：
  - [`omnigrab/gui/aggregation_sources_dialog.py`](omnigrab/gui/aggregation_sources_dialog.py)：登记 `cnhifi_music` 类型显示标签；
  - [`omnigrab/gui/music_player.py`](omnigrab/gui/music_player.py)：`resolve_playback()` 支持解析 `cnhifi:audition_stream`（站内 APlayer MP3 试听流），同时保持 `streamable()` 对公开全曲的严格契约；
  - [`omnigrab/gui/music_workspace.py`](omnigrab/gui/music_workspace.py)：添加「CNHiFi 账号」快捷状态按钮与 `netdisk_handoff_requested` 信号；清晰区分「整包转网盘下载」「浏览目录挑单曲下载…」与「仅试听预览」；
  - [`omnigrab/gui/studio/accounts_overlay.py`](omnigrab/gui/studio/accounts_overlay.py)：Header 栏增设「CNHiFi 会员…」入口，保持 `AccountsDialog._grid.count() == len(LOGIN_PLATFORMS)` 契约不破坏；
  - [`omnigrab/gui/studio/page_discover.py`](omnigrab/gui/studio/page_discover.py)：对接 `_open_cnhifi_login()` 与 `_on_collection_netdisk_handoff()`（自动抽取网盘分享链 + 提取码转 `ShareFilePickerDialog` / `_admit_netdisk_hit`，并将站内提取到的默认解压码写入 `PasswordVaultStore`）。
- **离线单元测试**：[`tests/test_cnhifi_music_provider.py`](tests/test_cnhifi_music_provider.py)

### 2. 已实装的五重防安全风控机制
经对公开登录及响应特征核查（Microsoft-IIS/8.5 会话、`iiippp` 计数 Cookie 及站方“禁止共享账号与爬虫脚本”风控策略），`cnhifi_account.py` 与 `cnhifi_music_provider.py` 已内置以下保护：
1. **Windows DPAPI 凭据隔离**：密码仅在单次 `POST /user/?action=login` 期间短驻内存并立即清零，绝不写盘、不入日志；本地 `cnhifi_account.bin` 仅 DPAPI 加密保存脱敏手机号（如 `176****3397`）、VIP 等级与同源 Cookie（容量上限 48 条，正确维持 `ASPSESSIONID*`、`acc`、`uid`、`iiippp`、`dqtime` 等连续性并自动剔除过期短期 Cookie）。
2. **严格串行限速 + 人工节奏抖动**：`_io_lock` 强制同时最多 1 个并发请求，两次实网请求间隔 `>= 2.5s + 0~0.6s 随机抖动`（`DEFAULT_MIN_INTERVAL` / `DEFAULT_JITTER`），严格绑定 Chrome 桌面请求头与上下文 `Referer`。
3. **禁止批量预取与扫站**：未登录状态下检索返回提示且**零网络请求**；已登录检索仅请求 `/search/?key=...` 1 页（<= 30 条），**绝不在搜索阶段预取详情页**；只有用户明确点击“播放”或“下载”某一张专辑时才按需请求 `/show/?id=...`，且结果写入有界 TTL 内存缓存（搜索 300s / 详情 900s），同一专辑点完试听再点下载只发 1 次请求。
4. **每日请求软上限**：默认 `max_daily=180`（跨重启持久化计数），超限温和提示停止请求。
5. **风控自动熔断保险丝**：命中 HTTP `403/429` 或页面出现“黑名单 / 永久删号 / 过于频繁 / 异常访问 / Cloudflare / 验证码”立即触发 30 分钟冷却熔断（`DEFAULT_RISK_COOLDOWN=1800s`，持久化防重启重置）；若仅会话失效（“访问受限 / 请登录”），自动清理 `acc`/`uid` 授权态并提示重新登录，绝不后台死循环重试。

### 3. 测试环境与验证记录
- Lint：`F:\og-venv\Scripts\python.exe -m ruff check --config ruff.toml omnigrab tests/test_cnhifi_music_provider.py` -> `All checks passed!`
- 定向回归：`F:\og-studio70-validation312\Scripts\python.exe -X utf8 -m pytest -n 0 -q tests/test_cnhifi_music_provider.py tests/test_studio80_p5_p7ui.py tests/test_studio80_p7_sources.py tests/test_v028_aggregation_sources.py tests/test_v030_simple_collection_pages.py tests/test_v032_qing_music.py tests/test_v036_music_playback.py tests/test_v044_zlib_account.py tests/test_studio80_p8_automation.py tests/test_studio_ui.py tests/test_v066_studio60.py tests/test_v065_studio_ui_motion.py` -> **`217 passed in 32.66s`**。
- 打包环境：`F:\og-build-venv312`；绝对不可将真实账号凭据或用户个人配置写入源码、测试夹具或 `%APPDATA%\OmniGrab`（自动化测试统一隔离在 `tmp_path`）。

---

## 一、Studio 8.0 现状深度审计结论（源码逐文件核查）

以下问题均为核查 `omnigrab/gui/studio/`（26 文件）与核心模块后确认的真实痛点：

### 1. 模块入口重复、跳转碎裂（“看起来一团乱”的核心根源）
| 功能域 | 当前分散入口数量 | 实际代码位置（已核查行号） | 混乱症结 |
|---|---|---|---|
| **账号 / VIP 登录矩阵** | **6 处入口** | `window.py:215` 左侧栏 `账号与代理`；`page_capture.py:206, 443`；`netdisk_search_widget.py` / `page_discover.py:409`；`page_transfers.py:625`；`omnibar.py:96`；`mini_pill.py:516` | 用户常被拉进多层模态弹窗；`Z-Library`、`CNHiFi` 与 13 平台 Cookie 割裂在主卡片矩阵之外（被塞进弹窗 Header `accounts_overlay.py:59-70` 及音/书子工具栏 `music_workspace.py:268` / `ebook_workspace.py:57`），入口重重叠叠。 |
| **Clash 搜索代理管理** | **3 处独立弹窗入口** | `accounts_overlay.py:53`；`page_discover.py:97`（头部常驻）；`page_control_center.py:643`（网络页签） | 搜索专用代理本质属于网络策略/发现源前提，但在账号窗、发现顶栏、控制中心反复摆设相同按钮，且发现中心 4 个标签共享一个顶栏按钮导致视觉噪声。 |
| **源管理与跨区搜索** | **顶栏 + 子模块双重控制** | `page_discover.py:73-108`（`fed_input` + `四源齐搜` + `src_btn`）与下方 `NetdiskSearchWidget`（`netdisk_search_widget.py:152-203` 内自带搜框+`跨区联动`）/ `MusicWorkspace`（`music_workspace.py:227-269`）/ `ResourceSearchWidget` 重叠 | 进入音乐工坊会出现**三层横排条**：① 发现中心联搜 Header；② `SimpleCollectionWorkspace` 自带搜索框；③ `MusicWorkspace` 歌单链接框 + 收藏/CNHiFi 行。窄屏（940–1180px）视觉极挤。 |
| **网页分享提取 / 挑文件** | **多处触发、文案不统一** | `omnibar.py:128` (`提取网页全部分享链接…`) vs `page_capture.py:228` (`提取网页全部分享…`)；挑文件对应 `选文件` / `预览选文件…` / `浏览目录挑单曲…` | 文案与图标样式分裂；`IntentPopover` 与 `CapturePage` 几乎复制了相同的一组识别后动作栏。 |
| **文件去重与垃圾清理** | **2 处相似但语义混淆** | `page_control_center.py:852-863`（`扫描重复大文件 (>1MB)`）vs `page_library.py:256`（工具箱 `查重去重…` -> `_DuplicatesDialog`） | 用户极易混淆“作品库元数据去重”与“下载目录 SHA-256 大文件查重”，且两处扫描逻辑和视觉体验完全不同。 |
| **主题与外观设置** | **3 处入口 + 页内双控件** | `omnibar.py:477` 主题图标；`window.py:925` `Ctrl+K`；`page_control_center.py:380-405` 可视化色卡 `c_vis` + **同页下方仅隔一行又重放** `theme_combo`/`accent_combo`（`:427-444`） | `ControlCenter -> 常规与外观` 同一滚动区上下同时摆了两套调主题、改强调色的控件，冗余明显。 |

### 2. UI 布局拥挤与观赏性打磨空间
1. **`TransfersPage` 工具栏超载**（[`omnigrab/gui/studio/page_transfers.py`](omnigrab/gui/studio/page_transfers.py#L126-L181)）：`filter_bar` 一行横向硬塞 11 个元素（5 状态胶囊 + 多选 + 全选 + 速率火花线 + 速度文本 + `限速 2M` + `完成后动作` 下拉），当窗口宽度处于 `940px–1180px` 时极易触发裁切或压缩。
2. **`LibraryPage` 双重顶栏 + 隐藏抽屉式工具箱**（[`omnigrab/gui/studio/page_library.py`](omnigrab/gui/studio/page_library.py#L145-L266)）：`StudioPageHeader` 已放 8 个组件，下方 `filter_row` 再放搜索+4下拉+2胶囊，点「工具箱」后再向下推开一张 7 按钮面板，视觉焦点不集中。
3. **`MusicWorkspace` / `EbookWorkspace` 停留在旧式表单风**：继承自 [`omnigrab/gui/simple_collection.py`](omnigrab/gui/simple_collection.py)（740 行），仍用 `QTableWidget` 单元格嵌大量独立 `QPushButton`（「播放」「下载」），封面尺寸仅 `34px`，缺少 Hi-Res 采样率/位深/DSD 金标芯片与专辑分组视觉美感，和 Studio 主界面卡片美学割裂。
4. **`OmniBar` 右侧功能堆叠**：[`omnigrab/gui/studio/omnibar.py`](omnigrab/gui/studio/omnibar.py#L424-L485) 将 `Ctrl K`、`● 伴侣`、`空闲`、`通知`、`迷你条`、`F1`、`主题` 全部平铺，且与无边框窗口三键之间缺乏清晰功能分组间隔。

### 3. 动效流畅性与技术债（代码实测定位）
1. **`FadeSlideStack` 切页过渡缺“新页图像”**：[`omnigrab/gui/studio/motion.py`](omnigrab/gui/studio/motion.py#L712-L762) `_CrossfadeVeil.paintEvent()` 写了双层滑动渐隐，但 `FadeSlideStack.setCurrentIndex()` 第 761 行调用的是 `self._veil.start_transition(old_snap, None, ...)`，**`new_pix` 恒为 `None`**！实际表现只有旧页面透明退走、底层新页直接生硬出现；且 `old_w.grab()` 在含大列表页面仍有微卡。
2. **`NavRail` 折叠期布局抖动未根治**：[`omnigrab/gui/studio/window.py`](omnigrab/gui/studio/window.py#L522-L546) 虽然做了 `>= 4px` 节流，但动画期间每 4px 仍调用一次 `self.nav_rail.setFixedWidth(nv)`，导致右侧整块 `QStackedWidget` 在一次折叠中反复触发约 35 次完整 Layout 重排（Relayout Thrashing）。
3. **图标临时文件写盘**：[`omnigrab/gui/studio/theme.py`](omnigrab/gui/studio/theme.py#L361-L385) `_qss_svg_url()` 通过在 `%TEMP%/omnigrab_studio_svg` 落盘 SVG 供 QSS 引用，缺少纯资源/批处理预热清理与零 IO 优先策略。
4. **巨型文件维护压力**：以下核心 UI/核心调度文件仍超千行，需要二阶段职责拆分：
   - [`omnigrab/core/scheduler.py`](omnigrab/core/scheduler.py)：2,619 行
   - [`omnigrab/gui/studio/widgets.py`](omnigrab/gui/studio/widgets.py)：2,046 行
   - [`omnigrab/gui/studio/page_transfers.py`](omnigrab/gui/studio/page_transfers.py)：1,858 行
   - [`omnigrab/gui/studio/window.py`](omnigrab/gui/studio/window.py)：1,572 行
   - [`omnigrab/gui/studio/page_control_center.py`](omnigrab/gui/studio/page_control_center.py)：1,415 行
   - [`omnigrab/gui/aggregation_sources_dialog.py`](omnigrab/gui/aggregation_sources_dialog.py)：1,398 行
   - [`omnigrab/gui/studio/netdisk_search_widget.py`](omnigrab/gui/studio/netdisk_search_widget.py)：1,374 行
   - [`omnigrab/gui/studio/theme.py`](omnigrab/gui/studio/theme.py)：1,291 行
   - [`omnigrab/gui/studio/engine_host.py`](omnigrab/gui/studio/engine_host.py)：1,217 行
   - [`omnigrab/gui/studio/page_capture.py`](omnigrab/gui/studio/page_capture.py)：1,144 行
   - [`omnigrab/gui/studio/page_library.py`](omnigrab/gui/studio/page_library.py)：1,141 行
   - [`omnigrab/gui/studio/library_lightbox.py`](omnigrab/gui/studio/library_lightbox.py)：1,047 行
   - [`omnigrab/gui/music_workspace.py`](omnigrab/gui/music_workspace.py)：1,035 行

### 4. 资源来源现状与扩展点
- 已就绪盘源统计（实测当前运行态）：**36 个内容/网盘平台**（其中 13 个支持登录凭据）、**35 个内置 BT 资源源**（默认启用 30 个）、**11 个网盘聚合检索源**（默认启用 7 个，覆盖 8 种适配器）、**12 个内置音乐源**（含本轮新增 `cnhifi_music`）、**9 个电子书源**（含 `zlibrary` / `doab_books` / `arxiv_books` / `openstax_books` / `openalex_books`）。
- 空白与不足：
  1. **音乐 × 网盘无损双协同未打通**：目前音乐工坊找不到冷门 Hi-Res 原盘（如整轨 FLAC/DSD/SACD ISO）时，用户必须手动切去网盘聚合重输关键词、手动加“无损/FLAC/DSD”过滤；同理网盘聚合搜到的百度/夸克音乐文件夹不能直接联动到音乐工坊元数据卡片。
  2. **有认证站点的统一会话生态未抽象**：`zlib_account.py` 与 `cnhifi_account.py` 已实现两套极具价值的 DPAPI + owned-worker + 风控保护模式，但尚未抽成复用的「个人授权站点插件底座」（供后续自建/私藏站点如 Pt/个人音乐站/NAS 书库快速接入）。
  3. **默认 11 网盘检索源中仍有 4 个可选/需代理源缺少一键分组启用体验**，且 BT/网盘混合搜索缺少“音视频/软件/文档/镜像”语义预设快捷按钮。

---

## 二、六大核心目标映射矩阵

| 维度 | 核心着力 Phase | 关键交付与改变 |
|---|---|---|
| **模块入口结构优化** | **P1 · P2** | 建立“单一真相入口规范”：全端去重账号/代理/查重/网页提取/外观控件；DiscoverHub 消灭 3 层工具条；Transfer/Library 工具区降维收纳 |
| **UI 布局精修** | **P2 · P3 · P6 · P8** | Discover 三源统一顶栏检索、Transfer 次要工具进 popover、ControlCenter 消除常规页双主题控件、Music/Ebook 迁移至 Studio 现代列表布局 |
| **动效流畅性** | **P4 · P6** | 修复 `FadeSlideStack` 双层渐变逻辑（消掉硬切与大表首帧阻塞）、消除 `NavRail` 35 次/动画的 Relayout 抖动、全动效收口 QPC `FrameClock` |
| **观赏性与质感** | **P3 · P5 · P9** | Surface 0–3 景深微调、音频封面 + Hi-Res/DSD 金标微徽章、传输波形光带与矢量空态插画、音乐播放器实时频谱韵律条、悬浮胶囊精致化 |
| **资源来源拓展** | **P7** | `SiteAccountSession` 防风控会话基座（复用 CNHiFi 保护体系）、音乐↔网盘无损一键联动检索、OPDS 2.0/NAS 书库深化、开源镜像/Podcast 目录扩容 |
| **功能与 UX 拓展** | **P6 · P8 · P9 · P10** | 音乐批选网盘单曲流转（Album Pack → FilePicker）、智能缺码/风控纠错引导、`SniffStudio` 流雷达分类视图、手机遥控 2.0、入口唯一性静态守门测试 |

---

## 三、Studio 9.0 P1–P10 详细工程蓝图

### P1 · 信息架构收敛与「单一主入口」重构（模块入口结构优化 · 核心地基）
- **目标**：明确定义 Studio 的导航拓扑——**每个全局能力仅有一个固定主入口**，其余场景只允许以**精准上下文行动**（Contextual CTA，例如任务报错行点“去登录该平台”）出现，彻底消除满屏“到处都是设置/账号/代理按钮”的零乱感。
- **入口归并决策表**：
  1. **账号与站点会员统一收口**：
     - 唯一主入口：`NavRail` 底部 `AccountsDialog`（更名/定位清晰：`账号与会员`）+ `Ctrl+K`。
     - 清理冗余：移除 [`page_capture.py`](omnigrab/gui/studio/page_capture.py#L443) 底部通道卡片常驻 `配置账号 / Cookie →`（仅在上方识别出 `needs_login` 时展示上下文 `去登录 {平台}`）；移除 [`accounts_overlay.py`](omnigrab/gui/studio/accounts_overlay.py#L53-L68) Header 杂乱的 3 个外部按钮——**将「Z-Library」与「CNHiFi 会员」融合进统一的可配置站点分组或右上角精简 `添加/管理扩展会员 ▾` 菜单**，而 Clash 搜索代理不再挂在账号弹窗 Header。
  2. **Clash 搜索代理归位**：
     - 唯一主入口：`ControlCenterPage -> 网络与策略`（[`page_control_center.py`](omnigrab/gui/studio/page_control_center.py#L643)）+ 在 `OmniBar` 右侧增设轻量连接状态胶囊（直连 / 代理节点名，点击直达网络页或速切代理节点）。
     - 清理：`DiscoverHubPage` Header（[`page_discover.py`](omnigrab/gui/studio/page_discover.py#L97)）与 `AccountsDialog` Header 中移除重复的常驻 `搜索代理 (Clash)…` 按钮，仅在“需要代理的源失败/超时”诊断条提供一次直达链接。
  3. **查重清理 vs 作品库整理边界明晰**：
     - 文件级磁盘瘦身（大文件 SHA-256 查重 & `.incomplete` 扫描）唯一归属 `ControlCenterPage -> 清理与健康`；
     - [`page_library.py`](omnigrab/gui/studio/page_library.py#L256) 移除工具箱里重复的磁盘查重按钮，或改为仅展示“同链接/同作品元数据去重”并清晰引导至「存储清理」一处完成，禁止两套查重各扫各的。
  4. **网页全分享提取 & 挑文件交互一致化**：
     - 统一入口文案与图标命名（全部统一为 `提取网页分享…` 与 `目录选文件…`）；[`page_capture.py`](omnigrab/gui/studio/page_capture.py#L214-L235) 与 [`omnibar.py`](omnigrab/gui/studio/omnibar.py#L128) 的识别逻辑共享同一核心 Intent 动作生成器，消除双份差异维护。
- **涉及文件**：`window.py`、`omnibar.py`、`accounts_overlay.py`、`page_capture.py`、`page_discover.py`、`page_library.py`、`page_control_center.py`
- **关键验收门禁**：
  1. 编写结构静态/Widget 契约测试（验证 `AccountsDialog`、`DiscoverHubPage` Header、`CapturePage` 不再存在规划已裁撤的重复平级入口按钮，同时 `test_studio_ui.py` 的 `_grid.count() == len(LOGIN_PLATFORMS)` 等既有契约全绿）；
  2. `Ctrl+K` 命令面板覆盖所有收敛后的直达目的地。

---

### P2 · 发现中心 / 传输 / 作品库 / 控制中心 顶栏瘦身与三段式布局重构（UI 布局精修）
- **目标**：大幅降低同屏并行工具栏层级与控件数量，确保在最小支持窗口 `940×620` 下任意页面**不挤占主内容区、不发生按钮换行折断或裁切**。
- **涉及文件**：[`page_discover.py`](omnigrab/gui/studio/page_discover.py)、[`netdisk_search_widget.py`](omnigrab/gui/studio/netdisk_search_widget.py)、[`music_workspace.py`](omnigrab/gui/music_workspace.py)、[`ebook_workspace.py`](omnigrab/gui/ebook_workspace.py)、[`page_transfers.py`](omnigrab/gui/studio/page_transfers.py)、[`page_library.py`](omnigrab/gui/studio/page_library.py)、[`page_control_center.py`](omnigrab/gui/studio/page_control_center.py)、[`omnibar.py`](omnigrab/gui/studio/omnibar.py)
- **关键改动**：
  1. **DiscoverHubPage 消灭“三层横排工具条”**：
     - 收拢单一顶栏搜索经验：Header 保留「页面标题 + 4 分区胶囊 + 精简模式切换（`单区检索 / 四源并发`）+ 唯一 `源管理…` 胶囊」；当处于网盘/音乐/电子书子视图时，允许统一从顶栏发起或折叠子视图顶部冗余第二条搜索框；
     - `MusicWorkspace` 将“搜歌曲输入框 + 歌单粘贴框 + 我的收藏 + CNHiFi 状态”重构为 **紧凑单主搜索栏 + 可折叠「歌单导入/收藏/会员状态」抽屉卡（带 `CNHiFi` 状态微徽章）**，默认省出 84px+ 垂直可视面积给歌曲/专辑列表。
  2. **`TransfersPage` Header/FilterBar 降维**：将 `filter_bar`（目前 11 个横向控件）重构为：左区「5 个状态筛选胶囊 + 多选」，右区「速率花火条 + 更多策略 popover（含 `限速 2M`、`队列全部完成后动作`）」。
  3. **`LibraryPage` 顶栏 & 过滤区合并收纳**：将 `tile_slider`、`标为已看`、`重建索引` 与原 7 个 Toolbox 动作统一收进右侧 `视图与工具 ▾` 分组菜单（仅保留高频 `网格/列表` + `多选` + `工具 ▾`），消除两行 15 个控件同时压顶。
  4. **`ControlCenterPage` 消灭 `general` 双外观控件**：保留可视化主题预览卡 `c_vis` 与强调色圆点，**移除或隐藏 [`page_control_center.py`](omnigrab/gui/studio/page_control_center.py#L427-L444) 下方完全重复的 `theme_combo` / `accent_combo` 下拉框**，保持单向双向绑定干净（“跟随系统”作为 `c_vis` 卡片第 5 块或顶角开关）。
  5. **`OmniBar` 视觉分组呼吸感**：左侧（折叠+Logo+伴侣绿灯），中区（居中 Spotlight 聚焦框含嵌入 `Ctrl K` 提示后缀），右侧（`速率胶囊 · 通知铃鐺` | 细竖分隔线 | `小窗 · F1 · 主题` | 窗口控制），窄屏 (`<1080px`) 自动平滑隐藏次要文本保持对称。
- **关键验收门禁**：
  1. `940×620`、`1280×800`、`1920×1080` 三档分辨率截图/几何测试断言零按钮溢出视口宽度、无文本重叠或截断关键操作 CTA；
  2. Discover 各子 Tab 工具栏高度占比下降 `>= 25%`。

---

### P3 · 视觉材质 2.0、Hi-Res 金标美学与内存化 SVG（UI 精修 + 观赏性）
- **目标**：从“规整的暗色卡片”进化到桌面设计软件级质感，同时彻底清除主题切换磁盘写入与字符拼凑 UI。
- **涉及文件**：[`theme.py`](omnigrab/gui/studio/theme.py)、[`widgets.py`](omnigrab/gui/studio/widgets.py)、[`transfers_model.py`](omnigrab/gui/studio/transfers_model.py)、[`library_model.py`](omnigrab/gui/studio/library_model.py)、[`discover_admission.py`](omnigrab/gui/studio/discover_admission.py)
- **关键设计**：
  1. **Surface 0–3 景深对比度校准**：优化 `obsidian` / `midnight` / `alabaster` / `paper` 4 主题下 `surface1` 侧边栏与 `surface2` 卡片的明度差与 `1px` 边框亮度梯度；Hero 卡片顶部柔和极光光晕增加基于 `accent` 色调的细腻渐变，提升第一眼惊艳度与辨识度。
  2. **内存级 QSS / QIcon SVG 引擎**：重构 [`theme.py`](omnigrab/gui/studio/theme.py#L361-L385) `_qss_svg_url()` —— 高频控件复选框/下拉箭头优先通过 `QProxyStyle` 自绘（直接读取内存 `QSvgRenderer` 矢量指令），免除向 `%TEMP%/omnigrab_studio_svg` 频繁写入海量临时 `.svg` 文件，加快主题与强调色热切速度。
  3. **音乐 & 网盘视觉卡片升级**：
     - 专辑/音乐行清晰区分 Hi-Res 等级金/蓝/翡翠色角标（如 `DSD` 琥珀金、`24bit/96kHz+` 翡翠、[VIP 专享]、[试听]），封面圆角缩略图升级为 `44×44px` 含 1px 内高光边框；
     - `EmptyState` 组件增加多款 Studio 自定义双色线性 SVG 插画（采集沙漏/声波黑胶/书架光影/雷达扫描），替代单调的 `36px` 小图标占位，显著提升空白态高级感。
- **关键验收门禁**：
  1. 4 主题 × 6 强调色 × 3 密度全组合渲染无 Qt QSS 报错，`QTemporaryDir` 下检测不到频繁写 SVG 临时目录增量；
  2. 所有矢量与 Hi-Res 角标在 100% / 150% / 200% DPI 缩放下边缘锐利。

---

### P4 · 零 Relayout 动画管线与真实双层滑变转场（动效流畅性核心突破）
- **目标**：根治大列表与切页期间的最后几个动画丢帧点，做到丝滑跟手、60/120fps 同频步进。
- **涉及文件**：[`motion.py`](omnigrab/gui/studio/motion.py)、[`window.py`](omnigrab/gui/studio/window.py)、[`mini_pill.py`](omnigrab/gui/studio/mini_pill.py)、[`widgets.py`](omnigrab/gui/studio/widgets.py)
- **关键改造**：
  1. **修复 `FadeSlideStack` 切页双层动画**：
     - 修复 [`motion.py`](omnigrab/gui/studio/motion.py#L758-L762) `new_pix=None` 缺失问题：在切换完成新页隐式布局计算后抓取一次低代价可视区域快照或复用预绘制缓冲，使进场页真正伴随 `12px * direction` 柔和滑入 + 交叉渐显；
     - 同时加入帧预算护栏（若单次 `grab()` 超 `14ms` 或页高超大，自动切为纯透明度轻量 Veil，禁止拖拽切页首帧）。
  2. **根治 `NavRail` 折叠期 Relayout Thrashing**：
     - 将 [`window.py`](omnigrab/gui/studio/window.py#L522-L546) 的动画期每 ~4px 强改 `nav_rail.setFixedWidth()` 替换成：右侧工作区**一次切换终态宽度** + `NavRail` 背景与边框通过自绘平滑伸缩胶囊过渡 + 文字采用透明渐隐，折叠/展开期间右侧大表格 **1 帧也不再反复重排**！
  3. **统一动效收口 QPC `FrameClock`**：
     - 将 [`mini_pill.py`](omnigrab/gui/studio/mini_pill.py#L46-L58) `_RingGauge`、[`page_discover.py`](omnigrab/gui/studio/page_discover.py#L282) Tab 数字滚动及微徽章脉冲统一接入窗口/全局共享 `FrameClock`（移除多余孤立 `QVariantAnimation` 与回退 `16ms` 定时器），保证无动画页面 `active subscribers == 0`。
- **关键验收门禁**：
  1. 新增 `test_studio90_motion_budget.py`：测算 `NavRail` 折叠期间 `QStackedWidget` resize/layout 事件次数 <= 2（现状 ~35 次）；
  2. `FadeSlideStack` 验证 `_new_pix` 非空双层平滑过渡与 `reduced_motion` 零残留定时器。

---

### P5 · 呼吸感微动效追加与播控声学氛围感（动效追加 + 观赏性）
- **目标**：在不打断键盘流和降低效率的基础上，给界面增添有生命力的响应反馈与听觉氛围视觉。
- **涉及文件**：[`widgets.py`](omnigrab/gui/studio/widgets.py)、[`music_player.py`](omnigrab/gui/music_player.py)、[`transfers_model.py`](omnigrab/gui/studio/transfers_model.py)、[`library_model.py`](omnigrab/gui/studio/library_model.py)、[`mini_pill.py`](omnigrab/gui/studio/mini_pill.py)
- **关键视效清单**：
  1. **`MusicPlayerBar` & `MiniNowPlayingCard` 灵动声效微件**：播放态在封面或播放按钮旁显示 4 柱轻柔 QPC 律动频谱条（暂停平滑落底，100% `QPainter` 绘制，零 CPU 闲耗）；切歌时底部唱片封面平滑淡换与主色调微浸染底部进度条。
  2. **`TransfersDelegate` 高帧率状态流与微反馈**：`RUNNING` 任务进度条使用基于 QPC 时钟的高帧柔和光扫流光（局部脏矩形仅重绘进度条区域，不再重整卡片）；行内操作按钮（继续/目录/删除）增加平滑 hover 缩放/透明度渐变；任务完成时行边缘轻闪一记翡翠微脉冲提示。
  3. **卡片与胶囊手势弹性细节**：`LibraryPage` 缩略图格悬停增加轻微边框光泽亮起 + 右上角星标/文件夹按钮渐显；`DropZoneOverlay` 升级“呼吸虚线脉冲光环”；`PillSegment` / `AnimatedNavRail` 连续快速点击时 `PhysicsSpring` 保持完美动量续接。
- **关键验收门禁**：
  1. 静态测试验证新增视觉绘制不触发主线程 `QGraphicsEffect`、无定时器泄露；
  2. 连续切歌、批量完成后 `MiniNowPlayingCard` / 频谱绘制在离屏及缩窄态下渲染稳定、边界无裁剪。

---

### P6 · 音乐/电子书工作台虚拟化重构与二阶段文件拆解（结构优化 + 流畅性）
- **目标**：消灭遗留未虚拟化的 `SimpleCollectionWorkspace` (`QTableWidget`) 及最臃肿的 4 个核心模块，消除长列表卡顿并大幅提升代码可维护性。
- **涉及文件**：
  - 虚拟化改造：[`simple_collection.py`](omnigrab/gui/simple_collection.py)（740 行）、[`music_workspace.py`](omnigrab/gui/music_workspace.py)（1,035 行）、[`ebook_workspace.py`](omnigrab/gui/ebook_workspace.py)（129 行） -> 抽取 `CollectionTableModel` (`QAbstractTableModel`) + `CollectionRowDelegate`（虚拟绘制封面缩略图、格式/无损/VIP 徽章、Hover 才清晰亮起的 Play/Download/Netdisk 按钮，彻底摆脱百行级 `setCellWidget(QPushButton)` 内存开销）。
  - 模块拆解（保持既有 `import` 路径兼容重导出，零破坏老测试）：
    - [`widgets.py`](omnigrab/gui/studio/widgets.py)（2,046 行）-> 拆出 `widgets_overlays.py`（`SlideDrawer` / `ToastBanner` / `DropZoneOverlay` / `ClipboardBar` / `FloatingActionDock`）与 `widgets_dialogs.py`（`StudioConfirmDialog` / `StudioPromptDialog` / `StudioAlertDialog` / `polish_studio_dialog`）；
    - [`page_transfers.py`](omnigrab/gui/studio/page_transfers.py)（1,858 行）-> 拆出 `transfers_subpages.py`（批量批次页与历史归档页）与 `transfers_inspector.py`（右侧响应式详情分栏面板）；
    - [`page_control_center.py`](omnigrab/gui/studio/page_control_center.py)（1,415 行）-> 按 4 个 Tab 拆出独立子构造器模块；
    - [`core/scheduler.py`](omnigrab/core/scheduler.py)（2,619 行）-> 继续解耦任务持久化快照写入器与速率限制策略，控制单文件 `< 1,000` 行。
- **关键验收门禁**：
  1. 音乐/电子书工作台加载 1,000 条结果耗时 `< 100ms`，主线程零千级 `QPushButton` 创建；
  2. 所有 `test_v030*`、`test_v032*`、`test_v036*`、`test_v044*`、`test_studio80_*`、`test_cnhifi_music_provider` 100% 兼容通过。

---

### P7 · 个人站点会话统一框架、音乐↔网盘无损双协同与开放源扩展（资源来源拓展）
- **目标**：把本轮为 CNHiFi 验证成功的“安全会话 + 防风控熔断 + 网盘协同”沉淀为可扩展平台底座，进一步打通**音乐 × 网盘**与**高质量合法开放源**覆盖率。
- **涉及文件**：`omnigrab/core/site_session_base.py`（新）、`cnhifi_account.py`、`zlib_account.py`、`cnhifi_music_provider.py`、`music_workspace.py`、`aggregation_sources.py`、`book_providers.py`、`netdisk_search_store.py`、`netdisk_source_health.py`、`page_discover.py`
- **关键扩展举措**：
  1. **抽取 `SiteAccountSession` 防风控公共框架**：抽象 `zlib_account` 与 `cnhifi_account` 的共通能力（Windows DPAPI 密文库、同源 Cookie 合并边界、串行节流锁 + 抖动、日预算计次、30 分钟异常熔断、可选 `CollectionConnectionManager` 浏览器人工验证兜底），方便后续极简接入个人 NAS / OPDS 私有站 / 其他个人会员音频或资料站点（严格仅用户本人主动填入/登录，不内置任何共享号或反爬绕过）。
  2. **音乐工坊 ↔ 15 大网盘「无损专区联动」（高实用度拓展）**：
     - 音乐工坊新增可选联动来源开关或结果底部“去 15 大网盘搜整轨 FLAC / DSD / WAV 原盘”；
     - 在网盘搜索模块识别出“带 FLAC/APE/DSD/WAV/Hi-Res 标签且命中音乐资源”的结果行，直接提供「用音乐标准命名入队 / 预览曲目并只挑无损音频下载」快捷键；
     - 为 CNHiFi 增强支持：若未来扩展分类/厂牌快览（如 `/hires/` / `/class/` / `/chanpai/` 经受控限速读取）以及网盘内常见压缩格式自动匹配密码本（`cndsd.com` 已自动记入 `PasswordVault`），实现“搜索 → 挑轨/整包 → 自动解压 → 自动标签归档到音乐库”。
  3. **公开合规源进一步丰富与智能排序**：
     - 音频：扩展 **Podcast Index / 推荐播客目录 OPML 导入**，为 `podcast_rss` 增加默认精选公开技术/经典有声书/免费创意共享（CC）播客 RSS 预置包（本地静态精选索引 + 用户可扩展，不硬连第三方隐私）；
     - 电子书：完善 **OPDS 1.2 / 2.0 本地/自建 Calibre-Web / Kavita 私有书库接入测试器**，增补 **Internet Archive & Standard Ebooks 高清封面与卷册排序**；
     - 网盘搜与健康引擎：在 [`netdisk_sources_dialog.py`](omnigrab/gui/studio/netdisk_sources_dialog.py) 增加每个源的「首包延迟 / 近 24h 命中率 / 熔断原因可视健康条」，支持用户导出/分享个人净化源包 `.ognetsrc.json` 并携带来源哈希摘要。
- **关键验收门禁**：
  1. `SiteAccountSession` 完整覆盖 DPAPI 加密、限速间隔、每日阈值、熔断重置及 `NEVER_NAMES` 审计测试；
  2. “音乐搜无损 → 一键网盘无损降维检索 → 挑单曲入队”端到端 Mock 链路全绿；
  3. 严格遵守“仅搜已登录或开放授权来源、不破 CAPTCHA/Turnstile/付费墙”。

---

### P8 · `SniffStudio` 原生沉浸重构与自动化链路打通（功能拓展 + UX 优化）
- **目标**：把媒体嗅探工坊与后处理自动化变成真正“顺手、高可用、视觉统一”的一等工作区，而不是藏在卡片里的旧界面。
- **涉及文件**：[`omnigrab/gui/studio/page_sniff.py`](omnigrab/gui/studio/page_sniff.py)、[`omnigrab/gui/media_capture_dialog.py`](omnigrab/gui/media_capture_dialog.py)、[`omnigrab/core/automation_rules.py`](omnigrab/core/automation_rules.py)、[`omnigrab/gui/studio/automation_dialog.py`](omnigrab/gui/studio/automation_dialog.py)、[`omnigrab/gui/studio/page_transfers.py`](omnigrab/gui/studio/page_transfers.py)
- **关键功能与设计**：
  1. **`SniffStudio` 工作台化**：
     - 在内嵌浏览器左侧/右侧增加可折叠「媒体流嗅探雷达」卡片侧栏：按 `HLS/M3U8` / `MP4 视频` / `无损/音频流` / `大图` 实时分组显示、高亮最大分辨率流、显示预估体积与分片状态；
     - 顶部内置常用工作流书签芯片 + 一键识别网页内嵌入的所有网盘与解压码（直接复用已验证的 `WebScrapePicker` 逻辑）。
  2. **下载异常处理 → 修复向导闭环**：
     - 当 `TransfersPage` 发现网盘缺码、解压需密码、403/过期或需要工坊接管时，在分栏 Inspector 给出**一步到位的上下文修复卡片**（例如支持直接在失败任务上输入解压密码并一键“重新尝试安全解压”，免去删除重下）。
  3. **规则引擎预设拓展**：增设 **Hi-Res 无损音乐预设模板**（自动解压下载到的 `.zip/.7z/.rar`、携带密码本如 `cndsd.com`、提取或整理 `.flac/.wav/.dsf/.cue/.lrc` 并自动扫描进入作品库“音频”分类）。
- **关键验收门禁**：
  1. 模拟嗅探到 M3U8/MP4 流 + 网页网盘分享的完整工作流集成测试通过；
  2. 失败解压任务“原地补填密码 -> 触发重新安全解压 -> 写入库分类”端到端单元测试通过。

---

### P9 · 全局播控体验升华、作品库音画阅读工作台与手机端 2.0（观赏性 + 功能拓展）
- **目标**：让用户下完内容之后，“看图、听歌、读电子书、手机遥控、桌面挂机”都有极致顺滑的完成感。
- **涉及文件**：[`library_lightbox.py`](omnigrab/gui/studio/library_lightbox.py)、[`page_library.py`](omnigrab/gui/studio/page_library.py)、[`mini_pill.py`](omnigrab/gui/studio/mini_pill.py)、[`omnigrab/core/lan_remote.py`](omnigrab/core/lan_remote.py)、[`omnigrab/gui/studio/window.py`](omnigrab/gui/studio/window.py)
- **关键功能**：
  1. **作品库原生音频专辑视图 & 连续播控**：已下载入库的 `.flac/.wav/.mp3` 支持在 `LibraryPage` 按「音乐专辑 / 作者」浏览与点击试听，并与顶部 `MiniNowPlayingCard`、音乐工坊播放器共享唯一底层音频通道，避免多播放器同时出声打架。
  2. **`MiniFloatingPill` 升级为“双模桌面悬浮胶囊”**：
     - 下载忙时显示环形速度波纹 + 当前速度；仅听歌idle 时可切换为精巧的「桌面 Mini 听歌胶囊」（歌名滚动 + 播放/下一首按钮）；
     - 支持靠窗边边缘自动贴靠吸附与鼠标悬停展开最近 3 个任务状态速览卡片。
  3. **`LanRemoteServer` 手机遥控页面 2.0**：前端内联 Web UI 升级现代暗色卡片主题，增补 **CNHiFi / 音乐快捷搜索直达**（在严格安全边界与仅当前机器授权态下展示进度）、传输失败提示与安全只读目录成品（带严格路径白名单与 PIN 鉴权）便捷浏览下载。
  4. **Lightbox 阅读与对比细节打磨**：EPUB/TXT 目录侧栏跳章动画、双图对比缩放同步锁定开关、ESC/Space/方向键连续切图零延迟感预加载下一张邻近图片缓存。
- **关键验收门禁**：
  1. 多播放器互斥与音频设备清理测试通过（切页/关闭主窗无音频残余与野指针）；
  2. `LanRemoteServer` 越权访问、目录穿越、XSS 转义回归全绿；Lightbox 邻近图片预取有严格上限（<= 2 张且异步防主线程阻塞）。

---

### P10 · 入口架构守门、自动化性能回归门禁与集成打包交付（结构收口 + 发布）
- **目标**：把 Studio 9.0 的入口规范、动画零 Relayout 与资源安全约束固化为自动化 CI 守门测试，然后完成便携版 Build 与真实桌面隔离核验。
- **涉及工作**：
  1. **新增架构 & 入口唯一性契约测试**：[`tests/test_studio90_ia_and_motion.py`](tests/test_studio90_ia_and_motion.py)
     - 验证所有关键页面不存在已裁撤的重复顶栏按钮（如 `DiscoverHubPage` 不含 Clash 按钮、`ControlCenterPage` `general` 页不含双主题下拉、`CapturePage` 无冗余底部重复入口等）；
     - 性能回归断言：`NavRail` 折叠期间主 Stack 布局事件计数、1,000+ 行虚拟列表零 `beginResetModel` 与零卡顿、QSS 临时 SVG 无磁盘冗余写、共享 `FrameClock` 闲置 0 活跃订阅。
  2. **全量自检与隔离冒烟**：
     - 全量跑通 `ruff check` 与 `F:\og-studio70-validation312` 全集 `pytest`；
     - 更新版本号（`v0.66.0` ~ `v0.70.0`）与 `docs/` 实测手册；
     - 运行 `--selfcheck`、`--native-probe js`、`build.ps1`（Full + Lite），并以 `--test-profile` 完整冷启动冒烟（验证首页、Discover Music CNHiFi 界面态、Transfer 分栏、Control Center 与干净退出）。
  3. **桌面交付物同步**：生成便携包、校验 `SHA256SUMS.txt`、更新桌面独立测试快捷方式且零污染真实 `%APPDATA%\OmniGrab`。

---

## 四、依赖拓扑与 4 波次推进排期

```mermaid
flowchart LR
    P1["P1 入口去重与单一真相规范"] --> P2["P2 布局减负与顶栏收口"]
    P1 --> P6["P6 集合工作台虚拟化与模块拆分"]
    P1 --> P7["P7 SiteAccount框架与资源拓展"]
    P2 --> P3["P3 Surface2.0与内存SVG美学"]
    P2 --> P4["P4 零Relayout管线与双层切页"]
    P3 --> P5["P5 呼吸微动效与声学视效"]
    P4 --> P5
    P6 --> P8["P8 Sniff原生化与自动化闭环"]
    P7 --> P8
    P5 --> P9["P9 作品库音画/胶囊/手机2.0"]
    P8 --> P9
    P9 --> P10["P10 入口守门测试与打包交付"]
```

- **Wave 1（架构理顺）**：**P1** -> **P2**（优先解决“入口一团乱 + 工具条过密”，让后续一切 UI 与资源扩展长在干净的骨架上）。
- **Wave 2（双轨深度升级）**：
  - Track A（视觉与丝滑引擎）：**P3 → P4 → P5**（材质美学 + 零 Relayout 过渡 + 呼吸微动效）；
  - Track B（底层虚拟化与资源扩容）：**P6**（集合列表虚拟化与大文件拆解）& **P7**（`SiteAccountSession` 基座 + 音乐网盘联动 + 开放源拓展）。
- **Wave 3（工作流融会贯通）**：**P8**（Sniff + 失败自愈 + 自动化闭环）与 **P9**（全局音乐播控 + 胶囊 + Lightbox + 手机遥控 2.0）。
- **Wave 4（守门收口与发布）**：**P10**（入口契约/性能门禁测试 + Full/Lite 打包 + `--test-profile` 实机冒烟）。

---

## 五、给用户与接手开发者的操作提醒

1. **如何使用刚刚接入的 CNHiFi VIP 音乐源（零硬编码凭据）**：
   - 打开 OmniGrab -> 进入左侧 **发现中心 -> 音乐工坊**，点击右上区 **`CNHiFi 账号`** 按钮（或在左侧栏 **`账号与代理` -> 顶部 `CNHiFi 会员…`**）；
   - 输入您本人的手机号与密码点击登录：程序仅在内存完成一次 `POST` 登录并加密保存站方 Cookie 到本机当前 Windows 用户的 DPAPI 密文文件中，不存明文密码；
   - 搜出 Hi-Res 专辑后：**点「播放」**可直接在线试听官方试听音轨，**点「下载」**会先按需读取该专辑页面并展示 **「整包转网盘下载」** 或 **「浏览目录挑单曲下载…」**（同时自动帮您将默认解压码 `cndsd.com` 记入本机密码库）；
   - **重要合规/防风控说明**：内置最小 `2.5s+` 串行间隔、结果缓存、单日 180 次请求保护与 403/429 自动 30 分钟熔断；请勿将其用于高并发批量扫站或共享账号，若触发站方验证提示可稍后手动去网页确认后点“解除冷却保护”。
2. **严守工程红线**：
   - 任何时候绝不可将真实手机号、密码、Session Cookie 写进源码、单元测试夹具、默认配置文件或 Git 提交记录；
   - 严禁对受 Cloudflare Turnstile / CAPTCHA / 付费墙保护的页面做自动化绕过。
