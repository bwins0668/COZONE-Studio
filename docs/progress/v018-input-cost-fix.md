# v0.18 输入复杂度修复与复验证据

记录日期：2026-11-13。执行者为 root；G1 只读解读差分、红绿测试和 GUI 03 报告，后经单独授权修复独立 v018 声明规则。原 01/02 目录完整保留。本轮没有修改预算、GC、暖身方式、采样次数或挑选更好的重跑值。

## 当前结论

`_split_glued` 增加前一字符为空白时直接重置 active 的五行守卫/注释，消除了分行粘贴时的增长前缀搜索。真实保存旧函数与候选函数的 16,055 个差分样本全部等义；正式非计时复杂度反证在旧源码 2F21P，在修复后 23P。03 四组合新输入 200 链接预览均达到原 15ms 预算；300 行插入与 10 万行粘贴也均通过原 10ms / 600ms 预算。

03 四个子进程仍均 exit 1，status=budget_missed：七列整行的首次 queued 绘制均超过 1ms，dark-1.5 的暖态最大值也超过 1ms。不能把 03 改称全部通过，也不能用历史三列均摊口径或暖态中位数覆盖该失败。历史三列目标与新增七列 cold/max 检查的区别详见 `v018-performance-diagnosis.md` 和 `v018-performance-budget-review.md`。

## 真实差分与非计时红绿

原始证据根目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-fastpath-diff-01`。

- launcher exit 0，elapsed 6.328s；child 6.047s；before/after 源码不变，changed_files=[]。
- `comparison/report.json`：checked=planned_cases=16,055，status=equal_for_all_generated_cases，failure=null。固定 seed=4028112915，随机组合 12,000；已有测试源码 AST 字面值 645；其余固定边界、Unicode 笛卡尔组合和 200 分行样本 3,410。这里是脚本样本数，不是 pytest 项数。
- 全 Unicode `str.isspace()` 共 29 个码点：U+0009–000D、U+001C–001F、U+0020、U+0085、U+00A0、U+1680、U+2000–200A、U+2028、U+2029、U+202F、U+205F、U+3000。包含控制空白、NBSP、全角空格、行/段分隔符。
- 从修改前 router 的 AST 保存真实旧函数；候选只插入空白守卫，同一真实 router globals 环境比较函数返回/异常，以及实际 occurrences/extract/classify/Route 字段、key、legacy_key、拒绝原因。没有导入 Qt/gallery-dl/yt-dlp，没有线程、网络、子进程尝试。
- 两个刻意错误的函数副本 `nonspace-shortcut`、`whitespace-output` 均被既有敏感度控制击杀；不是产品变异，也不是旧 GOLDEN/MUTANTS 修改。无差分失败，因此没有触发缩减，不声称存在“全局最小失败”。
- corpus SHA256：`57168ae259902b0a86578be0e4ceeb075f01de17f0ca0ff86c9b33f235c3132c`。

正式测试文件 `tests/test_v018_input_whitespace_cost.py` 与 Temp 候选原字节 SHA256 相同：`04dfc95e47f1aa50fdcc25ce690812f3ec6193f5540acd1e47709a9ac15155cd`。root 保存的旧源日志 `v018-fastpath-old-test/pytest.log` 为 2F21P/0.45s；两个失败均观察到 200 次 re.search，增长前缀分别从 [0,41,82,…]、[0,42,84,…] 起，要求 ≤1 次。输出相等断言已通过。修后 `v018-fastpath-new-test/pytest.log` 为 23P/0.42s。all-isspace 枚举是一项正式测试，其余含独立明确 expected 边界与实际路由投影，并有非空白 bare-host 搜索正控制证明 spy 实际生效。

## 03 与 02 的精确测量

03 根目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-results-03/gui`，02 为同级 `v018-perf-results-02/gui`。四组完整 report、原始 samples、summary、锁释放日志、manifest 和 before/after 源快照齐全；03 child elapsed 依次 5.640、5.688、5.656、5.703s。以下单位均 ms；p50/p95/p99/max 是测量样本统计，首次单列不混入分位数。每项首次、暖身和样本阶段与 02 保持原方法。

200 链接 fresh：每轮 seed/URL 变化，由真实 extractor spy 验证数量与首尾 URL；100 个正式样本，另有 1 次首次与 5 次暖身。setPlainText/验证在计时外，spy 的少量开销计入。没有拿重复文本缓存命中充当 fresh。

