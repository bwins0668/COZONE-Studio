# v0.23 G3：资料库预览版本、缓存与失败恢复准备

状态：Root统一真实红测已经确认本模块原五例全部失败（换图仍旧像素、修图仍failed、迟回旧图接管），原函数/断言保持不变。G3现已实现产品候选和边界测试，仅作AST检查；G3没有运行Qt、pytest、构建或产品。以下新实现尚待Root统一实跑，不能称为已修复通过。

## 当前实现与待验证行为

- `omnigrab/gui/library_dialog.py` 的 `_GridModel` 把成功 pixmap、失败路径分别存入 `_pix` 与 `_failed`，均只以路径为身份。`set_rows` 清排队和 `_asked`，但保留这两种缓存；`update_rows` 对相同元数据没有失效动作。磁盘 `thumbs.load_cached` 已校验 mtime_ns/size，所以不能把网格内存陈旧归因于磁盘缓存缺少校验。
- `omnigrab/gui/thumbs.py` 的 `ThumbLoader.cancel_all` 清待请求集合，当前工作继续；同 key 再请求复用进行中的结果。该旧政策对同一来源版本合理，必须保留旧测试中“不重复解码未变的 in-flight 文件”的保证；不同来源版本不能因此接收旧像素。
- 工作线程启动时 `prune_cache` 一次；持续浏览同一线程的磁盘增长缺少周期收敛证明。`_pix` 有400项LRU，但 `_failed` 尚无独立容量上限。

## 本轮新增反例（待运行）

`tests/test_v023_library_preview.py` 使用旧 `_GridModel`、真实 `ThumbLoader`、实际写入和解码的 PNG。每例均在 `og_tmp` / `fresh_appdata` 中运行，禁止 Popen、Shell、外部默认处理器；finally 释放屏障、shutdown 等待真实线程退出并检查 orphan 回收。

1. `test_refresh_replaces_memory_thumbnail_when_real_png_changes[reset|quiet]`：先真实得到红图和磁盘 JPEG；同路径原子替换为蓝图，确定改变 mtime；确认磁盘旧 JPEG 已被原有 freshness 校验拒绝。索引元数据保持原样，通过 `set_rows` 或 `update_rows` 刷新后应真实显示蓝图。
2. `test_refresh_recovers_after_broken_png_is_repaired[reset|quiet]`：损坏 PNG 首次真实解码失败，不生成 JPEG；实际修复蓝图后刷新应从 failed 恢复 ok，并显示蓝色。保留行ID、收藏、标签、新内容标记、描述及所有元数据。
3. `test_cancelled_old_decode_cannot_take_over_replaced_source`：真实工作线程完成原红图解码后，在返回真实 QImage 前用 Event 屏障阻塞；主线程替换蓝图、真实 cancel_all 后同路径请求，再释放旧响应。新版必须最终显示真实蓝图。没有替造返回值、ready 信号或成功状态。

以上测试不验证“内容及 mtime/size 均完全相同”的替换；当前声明的版本键仍无法识别该情形，后续显式重试应支持绕过缓存。它们也不冒充真实 MainWindow、跨重启元数据或视频 ffmpeg E2E。

## 文件所有权与最小接口建议（待 root 确认）

Root 持有 `gui/library_dialog.py`；G3本轮实现 `gui/thumbs.py`、新 `gui/library_previews.py`，以及Root额外授权的新 `core/library_preview_check.py`；不直接编辑主dialog。

- 新 `library_previews.py` 提供独立 `PreviewState` / mixin，供 `_GridModel` 组合使用。保留现有 `state_of(row)`、`pixmap_for(row, request=True)`、`_thumb_ready` 的调用适配，不把标签、收藏、新内容或数据库读写搬入预览层。
- 提议 `refresh_sources(rows, *, retry_failed=False)` 明确刷新边界；`retry_sources(paths)` 只重试当前选择的来源；`cancel()` / `close()` 形成幂等生命周期。Root 在真实 set_rows / quiet update_rows 和用户“重试预览”入口调用。具体名称在实施前双方确认。
- `ThumbLoader.request(key,path)`、`ready(str,QImage|None)`、`pending`、`running`、`wait_idle`、`cancel_all`、`shutdown` 的旧接口和旧信号形状保留。新版本身份通过独立 DTO/信号或不透明 token 绑定，不把路径硬编码为唯一身份；不能破坏旧测试的任意字符串 key。请求至少绑定 generation、绝对路径、来源版本、请求像素尺寸；取消后不同版本的迟到结果不得覆盖新状态。
- GUI paint / `pixmap_for` 不增加 stat、解码或磁盘遍历。来源版本及缺失/不可读/解码失败检查在后台完成；刷新仅固定需要检查的当前范围，仍按可见项懒加载。相同来源版本的进行中请求可以复用。
- 成功 pixmap 与失败记录都有明确容量上限；失败记录可按版本失效，显式重试必须能绕过失败与磁盘缓存，且保留元数据。区分 missing / unreadable / decode_failed / cancelled，检查失败不能删除文件或索引。
- 长期磁盘缓存应在后台按生成次数/新增字节节流 prune，启动 prune 保留；允许一次新条目带来的短暂超额，明确收敛边界，不在每次 paint 扫磁盘。读写失败降级为当次内存结果，缓存故障不能改变源文件或资料库。

