# 0.18 GUI性能预算口径独立审查

状态：**只读解释；未改预算、产品、测试或harness，未运行新负载。** 两个完整功能／timing轮次通过，与本节性能矩阵是否达标是两类结论，不能互相替代。

## 结论先行

1. `v018-perf-results-02`四组合确实都是`budget_missed`、子进程exit1；不得因中位数较低把它们改叫pass。light/1.5的200 fresh预览有两次超过15ms；完整七列绘制的首次controlled queued在四组合均超过1ms，另有首次running和少量暖后超限。
2. **原计划写了数值，但没有明文规定cold、每次max、p99或均值。** 不应声称“首次／每个样本均≤1ms”早已是原文明确的hardgate，也不能反过来说原文明确允许只看p50。
3. 找到了810／528µs的原始原型测量代码：其“每行”实际是三个cell、每次3000行总时长÷3000，五个run的均摊结果取median。它不是单次行延迟的p50，也不是cold／max测试。当前旧正式测试同样是200次均摊、三个cell，且assert只守`<5ms`松上界。因此旧pytest绿不能证明计划1ms达标。
4. 当前七列暖后**算术平均**0.551–0.578ms，为历史均摊解释提供有利旁证；但工作量、绘图对象建立方式、DPR／QPA、模型索引都不同，不能直接据此宣布“原型同方法门禁已通过”。严格新门禁仍失败，初次及长尾问题仍要保留。
5. 建议先做有界profiling，而非立刻凭猜测改产品或单纯增加warmup。重复四组出现的首次queued超限值得定位；light/1.5两次相邻预览长尾和1.0绘制离群也需要证据。尚无连续资源遥测或调用级profile，不能把它们归咎已证明的系统忙、GC或称为flaky。

## 读取来源及其效力

| 来源 | 实际内容 | 能证明什么／不能证明什么 |
| --- | --- | --- |
| `Temp/og/v016_plan_dump.txt:499` | “每行绘制≤1.0ms（原型810µs，现在528µs）” | 明确数值目标；未定义平均／分位／cold／max、样本数或七列范围 |
| `Temp/og/audit3_visual/paint_bench.py` | 原型微基准完整算法 | 能还原所引810／528的历史测量口径；不等于后来计划逐字采纳了完整统计合同 |
| `Temp/og/audit3_visual/NOTES.md:71` | HEAD528／prototype810µs，明确3cells、当时负载46–70% | 历史结果条件；不能将当时负载推定为此次长尾原因 |
| `tests/visual/test_main_delegates.py::test_row_paint_cost` | 三delegate、200次总时长平均、松assert<5ms | 旧防退化测试；不是1ms门禁，也没覆盖七列或cold/max |
| `Temp/og/v017_plan_dump.txt:468` | 200预览≤15ms，place300≤10ms，100k粘贴阻塞<0.6s | 输入原数值目标；同样未定义样本分位／每次要求 |
| `Temp/og/v018-perf-prep/README.md`、`gui_micro_child.py` | 新first＋样本max＋first_per_state检查 | 新工程化验收策略更严格；不是独立证明它就是原预算未变的统计口径 |
| `Temp/og/v018-perf-results-02/gui/*/report.json` | 四组合全部raw samples／首次／暖身／状态首次 | 本次实际数据；本审查直接读样本并算mean及超限次数，不只引用analysis.md |

路径前缀`Temp/og`均指`C:/Users/lvgua/AppData/Local/Temp/og`。当前仓库没有`docs/progress/reference/v016_plan_dump.txt`或根目录`tests/test_main_delegates.py`；正确原计划在Temp、测试在`tests/visual/`。不存在的路径没有被当作已读证据。

## 原型、旧测试、新harness的method差异

### 原型810／528µs是“run平均值的中位数”

`paint_bench.py`明确`N=3000`。每run创建一个QPainter后才开始计时，在循环中画平台／状态／进度三格，状态轮换running／done／failed／queued；末尾先结束计时，再painter.end。返回`dt/N*1e6`微秒／三格行。对HEAD和prototype各做五run，最终对五个均摊结果取statistics.median。

QImage、view、QStyleOption在循环外创建，option在每格只更新rect；QPainter建立与end不计入其区间。无单独cold sample，无每次行样本，无p99或最大值。前几次字体／样式懒初始化被3000次平均摊薄，异常run又会被五run中位数降低影响。这是历史方法事实，不是为本次失败临时选择的统计。

其docstring称“DPR1.5 size”，但可读代码是og_env.setup(scale=1.0)、QImage(1900,60)，没有对该image设DPR1.5；因此不能直接把这个历史数字称为已证明真实DPR1.5的全行性能基线。该脚本此时没有被重新执行。