| 主题 / DPR | 轮次 | first_ms | p50_ms | p95_ms | p99_ms | max_ms |
|---|---|---:|---:|---:|---:|---:|
| light-1.0 | 02 | 11.8867 | 11.0379 | 11.4874 | 12.1688 | 12.2430 |
| light-1.0 | 03 | 2.9799 | 1.6839 | 1.8795 | 1.9707 | 1.9726 |
| light-1.5 | 02 | 12.0303 | 11.0361 | 12.2429 | 19.2191 | 19.6205 |
| light-1.5 | 03 | 2.9028 | 1.7078 | 1.8812 | 1.9550 | 1.9579 |
| dark-1.0 | 02 | 12.5382 | 11.0256 | 11.3218 | 11.7211 | 12.1266 |
| dark-1.0 | 03 | 2.7447 | 1.6930 | 2.0044 | 2.5156 | 2.9985 |
| dark-1.5 | 02 | 12.2779 | 10.9879 | 11.5183 | 11.9640 | 12.2164 |
| dark-1.5 | 03 | 2.7954 | 1.6962 | 1.8749 | 1.9003 | 2.5411 |

02 light-1.5 的 p99=19.2191/max=19.6205 未达标事实保留；03 四组 first 2.7447–2.9799，样本 max 1.9579–2.9985，全部 first 和全部正式测量均 ≤15ms。

199 链接为完整逐条预览分支的报告项；其重复分类成本没有在本修复中改写。100 个样本，seed 同样每次变化：

| 主题 / DPR | 轮次 | first_ms | p50_ms | p95_ms | p99_ms | max_ms |
|---|---|---:|---:|---:|---:|---:|
| light-1.0 | 02 | 17.9673 | 16.8045 | 17.7944 | 18.5138 | 19.8964 |
| light-1.0 | 03 | 7.6575 | 7.4457 | 7.9998 | 8.7140 | 8.7540 |
| light-1.5 | 02 | 17.2566 | 16.7516 | 17.4303 | 18.3187 | 18.7653 |
| light-1.5 | 03 | 7.7374 | 7.5323 | 8.0960 | 9.4217 | 10.1137 |
| dark-1.0 | 02 | 16.8949 | 16.7573 | 17.4546 | 17.9340 | 19.0425 |
| dark-1.0 | 03 | 7.6695 | 7.4925 | 7.9232 | 8.8983 | 9.0110 |
| dark-1.5 | 02 | 16.9176 | 16.7895 | 17.6568 | 18.2145 | 19.0039 |
| dark-1.5 | 03 | 7.8597 | 7.5831 | 8.0785 | 8.1768 | 8.2060 |

300 行真实空编辑器插入（50 样本，1 首次、5 暖身）：

| 主题 / DPR | 轮次 | first_ms | p50_ms | p95_ms | p99_ms | max_ms |
|---|---|---:|---:|---:|---:|---:|
| light-1.0 | 02 | 0.7267 | 0.4685 | 0.5568 | 0.5943 | 0.5943 |
| light-1.0 | 03 | 2.9049 | 0.4633 | 0.5348 | 0.6129 | 0.6129 |
| light-1.5 | 02 | 0.7352 | 0.4783 | 0.5541 | 0.6726 | 0.6726 |
| light-1.5 | 03 | 0.7439 | 0.4780 | 0.5427 | 0.5843 | 0.5843 |
| dark-1.0 | 02 | 0.7165 | 0.4652 | 0.4955 | 0.5066 | 0.5066 |
| dark-1.0 | 03 | 0.7818 | 0.4652 | 0.5295 | 0.6640 | 0.6640 |
| dark-1.5 | 02 | 0.7596 | 0.4814 | 0.5326 | 0.6676 | 0.6676 |
| dark-1.5 | 03 | 0.7479 | 0.4853 | 0.5249 | 0.6343 | 0.6343 |

10 万行真实空 MainWindow 输入框粘贴至返回，包括 pasted 信号和有界预览（7 样本，1 首次、1 暖身）：

