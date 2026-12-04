# v0.18 整体门禁首轮失败复核：G3

## 来源、授权与隔离

主代理功能阶段首轮为32 failed、6034 passed、62 skipped、6 xfailed／550.59s，完整日志 `C:/Users/lvgua/AppData/Local/Temp/og/v018-functional-suite-1.log`。本组仅接下列7个旧失败、1200children资源压力与UTF8 reader warning；没有重跑全套，没有使用真实账号/平台/用户数据，没有改冻结路由表或格式大表。主代理后续明确授权 `mw_safety.py`、`mw_subscriptions.py` 的实际通知竞争修复，已告知G2避免同时写。

## 七个旧失败逐项判定

| 原节点 | 判定与精确处理 | 保护边界 |
| --- | --- | --- |
| contracts_v017_gui::stub_dropped_files | 合法能力新增：可接.url/.webloc，旧拒绝提示仍写仅torrent/TXT/CSV。仅迁移该中文精确断言；小文件内容、torrent派发、bulk大文件与空列表断言保留。 | 未改C8接口或冻结格式；不是任意接受未知文件。 |
| v016_e2e_safety::a3 | breaker的40条是异步计数旧文案；已按gates-3新设计精确迁移为“这批（links.txt）的后续链接已暂停”。 | 后续真实登录、只重试3个匿名拒绝任务、不重试已删除项、bulk hold释放、无匿名后续请求的全部原断言保留并通过。 |
| v016_e2e_safety::a5 | 夹具把所有平台sleep设0以加速其它场景；v0.18会把显式非默认参数的平台保留可见，故全平台出现是预期。该测试改为用Settings().sleep默认值启动，继续严格验mine-only。 | 不放宽为“允许任意行”；show-all所有行总数、其它窗口过滤、每日probe不Instagram的原断言全部保留并通过。 |
| subscriptions::auto_batch_notice_counts_failures... | **实际产品竞争**，不是旧语义：最后总结曾有“查看失败”按钮，150ms迟到login coalescer覆盖为登录按钮。见下节正式反证与产品修复。 | 原总结文字/计数/按钮/失败过滤/托盘路由/部分成功记录全部原断言保留并通过。 |
| listing_gaps::IG cookie_login_failure... | v0.18安全语义：只有明确登录失效才可无Cookie匿名fallback；普通OSError不能把账号视作已失效并发第二批匿名请求。首分支NeedLogin后匿名9文件保持；次分支精确要求TransientError("OSError: x")且没有新Downloader。 | 不吞异常，不把普通错误报need_login，不恢复带Cookie匿名fallback。真实API安全矩阵同跑。 |
| v017_g3_core::held_guard... | 旧断言被占用时空保护。现要求临时IG LOCKED_REASON、is_locked、无damage_report、原文件字节不变、无.bad且临时项不在_pending；解锁重新读取后仅douyin真实hold。 | 第一次追加断言误把None当dict报TypeError，改为_pending or {}；这不是产品失败。临时保护不落盘。 |
| v017_g3_core::damaged_guard... | raw坏文件还识别出tiktok键，它是RECOVERED_REASON真实待验证保持；只有防损坏新增IG属于added/DAMAGED_REASON。精确改added=[instagram]并追加两种reason断言。 | 保留platforms两项、aside原件存在和重建文件两项；不能用损坏确认按钮解除tiktok。 |

## 自动订阅总结动作竞争：独立失败到修复

1. 真实MainWindow／调度暂停／两条合成Threads订阅，第一条NEED_LOGIN、第二条DONE，先观察最终summary与“查看失败”；等待NOTICE_DELAY_MS+100后观察同一结果。
2. 新正式 `tests/test_v018_auto_batch_notice_review.py` 首次误用默认manual更新夹具，没有形成auto batch，失败不作为产品反证；更正auto=True后 **1 failed、1 passed／2.24s**，实际summary被“1个Threads任务需要登录”取代。
3. `_check_auto_batch` 在报告与settle前调用安全mixin内部hook，给该次登录结果记瞬时完整签名：status、ended、error_kind、error_reason、message。`_login_notice` 仅在全部等待项都与自动批次已报告签名一致且当前并非saved-login时，停止重复UI发布；仍保留_safety.seen与全部等待任务，登录保存后仍能重试。
4. 新手动任务或同任务的新结果签名不同，继续正常提示；登录已保存的通知走原路径。需要验证不属于LOGIN_KINDS，guard、scheduler验证通知与“处理验证”完全保留。
5. 正式三例分别断言：迟到timer后summary按钮与气泡不被重复替换且可打开正确失败订阅；之后新手动NEED_LOGIN仍有登录动作；同已报告任务出现新的真实challenge经scheduler._finish产生Threads hold、验证notice及处理验证动作。第三例初版误向内部接口传str而非ErrorKind导致夹具AttributeError，改Enum后通过，不修改产品接口吞错。
6. 没有新增持久格式：签名仅为TaskState实例临时属性，to_dict使用显式字段，不序列化此值；没有改Settings/guard/subscription JSON、SQLite列或冻结接口。