### 旧正式测试并未落实原1ms硬边界

`test_row_paint_cost`只构造PlatformDelegate、StatusDelegate、ProgressDelegate三个对象，使用轻量_Index，只返回UserRole任务或预给的文本。每个cell经`_paint`／pixels.render创建自己的QImage／QPainter／option；计时覆盖200次×三格，再除200。只用DPR1.0，主题fixture覆盖浅深，最后`assert per_row < 5.0`，docstring也说明是loose bound。

虽然docstring说every delegate，代码只有上述三种。不能依赖测试描述把它读成全七列，也不能把<5自动等同计划≤1。本次不修改这个旧测试或其阈值。

### 新harness测量了更完整的真实表格，但不是所有维度的简单超集

- 真实MainWindow／TaskModel／proxy的2000条只展示记录，scheduler.tasks为空；七列、1158逻辑px宽、32px行高，六种状态交替selected／unselected。
- 填模型时暂停viewport自动更新，使控制采样前这些记录未先被常规视口绘制。每次draw_row创建／结束一个QPainter，对七格各建option并table.initViewItemOption，取得真实proxy.index和实际委托；QImage在计时外复用。
- 七列比三格的内容范围广，但新方法每行一Painter，旧测试每格一个，而原型每3000行一个；不同索引、option、图像构建开销相互交错，不能只说“范围更大所以一定是等价更严的旧方法”。
- first_per_state是按固定顺序各画一行后的记录；queued先发生，之后共享cache已改变。它们不是六个各自全新进程的完全cold测量。row_paint.first_ms又发生在六行之后，不能将它叫首次冷态。
- 有10次row warmup和200次正式样本。gate检查first_ms、正式sample max和六个first_per_state；warmup保留但不参加gate。README的“所有样本”应理解为所标正式样本，不是所有记录的调用。
- 启动theme bootstrap约27–28ms、空主窗构建及初绘约116–125ms另列；首次受控行的1.4ms不是完整Qt／主窗cold startup。
- 当前QPA为offscreen、系统Fonts、实际DPR1／1.5；报告actual_font为Segoe UI。历史原型经screenshots选择windows QPA。不能把差异当纯产品版本回归倍数。

新harness的cold／max要求是合理的更全面诊断，但“在README叫原预算未变”不足以使新增统计条件自动成为历史明确合同。

## 本次raw数据：严格失败保留

以下mean均由`report.json.samples_ms`重新计算；p99为原harness最近秩，不是插值。单位ms，超限数不包含first或warmup，另列首次。

### 200 fresh预览（每组100次正式样本）

| 组合 | first | mean | p95 | p99 | max | 正式>15次数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| light1.0 | 11.8867 | 11.0932 | 11.4874 | 12.1688 | 12.2430 | 0 |
| light1.5 | 12.0303 | 11.3304 | 12.2429 | 19.2191 | 19.6205 | 2 |
| dark1.0 | 12.5382 | 11.0329 | 11.3218 | 11.7211 | 12.1266 | 0 |
| dark1.5 | 12.2779 | 11.0413 | 11.5183 | 11.9640 | 12.2164 | 0 |

light1.5超限是第39／40个正式sample（零起点38／39）连续两次19.2191／19.6205ms，不能删掉或用全组mean11.33说严格门禁通过。其余三组在这次first与正式max均满足15；每组五次warmup也没有超15。

fresh每次更换URL seed、spy核对实际提取数和首尾URL，spy的小额记录成本在计时内；不能把同文本缓存的耗时拿来替换。计时外setPlainText／processEvents、计时内_preview_links，因此这是同步预览调用成本，不包含输入编辑／debounce等待或整次用户操作。

199 fresh走明细分类，其mean四组16.8505–16.8987、max18.7653–19.8964ms。原文明确200条，不是“所有≤200条”；199没有被该harness赋15ms预算，所以不能额外篡改成正式failed gate，也不能把200阈值摘要结果推广成所有预览都在15内。它是0.19输入体验优化的重要旁证。

代码200分支提取后直接给批量摘要；199还逐项safe_classify、link label／input route、计数／tooltip。约5–6ms差异给出了应profile的范围，但尚不能把全部差值归因于某一个函数或作已测耗时拆账。

### 完整七列绘制（每组200次正式样本）