| 主题 / DPR | 轮次 | first_ms | p50_ms | p95_ms | p99_ms | max_ms |
|---|---|---:|---:|---:|---:|---:|
| light-1.0 | 02 | 179.3321 | 179.3988 | 179.8825 | 179.8825 | 179.8825 |
| light-1.0 | 03 | 186.9956 | 174.8781 | 182.4943 | 182.4943 | 182.4943 |
| light-1.5 | 02 | 180.3920 | 180.1516 | 182.9385 | 182.9385 | 182.9385 |
| light-1.5 | 03 | 179.2623 | 178.2138 | 182.9573 | 182.9573 | 182.9573 |
| dark-1.0 | 02 | 183.2267 | 178.1701 | 181.1350 | 181.1350 | 181.1350 |
| dark-1.0 | 03 | 179.6822 | 181.8609 | 185.8291 | 185.8291 | 185.8291 |
| dark-1.5 | 02 | 179.4033 | 176.2947 | 179.4798 | 179.4798 | 179.4798 |
| dark-1.5 | 03 | 176.2851 | 176.8710 | 183.5792 | 183.5792 | 183.5792 |

03 四组 300 行 first/max 均 ≤10ms，10 万行 first/max 均 <600ms。10 万行每次实际 100,000 个非空链接、100,001 个 Qt blocks（最后 1 个空 block）、原文加一个换行完整相等，preview_source 摘要精确 6 行；每组共 17 项输入验证。重复 300 行路径实际成为 600 行，交由批量入口后续判重；10 万行第二次粘贴触发现有上限拒绝，均单独记录，没有冒充空编辑器成功性能。

七列真实 MainWindow delegate 一整行，模型 2,000 行，字体/主题/DPR 真实初始化；以下是 200 个暖态样本的统计，6 个状态首次另列：

| 主题 / DPR | 轮次 | first_ms | p50_ms | p95_ms | p99_ms | max_ms |
|---|---|---:|---:|---:|---:|---:|
| light-1.0 | 02 | 0.5377 | 0.5456 | 0.6300 | 0.8936 | 1.3493 |
| light-1.0 | 03 | 0.5479 | 0.5537 | 0.6896 | 0.8679 | 0.9694 |
| light-1.5 | 02 | 0.5616 | 0.5700 | 0.6781 | 0.8719 | 0.9648 |
| light-1.5 | 03 | 0.5661 | 0.5712 | 0.7267 | 0.8224 | 0.9203 |
| dark-1.0 | 02 | 0.5460 | 0.5455 | 0.6321 | 0.7321 | 1.0812 |
| dark-1.0 | 03 | 0.5436 | 0.5496 | 0.7254 | 0.8906 | 0.9492 |
| dark-1.5 | 02 | 0.6441 | 0.5658 | 0.6820 | 0.9184 | 0.9674 |
| dark-1.5 | 03 | 0.5710 | 0.5723 | 0.7304 | 0.8564 | 1.1419 |

| 主题 / DPR | 02 queued 首次 | 03 queued 首次 | 03 暖态 max | 03 严格门禁 |
|---|---:|---:|---:|---|
| light-1.0 | 1.4385 | 1.4074 | 0.9694 | 失败 |
| light-1.5 | 1.4791 | 1.5311 | 0.9203 | 失败 |
| dark-1.0 | 1.4196 | 1.4352 | 0.9492 | 失败 |
| dark-1.5 | 1.4246 | 1.6001 | 1.1419 | 失败 |

03 所有 queued 首次都 >1ms，dark-1.5 暖态 max=1.1419ms；其他三组暖态样本全部 ≤1ms。这些失败不归因于已修改的 router，也不以本次样本波动宣称绘制优化。

## 守卫与原始失败的保留

03 每组 forbidden attempts=[]、source_unchanged=true，内核未导入；使用独立 APPDATA/LOCALAPPDATA/USERPROFILE、offscreen、系统 Fonts，不创建下载 Task、不读取真实剪贴板、不联网/更新。每组 12 次 metadata-only 检查：4 次 Settings.cookie_spec（douyin/xiaohongshu 构造和关闭），mode 严格 none、实际返回 None、bytes_read=0；8 次仅自身临时 profile 中不存在的 `{instagram,x,threads,weibo,bilibili,douyin,tiktok,xiaohongshu}.meta.json`，mode='r'、flags=32896、exists=false、choice_mode='none'、调用链 read_login_meta。真实 Cookie 字节文件、其他目录/模式/写标志均仍禁止，原始上下文/path 保留在每组 report。没有把这些不存在元信息文件的检查等同真实凭据读取。

01 的四个 harness_error 仍保留：原错误将 Qt 尾部空 block 当作第 100,001 个链接，及过宽 Cookie 元信息拦截。02/03 只将非空数量、原始内容、尾空 block 精确分开，并限定上述 strict-none metadata 检查，没有关闭 guard。02 的预算失败也完整保留，没有覆盖目录或改阈值。

## 559 文件来源与验收边界

