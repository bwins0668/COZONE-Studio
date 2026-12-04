# v0.27 平台、媒体嗅探与桌面体验

本轮用户明确要求扩大其他网站、短剧和音视频平台、微信短视频相关支持，支持图片视频之外的资源，深化嗅探，现代化界面与按最高可用刷新率适配的顺滑动效。交付停在0.27.0，替代之前0.26.2停止点；保留资源搜索35源和BT已移除决定。

所有可独立验收工作并行，团队最多64子任务。真实账号、Cookie、日常应用配置和微信数据不读取；不安装依赖、不改系统代理、不推送。现有16锁和原生核心保持，测试使用隔离配置及本机夹具；公开站点研究仅匿名元数据。最后实际构建、快捷方式读回、便携四件及完整恢复断点。

## 实现合同

保留专用内核的sites路径，不全局开放GenericIE。新的主动媒体发现与用户确认下载使用独立模块；旧资源搜索仍不得向下载队列派发。内核class数量不是网站数量，路由识别不是在线下载成功。

### 纯候选层：core/media_discovery.py

`MediaCandidate` 为 frozen dataclass，必需 `url: str, kind: str`；默认字段 `title="", mime="", source_url="", evidence: tuple[str,...]=(), size_bytes: int|None=None, drm=False, live=False, requires_resolution=False, note=""`。kind取 `image/video/audio/subtitle/document/hls/dash/unknown`。提供 `key`、`downloadable` 属性、`to_dict(redact=False)` 与 `from_dict`。可追加默认字段，不能改变上述名称。

`DiscoveryResult(candidates=(), warnings=(), truncated=False)`；`make_candidate(url, *, kind="", title="", mime="", source_url="", evidence=())`；`merge_candidates(candidates, limit=512)`；`redact_url(url)`。纯解析不联网/不读设置。保留签名URL的真实查询用于显式操作，日志/默认导出脱敏。拒绝非HTTP(S)下载；blob/MSE作为待解析观察说明，不能伪造可下载链接。

### 解析与观测

- `core/media_document.py::discover_document(body, page_url, content_type="", *, limit=512) -> DiscoveryResult`：HTML5/DOM、JSON-LD与有界嵌入JSON、OpenGraph、RSS enclosure、字幕/音频/文档，公众号公开媒体、腾讯iframe VID，红果实际src。无网络，XML禁止实体/DTD，深度/条目/长度限额。
- `core/media_manifest.py::discover_manifest(body, manifest_url, content_type="", *, limit=512) -> DiscoveryResult`：HLS/DASH变体/音轨/字幕、相对URL、质量与DRM/直播事实，不猜不存在的资源。不连接license服务器。
- 新匿名 `core/media_transport.py`：`fetch_metadata(url, *, referer="", cancel=None, timeout=25, max_bytes=4194304)` 返回具备 `url/body/content_type` 属性的结果；每跳公共IP/DNS固定/协议检查，传输和取消有界，不复用真实Cookie/visitor/environment session。真实字节下载另有流式API，由owner给出稳定签名并通知调用方。
- `gui/media_capture_browser.py`：可选QtWebEngine独立私有profile，用户显式打开的页面；拦截器只快照排队、不做DNS/网络/JSON重解析。请求、动态DOM、受限fetch/XHR和子帧观察，预算/取消/代际/关闭保护；无WebEngine则明确保留静态分析。源码与打包显式包含新JS。
- `gui/media_capture_controller.py`、`gui/media_capture_dialog.py`：静态分析/浏览器嗅探、类型筛选、来源/格式/状态、复制/默认脱敏导出、明确选中和用户确认的下载信号。资源区无下载不变。主窗口入口由root集成。

### 下载和类型

执行身份仍为sites。`TaskOptions`末尾增加向后兼容的 `audios=True, documents=True, media={}`；YouTube字幕默认none及用户原选择不受影响。media保存经验证的显式候选DTO，不保存Cookie/Auth。新增 `core/media_admission.py` 和 `engines/media_direct.py` 验证准入/目录/文件名、匿名流式下载和进度；HLS/DASH实现单独owner，不能把清单观察冒称已传输成功。媒体来源必须有可验证事实，unknown/blob/DRM等不启用直接保存。

统一音频/文档开关、GDL/yt-dlp类型意图、完成态扩展与库audio/subtitle/document分类。旧存储字段保持兼容，不接触真实数据库。新专业能力目录说明内核适配/公开页面/条件嗅探/受限四类及验证等级，不能把内核全量class数当平台成功数。

### 动效和外观

QWidgets/WebEngine现有技术栈，不引入QML/QtQuick/native依赖。新 `gui/motion_policy.py` 持久system/full/reduced偏好并桥接Qt系统motionPreference；新 `gui/frame_clock.py` 采用高精度QPC时间轴。QWidget走正PreciseTimer和相位保持的剩余时间调度，仅自管QWindow使用requestUpdate，避免Qt默认事件使整个关联widget同步重绘。窗口不可见/最小化/减少动效时停载，有界时间轴、取消与析构保护。基于当前屏幕近似刷新率选择调度政策，不能把定时器tick或屏幕报告值冒称物理呈现FPS。

WorkspaceShell、theme、task呈现分别独占，保持键盘访问、焦点、明暗/缩放、局部可见行重绘。保留下载数据节流，动画不触发每帧全表计算或0ms忙循环。原生探测本机屏幕报告240Hz/DPR1.5，仅是能力事实；实际paint/调度/CPU/输入延迟单独验证。

## 当前状态

范围、实现和模块接口已集成，研究及独立组件验收位于Temp/og/v027-intake；各owner在独立worktree提交，由root集成。新增媒体类型、静态/浏览器发现、HLS/DASH元数据、严格准入、匿名公共地址固定传输、实际字节保存、确认工作流、资源库分类、能力说明与现代Qt界面已经实现。资源搜索仍35源且只做搜索，内置BT保持移除。

