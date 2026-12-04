# v0.18 独立集成与生命周期验收

## 范围与隔离

- 实现计划E1–E8：真实Qt MainWindow、调度循环、worker子进程、真实新平台引擎与loopback HTTP。复用夹具构造器提供字节和metadata，不调用已有test函数冒充端到端。
- 生命周期独立阅读app.py租约／异常限流／crash轮转与mw_tray隐藏winId，补main-10退出证据。
- 使用既有venv-test；临时APPDATA／LOCALAPPDATA／USERPROFILE；父进程和worker均禁止非127.0.0.1网络，不读真实Cookie，不装包。

## 第一阶段：Sites安全与收尾复验

- 新13条网络重定向矩阵＋1200-child释放：**14 passed / 34.14s**。原三条外站直链302→Instagram／Facebook／YouTube现抛PermanentError，目标主机请求均为0；允许的外站链仍实际下载。
- G3 finally drain／close与原匿名IG／资源错误语义矩阵：**7 passed / 7.32s**。
- 不据此声称真实平台兼容性；外部下载器不受控网络路径明确拒绝，本地后处理不受影响。

## E1首次集成反证

- 新测试`tests/test_v018_e2e.py`实际粘贴t.cn，假302→IG，预览后台解析后点击添加。
- 结果：UI直接建立Instagram任务并进入IG引擎；假站404后最终失败“找不到@alice”。**1 failed / 7.77s**，失败在任务平台不能自动切为IG的反证断言。所有请求仍loopback／socket guard，没有真实平台请求。
- 这与父代理本轮明确的“先拒绝跨平台，要求直接粘贴展开URL”冲突。原plan有“预览按目标建任务”，已明确报告冲突，以最新指示为准，交G1修；本代理不跨写输入／路由文件。
- 最终E1应证明用户可完成两步：被拒短链保留明确目标／提示；用户直接粘贴目标后，Instagram任务使用自己的来源、节奏与冷却，不带原短链平台Cookie自动切换。

### E1口径纠正（以上首次失败不是产品漏洞）

- 父代理随后明确纠正了自己的前条指令：原计划UI预览按目标平台建立新spec属于既定功能；跨平台worker拒绝只针对仍持原平台身份／Cookie的旧spec，不应扩大到UI。
- 已立即通知G1停止相关UI修改（本代理没有改输入／路由源码）。首次`platform!=instagram`失败是错误预期，撤销漏洞结论，不以此修改正确产品行为。
- 最终E1按阶段分开：预览只请求t.cn、IG 0请求；用户显式开始后IG任务不带Weibo文件Cookie，受IG自身cooldown；另起真实Weibo worker持t.cn与原Cookie，则在任何IG请求前失败并要求直接粘贴。

## 生命周期只读检查（进行中）

- 单实例：Windows命名mutex在QLocalServer listen前原子获取；pipe不存在而租约仍在时不能再启动；listen失败释放租约；QObject销毁和显式release均幂等关闭。
- 异常：签名为异常类名＋最后栈位置，512项上限；每签名首条完整traceback、窗口一条，重复按QT_REPEAT_S压成计数，锁保护并发。
- crash：启动时>=256KiB轮转成crash.log.1；锁定失败不阻止启动；保持文件句柄供faulthandler。
- tray：隐藏启动先winId创建native顶层窗口再hide，准备验证Windows session消息确实进入自身保存链，不能只断言调用过winId。
- 上述为代码审查，尚不代替本轮独立行为证据。

## E1–E8真实集成首轮收敛

