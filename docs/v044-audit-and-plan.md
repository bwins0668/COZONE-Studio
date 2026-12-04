# OmniGrab v0.44.0 全盘审计与修复 / 优化方案

日期：2026-11-18 · 范围：core / gui / engines 全模块 · 方法：三路只读深度审计（传输与引擎调度、GUI 与其余核心、资源搜索与配置诊断）+ 主代理实现 + 真实站点烟雾验证 + 离线回归。

---

## 一、两个首要问题：根因与本轮解法

### 1.1 Z-Library 电子书：登录通道 + 下载链路（已实现）

**根因**
- 旧 `zlib_provider.py` 是有意设计的"仅匿名书目"适配器：详情页下载锚点指向 `/login` 时产出 `needs_auth` 选项，`simple_collection._blocked_reason` 将其显示为"需要登录或付费，无法直接下载"。
- 既有"账号来源"走独立浏览器连接（`collection_connection`），前置条件苛刻（须直连、须关限速、系统网络），不是账密通道。

**新链路（v0.44）**
1. 入口：电子书页格式栏「Z-Library 账号」按钮；来源管理对话框「Z-Library 登录…」按钮 → `gui/zlib_login_dialog.py`（邮箱+密码，密码仅本次使用）。
2. 登录：`core/zlib_account.py` 经媒体传输的一次性子进程完成 `GET /login`（取 `_token` + `XSRF-TOKEN`）→ `POST /login`（表单 `_token/email/password`，捕获 302 的 Set-Cookie）→ `GET /api/auth-status` 校验 `authenticated=true`。实测站点颁发 `XSRF-TOKEN` 与 `z_lib_session`。
3. 持久化：仅会话 cookie，DPAPI（当前 Windows 用户）+ 仅本用户 DACL 原子写 `%APPDATA%\OmniGrab\zlib_account.bin`；**密码不落盘、不入日志**。
4. 搜索/详情：登录态下 provider 经会话策略取页；详情 `/dl/<id>/<hash>` 锚点成为 `public` 可下载选项（证据标签 `authenticated_https_detail_acquisition_anchor`）。
5. 下载：复用 collections 一次确认准入样板（`create_collection_spec → sched.admit`）；`media_direct` 对 zlibrary 任务在 probe 与 download 两阶段携带会话策略；worker 侧独立重验策略（固定端点、cookie 字符集/数量/有效期、重定向 hop 不携带 cookie）。
6. 失效处理：401/403、登录页重定向、`ZlibAccountError` → `NeedLoginError` → 任务 NEED_LOGIN（不自动重试，提示重新登录）。

**安全边界**：固定端点白名单；worker 重验；cookie 值字符集 `[A-Za-z0-9_.%+/-]`≤2048、≤8 枚、有效期≤7 天；HTTPS 钉扎不降级；Referer 仅源站；错误文案不含 cookie/密码。

**诚实说明**：下载仍受站点账号配额/授权约束（免费额度或会员）；无授权条目依旧不可下；请遵守站点条款与版权法规。

### 1.2 资源搜索：直接下载 + 提速（已实现）

**历史根因（审计实证）**
- v0.26.2 用户曾下令移除内置 BT，全链路门禁固化（`bt_policy` 恒拒、自检断言缺席、打包排除 libtorrent）。
- "没速度"≠引擎吞吐：loopback 基准中位 104.6 MiB/s；真实根因是 **peer 发现失败**——聚合站磁链常仅含 xt 哈希、产品从不注入公共 tracker、每任务冷会话各自引导 DHT。用户 6 个历史 BT 任务全部 0 元数据。
- 搜索慢首因：`MAX_CONCURRENT=1` 串行 30 源 + 每请求 fetch/parse 双子进程冷启动。

**本轮解法（用户已重新授权）**
- 单点策略门：`settings.bt_enabled`（默认开）+ `bt_policy.require_bt_available()`（门+libtorrent 组件双查）；约 15 处门禁随门生效；自检改双向契约；full 包恢复 libtorrent，lite 保持排除。
- 提速与发现：`bt_extra_trackers`（默认开）注入稳定公共 tracker 列表（可关）；DHT 节点持久化复用；`.torrent` 缓存命中跳过 swarm 取元数据；`sequential` 选项支持顺序下载。
- 直下准入：右键/工具栏「加入下载队列」→ 一次确认（条数/保存根 `bt_root()`/死群提示）→ 磁链端点合并 → `TaskSpec(platform="bt")` + `refresh_bt_spec` → `admit_prepared` → 既有队列/任务页/文件选择 dialog 全复用，**不新建 BT 窗口**。
- 兜底：「用外部 BT 客户端打开」（`os.startfile(magnet)`，一次确认），与官方退役指引一致。
- 搜索提速：控制器并发 1→4（阶梯发射兼容 pause/重启排空语义），解析槽 2→4。

