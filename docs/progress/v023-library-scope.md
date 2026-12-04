# v0.23 资料库固定整理范围与原子写入

## 当前状态

v0.22 已交付后的分组工作。Root 已在 `v023-library-boundaries-red-01` 实际执行第一组红例；两条标签回归均证实添加已部分提交，revision 从 8 增加至 9，详见事件0107及其原始证据。随后按授权新增核心固定范围和原子整理实现，以及纯核心新测试。当前实现仅通过 AST 静态检查，尚未运行修复后测试；测试执行由 Root 串行调度，本文不能作为绿色验收证据。

## 第一组真实反例（已由 Root 执行，原断言保持）

`tests/test_v023_library_scope.py::test_edit_tags_delete_failure_rolls_back_the_whole_edit[fts]`

`tests/test_v023_library_scope.py::test_edit_tags_delete_failure_rolls_back_the_whole_edit[like]`

两例使用真实 Library、SQLite、图片和 LibraryDialog。两条作品各有共有保留、待移除和独有标签；收藏、新内容及来源也先落库。在 tags 表建立真实 `BEFORE DELETE` 触发器，删除指定共有标签时执行 `RAISE(ABORT)`。经既有 `edit_tags()` 入口同时添加新标签、删除旧标签，要求入口报告失败，实际错误可见，而且当前连接、独立 SQLite 连接与重开 Library 都保持完整原标签，revision 和其他元数据不变。没有替换 add_tags/remove_tags、提交、回滚或真实 SQL。

实际旧行为与静态预期一致：旧入口按顺序分别调用 add_tags 与 remove_tags，两次独立提交。第二步被触发器拒绝后，第一步新标签及 revision 已提交。原测试文件 SHA `6154e15343e2d45f4ad2e0c4e38bbf4f1a1dcf28799521150d8d0d685b7c0635` 保持不变；AST 对比 bbb74ab 的原测试函数一致。

## 已授权实现的核心接口（待实际验证）

- 不可变范围包含原 Library 运行时 token、数据库文件身份、固定查询和成员 id/platform/work_id/folder/added_at。选中和已加载范围应验证原 rows 身份，不能仅按 ID 回查后认领替身。
- 全匹配范围一次 SQL 捕获全部筛选成员，避免分页捕获时被新匹配扩张。捕获后的新索引、界面筛选变化都不扩大本次范围。
- 组织操作在单事务内验证范围并增删标签、设置收藏或仅标当前范围已看。取消、SQL 失败、成员失效或能力不足均整批回滚；只在成功 commit 后增加 revision。已经 commit 后的取消不能冒称回滚。
- 保留旧 API、规范化、非共有标签、打开即已看及 FTS/LIKE 等既有合同，无 schema 或持久化格式变更。

公共类型和异常位于 `core/library_scopes.py`，同时由 `core/library.py` 重导出：`LibraryMember`、`LibraryScope`、`LibraryOrganizeReceipt`、`LibraryScopeError`、`LibraryScopeCancelled`、`LibraryScopeChanged`、`LibraryScopeUnsupported`。

- `Library.capture_scope(query=None, rows=None, cancelled=None)`：范围成员为不可变 tuple，query 保存为不可变键值 tuple，`query_dict()` 返回新字典。选中/已加载 rows 使用原身份，全部匹配使用单一 identity SELECT；排序不改变成员，忽略分页，尤其不把 size 排序专用 `_where` 分支误用于没有 aggregate JOIN 的 SELECT。
- `Library.organize_scope(scope, *, add_tags=(), remove_tags=(), favorite=None, mark_seen=False, cancelled=None)`：真实 `BEGIN IMMEDIATE`、整批身份和能力核验、单事务增删标签/收藏/已看，提交前最后一次取消检查，提交后不再询问取消。receipt 为 `committed/count/changed/tags_added/tags_removed/favorites_changed/seen_changed`；changed 按真实影响的不同成员计数，而非标签对数。无修改不增加 revision。
- `Library.scope_files(scope, cancelled=None)`：只在短读事务内核身份、读出独立 file dict 快照，包含 id/item_id/path/size/ext/kind/mtime；不检查媒体文件、不扫描、不删除、不变更索引。调用方在锁外进行媒体 IO。

