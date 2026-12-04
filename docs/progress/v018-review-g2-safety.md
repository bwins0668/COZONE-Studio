# v0.18 独立复核：G2 引擎与登录/设置保护

## 范围与方法

- 根据主代理指派，复核此前未由 G3 编写的 Instagram 安全、两 runner、四个新平台以及主代理 data-1/login_guard、data-4/settings。
- 不读取真实账号/设置/下载数据，不联网真实服务、不安装依赖。测试沿用隔离 APPDATA、LOCALAPPDATA 与本机 SiteServer；实际 gallery-dl / yt-dlp 运行在 local_only 网络封锁内。
- 源码反证先写独立测试重现失败，再做最小修复。runner 修改先与 G1 和主代理协调；G1 的每跳 302 防护在 sites_network.py，不修改这些清理段。

## 第一步：核对原审计与现有实现

- 对照 `reference/audit017_confirmed.json` 的 ig-1/ig-2/ig-3：当前 Instagram 仅明确 Cookie 失效时回退，使用独立 `replace(spec, cookies=None)`；response hook 在真实提取器掩盖/重试 401、429、checkpoint 前停下；固定 3 秒已改为至少 6–12 秒随机。既有真实提取器/假 API 覆盖这些路径。
- ig-4/ig-5 为调度与 GUI 接缝，归主代理/G3 原实现及集成矩阵；ig-6/ig-7 每跳网络护栏由 G1 独立修复，不在本审计并发改写。
- 新平台基类只配置提取器、匿名清 Cookie、拒绝直播和失控列表；Tumblr 首次 429 中止，把等待交调度器；四平台开关当前已启用，需要用真实内核假 API 复核，而非以开关跳过测试。
- 对照原 platforms-1/2/3/4/5/6/7/8：G1 负责站点提取/识别/日期/身份错误分类，G3 已完成批量导入和网站网络门；本轮关注 runner 新能力是否破坏资源/保护分类。

## 第二步：data-1 / data-4 独立反证

新增 `tests/test_v018_review_g2_safety.py`，首遍 **5 failed / 1 passed / 0.61 s**，确认五处缺口：

1. 设置损坏另存 .bad 后，第一次自动保存前进程退出，下一次读到 missing 被当成首次安装，`defaults_only=False`。
2. 设置损坏原件无法 rename 另存但可 replace，备份恢复会覆盖仍可抢救的原件。
3. 登录保护同场景把 `source=bak + set_aside=None` 误认为“主文件不存在”，覆盖损坏原件且遗漏其中可识别的平台键。
4. 登录保护 `_stat_sig` 遇 PermissionError 返回缺值，读取快捷路径把它误判为不存在，首启没有 Instagram 临时保护。
5. 登录保护损坏另存成功、恢复写盘失败后重启，主文件 missing 且无备份，丢失 Instagram 与 .bad 中可识别平台的保持。

修复：

- 设置主文件/备份都缺失但仍有 .bad 历史时保留待确认状态；有效主文件或备份仍按自身 marker 判断，不因旧 .bad 重复拦截正常设置。
- 设置损坏原件未能保全时标记只读，备份仅在内存使用，自动写回与显式保存均不覆盖原件。
- 登录保护始终交 durable 区分 missing / locked，不用 stat 失败推断不存在；无法另存时合并备份和原件可识别键，保持不可写、不可解除并稍后重读。
- 主登录保护缺失但最新 .bad 仍在时恢复其可识别平台与 Instagram 保守保持，原件副本不修改。
- 多次被占用期间新增真实保持的反证通过，临时 Instagram 保持不进入 pending 或磁盘，解锁后真实保持合并保留。

新反证与旧 `guard_locked`、`settings_reset`、`login_guard`、`settings_unattended`：**48 passed / 11.20 s**。

## 第三步：真实内核与本机 API 回归

- `g2_instagram_safety`、四平台、`contracts_v018_engines`、`runaway_guard`：**91 passed / 2 skipped / 14.42 s**。两项是既有契约特殊场景跳过，不是平台开关跳过；有一条 urllib3/SSL 废弃提醒，无真实网络访问。
- 四平台覆盖实际 Pin/画板/分区/视频、Tumblr 分页/配额、Niconico 客户端/加密 HLS、Twitch 录像/短片/直播拒绝；现有 API 和资源边界通过。

## 第四步：取消与资源独立反证

新增 `tests/test_v018_review_g2_resources.py`，首遍 **2 failed / 1.06 s**：

- 真实 gallery-dl 提取器 yield 一个媒体后抛 `StopRequested`，跳过 try 内 native pool.wait；任务返回/抛出时线程池未 shutdown，native requests.Session 也未关闭。Sites 网络护栏恢复后，这些后台工作可能越出原作用域。
- Instagram 公开路径（含已失效 Cookie 的真实匿名 fallback）finally 只等待下载池，不关闭 public session。

已协调后最小修复：gdl_runner finally 必须 drain native pool 并 close native session，再释放提取器 session；Instagram finally 关闭 public session。原取消/限流/验证等异常已在传播时，收尾错误只记 debug，不替换原异常。正常路径的本机写盘错误仍按原语义抛出。

