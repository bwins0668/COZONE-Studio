# v0.26.1 BT 补丁（已本地交付）

用户在 v0.26 完成交付后报告资源库磁力能创建任务，但一直停留在“正在获取种子信息”，载荷速度为零；同磁力在迅雷可下载。此新请求仅重新开启 BT 修复及其本地补丁交付，不恢复历史 v0.27/v0.30/v0.38 路线。v0.26.0 原版、tag、验收和便携包保持历史原件。

## 已证实并合入的修复

- 结果去重、详情页同 hash 磁力去重及下载批次去重，原先保留首条链接，会丢失后续同一完整 hash 声明的 tracker、web seed、显式 peer。现在只合并来源实际报告的端点，保留首 URI 的名称、选档和未知参数；不注入公共 tracker，限制端点数量和入口长度，不混合冲突 hybrid hash。
- fastresume 保存的 disable_dht/disable_pex/disable_lsd 位，原先在当前设置重新开启发现后仍可能保留；现在逐项按当前设置重建。
- 元数据阶段增加有节制的实际诊断：发现开关、tracker/显式 peer 数、DHT 路由节点、监听、暂停及数字错误码；不可读取保持未知，不输出原生消息、tracker URL 或 token。
- 资源右键及“更多”新增“补全详情连接信息”：由用户主动读取原来源同源详情，仅合并与已选资源完整 hash 一致的端点，保留原 URI 及各来源记录；失败保留原磁力，不自动开始下载。取消入口改为“取消详情读取/补全”。独立审查发现并修复了冲突 hybrid 来源/返回回执、已有端点误报新增以及循环内取消响应边界。

## 分支验证（尚非最终集成或冻结验收）

