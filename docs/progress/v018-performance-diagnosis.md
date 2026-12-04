# v0.18 性能诊断：热点、GC 与后续承接

2026-11-13。父代理统一执行一次诊断后，G1 仅只读分析产物和源码、写本文；未启动新的性能测量、未修改产品/正式测试/工具、未关闭 GC 或调整预算。父代理正在另行安排带宽及长稳阶段。

## 结论与验收边界

1. fresh200 的热点明确集中在链接提取，尤其 `_split_glued` 的正则搜索；不是 `_preview_links` 外层把整段文本提取了多遍。
2. fresh199 的明细路径另有大量重复路由/身份计算：每个候选调用 `classify` 11 次。0.19 共享本地结果模型有明确、可复验的消除重复工作目标。
3. 本次诊断不支持把 GC 当作主要原因：200 首试次只重叠一次约 0.0474ms 的 gen0 GC，199 的所有操作及首次 queued 七列绘制均无 GC 重叠。02 未记录 GC，因此不能反向排除其个别长尾与 GC 的关系，更不能称已证明系统忙或 flaky。
4. 首次七列绘制热点分布在真实标准委托/模型取数/文字尺寸与状态胶囊等路径。单次 profile 尚不能证明“字体懒加载就是根因”，也不能分解 Qt 内部缓存。
5. 历史三格循环方法在当前环境得到五次 run 均摊中位数 **146.290µs/三格行**。它与七列 cold/max 是不同工作量和统计口径，不能用来把 02 改称通过。

02 原始结论保持：300 行和 100k 粘贴四组合达标；fresh200 的 light/1.5 有超过 15ms 的长尾；七列首次 queued 四组合均超过 1ms，部分暖样本也超过。原计划未明确 cold/均摊/分位数，历史方法的可比性需与新严格检查分别记录。本文不更换已执行的判定口径。

## 诊断执行与来源