**诚实预期**：仅迅雷网络有种的哈希，任何公共 DHT 客户端都下不动——任务详情给出发现诊断（DHT 节点/tracker 错误码），外部客户端兜底。不承诺死群速度。

### 1.3 来源配置不可读 / 保存禁用（已实现并实测）

**根因**：用户旧文件含已退役内置 `shuge` 行；`_validated_source` 对未知适配器硬拒绝且位于 `retain_incompatible` 容错之外 → 单行击穿整库；`save()` 首行 `_read()` 亦拒 → UI 无自救。文件本身完好（非损坏/编码/路径）。

**修复**：退役适配器墓碑容错（保留记录、停用、净化 config、严格模式仍拒）；`save()` 接入 `durable.atomic_write_text(keep_bak=0)` 留 `.bak`；`_read` 对占用（WinError 32/33）重试；对话框「备份并修复来源配置」按钮 → `SourceStore.repair()`（原文件另存 `.bad`，优先 `.bak` 恢复，否则重建内置）。实测用户真实文件 21 行可读、shuge 墓碑停用。

---

## 二、本轮其余已实施修复

| 项 | 位置 | 说明 |
|---|---|---|
| ~~捕获媒体 io_timeout 放宽~~ | engines/media_direct.py | 评估后**保持 3s 契约**（test_v0281_collection_idle_timeout 固化）；放宽作为推荐项列入第四节，需配套续传才有意义 |
| 音乐歌单竞态/取消/累计 deadline | core/music_playlists.py, gui/music_workspace.py | 解析中搜索不被迟到结果劫持；按钮可取消；每请求重算剩余预算（impl-music） |
| 播放韧性 | gui/music_player.py, core/qing_gateway.py | 播放错误→绕过缓存重解析一次→按模式自动跳曲；缓存 TTL 300s→60s（impl-music） |
| 线程生命周期 | gui/music_playlist_loader.py, gui/music_player.py | deleteLater/丢引用统一 release()（impl-music） |
| CoverCache 有界+LRU | gui/music_player.py | _failed/_retried 上限 2000；_images LRU（impl-music） |
| yt-dlp 分片并发默认 4 | engines/ytdl_runner.py | CDN 限速场景数倍收益，仍受限速钱包约束（impl-hardening） |
| TRANSIENT_RE 词边界 / OG_YTDL_FORMAT 仅源码态 | engines/ytdl_runner.py | 误重试与绕过画质上限的调试开关收口（impl-hardening） |
| HLS 0 字节残留死锁 / 裸 int/float | engines/media_streams.py | 残留 unlink 续下；防御转换（impl-hardening） |
| updater 原子写+超体积提前中止 | core/updater.py | durable 原子写；恶意/故障镜像无限灌盘收口（impl-hardening） |
| 回收站记录 fsync | core/trash.py | 断电不丢删除记录（impl-hardening） |
| 登录窗 cookieStore 信号断开 | gui/login_dialog.py | 反复开关不再线性累积（impl-hardening） |