- 端点补丁：真实缺陷 RED 为 3 failed + 1 passed；最终相关六模块 302 passed、无 skip/xfail。证据 BASE/v026-bt-resource-endpoints-final-green-20261114/result.json，SHA256 `0a8141eae4ca1c8a8014cb70d5c32092f18ec41181fbb0f2e736e98d5eda63a5`。
- 恢复位补丁：实际 libtorrent fastresume 编解码 RED 为 2 failed + 1 passed；修复后 3 passed。最终引擎 55 passed、无 skip，另五项原行为保留通过。最终报告 BASE/v026-bt-engine-final-green-b/result.json，SHA256 `d3c7954dc5b011a730dfc0a12c140cbb921f8f703ab75544ef08ac5a384121da`。
- 空白生产模式会话（没有任何 torrent/hash）在独立临时 profile 成功引导公网 DHT；约 1.844 秒观察到 16 个路由节点，关闭保存 24 个 DHT 节点。16.703 秒退出、Job 活动进程为零。原日志 BASE/v026-bt-empty-dht-probe-a/，SHA256 `deb7578ffe3906ac4f74b29a000cd8604157280dfd80787541d8225b337d817b`。这个结果不能证明用户具体资源有活跃普通 BT 节点，也不能代表旧 exe 的实际网络状态。
- ROOT 首轮集成（详情补全合入前，源码 `0a40963c950f9a10e3467d555075b1e56c5d8e65`）：16 模块 278 passed / 318.83 秒，issues=[]。包含实际 BT 有限预算、资源 tracker 下载、文件选择、loopback 守卫。报告 BASE/v026-bt-patch-integrated-source-a/result.json，515974B / SHA256 `edf5812d8652d4158a09832c25353486187b76603b8471fc2056804aeb9c65b0`。本结果不冒称覆盖稍后加入的详情补全。
- 详情补全最终分支 55 passed、无失败/跳过/xfail；报告 BASE/v026-detail-enrich-accepted-green-d/result.json，SHA256 `62c28c4853e4defd085c3c0d04dd6268aba0dd04b4abc6135f428c58a9de85ca`。随后仅默认绑定 matcher 的循环值及测试 strict zip 两行质量修订，进入最终集成验证。
- 首次构建候选源码 `0a2ecec9572d52ab17b565cbc1d0ebf0f29b47cb` 的 9 模块源码验证 157 passed，真实 tracker 载荷通过；但 full 冻结 native BT 自检 60 秒 0/67108864 字节失败，未生成合格 full/lite 交付。失败报告 BASE/v0261-build-0a2ecec-a-patch-build-evidence/patch-build.json，SHA256 `e6149dc81aa91d23e863a1aa12200ef810f673790caf192b27642d08bae57da4`。该候选不分发、不冒称通过。
- 新发现自检启动竞争：原代码不等监听/做种就绪，只读取一次端口并 connect。真实 native 受控延迟端口观测的 RED 证明只连接 127.0.0.1:0 后 60 秒零载荷，正常 64 MiB 正控 0.968 秒完成；原冻结失败当时未记录端口，不能把控制注入冒充原次实际端口观测。RED 报告 BASE/v026-bt-selftest-readiness-red-a/result.json，SHA256 `2fba815eab0b41cf9717d7847f62d0315038c5a3b51869d46b90ce845acf0c85`。
- 已修自检为等待原生监听与做种就绪，等待与传输共享原 60 秒期限；错误保留数字分类，不放宽隔离或吞掉失败。独审再修“就绪时已过期限仍连接”次序边界。最终分支 45 passed（正常/延迟两次真实 64 MiB、两项期限控制、原 8 MiB 与 40 项 loopback 守卫），报告 BASE/v026-bt-selftest-final-green-b/result.json，SHA256 `8c680598c5a5a2472fc9cce8b8bb27ab3277eb61cf54d7549f8c74d3a44a1124`。最终补丁仍须重新实际构建与冻结验证。
- 候选 `2ca6a1f793d11545e76e5304eab40cb096ae9ad7` 构建及 full/lite 原 64 MiB 冻结 BT 自检通过（1.046/0.969 秒），两种冻结 worker tracker 闭环和资源 18/18 通过；但 source-c 为 175 passed / 1 failed，唯一 dark/1 UI 子进程原生退出 0xc0000005，不能改记全绿。原报告 BASE/v026-bt-patch-final-source-c/result.json，SHA256 `7f7374432e6e838ce0556124919e1f453016c76fce084cfd8be8dbede175aa7f`。
- 限定两分钟系统事件窗口发现 python312.dll+0x8d08d 的高度吻合候选事件，原测试未留 child PID，不能确指；没有读取 WER/dump 或真实 profile。定源原 UI 仅启用 faulthandler 的一次 dark/1 与完整四组合均未复现，静态未证生产缺陷，原 UI 也未触发新增补全动作。历史异常保留，不据此无证修改生产代码。
- 已仅补强原 UI 测试取证：最早 faulthandler、child 自写 PID/阶段、失败仅保留四份明确 metadata，避免 fixture 清理后丢失堆栈与身份。独审确认 254 条原断言、四组矩阵、原 60 秒和 Qt 生命周期顺序保留；clean 分支原四组 4 passed，报告 BASE/v026-native-ui-crash-evidence-green-a/result.json，SHA256 `b73aff40ad621ef64ee83532e150f47eeda406caa297ecd9779926f2b1f16807`。这不是未知原生崩溃已修复的证明；新最终源码仍须实际集成与冻结验收。
- `cb334432c0e9dcc3f6cf5224a55b9b1421d07167` 原组合再次 175 passed / 1 failed，保留报告 BASE/v026-bt-patch-final-source-d/result.json，SHA256 `52b68105b086f99c8bf28761d142c49343dea7255a79e548515974e0ab0d3fca`。这次四文件取证在 BASE/v026-resource-ui-failure-awo8rtso，记录后台 catalog QThread 的 Garbage-collecting 堆栈（asdict 分配触发全进程 GC），主线程正等待第二次规则预览；不能把普通 DTO 序列化或当前仍有强根的 worker 直接认作受害对象。
- 找到可证实的 QA 事件循环差异：原 runpy UI 子进程只手动 processEvents，跨关闭预览/新操作不投递 DeferredDelete；真实 QApplication.exec 会处理延迟删除。参见 [Qt processEvents](https://doc.qt.io/qt-6/qcoreapplication.html#processEvents) 与 [deleteLater](https://doc.qt.io/qt-6/qobject.html#deleteLater)。仅修原 UI 测试 pump 与独立用户操作间事件推进，不更改生产或 GC 策略；原 254 条业务断言、四组合与原预算保留。
- 真实受控 RED（自动 GC 开、实际 FnWorker 后台 gc.collect）证明旧 pump 后原生 widget 仍活着、主线程销毁未发生；修后原生对象先在 GUI 线程销毁、后台 GC 实际执行、weakref 可回收。受控加原四组 5 passed，两路独审通过；RED BASE/v026-qt-deferred-gc-red-a/result.json，SHA256 `f4981c63a70ac0297c3911bd8c84b4e2591c3a9b52a736eeb4a0f3ff5fa2ce6e`；GREEN BASE/v026-qt-deferred-gc-green-a/result.json，SHA256 `f76376af1d06fcfb1b662ec13964afdf0acc6869682f1e972684e3abe0ca63ec`。此证明测试退休契约修正，不冒称识别了原访问冲突的具体 Qt victim；随后仍需相同整合回归实际通过。

## 验收范围与判断边界

最终程序与分发已验证，实际范围见下节。恢复断点在后置交接提交之后创建，其实际结果由桌面持久JSON和校验清单确认；不预判未来成功。

截图只有 xt 信息，缺少 tracker/显式 peer。已证实的恢复位问题影响旧续传，不必然解释全新任务；端点合并只对来源已报告端点有效。迅雷可用不能单独证明同 hash 在公共 DHT 存在活跃元数据提供者。未运行截图磁力、未访问其保存目录、未读取真实账号/Cookie/日常配置、未改变系统代理或默认协议策略。

BASE 为 `C:/Users/lvgua/AppData/Local/Temp/og`。最终补丁的验收范围、具体提交与产物校验值将在实际执行后追加，不能沿用 v0.26.0 的全量回归为补丁作证。

## 最终本地交付与恢复权威

时间：2026-11-14T19:49:41.452766+09:00。发布源码 `65c1b6ec33b50ca9f85f0985ed52053364c0be0a`，annotated tag `v0.26.1`。

- 最终相同组合10模块加受控GC：177 passed、0 failed/skip/xfail，203.92秒；报告SHA256 `c7f6589145f8cb2103fa81755bac8609395c0de598ac7c190f10677a04a51b7a`。这是定向范围，不是原v0.26全应用8259项回归的新重跑。
- full/lite原64 MiB native BT及JS、最终两路真实tracker→metadata→非零payload→DONE→4 MiB SHA通过；两路17.532/17.641秒。冻结报告SHA分别 `2312e7982322cae5088a79137c4e20ce43a3d34f837b312e035c2774b19b1aa3` / `37418c5c0f28bd2d930a759ba0b5b3d887f1670e4e16b3c13cdf6cd675efb3ef`。
- 最终冻结资源18/18、0skip，独立verify及全bundle读回通过；报告SHA `063f088e0c3ae277fb3517a397a765d43451beac05401761da48b0c70326afa0`。原OwnedJob均无孤儿、句柄关闭；生产17 METADATA与构建输入稳定。
- 程序 `C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.26.1`，192文件；EXE SHA `ab8e7fdb527168342126524019bd14db21d48d4f28d7461506aacb3f8e686420`。两快捷方式均读回指向OmniGrab.exe及同目录工作路径、参数为空；旧版192文件/旧版快捷方式仍与历史收据相同。
- 桌面测试目录 `C:\Users\lvgua\OneDrive\Desktop\OmniGrab 便携测试包\v0.26.1`，严格四件。运行ZIP 263014710B / SHA `624223df74ce27712db568f25541cdb2006b73567c106f63baf11fdd1f9a3ce5`；原生源码ZIP仍原名v0.26.0、原SHA f2a43359…，明确复用未变8a核心，未伪改内部版本。
- 独立交付读回SHA `5acd446190c6a08f54f04c0f0a161cfb592dada33b7c803abf510b8139fa3361`。只核对测试产物，未启动日常程序。
- 原件metadata归档 `docs/handoff/2026-11-14-v0261-bt/metadata-evidence`：891映射文件 / 35747383B；index SHA `74ecc789c472f6110cd0d6183e3f0181ed803faa6bc60403c4dfce8356b0dda6`。保留RED、失败候选、两次native UI堆栈及最终GREEN原件，不改写原绝对引用，桥接表保留COM原始字节来源。无profile、下载载荷、venv/SDK或发行二进制。

完整恢复目录目标 `C:/Users/lvgua/OneDrive/Desktop/OmniGrab 开发断点/v0.26.1`；本后置提交之后实际创建11件断点并fresh clone/fsck/refs/blob验证。以该目录的checkpoint.json、SHA256SUMS.txt及同级`v0.26.1-完成回执.json`实际生成结果为最终权威，避免自引用，不凭本Markdown预判尚未运行的步骤。完成后停止于此BT补丁。

## 恢复工具规范字节修正

首次恢复工具严格检查发现git archive按.ps1属性转换CRLF，源码ZIP不是canonical Gitblob；原失败保留在post-delivery-tools/checkpoint-v1-failure.json。v2改为单次受控cat-file --batch读取原始对象字节、逐blob验证后写ZIP，原archive_map/fsck/refs/clone/11件门槛保持。最终writer-only对b0提交4449个成员的原始Gitblob与CRC全部通过，build.ps1精确19647B/e502746b…；证明及最终ff3f54c7…工具源码已逐字节保存，原始payload不入日志。最终恢复仍需绑定本后置提交实际apply，成功由桌面持久JSON与完成回执确认。