原始根目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-diagnostic-01/`。三个顺序独立子进程均 exit0，状态均为 `diagnostic_complete_not_budget_verdict`，`budget_verdict=null`：

| 子进程 | 内容 | 外层墙钟 |
| --- | --- | --- |
| preview-light-1.5 | 200/199 各固定 12 个 fresh seed 试次，真实 extractor 数量/首尾及预览结果验证 | 1.579s |
| row7-cold-light-1.0 | 首次 controlled queued 七列一次 cProfile | 0.750s |
| prototype3-current-dark-1.0 | 当前三委托，3000 行均摊 ×5 runs 的历史循环方法 | 2.906s |

产物含每组 `report.json`、`.pstats`、全部函数与 top50 cumulative/self-time JSON/TXT、GC/phase 时间线、二进制原始输出日志，以及根部 before/after/source-verification/manifest。profile 期间的 wall/self/cumulative 时间含插桩开销，**均不作 15ms 或 1ms 门禁通过/失败依据**。同一函数的 self 与 cumulative、父子 cumulative 不能相加。

三个子进程分别隔离 APPDATA/LOCALAPPDATA/USERPROFILE/TEMP/TMP，使用真实系统 Fonts/offscreen/主题，未向 scheduler 添加任何下载任务。每组禁止访问记录为 0；仅有严格 mode=none 的原 `cookie_spec` 返回 None 和自身临时目录不存在的 `.meta.json` 只读检查，共 12 条元数据记录。实际凭据字节、真实剪贴板内容、外网及子进程下载仍被硬拒，guard 未为 profiling 关闭。

诊断前后 **558 文件映射完全相同**，canonical SHA256：`05464a88d2fe7962a052df95c3d71cb1550a8424375c19afa4e9443bf092b217`。不能称与两轮发布验证/02 的全部文件仍同字节：相对旧映射 `ebd866213a2b08d860ee92b18205e7ef0333c4dc6201bd1dbf33a1bc8a87701a`，唯一变化是独立 CLI `tests/tools/bulk_dispatch_bench.py`：

- 迁移前：`c4d6cd0425c078f36edcec6f180207351cfcf33f7f61ee06e7c05716637ecc25`。
- 迁移后：`7092cdd55d39b37eea6e757edfce9c68fe988ad366a3dbe4af2d5f116ebe2ddf`。

该工具按平台驻留配额设置压力 fixture，迁移及完整复验已由 G3 单列在 `v018-dispatch-bench-migration.md`。产品、正式 pytest 测试及依赖没有因此改变；诊断自身运行前后没有变化。

## fresh200：提取内部扫描占主导

`preview200-hotspots.*` 的 12 次 profile 合计 self-time 为 201.523ms；下表均为这 12 次的累计值，不是未插桩单次耗时：

| 函数/路径 | 次数 | cumulative | self |
| --- | ---: | ---: | ---: |
| `_preview_links` | 12 | 201.563ms | 0.208ms |
| `extract_link_occurrences` | 12 | 199.784ms | 8.795ms |
| `_split_glued` | 2412 | 147.648ms | 7.940ms |
| `re.search`，由 `_split_glued` 调用 | 4800 | 114.161ms | 不与 regexp 内层相加 |
| regexp `Pattern.search`，全部调用 | 7200 | 110.149ms | 110.149ms |
| `_trim_link` | 2400 | 37.218ms | 3.272ms |

真实 200 分支在提取后直接显示批量摘要，未进入逐条标签/队列/历史任务判断。源码解释与热点一致：

- `_split_glued` 对每个 scheme 位置搜索不断增长的 `text[:pos]`，寻找可能位于其前的裸域名。分行 URL 也会走这个正则搜索，有二次总扫描风险。
- `extract_link_occurrences` 末尾又为每个原始行调用 `_split_glued(line)` 计算偏移。每个 200 链接试次因此出现 201 次 `_split_glued`，12 次合计 2412。
- `_trim_link` 每个 URL 解析 hostname 并扫描平台注册表，判断 ASCII 链接尾部契约；这也是实际工作，但当前热点排序低于前缀搜索。

这已经给出候选优化位置，尚未证明任何具体替换算法的语义或速度。不能直接删除裸域名/archive/query/base64 分支，不能只对基准字符串开快路；这些都是冻结安全/提取 pins 所覆盖的规则。

## fresh199：共享结果模型的重复计算目标

12 次试次共 2388 个候选，profile 合计 self-time 为 552.560ms。插桩 trial wall 为约 44.725–48.148ms，明显不同于 02 未插桩明细约 16.8ms，不能据此认定产品突然变慢。

| 路径 | 总调用 | 每候选调用 | profile cumulative |
| --- | ---: | ---: | ---: |
| `classify` | 26268 | 11 | 240.032ms |
| `safe_classify` | 14328 | 6 | 132.097ms |
| `_url_key` | 11940 | 5 | 143.401ms |
| `paste_key` | 4776 | 2 | 96.857ms |
| `_input_route` | 4776 | 2 | 61.626ms |
| `_past_task` | 4776 | 2 | 101.068ms |
| `extract_link_occurrences` | 12 | 每试次一次 | 204.846ms |

以上累计成本嵌套，不能逐列相加。源码可解释重复来源：初始 classify、标签/拒绝页、构建 input route、历史任务检查、统计重复、查主队列和批量 active，再次历史检查分别计算路由或身份；即使没有 DONE/active 任务，也发生部分 key 计算。

另有工具解释限制：199 的 `.pstats` 根 `_preview_links` 显示 `14/1` 的 total/primitive 计数及不适合作为总分母的 cumulative（约 19.078ms），`_count_preview` 也有非普通线性调用树记录；源码没有对应的直接 Python 递归链。保留该原始记录，不把它解读成已证实的递归产品问题，也不按异常根项计算百分比。本文依据各 trial 外层时间、profile 全部 self-time、明确候选数量和叶/实际路径调用热点交叉解释；没有为修 profiler 追加重跑。

## GC：只说明本次实际重叠，不能解释未观测的 02 长尾

GC 始终开启，初始/结束阈值均 `[700,10,10]`，没有 `disable/collect/set_threshold`。按 `(thread_id,generation)` 配对 start/stop，再与 phase 记录中的操作区间比对：

| 子进程 | GC 周期 | 与被诊断操作重叠 | 较大 GC 所在阶段 |
| --- | ---: | --- | --- |
| preview | 102 | 仅 200 的 trial0：gen0，0.0474ms，collected=33；其余 23 次无重叠 | gen2 7.611ms 在 cleanup |
| row7-cold | 134 | 首次 queued 绘制无重叠 | gen2 8.436ms 在 row_model_setup |
| prototype3 | 97 | 五个 3000 行循环中没有记录到 GC | 最长约 0.687ms 在 setup |

导入/建窗、模型建立和生成 profile 报告本身产生的大多数 GC 不属于被计时的目标操作。诊断不能支持“关 GC 就解决”的建议；02 没有 GC 时间线，仍不能声称它的个别长尾已被彻底排除为 GC。

## 首次 queued 七列：实际委托/取数/文字路径

一次插桩 queued 行 wall 为 1.836ms；它包含 painter/七个 option/proxy index/真实 delegate 调用，没有之前的 controlled 行绘制，但未重放 02 之前的预览/粘贴，因此缓存前史不同。主要观察：

| 路径 | 调用 | cumulative | self |
| --- | ---: | ---: | ---: |
| 标准 `QStyledItemDelegate.paint` | 4 | 0.977ms | 0.496ms |
| `TaskModel.data` | 34 | 0.354ms | 0.218ms |
| 状态委托 paint | 1 | 0.308ms | 0.023ms |
| `theme.paint_pill`，嵌在状态委托内 | 1 | 0.268ms | 0.028ms |
| 平台委托 paint | 1 | 0.232ms | 0.040ms |
| `QFontMetricsF.horizontalAdvance`，嵌在文字/胶囊路径内 | 1 | 0.126ms | 0.126ms |
| 进度委托 paint | 1 | 0.102ms | 0.017ms |

不能将这些嵌套时间相加，也不能把标准 paint 的 C++ 时间全算成字体懒加载。`TaskModel.data` 按有效 index 取当前行/role，没有证据表明本次在扫描全部 2000 行。`Muted/Target/Info/Files` 等 option 路径和多个 role 查询形成重复边界，值得后续按完整实际绘制测量；字体/glyph/style 内部需要更专门的证据才能定根因。

## 历史三格循环：独立比较，不替换 strict 失败

历史方法来源 SHA256：`00471865d5dd17c6e8c5f8ccf04dc32c1b5633f959750beae89777e7d7de7c25`（`Temp/og/audit3_visual/paint_bench.py`）。当前复测只沿用循环/几何/均摊算法：三格平台/状态/进度、四状态轮换、QImage 1900×60、painter 在计时前建立/计时后结束、3000 行总耗时除 3000，五 run 均摊取 median。

五个 run 为 **142.968、147.282、146.290、146.422、145.201µs/三格行**，中位数 146.290µs，image DPR=1.0。它说明当前环境该工作量的稳态均摊成本较低；没有测首次单行/p99/max，也没有覆盖七列。当前实际委托/真实主题/offscreen/系统 Fonts，与历史 old HEAD 标准委托或 prototype monkeypatch、windows QPA、历史负载不同，不能宣称对旧 528/810µs 的等条件加速倍数或把 1ms strict 门禁重新命名为通过。

## 0.18 现在做什么，0.19/0.26 承接什么

**当前独立测量期间继续冻结产品；父代理已明确 fresh200 的已知 15ms 缺口需在 0.18 发布前收口。** 本诊断没有发现数据丢失、账号安全或持续阻塞的新增正确性问题，但这不能把已知预算缺口变成已通过。父代理决定在当前带宽阶段完成后，统一实施下面的窄等义候选、正式差分及边界反证，再按 02 原方法完整四组合测量一次，不放宽 15ms；当前仍未改源/未运行该候选。行绘制则明确并列历史三格 run 均摊原目标与新七列 cold/max 检查，保留后者失败，首次约 1.4ms 的改进可准确追踪到 0.26，不能事后用换统计抹掉结果。

| 版本/追踪建议 | 具体范围 | 完成证据 |
| --- | --- | --- |
| 0.19 `input-local-analysis-cost` | 按已规划的共享候选/route/editor_key/runtime_key/queue 快照模型，让标签/计数/开始消费同一结果；每次 revision 内复用，不使用跨输入的陈旧全局缓存；重点消除已观测 11 次 classify/5 次运行 key 的重复 | fresh 不同 seed 的 199/200 内容、账号子页/拒绝页/队列/DONE pin 完整一致；记录调用次数前后与非插桩时延；0 请求/0 Cookie 预览及晚到取消保护不退化 |
| 0.18 `input-extraction-whitespace-fastpath`，父代理统一安排 | 只跳过前一字符已经是空白时必失败的裸域名后缀搜索；不做复杂 token 重构。更广泛共享偏移/规范化留待必要时单列 | 正式纯函数差分、Unicode/归档/磁链/裸域名反证及旧 pins；同 02 四组合一次完整非插桩测量，保持 15ms 和原始失败 |
| 0.26 `table-first-row-and-font-layout` | 随既定窄屏/高DPI/键盘可访问性工作，核对七列 option/role/文字尺寸路径；若使用缓存，必须包含主题/font/DPR/列宽/实际显示状态等失效条件，不能提前预热后隐藏首次 | 两主题100%/150%及480px高度的真实全表首帧/滚动/选中/键盘焦点；冷首次、稳态、完整行和viewport分开报告，不靠三格均摊代替七列检查 |

首次七列的现有证据尚未指出必须立即重构的特定产品算法：四个标准 paint、34 次角色取数和文字/胶囊路径都有成本，但没有 IO 或全模型扫描。不能仅为压低首次数字而关闭 GC、提前画隐藏行预热或对不完整缓存失效条件作全局字体/状态缓存；0.26 应连同实际完整表格/高DPI/焦点场景验证。若后续另有窄修，应独立证明语义及实际收益。

## 父代理提出的空白 fastpath：独立静态等义性审查

候选只拟放在 `_split_glued` 的 `pos = m.start()` 之后、旧外分支之前：

```python
if pos > 0 and text[pos - 1].isspace():
    active = pos
    continue