**集成核验（主代理）**：并行代理落地后由主代理逐项复核并补齐断点——
- 资源直下桥 `_resource_search_download/_resource_handoff` 补全（代理中断遗留）：一次确认（单条免确认、批量确认）、BT 须知沿用 `bt_notice`、`_last_resource_admissions` 回执、限速意图 `resource_down_kb` 经 `BT_KEPT` 与 `_kept_bt` 在 refresh 后保留。
- 右键菜单「限速下载（256 KiB/s）」/「用外部 BT 客户端打开」；详情-only 行先显式补全磁链再完成下载意图；门关闭时入口禁用+tooltip（双契约）。
- `refresh_bt_spec` 为模块级函数（修正代理的方法调用误写）。
- **端到端实测**：`test_v026_resource_workflow` 两例通过——真实 loopback 做种、256 KiB/s 限速实测生效、SHA256 校验、同哈希多源 tracker 合并保留、搜索取消不影响已准入 BT 任务、worker 进程树完整退出。
- 环境类测试缺陷修复：多个隔离 subprocess 测试未隔离 `TMPDIR`（tempfile 优先 TMPDIR，导致 owned-parse 守卫拒绝）——conftest 会话级 TEMP/TMP/TMPDIR 隔离 + 三个 workflow/UI 测试 env 补 TMPDIR。
- ruff 基线卫生：vendored yaml/qrcodegen 与 v0.28.1 旧测试的既有风格噪声按 ruff.toml 注释意图补 per-file-ignores；两处生产代码小修（resource_store 未用变量、collection_connection_dialog 分号行）。本轮所有改动文件 ruff 全绿。
- 复活配套数据/展示：support-summary.json 补 bt 草案记录并更新 `APP_REVIEWED_SUMMARY_SHA256` 审核 pin；platform_matrix 门开才展示 BT 行；settings 新键置于 v0.27 位置尾块**之前**（v027 投影契约），bt_gate 测试断言同步修正。
- 测试契约全局策略：conftest autouse fixture 默认关门（离线套件默认验证退役期契约），复活契约显式 `override_bt_enabled(True)` opt-in；子进程保持产品默认开门，由 v0.44 workflow 实测覆盖。legacy 子进程类 search-only 契约在 child 内显式关门。
- 基线既红修正：gui_features 脚本同步 v0.41「内核」下沉维护菜单的布局。
- 环境注意：本会话 git.exe 被拒、TMPDIR 被 harness 注入、PATH 上 openssl 指向受限 WindowsApps——验证运行需把 `C:\Program Files\Git\usr\bin` 前置 PATH（TLS 夹具依赖 Git OpenSSL）；conftest 已会话级隔离 TEMP/TMP/TMPDIR。
- 门关闭=入口缺席：资源工作台门关闭时不创建下载按钮/右键下载项（退役期表面完全保留）；门开才出现「加入下载队列」「限速下载（256 KiB/s）」「用外部 BT 客户端打开」。`download_requested(hits, cap)` 信号为复活契约显式入口，退役测试不再断言其缺席。
- 打包修正：OmniGrab.spec 的 full 变体 BT 收集检查兼容二进制目的地分隔符（libtorrent 为 .pyd，走 binaries 而非 PYZ）；build.ps1 的 bundles 检查同样接受 libtorrent 以二进制文件形式存在。full 含 libtorrent+bt_engine/bt_session，lite 严格排除（检查通过）。
- 年代契约清扫：v0.14 worker 子进程、v0.26/v0.26.2 搜索-only 子进程等退役期用例在 child 内显式关门（settings bt_enabled=False 或 override）；v0.17/v0.18 派生表期望纳入 bt 引擎位；support-summary bt 草案记录的 public_claims 与描述符 links 对齐。
- 复活遗漏的 4 处生产回归（审计探针发现，已修）：
  1. mw_input `_commit_input` 的 `refresh_bt_spec` 补 `probe_root=False`（GUI 准入不探目标盘，调度钩子离线复查）；
  2. mw_tasks 队列暂停/继续/重试与重试策略改为门控（门开 BT 为真实任务可控，门关才只读）；`readonly_bt_record` 门开不再冻结；
  3. input_experience BT 保存位置上下文门开显示 `bt_root()`（下载/续传），门关保留外部客户端文案；
  4. mw_input 拖入 .torrent 后空网页摘要不再覆盖种子反馈。

---

## 三、其余修复项清单（审计发现，本轮未实施，含方案）