- `tests/v018_e2e_worker.py`是独立子进程引导，只替换外部HTTP transport和人工站点提取器。调度器仍通过stdin真实TaskSpec、stdout事件流启动worker，worker运行生产`run_worker`；niconico/Pinterest使用实际内核提取器与AES-HLS/图片字节。
- E1：最终按纠正后的两层合同，通过Qt预览与错身份worker两阶段；预览以及被IG cooldown挡住的显式任务阶段，IG目标所有path请求总数为0，Weibo文件来源未传入IG任务。
- E2：两链接从输入／预览／开始，到Scheduler两个worker，真实niconico guest＋加密HLS/FFmpeg与Pinterest PinResource，实际输出mp4/jpg，均DONE。
- E3：真实Sites worker请求本机API得到429/Retry-After600，假提取器按实际日志格式进入长等；Scheduler终止等待worker让位，第二网站实际下载DONE，slow仍QUEUED、retries0、proc释放；真实_save_waits与新MainWindow_load_waits后仍保留>500s域名冷却。
- E4：真实旧tasks.json中sites→Pinterest，MainWindow恢复时升格，显式继续后worker下载DONE；旧sites目录文件逐字节不变，新文件在内置平台目录。
- E5：Windows真实CreateFileW独占subscriptions.json，完整窗口启动/打开订阅只读；无重新开始入口，添加拒绝、保存不覆盖；解锁后字节不变。
- E6：Windows真实独占scheduler_state.json，完整窗口启动IG保守>1700s冷却；真实通知“立即继续”按钮可解除；锁定原文件没有删除或改写。
- E7：真实两任务、worker产出后注入一次_finish异常；错误可见“内部错误”、一次自动重试队列仍在，名额释放，同平台下一任务实际下载DONE。首轮组合25秒deadline在竞争时未等到第二完成，单场景16.95s通过；将真实子进程集成deadline统一45s后整组通过，未改生产行为或减弱“第二实际DONE”的断言。
- E8：由MainWindow实际打开SettingsDialog平台tab，Path.open对假Cookie、__import__对两内核设陷阱，均0命中；HTTP计数未增长，网络guard无外部尝试。
- 最新全新进程 **8 passed / 42.67s**（无skip）。

## 独立生命周期验收

- `test_v018_integration_lifecycle.py`五条全新证据 **5 passed / 20.08s**，不是调用父代理已有测试。
- 租约：真实子进程只持命名租约、没有pipe；当前实例不能抢占。终止该测试自己启动的owner后，OS释放租约，当前实例可获得。没有碰真实实例名／真实进程。
- 异常限流：24个实际Python线程同调用点未捕获RuntimeError，真实threading.excepthook只记1条traceback／1次UI；过61s再一次变“重复24次”摘要；不同ValueError仍产生第二条UI。hooks完整恢复。
- crash：Windows独占crash.log.1造成真实轮转失败，启动仍保有faulthandler文件、原证据不丢；解锁、移除hooks、再次安装后完整旧内容进入.1，新日志<1KiB。
- main-10：完整MainWindow挂通知存储，真实_save_long_tasks在短预算等待假BT活动计数，状态栏显示“正在保存BT续传点”；flush后新NoticeBar加载同一文件，unread0且无过期退出提示。本代理可对main-10标独立行为验收，不再仅源码复核。
- 隐藏窗口：独立Windows子进程运行真正`run_gui(start_in_tray=True)`，仅托盘显示与提示用空实现避免污染桌面。真实MainWindow未显示，通过自身native HWND收到WM_QUERYENDSESSION，真实QApplication.commitDataRequest→生产_session_end链保存1条任务与>500s IG冷却；随后正常shutdown。结果文件确认native=true、hidden=true、saved=1，exit0。
- 本轮未发现这些新生命周期实现的生产问题，因此不为制造变更而改源码；锁定轮转的恢复路径已实际覆盖。不同Windows会话/用户与真实系统注销没有执行，消息只发送给测试自己创建的HWND。
- E7强化后全新E1–E8＋生命周期进程：**13 passed / 47.31s**，无skip。Ruff与这组diff检查通过。
- 再加强worker网络审计：任何socket／外部子进程URL拒绝在抛错前立即写入临时审计文件，父进程清理后断言文件不存在。这样被引擎吞掉的拒绝、或长等待worker被调度器杀掉而未走context退出，也不能成为安全测试假通过。

## 强化网络审计后的启动预算修正