```

对普通 `str` 与当前正则 `re.I`、默认 Unicode 字符类别，旧代码在此条件下必执行同一状态转移：

1. `active is None` 时旧外分支必进入；否则 active 只由更早匹配的 pos 或前缀中的 bare.start 赋值，始终不晚于当前 pos。`text[active:pos]` 包含当前 scheme 前的空白，因此旧 `any(c.isspace()...)` 必为 True。
2. 旧裸域名表达式必须由 `/[^\s]*\Z` 结束；当前 `text[:pos]` 的最后一个字符为空白。当前没有 ASCII flag，Unicode `\s` 与 `str.isspace()` 的空白分类一致，故 bare 搜索不可能成功，也不会调用其 host-owner 分支。
3. 旧 else 将 active 设为 pos；magnet 插空还要求 `not text[pos-1].isspace()`，在已知条件下必 False。因此旧代码不改变 out/last 并 continue，恰等于候选。

覆盖边界的静态结论：pos0 不走候选；activeNone 和已有 active 均满足证明；ASCII 空格/Tab/CR/LF/Unicode 空白适用；零宽空格/BOM 等不满足 isspace 的字符仍走全部旧逻辑。匹配到的 scheme 大小写或类型不影响该条件下的状态转移。归档 `.../https://` 前是 `/`、magnet tracker/query 的 `=https://` 前是 `=`，均不会走 fastpath；若嵌套 scheme 前确有字面空白，旧算法本来就重置 active，因此结果仍相同。百分号编码的空格没有字面空白，不走 fastpath。

对当前 200 条分行 fixture，可由循环静态推导每试次跳过 199 个增长前缀搜索及相应 any 扫描；单行 pos0 的搜索仍在，不需改 offset、裸域名 fallback 或其他提取规则。**这不是候选已 profile、已差分、已跑 Unicode 反证或已测出净收益的声明**；旧路径的热点只证明值得实测，不保证这一步消除所有 02 长尾。所有源改动、正式反证和再次测量由父代理在当前测量结束后统一安排。

未解决限制继续公开：02 长尾的具体成因尚无同一次未插桩 GC/资源轨迹；首次 native Qt 字体/样式内部成本未分解；没有对真实桌面 windows QPA 重做等条件历史原型；也没有把三格结果外推成整个 viewport 的帧率或“用户一定看不到卡顿”。