能力目录共27条描述，区分已有内核、公开页面、条件嗅探和受限能力，不能称为27个平台全部在线成功。微信仅对用户显式打开的公开页面实际暴露的媒体进行观察；未读取原生微信、缓存、账号、真实Cookie，不保证登录内容、视频号全部链接或受保护流。动态浏览器为新建私有profile，lite明确保留静态发现。HLS/DASH仅保存受支持的未加密点播子集，直播、DRM和未实现形式明确拒绝。

Root首轮集成955项为953P/2F，两个失败是YouTube纯音频路径，已以真实容器/解码PCM及视频段不请求证据修复，原失败保留。旧行为受影响回归1099项通过。上述为相应原HEAD实际结果，不能替代最后冻结HEAD的新验收。

原生Windows测量先发现15.625ms时钟量化（约64回调/秒），QPC修复后相同原生工具测得约173回调/秒，隐藏/空闲/减少动效均0；进一步定位Qt6.12 QWidgetWindow UpdateRequest会重绘整个关联widget，正在用QWidget局部重绘计时后端修复并进行必要的C测量。屏幕报告240Hz并不表示实际240FPS；保留A/B原始报告与完整分析，不删去发现问题的测量。

## 最终功能与本地交付

交付源码及注解tag `v0.27.0` 固定 `4276705a670e268e3265752565dbe61b47151071`。上一功能验收源 `eb3ddca27355e766d167f10766ced4e599f6b898` 的新功能912P与旧行为1102P合计2014个无重叠parent。之后只改 `build.ps1` 和两个测试文件：隔离PowerShell无Get-FileHash时改用.NET流式SHA256，浏览器测试把八份临时元数据复制到持久证据目录。生产Python／JS／资源Git路径无变化，237个原快照产品文件raw逐SHA保持。原2014不重标为新HEAD；最终427另实跑36P/0skip（packaging10、browser19、确认媒体3、资源搜索4），其中34节点与前2014重叠，不能说2050个唯一测试。

NativeC原测eb3：240Hz/DPR1.5屏幕，480×260任务表组件、10,000合成行、32活跃／7可见。自动调度239.951 callbacks/s、240.316 paints/s，间隔p50约4.214ms/p95约5.117ms，单逻辑核CPU23.83%，合成输入投递延迟p95约1.959ms；恢复两段240.15／240.09 callbacks/s。局部paint包围盒比例p50约0.478，包围盒不是精确绘制面积。隐藏／减少动效／无订阅／关闭均0回调和paint，前台不变、对象释放、Job0。对比B的约173回调/秒和61.33%单核CPU，实际消除了整窗repaint成本。不是全应用恒定240FPS或物理呈现测量；最终427仅以原始快照、三文件差异及声明EOL等价静态绑定，不重复测量或改原报告。

真实Qt主窗口15图、两个新增对话框8图，明暗／100%／150%逐图验收及独立审查通过。六张实际前后PNG另存交付目录visuals；对话框候选为明确合成数据，不是在线下载证据。

BuildA保留真实失败：full184文件编译成功后，资源校验在隔离PSModulePath下找不到Get-FileHash，未生成两包。上述.NET修复保留原hash门禁，真实无模块cold test通过。新目录BuildB同427一次SkipDeps完成full/lite，源码、16锁及34已装分发不变。实际冻结启动／兼容19节点为18P和1原公网skip；full/lite各13资源case共26/26，包含真实EXE→CLI／Sites／匿名传输WAV、PDF、VTT和3段HLS／12解码帧hash。另新进程逐物理载荷复验通过，无Python源码替代冻结EXE。

本地新程序 `Programs/OmniGrab-v0.27.0/OmniGrab/OmniGrab.exe` 16,288,425字节，SHA256 `f8b668e3face79e99887d70a5e77740f725ee24e41f4b9c59e4e8b8ce5c33231`；184文件完整核对。两个桌面链接均指向此EXE，工作目录为同OmniGrab目录，参数为空。旧0.26.2程序182文件、版本链接及latest备份经前后快照与历史交付双重核对保持。

桌面 `OmniGrab 便携测试包/v0.27.0` 严格四件：full ZIP258,914,775字节／SHA `178fb4321a5e79f18910c9d5f1fba75602157207fe9f15b4ed660f9930eaf0fe`，原名原字节native源码附件、测试说明与SHA256SUMS。独立readback退出0，完整新旧filemap、两COM读回、ZIP CRC／每成员hash／四件均通过；实际报告SHA `7c1d3533398c6ebd646c72400aab703a44928c6152a9ee5c0520fb9dff3e7c1a`。交付没有启动真实日常应用或读取用户profile。

旧首次集成浏览器八份临时raw元数据缺失如实登记，不假补旧路径；最终427新八份已持久保存并逐bytes/SHA复核。未运行历史全套8千余项，不把收集、内核识别、截图、屏幕刷新率或目录数量冒称在线成功。最终静态安全审计无已确认P0/P1；浏览器不冒下载层的numeric DNS pin保证，stream文件/清理故障注入未全覆盖。

最终元数据归档、暂存Git raw blob核验及后置文档提交详见事件0146与交付目录。完整恢复的最终权威是桌面 `OmniGrab 开发断点/v0.27.0-完成回执.json`：必须在后置提交后实际fresh mirror／work clone／fsck／全refs／canonical Gitblob ZIP／声明EOL／CRC及十一件durable readback通过才可写该成功回执。此前不预写恢复成功；回执有效后停止在0.27.0，不推进旧0.28～0.38目标。