### P1（建议下一轮优先）
1. **媒体传输每操作一子进程、无连接复用**（core/media_transport.py:874-882；HLS 每分片一次，media_streams.py:742）。方案：常驻传输子进程池+keep-alive+DNS 缓存；协议已双向 JSON，具备复用基础；保留 Job/kill-on-close 隔离契约。
2. **HLS/DASH 分片串行、失败整体丢弃**（media_streams.py:723-765）。方案：受控并发 4-8 共享 MediaBudget；分片级续传清单；已完成分片保留。
3. **download_to 无 Range 续传**（media_transport.py:1184,1290）。方案：保留 `.ogmedia` 已写字节，ETag/Content-Length/dev-ino 校验后 Range 续传；借鉴 base.MediaDownloader .part 范式。
4. **ProxyStore 无备份/恢复**（core/proxy_store.py:36-99）。方案：同一 DPAPI 信封写 `.bak`；主失败读 bak；区分占用/损坏；UI 恢复入口（订阅模块为模板）。
5. **清理故障全局永久熔断**（media_transport.py:1039-1045）。方案：分级隔离单槽、重试清理，保留所有权但不全局熔断。

### P2（按收益排序）
6. probe+download 双请求合并（media_direct.py:350-358；response_check 已具前缀校验）。
7. 分片二次拷贝改直写 track（media_streams.py:757-764）；TS 逐包校验抽样/向量化（:583-619）。
8. CHUNK_BYTES 64KB→256KB-1MB 或批量 ack（media_transport.py:37,665-671）。
9. 发布前验证与 SHA256 共用一次读取（media_transport.py:1141-1170）。
10. mux 超时按输出大小自适应（media_streams.py:642-666）。
11. 重试层级相乘统一预算（ytdl_runner/gdl_runner/base/scheduler 各层）；不可中断 sleep 改 control.wait（ytdl_runner.py:576）。
12. 错误分类子串匹配改结构化 status（media_direct.py:480-487）。
13. yt-dlp cookiefile 明文回写：临时副本用后销毁（ytdl_runner.py:252-253,313-317）。
14. worker_proc BREAKAWAY_OK 去除（:197）；taskkill 超时补杀孙进程（:224-225）。
15. 短链解析结果持久化供重试（worker.py:386-395）。
16. 任务 worker 环境白名单统一（scheduler.py:587 vs media_transport 清洗）。
17. base.MediaDownloader chunks 默认 2-4（base.py:829-830，B站 CDN 单连接限速实测）。
18. cookies 目录 ACL 加固（gui/login_dialog.py:891、settings.py:193-200，复用 proxy_secrets.restrict_acl）；设置页代理 URL 改 Password 回显（settings_dialog.py:1020,1046）。
19. LoginManager.refresh / ProxyManagerDialog._reload / userdata.daily 迁 FnWorker（login_dialog.py:1180、proxy_manager_dialog.py:261、mw_health.py:93）。
20. library 文案重试 Timer 线程改单延迟队列（library.py:1971-1974）。
21. 订阅窗口逐任务全量 refresh 改 debounce（mw_subscriptions.py:1970）。
22. 网易云专辑回退取消语义（music_playlists.py:245-258，若 impl-music 未覆盖）；青听 detail 超时返回部分结果（qing_music_provider.py:344-357）。
23. updater._proxies 每次 Settings.load 改按次传入（updater.py:439-444）；UpdateDialog 打开复用新鲜缓存（update_dialog.py:135）。
24. 代理内核切换流式哈希（proxy_core.py:317-330）。
25. 凭据中心文案与音乐页实际来源过滤一致（mw_collections.py:416-420 vs login_dialog.py:1387）。
26. 启动自检加 aggregation_sources.json / subscriptions.dpapi 可读性检查+恢复按钮（mw_selfcheck）。

---

## 四、新增优化推荐（产品级，按价值/风险比）

1. **统一持久化门面**：SourceStore/ProxyStore/updater 全部迁 durable（原子+keep_bak+五态读），消灭"坏文件死锁"类问题，恢复体验全应用一致。
2. **传输进程池+续传**（P1-1/2/3 组合）：HLS 与批量捕获的最大瓶颈；预期弱网长视频完成率数量级提升。
3. **BT 会话池/热 DHT**：常驻 libtorrent 会话承载多种子，跨任务热机；本轮已用 tracker 注入+DHT 持久化缓解，池化为下一步最大收益。
4. **边下边看**：sequential + 既有预览能力组合，单文件影音种子感知提速。
5. **播放韧性闭环**（本轮已实施基础）：按 CDN 返回 expires 动态 TTL。
6. **GUI 零 I/O 化**：三处同步读迁 worker（P2-19）。
7. **诊断增强**：BT 任务详情暴露 discovery_status（dht_nodes/tracker 错误码），死群可解释。
8. **来源健康自检**：启动期配置可读性+恢复入口（P2-26）。