## 1200 children：句柄来源与真实worker压力

原测试session计数≤2、最后空、真实API1200次全部通过，但共享全套worker句柄3389→4607，超原300上限。没有扩大阈值。

### 逐步诊断

- 原测试独立正常GC运行 **1 passed／4.38s**；同一测试在启动时gc.disable()后稳定 **1 failed／4.00s**，句柄214→1464。
- conftest在QApplication存在时故意禁用项内循环GC，防止PySide对象在工作线程被回收；此策略未修改。真实下载worker独立、无Qt、正常GC。
- 在闭会话第300／600／900／1200次记录对象和句柄：实际threads始终2–3，socket对象2；RLock分别317／617／917／1217，已close Session分别301／601／901／1201。结束前句柄1443，手动诊断gc.collect后240，Session/RLock回基线；这次collect仅审计诊断，不加进生产。
- gc.get_referrers看到每个Child extractor的config和config_accumulate是绑定自身的方法，直接自循环；锁属于Session的CookieJar。gallery-dl原生 `job.py:54–55` 赋值 `extr.config=extr._config_shared` 与config_accumulate，循环并非我们的包装器引入。此例platform=x、guard=False，Child vars无request_guard。服务器线程/socket不增长，因此不改SiteServer，也不拆第三方配置绑定。

### 正式压力修正

- 原节点名保留，父测试启动隔离新Python子进程，执行同样1200真实gallery-dl Queue children／真实loopback HTTP与已有文件skip。子进程显式断言GC enabled且无PySide6.QtWidgets；child_env隔离profile，UTF8输出，60秒有界。
- **仍使用原Windows峰值句柄增量≤300**；仍要求API1200、skip1200、session峰≤2且最终空。
- 新增真实资源证据：调用真正requests.Session.close后逐adapter验证poolmanager.pools已清空；WeakSet跟踪实际socket对象，开放fd峰≤8，防止仅“active集合删除”掩盖未关连接。父进程重读子进程JSON数值再次断言。
- 修后隔离压力 **1 passed／5.12s**；随后117项真实Qt在先的同进程矩阵再次包含它通过，证明不受父测试Qt/GC策略污染。不是在生产每child强制GC，也不是把资源峰限加大。

## UTF8子进程日志warning

`test_v018_review_g2_safety` 两处subprocess原用text=True但父系统默认cp932，而子进程-X utf8会输出UTF8中文日志，readerthread可能UnicodeDecodeError。两处均显式 `encoding="utf-8"`，保留capture_output与15秒timeout，不静默忽略warning。

## 验证与交接

- 第一次精确迁移组合：13 passed、1夹具TypeError／7.39s；修夹具后并入下列完整本组矩阵。
- 通知修复后新2例＋原订阅失败＋guard占用＋隔离1200：**5 passed／7.21s**。
- 扩大7文件首轮：113 passed、1夹具Enum误用失败／22.44s；没有隐去这次失败。
- 最终10来源定向：**117 passed／27.57s**。含本组全部旧失败节点、整个subscriptions／listing_gaps／v017_g3_core／独立guard/settings安全／IG真实内核假API／1200压力，3个新的迟到通知与保护回归。
- 仅1个既有urllib3 ssl.OP_NO_TLS弃用warning；无cp932 readerthread异常。项目Ruff及新增产品/测试isolated E/F/W/B@120、相关diffcheck通过。
- 产品最终hash：`mw_safety.py=fc0ad845eef2f1ff1506fc4b2ac158cb5056cea35bd2568abf14fade87fd2f4b`；`mw_subscriptions.py=70c886ba5a8f22d517343e945dfE9bfc9c331945478f68bab97aedcb04b09ccf`（大小写无关）。其余产品文件未改；不触gdl_runner/SiteServer/conftest。
- 已通知父代理和G2源码稳定，可纳入下一轮完整功能/计时快照；本组不自行重复完整门禁。