03 的 source-before/after 559 个文件相同，source_map_sha256=`b19b77937ea3130e43f88a929ca591684aae8f25b4e282f1be8b92de8fb16e9b`；依赖快照与 02 相同。相对 02 的 558 文件映射，只有：

- `omnigrab/core/router.py`：`707b60e277a7d5b5ae14ef8e07489630eafb3ff6eaa9b525499ac3255f97419c` → `331493386c572dd2dcd53ec781e33528a7476e8c8e2be1f677e4b72e778f7109`，上述五行守卫/注释。
- 新增 `tests/test_v018_input_whitespace_cost.py`，SHA 如上。
- `tests/tools/bulk_dispatch_bench.py`：`c4d6cd0425c078f36edcec6f180207351cfcf33f7f61ee06e7c05716637ecc25` → `7092cdd55d39b37eea6e757edfce9c68fe988ad366a3dbe4af2d5f116ebe2ddf`。这是 fastpath 之前已完成的 CLI-only 压测夹具迁移，详见 `v018-dispatch-bench-migration.md`，不是本修复新增调度器产品变化。

该映射不能冒充原两轮全部通过时的相同源码。03 测量之后的独立声明修复只改 `tests/test_v018_link_ends.py`，产品/router 字节不再变化；新的测试映射与回归证据须独立记录，不能隐含继承 03 或旧全套结论。

## 新 pin 失败的独立因果与窄修

root 第一组 17 模块定向为 1F545P/51.20s，唯一失败是 v018 路由 pin。单文本纯函数证据在 `C:/Users/lvgua/AppData/Local/Temp/og/v018-fastpath-single-text-review.json`，未导入 Qt/内核：

以下以JSON转义展示，末尾两个空格保留为`\u0020\u0020`：

```json
"www.threads.com/@newname\nhttps://web.archive.org/web/2024/\n  www.threads.com/@newname\u0020\u0020"
```

保存的真实旧 `_split_glued` 与候选放入相同当前 extract 环境，split 文本、三次 occurrences、去重后的 [Threads, archive-prefix] 和两条 Route.key 完全相同。失败 pin 的旧发布版先收集 scheme，再追加 bare 行，给出 [archive-prefix, Threads]；v018 已声明按源序收集。旧独立 helper 却无条件把旧数组的 archive-prefix 与下一项拼成不存在的 archive/https://Threads wrapper，随后拒绝合法新序。

根因不是模块状态或随机顺序：现有 P14 harvested_links 从 tests 文本用正则提取 link-shaped 字符串，route_links 排序，route_texts 用 `(i*7+3)%len(links)` 选配对。去掉新 test 时共有 2,838 links，Threads 索引 1,810、next 索引 1,321 指向 vxbsky；含新 test 时 2,848 links，索引 1,817、next 1,330 恰指 archive-prefix，精确产生该失败文本。新增 10 个 harvested 字符串与完整计算均记录于纯函数 JSON。这里不是 AST 导入执行，也没有删除或固定原动态语料。

16,055 差分语料未包含这个完整动态 text，也不含 `www.threads.com/@newname`；因此不声称差分已经覆盖它。后续单文本等义性实证补上该覆盖边界，原差分报告不改。

经 root 授权，helper 两处 archive 合并仅在给定 source 中 prefix+inner 字面真实相邻时允许；提供 text 且结果发生变化时继续执行严格源首位置顺序检查。只有独立 transformed==new 且 new==old 时才接受无需新顺序声明的不变投影；不能无条件 old==new 放行，否则真实拆分变异会恢复旧 glued 输出而逃过规则。比较主循环本来跳过等值，但独立变异反证仍要求已声明拆分发生。text=None 的历史抽象列表契约单列测试，保留兼容但不宣称它能证明真实邻接或源序。

新增 8 个正式项包含：复现文本、三链接的真实变化错序、换行/空格分隔、真实连续 snapshot、重复 snapshot、重复 barehost、丢失/伪造/非相邻假 wrapper，以及不变输出与无 source 抽象兼容。修前 5F3P/0.45s，修后 8P/0.40s；原始 logs、evidence 和前后源/依赖快照在 `v018-archive-rule-red` / `v018-archive-rule-green`。首轮整 v018 pin+linkends 为 2F83P/18.56s（`v018-archive-rule-pins`），保留全部证据：无条件 old==new 接受导致 link_ends 真实变异逃逸，以及 malformed-host-prefix+真实相邻 snapshot 的合法投影被误判 nested。前者撤去宽捷径，后者只在独立 ref_links(outer) 已识别该 snapshot 外层前缀时解释字面位置，query 中本不独立的 archive 不会因此升格；补上合法 snapshot 的错误反序与 query 假拆分负例。第二版专用项 8P/0.46s（`v018-archive-rule-green-2`）。未修改产品、旧 GOLDEN 或旧 MUTANTS；整 v018 pin 和原 17 模块回归将顺序执行并补记真实结果。