| 组合 | queued首次controlled | mean | p95 | p99 | max | 正式>1次数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| light1.0 | 1.4385 | 0.5560 | 0.6300 | 0.8936 | 1.3493 | 1 |
| light1.5 | 1.4791 | 0.5778 | 0.6781 | 0.8719 | 0.9648 | 0 |
| dark1.0 | 1.4196 | 0.5510 | 0.6321 | 0.7321 | 1.0812 | 1 |
| dark1.5 | 1.4246 | 0.5779 | 0.6820 | 0.9184 | 0.9674 | 0 |

补充不能遗漏：dark1.5的首次controlled running还为1.0298ms；light1.0 warmup中有1.0549ms，虽然不纳gate，raw仍须保留。四组queued首次全部比1ms高约42–48%，是稳定出现的初次成本，不只是孤立暖态离群。

正式暖态800次中两次>1，分别light1.0第191次1.3493、dark1.0第63次1.0812；p99都<1不意味着每次≤1。新严格row gate四组均失败。均值和median约0.55–0.58只支持“典型／均摊成本较低”，不能作为所有调用达标的替代结论。

### 另外两个原输入目标

- place300：首次0.7165–0.7596ms，各组正式max0.5066–0.6726ms，四组在本次定义下满足≤10ms。它是现有big-text as-is分支，不是300条逐个分类／去重耗时；第二次相同300行留600行是单列的现有行为，不冒充快速去重。
- 100k：首次179.3321–183.2267ms，正式max179.4798–182.9385ms，均严格<600ms。真实100000非空链接附一个正常尾换行，共100001 blocks，文本与前六行摘要逐次验证；不是把99999冒作100000。第二次粘贴因行上限拒绝另报，不计成功插入预算。
- 因而输入两项确有达标证据，但不足以改变整个矩阵四个exit1。此处<0.6s仅同步插入与有界预览，不代表批量导入／写库／下载已在0.6s完成。

## 诚实分类及下一步依据

| 观察 | 分类 | 建议 |
| --- | --- | --- |
| 四组strict row fail；light1.5 preview fail | 新harness定义下真实未达标，必须保留 | 不改JSON状态、不删first／长尾、不拿p50叫pass |
| 历史原型用run均摊、旧正式测试用200平均且<5 | 原计划统计合同未明确，已有历史方法可溯源 | 分开报告历史比较与新cold/max；如需确定发布统计合同，由主代理明确记录，不能本次事后默改门槛 |
| 七列warm mean均<1 | 有利的稳态成本证据，不是所有调用证明 | 可保留数字作为历史均摊解释的旁证；不得声称已复测同一三格原型基准 |
| queued首次四组都高；另一次running首次高 | 可重复的初始化／路径成本，应profile | 分解第一次QPainter／option、逐委托、字体／glyph／样式调用；懒初始化只是候选原因，未被证明 |
| 两次预览相邻19ms、两次暖态row>1 | 有界长尾，原因尚不明 | 下次诊断记录GC／线程／资源条件与慢sample对应区间；协作锁只防合作任务，不是连续CPU／磁盘遥测 |
| 199明细稳态约16.9ms | 没有本次正式15ms gate，但真实体验值得优化 | 对extractor、source获取、分类／route、label／tooltip分段profile；不以缓存同一文本绕过fresh工作 |

**建议需要profiling；目前不足以指定某个产品优化为唯一正确修复。** 优先解释四组合稳定first-row成本和199／200不同路径，再看长尾是否由同一热点造成。不能为了降低数字删安全边界、缩小计数范围、提前画过测量行或增加warmup来隐藏first。

后续诊断run应单独命名、带锁／隔离／source SHA和完整raw，插桩耗时只用于归因，不替换无插桩预算结果。优化若改变产品，需重新快照与适当回归，再在同一未放宽harness下完整四组合执行一次；原02失败仍保留，不重复择优。

若主代理选择另建**历史可比**的三格3000行均摊／五run报告，也应与七列cold/max并列，写清它回答的是不同问题；不能把它作为删除本次strict failed的理由。本审查没有批准这种新测试或改变任何验收预算。

## 来源与限制

02四个child报告source_unchanged，外层source-verification也为changed_files=[]，558文件／依赖／HEAD冻结映射SHA为`ebd866213a2b08d860ee92b18205e7ef0333c4dc6201bd1dbf33a1bc8a87701a`。执行harness hash另见executed-harness-manifest.json；01的harness_error和debug输出仍保留，不冒充产品性能失败或从记录中删掉。

本次只有协作锁与无其他计划内负载的记录，没有连续CPU／磁盘遥测。字体、QPA、DPR、payload与计时边界必须随数字一起引用；本结果不证明真实平台、GPU／合成器整帧、全视口或24小时运行性能。capacity／bandwidth／BT／soak是独立阶段，不由本GUI报告代替。