- 强化后的E1–E8复跑出现 **1 failed / 7 passed / 259.21s**。完整输出表明E7新增的首finish错误观察默认15s先超时：首worker仍RUNNING、stdout事件／logs为空，直到清理时才触发注入finish；没有网络越权审计命中。同期只读Ruff/git命令也有显著延迟。
- 为这项真实子进程观察同样使用45s预算，保留首错误文本、retries=1、finish_errors=1、proc释放以及下一任务真正DONE/ok1/API一次等断言；没有改生产finish路径。独立重跑 **1 passed / 15.51s**，开启60s faulthandler以便真卡住时保留栈。
- 不将慢启动称为产品逻辑错误；13条47.31s通过与本次失败均留档。最终E1–E8还会针对G3最新mw_input修复快照复验。

## 原78追加三项：data-8／dialogs-8／dialogs-11

- 新增`tests/test_v018_review_remaining_ui.py`，先反证 **5 failed / 4.12s**：通知PermissionError后dirty变False；订阅重复粘贴反馈空白；超限提示不存在的批量导入；重复drop同txt使拒绝行重复；ManualLoginDialog打开设置虽保存720p，真实主窗QUEUED任务spec仍0。
- data-8：NoticeBar仅写成功后清dirty；失败保留dirty并按原写盘间隔启动重试定时器，原文件和存储格式不变。
- dialogs-8：订阅输入接pasted显示新链接／重复反馈；超限提示指向实际“导入 / 导出 → 从txt文件导入”；追加拒绝／未保存原文按原行去重，不反复堆同一文件内容。大文本反馈说文本，避免把注释行数冒称链接数。
- dialogs-11：Manual打开设置有主窗时走其保存后处理hook；MainWindow._open_settings_tab返回bool(ok)，原调用者忽略返回值兼容；仅保存接受后关闭Manual，取消不变；无主窗时保留原fallback。未改父代理正在修的_check／core.cookies账号检查保护。
- 五条修复后 **5 passed / 7.21s**。另加真实Windows持有通知文件使atomic replace失败、解锁后定时器自动落盘，以及Manual取消不改变队列规格两反证，和旧通知／订阅／首次登录矩阵进行中。
- 最终这七条＋旧`test_v017_notices`／`test_subscriptions`／`test_first_login_gate`组合 **101 passed / 108.03s**。Ruff与本组diff检查通过；已把三ID及正式测试路径发G3纳入78 ledger。

## 最终集成源码快照

G3确认以下mw_input/bulk_input为最新稳定版本，包含拒绝tab不占主页、同账号不同页面保留输入、DONE页面不误重试旧URL；E1的既定目标平台规则未改。最后13场景从这个快照启动。

| 文件 | SHA256 |
| --- | --- |
| gui/mw_input.py | 07da38c3474e9d58c76b2708d04decc36e67606521d59296b11fa33f8990c8ea |
| gui/bulk_input.py | 5e3b1776aaf5ef94b1a69c6290d13ef734cde15e23879604a24abb344936c152 |
| core/router.py | 707b60e277a7d5b5ae14ef8e07489630eafb3ff6eaa9b525499ac3255f97419c |
| engines/sites_network.py | a9776c8e8ac4e149914be082ddb813efac0a9ca75a87e8bcbfb727fccd88e3c5 |
| gui/app.py | c926629921767f5f1912e768fb0b78a1cab8544740f52b61003a830fa9595432 |
| gui/mw_tray.py | c699ddec8e0a33fc84639e7d26965ab85627f94e70f67b3e988f768ef2394ce0 |

E7捕获生产on_change发出的首失败快照，精确断言QUEUED／proc已释放／retries1／自动重试一次文案；这样GUI线程即使长暂停跨过重试窗口，也不会因为只读“当前状态”而错过已发生的失败。后续同平台任务仍必须真实下载DONE／ok1／API一次，不降低成功路径要求。worker持久网络拒绝审计保持开启。

最终新进程`test_v018_e2e.py + test_v018_integration_lifecycle.py`：**13 passed / 33.08s**，无skip、无持久网络拒绝审计文件。运行后重新读取以上六文件SHA256，全部与表中启动快照一致。三个追加UI修复矩阵101passed仍有效；最终Ruff与本组git diff --check通过。

本任务交付：E1–E8/worker引导、独立生命周期五场景、原78追加三项七条反证与修复。main-10可按独立实际退出链关闭。没有跑全套、安装依赖、读取真实用户配置／Cookie或连接真实平台；真实Windows注销和真实账号仍不在测试范围。