## 扩大语料后的严格收尾

第二版 17 模块回归暴露 2F552P/51.77s（`v018-archive-rule-focused-2`）：源位置的旧 nested 启发式把已由独立 trim 投影验证的短 URL 当作旧 URL 内部目标，例如 `opus/{other[` → `opus/{other`。位置判断只增加 `ref_links(outer)` 直接识别片段的前缀允许；query 内目标仍不会由 ref_links 识别为独立片段。随后原 17 模块全部 554P/51.50s（`v018-archive-rule-focused-3`），源/依赖前后不变，旧 v14/v16 pins 的真实 MUTANTS 同样实际执行。

G3 再独立静态指出两个 false-accept，G1 用纯函数真实确认，不误称 G3 已执行：重复 new 结果会被 set 比较吞去重数；保留外层 URL query 内的 bare host 可以冒充新链接。最小修复在入口拒绝重复 new URL；新增 bare 匹配只过滤仍被保留 new 外层 URL 的字面覆盖位置，并选第一个未覆盖匹配。不会把已合法拆分的旧外层整个屏蔽。

三个新增正式项分别为 `test_declaration_refuses_duplicate_result_urls`、`test_declaration_refuses_bare_url_covered_by_a_retained_outer_url`、`test_declaration_uses_first_uncovered_bare_occurrence_for_source_order`。第三项在 query 内裸域匹配与外部相同裸域之间放置 X 链接，必须选真实外部位置才可维持 [outer, X, bare] 的精确顺序，并拒绝 [outer, bare, X]。真实 extract 只用于证明正例预期，不参与声明函数决策。

原始红绿：`v018-archive-rule-g3red-4` 为 3F/0.47s；`v018-archive-rule-g3green-4` 为 3P/0.41s，两个阶段均源/依赖前后不变。未增加重复的三个 archive 分隔符正式项；改为 Temp 纯函数控制直接证明旧 helper 对换行/空格/tab 非相邻 fake wrapper 均 True，最终均 False。另两孔 True→False、外部同 bare True 保留；六个控制原始输入/old/new/输出在 `v018-archive-pure-negative-red.json` 与 `v018-archive-pure-negative-final.json`。旧 helper 来自保存的 prepared 模块，精确逆转原三个 patch 条件后取纯函数 AST；没有改旧 GOLDEN/MUTANTS、导入 GUI/内核或调用产品网络。

最终规则与反证同属 `tests/test_v018_link_ends.py`，SHA256=`cf7524bae940b081f1c0e3388e24b75ee927f4c9c3f7a8603da95d807b645514`。Ruff 与限定文件 git diff --check 通过。最终 17 模块已真实完成 **557 passed，2 warnings，51.72s**（外层 52.14s），exit 0，无超时；证据目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-archive-rule-focused-4`。两条 warning 是已有 Qt drag/drop API 的 DeprecationWarning。覆盖原 v14/v16 pins 与旧真实 MUTANTS、整 v018 的 37 pins/12 真实 mutants、23 项复杂度反证、新增 11 项声明边界，以及真实输入/短链/repaste/HTML paste 矩阵。没有因追加反证删除或固定动态 harvest。

最终 before/after 各 559 文件，source_map_sha256=`f9190baf08621205d0b492e822609b92858725608d2ed846ac8d71e2ec9b0c8a`，changed_files=[]，dependencies_unchanged=true。与 03 映射相比只修改 `tests/test_v018_link_ends.py` 的独立规则/反证，产品 router SHA 仍为 `331493386c572dd2dcd53ec781e33528a7476e8c8e2be1f677e4b72e778f7109`。产品/测试现冻结；后续完整全套由 root 统一安排，本文件不把未执行的完整回归写成通过。

G3 随后只读核对了三项原始红/绿日志、result、before/after 清单、最终文件 SHA 与 focused-4 的 557P/exit0；确认去重护栏位于 archive 早返回之前、外部同 bare 正例真正检验首个未覆盖位置与顺序。其独立记录为 docs/progress/v018-input-rule-independent-review.md；执行归属仍是 G1，G3 未复跑或修改源。