## 后续高价值验证范围

- 上述五个真实反例先统一红测，再修产品并原断言转绿；同时保留旧 `test_thumbs.py`、`test_library_dialog.py` 和 v0.18 DPI/缓存升级契约。
- 长期同一线程生成多项，使用可注入的小缓存预算验证实际 JPEG 总字节最终收敛；不要以常量断言代替磁盘实测。并验证 cache 写失败仍可显示真实内存图，临时文件清理完整。
- 显式重试恢复同版本失败、缓存损坏与文件修复；实际缺失核对后比对数据库/收藏/标签/新内容及源目录的前后内容，确保只读与非破坏。
- 新窗口/重启恢复从真实磁盘 JPEG 读取正确来源版本，元数据不改变；同路径替换尺寸/DPI升级、关闭后迟到、取消后重开、不同条目共用同源、旧 worker 不接管新 generation；全部线程在 finally 完整回收。
- UI集成由Root持有：显示可理解的预览状态和选择范围重试，键盘/窄窗/双色主题保留；不把内部 generation 或版本键展示给用户。

## 本轮候选实现与精确接线

- `thumbs.SourceVersion` 为 frozen/hashable，字段 `state/device/inode/size/mtime_ns/ctime_ns`；`capture_source_version(path)` 只由后台调用。`library_previews.capture_preview_versions(rows)` 返回以原始 `first_image or first_file` 路径为key的独立字典，不改row。
- `_GridModel` 继承 `LibraryPreviewMixin`；初始化在保留 `rows/_by_path` 后调用 `_preview_init(loader, tile=TILE, pixmap_limit=PIXMAP_CACHE, role_state=ROLE_STATE)`。移除原3个同名预览方法/旧ready连接，继承 `state_of/pixmap_for/_thumb_ready`。每次set_rows/update_rows均 `_preview_refresh(rows, preview_versions)`，追加用 `_preview_append(rows, preview_versions)`，关闭用 `cancel_previews()` 后原loader.shutdown。保留原行模型、路径index、计数重置、排序与分页。
- 新 `ThumbLoader.result(PreviewResult)` 额外绑定 opaque request key、原path、SourceVersion、状态、long_side；旧 `ready(str,image)` 与 request/取消/单worker接口保留。同版本快照复用in-flight key；版本未知/变化的新refresh用新key，旧响应无当前归属即丢弃。解码期间变化最多自动重验两次，之后显示可重试的changed失败，避免无限后台循环。
- 显式 `model.retry_sources(paths)` 对当前模型scope内去重路径绕过失败/内存/磁盘cache，忽略scope外路径；来源文件、收藏、标签和数据库不改变。failed LRU上限400；pixmap原400上限。新增缓存FullVersion文本并保留旧Description格式；无完整SourceVersion的旧缓存必须重建一次，不能把旧像素绑定为新版本。
- worker启动、每32次生成/读取完成，以及本批结束转入idle时在后台prune至256MiB；不声称每瞬间都不超额。idle尾部只在本批确有处理后执行一次，CV锁外扫描；空闲等待不会重复扫描。缓存写入临时文件加入线程身份，避免关闭重开时不同worker共用同一临时路径。
- `inspect_library_files(files, *, cancelled=None, progress=None)` 返回 frozen `PreviewInspection`：total/checked/cancelled/ok/decoded_images/readable_other/issues/issues_total/issues_truncated。每项issue为frozen state/item_id/path/reason；缺失、不可读、解码失败分别报告。视频只计可读，不宣称已解码。最多保留1000项问题详情但继续核对全部输入；取消保留实际checked与原total。完全不写源/cache/数据库，不发现新文件。
- 新 `test_v023_library_preview_edges.py` 六项真实边界：同版本in-flight仅解码一次、显式retry绕过有效但错误的JPEG、实际失败记录有界、同一持续worker实际JPEG收敛、实际PNG检查/视频仅可读与原件不变、取消/详情截断如实报告。它们尚未执行，不代替Root后续真实Store/UI/E2E验证。