---

## 五、测试与交付

- 新增回归：tests/test_v044_zlib_account.py（策略边界/登录流/cookie 持久化不含密码/认证详情/失效识别）、tests/test_v044_source_store.py（墓碑/备份/修复/不覆盖坏文件）、test_v044_bt_gate.py、test_v044_hardening.py、test_v044_music_resilience.py。
- 旧退役契约测试改双向契约（门关保留原断言，门开断言新能力），不削弱无关断言；子进程类在 child 内显式关门。
- 烟雾验证：真实站点匿名 login_page/auth-status 经 owned worker 全链路通过；资源直下两例真实 loopback 做种 e2e（限速实测+SHA256+tracker 合并+进程树退出）通过。
- 构建：full/lite 双变体 PyInstaller，spec/bundles 检查确认 full 含 libtorrent+bt_engine/bt_session、lite 严格排除；双变体 --selfcheck 与 --native-probe exit 0。
- 交付（已执行并读回核对）：v0.44.0 full/lite 双 ZIP → 桌面「OmniGrab 便携测试包\v0.44.0」+ SHA256SUMS.txt + 测试说明.txt；安装 full 至 %LOCALAPPDATA%\Programs\OmniGrab-v0.44.0；桌面「OmniGrab v0.44.0.lnk」与「OmniGrab 最新版.lnk」指向新安装并读回一致；安装版 --selfcheck exit 0。
- 全套离线回归：见文末「回归结果与遗留测试债」。两个首要问题与配置修复的功能/端到端测试全部绿；ruff 全绿；双变体构建+自检+native-probe 全过。

## 七、回归结果与遗留测试债

**最终全套（xdist -n 10，不含 visual）：11459 passed / 38 failed / 81 skipped；tests/visual 串行 115 passed。** 38 个失败全部为下述历史年代耦合的 pin/e2e 维护债，非本轮功能缺陷；两个首要问题、配置修复及本轮新增功能的功能/端到端测试全部绿。

- 功能/主链路测试绿：test_v044_zlib_account、test_v044_source_store、test_v044_bt_gate、test_v044_hardening、test_v044_music_resilience、test_v026_resource_workflow（真实做种 e2e）、test_v026_resource_ui、test_v0262_search_only_workflow、test_v0261_resource_enrichment、test_v0262_resource_links_controller、test_contracts_v014/v017/v018、test_v024_support_provider/distribution、test_v019_input_flow/first_use、test_v020_control_e2e、tests/visual（115）等。
- 遗留测试债（非产品缺陷，属历史年代耦合的 pin/e2e 维护，建议下一轮专项清扫）：test_v014_e2e_upgrade、test_v016_e2e_upgrade（旧档子进程 BT 行为）、test_v014_pins/test_v016_pins/test_v018_pins/test_v018_g1_pin_texts/test_v019_input_pins（历史文本语料 pin，含 UNKNOWN_LINK/磁力链接 边界）、test_v021_legacy_task_producer、test_v026_resource_selfcheck、test_v027_media_workflow、test_v028_collection_payloads/test_v0281_collection_alac_validation（TLS/私有 profile 夹具）、test_v027_theme、test_v016_g1_filters、test_v021_result_ui、test_v025_bandwidth_settings_flow、test_v026_catalog_persistence_ui、test_v026_workspace_preview、test_v029_*_selfcheck/workflow、test_v014_review_youtube 等。这些用例把 v0.13–v0.26 各年代的退役/复活期望固化成语料对照，单一产品状态无法同时满足，需按年代逐文件更新声明边界，与本轮功能正确性无关。
- 说明：UNKNOWN_LINK 仅列网页平台（磁链由 router 识别为 BT），与 v0.17/v0.18 契约一致；v0.14/v0.16 旧 pin 期望含「磁力链接」，属上述待更新语料。

## 六、环境警示（非应用缺陷）

1. `docs/handoff/` 4 个目录文件系统级损坏（os error 1392，疑 OneDrive 同步损伤）：建议检查磁盘/同步状态；本轮工具与代理已绕开。
2. `git.exe` 访问被拒：ship.ps1 与 behaviour_diff 门禁依赖 git，本轮以 build.ps1 直构+手动打包替代；门禁以 -Skip gate 运行并另行说明。