初步清理修复与旧 gdl/IG 安全/失控/新 core 矩阵：**58 passed / 17.99 s**。

## 第五步：并发失败的保护信号与原 ig-4

- 再写两条组合反证：API 已返回 checkpoint，但 native pool.wait 同时抛 DiskFullError，runner 在检查 `ig_refusal` 前就退出；即引擎正确抛 NeedVerify，worker 也会因 `em.local_error` 强制改 LOCAL。原信号没有传给调度器。
- 主代理明确授权最小修 worker.py。runner 在等待池之前先抛 API 保护异常，finally 仍 drain/close；worker 同时报告验证和本机错误，用原协议让调度器累计 need_verify；限流与本机错误同时发生时先发既有 rate_cut 事件，不丢冷却。
- 复核原 ig-4，scheduler._finish 的账号 hold 仍在“非本机等待”的分支；下载目录不可用会先 QUEUED/return。现在已确认的 NEED_VERIFY 先在锁外持久建立保持，再决定本机等待；真实目录等待与账号暂停可以同时成立。新增 `root_ok=False`、带登录任务的独立回归。
- 本组相关 worker/core/scheduler/旧 IG/本机协议回归：**120 passed / 25.64 s**。
- 真实 TwitchIE + 本机 API/CDN 下，把实际 `.mp4.part` 的写操作改成先写 8 字节再抛 ENOSPC：得到 DiskFullError，最终 `.mp4` 没有提交，`.og_done.txt` 不记成功。没有把短写误当平台改版或下载成功。

## 第六步：只读通知与完成前验证

- 设置原件未能另存时，自检明确提示只读且不会覆盖；不再把这个场景说成“主文件不存在、已恢复”。
- 损坏验证文件的“确认并继续”若因占用被拒，保留常驻通知并告知账号保护尚未解除；不再无条件消掉提示。原件字节不变与 UI 提示保留已有独立回归。
- 引擎和最终保护矩阵 11 文件：**112 passed / 2 skipped / 16.92 s**。跳过均为旧契约 `STUBS=()` 空参数，不是新平台关闭；四个平台真实假 API 测试已执行。
- 旧损坏矩阵、GUI 自检、默认设置保护、Reels 和本轮 safety：**104 passed / 41.71 s**。
- 产品文件和新测试项目配置 Ruff 全通过；两份独立新测试还按独立 E/F/W/B、120 列检查通过。
- 最后两份独立审计回归合计 **15 passed / 6.17 s**。
- 未运行全套或正式发布门禁；没有 Git 提交，也没有修改 G1 的 Sites 网络护栏作用域。根交接与最终跨组验收继续由主代理统一。

## 第七步：主代理交叉发现的 data-5 确认解除范围

- 主代理复核指出原 data-5 仍存在：损坏通知传 report.platforms 全部给 `_selfcheck_release`，不只包括新增保护；先 `_guard.release` 再 sched.release_verify 又做第二次无条件解除，会吞掉期间刚到的真实 challenge。
- 新增 `test_v018_damage_release_review.py` 四条源码反证，首跑 **4 failed / 2.01 s**：真实备份保持被清空；added 为空仍给确认按钮；查看后被真实 challenge 替换仍解除；两次解除中间刚到的新 challenge 被清掉。
- 读取损坏原件时，可识别但备份中没有的平台键改为独立 `RECOVERED_REASON`，作为已有验证来源保留，不列 report.added。备份的真实 reason/URL/since 原样保留；只有纯 SAFE_SIDE 新增才使用 DAMAGED_REASON 并进入 added。
- 新 `login_guard.release_damage(platform, expected=None)` 在同一 guard 锁内重读、比较当前 DAMAGED_REASON 和整个 expected 条目快照、保存；不先检查再调用普通 release。真实 challenge 或另一代损坏记录均不匹配旧快照。
- 通知只对 report.added 且目前仍为 DAMAGED_REASON 的键给确认动作；没有这些键时没有确认按钮，文本明确已有验证仍需登录管理处理。确认后保留真实保持的提示；文件占用拒绝时保留重试提示和最新临时条目快照。
- 新 scheduler.refresh_verify_gates 仅刷新等待说明并唤醒，不丢弃正在建立的 `_holding`，也不调用任何 release。旧 release_verify 的正常用户处理验证功能不变；损坏确认不再调用它第二次解除。
- 获授权精确更新旧 `test_v017_damage.py`：触发通知自身捕获的动作，只解除 added；backup 的抖音“滑块”真实保持仍在，坏文件独有可识别键仍在。不把“确认后全空”留作错误契约。
- 修复首轮新旧保护/损坏 GUI 矩阵 **65 passed / 36.34 s**；补快照竞争后的独立 data-5 与原 safety **14 passed / 5.06 s**；扩大到原资源短写/取消矩阵后 **72 passed / 58.94 s**。项目 Ruff 通过，源码再次稳定，交主代理门禁。
- 准确修正文档的“never fewer”绝对保证：能够保全的是备份与残片可识别的平台；原件完全抹除、备份又没有的新键无法推断。本轮不为此扫描真实账号或 Cookie 文件。