普通文件库绑定初始化后的实际文件身份，允许该 Library 的不同线程使用和关闭自己的连接；其他 Library 实例或真实数据库文件替换不认领旧范围。`:memory:` 按实际 thread-local SQLite connection 绑定，不能用相同 Library 或相同整数 ID 冒充相同数据库。已有调用者的未提交事务会被明确拒绝，不能借新 API 提交或回滚别人的事务。

新增 `tests/test_v023_library_organize.py` 为纯 core 测试，不导入 Qt。静态包含20个测试函数，FTS/LIKE 与额外参数组合预期47节点（尚未实际收集）。覆盖230匹配分页后整理、完整组合筛选、size+kind、站点限定作者/局部作者、固定查询、新匹配不扩张、真实删除失败、真实 deferred FK commit 失败、写入后取消回滚、commit后不询问取消、真实行ID复用、成员删除、原实例/文件替换/memory连接身份、真实SQLite写锁、旧能力不足、调用者事务、缺文件非破坏SQL快照与空范围。

## 安全与协调

本组已按新增授权写 `core/library.py`、`core/library_scopes.py`、`tests/test_v023_library_organize.py` 和本文，原标签红例文件不变；没有修改 GUI、旧测试、conftest、工具或版本号。仅执行只读 AST 解析与原测试 AST 对比，没有启动 pytest、Qt、构建或平台请求；不访问真实账号、Cookie、用户配置、旧程序和文件打开动作。GUI由Root接入新接口，独立审计由安全组执行。

## 交叉审计新增缓存边界（仅反例准备，待 Root 实跑）

独立只读审计 thumbs/library_previews、非破坏核对与 Root 整理窗口后，新增专属 `tests/test_v023_library_cache_audit.py` 两条真实回归；不改 G3 实现和原测试，不启动测试或 Qt。

1. `test_legacy_cache_cannot_be_relabelled_as_a_new_source_version`：真实红色 BMP 生成 JPEG，去掉 SourceVersion 字段以复现旧缓存格式，保留真实 Description key。再用同大小、相同 mtime 的蓝色 BMP 实际 replace 原文件，确认强 SourceVersion 已变而旧 key 相同。由真实 ThumbLoader 工作线程解码，要求新版本对应蓝色真实像素；当前 `load_cached` 仅在 full_version 非空才比较完整身份，静态上可能把旧红 JPEG 标成新版本成功结果。未执行前不称已复现。
2. `test_single_generation_idle_tail_converges_to_the_disk_cache_limit`：保留默认每32次维护的真实周期，只把缓存上限缩为0，真实单图片生成后等待原工作线程空闲且仍运行，要求尾部缓存最终也收敛至上限。不会再启动新线程借启动维护通过，检查原 BMP 字节保持。当前仅周期维护而无 idle 尾部维护，静态上可能持续留下超限缓存。未执行前不称已复现。

两个反例均不替换缩略图函数、SourceVersion、QImage 或工作线程结果。Root 实跑红后再由 G3 最小修复；本组继续冻结所有核心实现和原测试。

## 第二次独立审计：连接建立前的原库身份边界

Root 实际执行 `v023-library-ownership-cache-audit-red-03`：8F，2.75秒，普通完整正常结束，源/HEAD/17依赖稳定。除上述两缓存问题真实红外，三个 scope API 各有两种原库边界失败：缺失原库时 `_conn()` 先创建数据库；原路径已替换为真实 SQLite DELETE-mode 哨兵库时，先连接并设置 WAL，使 header 的 read/write format 从01/01变为02/02且字节变化，然后才拒绝旧范围。原库已被拒绝不代表之前没有副作用。

按授权仅修改 `core/library_scopes.py`：三个公共 API 在锁内、任何 `_conn()` 之前做原 owner/type 和文件身份 preflight；文件缺失或替换先拒绝，不能为了拒绝而先创建、打开并改变新数据库。memory 旧 scope 同时在建立连接前确认当前 thread-local connection 就是原连接。原事务内 `_validate`、整批成员核验、写锁和提交前复核均保留。

该修复是提前观察和拒绝稳定的陈旧/缺失状态，不承诺彻底消除检查与连接之间的外部文件系统 TOCTOU。没有修改六条 ownership 或两条 cache 原测试，也没有改其他实现、既有测试、工具或版本。当前只做 AST 静态检查，修复后实测由 Root 串行执行，不能提前称绿色。