## G1独立只读审计：校验旧scope前不得触碰替代库

Root授权本组只读审查固定范围core后，发现 `capture_scope/organize_scope/scope_files` 都先调用 `lib._conn()`，之后才校验原数据库file identity。`Library._conn` 在本线程连接已关闭/尚未建立时会默认打开或创建路径，并执行journal_mode=WAL。故即使随后正确拒绝旧scope，仍可能创建原缺失路径的库，或触碰该路径处无关DELETE-mode替代库header/sidecar。此处截至测试准备仍只有静态调用链证据，未由本组实跑。

新增纯core `tests/test_v023_library_scope_ownership.py` 六例，三API分别检查缺失原库和真实raw sqlite3 DELETE-mode sentinel替代库。scope来自真实原索引成员，随后close/rename保留原库；替代库不用Library创建，避免预先启WAL掩盖影响。每例对比拒绝后连接仍在时与close后的实际DB字节、前100字节header、SHA、目录全条目和wal/shm/journal sidecar，并确认保留原库不变。没有改旧oracle/源码或运行测试；Root统一实跑确认后再由G1修复。

最小修复应在任何可能创建文件或执行PRAGMA的连接打开前预检owner/原file identity，同时保留事务内与提交前身份校验。只把最终校验前移不足以覆盖检查与新连接打开之间的外部换库窗口；不能把“当前replacement恰好也是WAL且表内容未变”的用例当成字节级无副作用证明。

## 第二轮真实审计红与G3最小修复候选

Root完成 `Temp/og/v023-library-ownership-cache-audit-red-03`：8F / 2.75秒，进程普通正常结束，source/HEAD/17deps前后稳定。原六个ownership断言均真实发现缺失路径被创建或raw DELETE替代库被触碰，由G1负责修复。

其余两例 `tests/test_v023_library_cache_audit.py` 为独立审计者写入的真实BMP/JPEG与真实worker反例：无SourceVersion的旧JPEG在同size/mtime替换后返回旧红像素却绑定新身份；默认32周期余数仅一张时，真实idle两秒仍超小预算。两例原oracle不改。

G3仅改thumbs：`load_cached`拒绝缺失/不符FullVersion的条目，正常后台生成重建；worker维护本批dirty标记，周期prune清标记，余数转idle只在CV锁外补一次prune，不在GUI扫描、不反复空闲扫描。仅AST，未自行运行Qt/pytest/构建；候选等待Root统一复核转绿。

## 视觉与正常子进程退出候选（尚未执行）

新增 `tests/test_v023_library_visual.py` 四node（light/dark × QT_SCALE_FACTOR=1/1.5），每node独立新Python进程，parent不导Qt。新 `tests/gui_scripts/v023_library_organize_visual.py` 直接使用真实 `LibraryOrganizeDialog`（当前实际类名），不加载MainWindow/WebEngine，不调用旧gui_scripts.finish或qt_helpers硬退出。

每child具有自己的HOME/USERPROFILE/APPDATA/LOCALAPPDATA/TEMP/TMP/HOMEDRIVE/HOMEPATH/DENO_DIR，强制offscreen并清除其他ambient DPI覆盖。child创建36张真实PNG逐项加入真实Library，删除这些原文件后由真实capture/inspect worker固定范围并核对长missing详情。元数据前后完整对比；路径含Windows合法的 `&copy;` 原文，范围label含HTML样式字面文本，确认PlainText而非HTML解释。

同一child在720×480及420×480两逻辑尺寸检查全部按钮几何和最小文字预算、实际activeWindow/focus、CtrlEnd到完整长详情尾部且光标在viewport、Tab可达主要操作、Esc关闭；Ctrl总在finally使用仍有效的原windowHandle释放。每node两PNG，合计计划8PNG；report同时记录真实DPR、逻辑/物理尺寸、原windowHandle、每个真实OpWorker原handle和finished观察、元数据/隔离断言结果。

关闭通过真实shutdown/close、wait_orphans、DeferredDelete和SQLite.close，app.exec正常返回0，再由Python正常SystemExit；禁止Popen/Shell/外部handler/网络/硬退出。parent保存原stdout/stderr/process JSON、原进程handle、退出码与时间；timeout仅失败kill并reap，不能当成成功退出。parent再独立解析PNG IHDR检查物理尺寸，并验证child前后Path.home/Qt标准数据缓存位置/settings.app_dir全部在own-home。输出位于OG_V023_EVIDENCE_DIR或og_tmp下独占目录。当前仅AST准备，不声称8PNG已经生成或视觉通过；Root将统一实跑并逐张查看。
