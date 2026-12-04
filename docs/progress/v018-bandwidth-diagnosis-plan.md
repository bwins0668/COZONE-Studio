# HTTP带宽未达标：只读核对与有界诊断计划

状态：**chunks4失败未解，不是pass或发布批准。** 本次不执行负载、不占benchmark锁、不改产品／门槛／正式测试。fullgates的YT／BT仍由父代理收尾；这里不提前推断其结果。下文准备的诊断只在Temp，尚未执行／验证。

## 当前实际结果

原始`C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/bandwidth/raw.log`的HTTP三次为：

| 运行 | 2GiB时长 | MiB/s | client CPU秒 | 全机busy% | 请求／最大并发 |
| --- | ---: | ---: | ---: | ---: | --- |
| chunks4-1 | 23.42s | 87.4 | 1.81 | 3.7 | 513／4 |
| chunks4-2 | 24.12s | 84.9 | 1.31 | 4.3 | 513／4 |
| chunks4-3 | 21.61s | 94.8 | 1.86 | 3.5 | 513／4 |

median87.4低于原90MiB/s门槛，第三次94.8不能替代三次median。每次512个4MiB子请求、无超过4MiB请求，另有Range探测；现有内容／大小检查通过。limit5为5.0MiB/s只证明任务限速路径正确，不能证明不限速路径一定达到90。busy3.5–4.3是全机平均，不证明任一线程、等待、线路供给或I/O都没有瓶颈。

## 下载代码与历史来源

直接读取工作区原始bytes及`git show`结果比较，未checkout／改树：

| 文件 | 当前／HEAD a1f8978／v0.14 328b6f3 |
| --- | --- |
| omnigrab/engines/base.py | 三者逐字节相同，86404字节，SHA256 `0a4d5ad650836ca61be99a6e2d04b3433c68067f82aef5cc83cdf887f133584b` |
| tests/tools/bandwidth_bench.py | 三者逐字节相同，SHA256 `e771dbf39977219058e1f73e07946b0988dc5aa4e424854d8865678ce2f1e6f8` |

因此90MiB/s是既有三次median gate，不是此次新harness加严。base字节相同排除了“此文件新增代码差异”这个解释，但不证明运行行为必然相同：调用配置、依赖、响应供给和执行条件仍需控制。

历史README记录的是BT在该机器的目标及83–106MiB/s等观察，不能拿其当HTTP chunks4三次≥90的原始成功记录，也不能搬用历史作者对BT磁盘的解释作为此次HTTP原因。本次已读材料未提供同源、同环境、相同513请求的历史HTTP三run完整绿报告，故不宣称已做有效历史性能回归对照。

**是否马上跑历史base对照：不建议把同一字节base再复制一份作为第一诊断。** 它只是重复同一代码，无法区分线路供给与消费者。若后续怀疑外围配置／依赖变化，可以用完整冻结HEAD及同一依赖／新诊断driver单独隔离对照；不能只换base文件便称已还原历史环境。

## 原模拟线路与计时实际如何工作

`bandwidth_bench.serve`为单独进程的ThreadingHTTPServer：

- 共享LINK＝117MiB/s、每连接CAP＝40MiB/s、每请求LATENCY＝20ms，body按256KiB送出，16MiB确定性随机pattern循环。
- 全局`link_wait`在锁内计算`start=max(now,link.t)`，预占`n/LINK`并在锁外sleep；这是速率上限排程，不是保证接收端每秒一定拿到117的供给承诺。
- 每连接在write之后按`t0+sent/CAP-now`再sleep。两种wait可能相互重叠／抵消，不能直接把它们相加说“双重限速”；实际需记录请求的wait与真实醒来时间。
- 每个4MiB请求都要付20ms请求延迟；多连接会重叠，不能把512×20ms直接加成墙钟耗时。
- `wfile.write`也可能等待消费者。若只看服务端送得慢而不量write阻塞，会把消费者背压误判为供给不足。

MediaDownloader的chunks4为四个range worker、各连续4MiB子请求；每256KiB写part、flush后才advance，保存chunk map时按1秒节流fsync／原子sidecar，最终清稀疏并完成命名。任务RateLimiter在limit=0时立即返回，仍保留正确性保障。不能为了吞吐诊断擅自去掉flush、fsync、4MiB请求规则或续传记账。

原速率以server记录的first到fetch返回计时，二者使用同机time.time，内容核验在区间外。源码进一步核对：生产探测是open-ended `Range: bytes=0-`，读到响应头后关闭，并非1字节探测；server.first在body write**之前**记，因此可能是随后已关闭探测请求的发送尝试，不代表确认交付的首字节。它不等于完整fetch wall time，也不是纯body发送耗时。原server.last记在请求末尾CAP sleep之后，可能晚于最后body write，不能直接用它当最后字节实际交付时刻。诊断必须保留原计时，同时另记真正有效payload的write起止，不悄悄改正式分母。

`/reset`清多数统计但不清active或link.t，也不等待前请求全部退出；当前是否存在跨run遗留未被观测，不能称已证实计时bug。下一诊断每阶段用新server，记录active与每request时间，避免混淆边界。

## 下一次仅两阶段的有界诊断（待批准运行）

保持117MiB/s共享／40每连接／20ms／4MiB／2GiB／4并发／513个数据请求，参数不改、不重试择优；两阶段分别独立fresh profile与fresh server，A＋B合计300秒总期限覆盖启动／测量／清理，沿用合作锁、原生二进制合并日志。报告`budget:null`，**诊断结果不提供pass，也不替代原三runmedian**。

### A：原MediaDownloader，一次精确插桩

保持同一冻结base及原客户端设置，首次2GiB下载。只计时／聚合，不改变返回值、读取大小、写入／限速／错误顺序：

| 位置 | 最小记录 | 用途 |
| --- | --- | --- |
| server请求 | Range、request ID、起止、bytes、active、异常 | 对应513请求及512个4MiB完整body，单列open-ended探测提前关闭／重试 |
| server LAT／LINK／CAP wait | 计划wait、实际耗时、超出计划的分布 | 看上限排程与实际供给间隙，不猜操作系统原因 |
| server write | 累计／max阻塞、相邻发送间隙、首次／末次实际write时间 | 区分主动wait与消费者背压；不能把write慢自动说成线路不够 |
| client Session.send／响应头 | Range、耗时、status、connection复用条件 | 区分请求切换／等header与body读 |
| client iter_content | next等待与yield到下次next的消费间隔 | 观察网络等数据和应用处理之间的占比 |
| client part write／flush、fsync、chunkmap.save | 次数、累计／max耗时、线程、force标记 | 定位生产消费者中的具体段；嵌套时间不能重复相加 |
| 完成阶段 | 最后收到body→fetch返回、总fetch monotonic、原first→fetch | 保留原门禁口径，并拆出完成命名／保护保存的尾部 |

server只保留每request聚合与少量桶，不每256KiB打印／写JSON；client也在内存聚合，结束后落盘。实际requested／observed bytes都验证，校验阶段独立记时。插桩本身有成本，结果只用于归因，不拿它覆盖原raw gate。

### B：同模式供给排空对照，不写payload文件

同样先做open-ended `Range: bytes=0-`、检查响应头后关闭的探测，再四个线程各管512MiB、连续4MiB请求，Session／adapter参数与A一致，iter_content同256KiB。512个有效payload body全部读完，共精确2GiB，把**每个字节**与相同确定性pattern比较；可预分片pattern避免每block构造大对象。探测提前关闭是生产路径的显式匹配，不能改成`bytes=0-0`，也不能把额外2GiB的探测body全读完再称工作量相同。不是对有效payload不读body、只读header或把接收丢弃称校验成功。只占有界块缓冲，不把2GiB放内存。

这里省去payload磁盘写入是明确的消费者对照，不是修改生产下载路径。仍记录校验成本、读等待与server write背压；校验本身若成为瓶颈，也不能把这个对照叫原始线路最大供给证明。

### 如何解释，不提前猜原因

- B也明显低且server主动wait／实际唤醒间隙占主导、write背压低：有依据进一步审模拟线路供给，但仍需排除校验成本，不能宣布生产无问题。
- B能供给足够，A较慢且server write等待／client处理间隔较大：定位消费者路径；只有具体write／fsync／map等记录才能说哪个段慢，不能直接归因存储硬件。
- 两者都慢但实际指标不足或互相矛盾：报告诊断未定，不自动加跑一堆矩阵、调LINK/CAP、换盘或提高阈值。
- 进程／安全／校验／513请求形状任何不符：harness error，停止，不输出性能pass。

本计划不使用YT或BT的通过来替HTTP失败开脱：二者连接数、流数、server和计时口径不同。它们完成后只作为补充线索分别收证。

## 执行与历史对照的后续门槛

待当前fullgates结束、锁释放，由父代理安排静机窗口。阶段A与B只各一次、按顺序，合计300秒，失败即保留，不自动重新运行。只允许停止本launcher实际创建且仍存活的子进程树；不按进程名扫杀，不偷取已有锁，不使用用户目录／外部平台。

若必须改server插桩，保留原serve源码摘录、hash与instrument diff，参数／排程算法逐句核对；未执行的准备只可叫“静态准备”，不能叫验证通过。若无法证明插桩没有改变原时序语义，应停止在详细设计，不将其当校准结果。

诊断得到明确可行动证据后再决定是否优化或修模拟器。若有代码变化，分别说明产品还是测量工具，保留此次87.4失败；最终仍用冻结的正式gate、原三run／median≥90、内容／range验证重新完整收证。没有诊断数据前，本问题继续为失败未解。

## Temp静态准备交付（未执行）

目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-bandwidth-diag-prep-20261113`。

| 文件 | 已准备的内容 |
| --- | --- |
| README.md | 未来执行命令、指标解释、退出／锁／observer effect边界；明确不是执行验收 |
| launcher.py | 显式`--run-diagnostic`才启动；同一合作锁O_EXCL、不抢已有锁；A→B各一次，280秒工作＋20秒清理、独立300秒watchdog；仅保留Popen HANDLE的自身孩子 |
| client.py | 原base.MediaDownloader＋模块局部包装聚合；全文件区间外核对；相同open-ended探测＋四lane全字节校验drain；无Cookie、仅自身loopback端口 |
| server_instrumented.py | 由当前原serve源码定点文字替换生成；保留原LINK／CAP／LAT／Range及first/last算法，附逐请求内存聚合，最多1024条 |
| serve.original.py.txt／base.original-excerpts.py.txt | 实际原始函数摘录，未重写成伪代码 |
| server-instrumentation.diff／manifest.json | 原serve至插桩serve的完整差异；base／原bench／三个脚本bytes与SHA |
| build_static.py | 只读AST摘录／生成／AST解析及compile代码对象，**不exec／不import项目／不启动准备脚本** |

此次只执行静态生成器及只读文件核对；三个未来运行脚本经过AST解析和不执行的compile。**没有运行launcher／client／server，没有下载、合作锁占用或吞吐结果。** 静态检查不是prep通过；锁冲突、超时终止、真实client wrappers和异常退出均未运行验收。未来必须由父代理在原fullgates结束后复核／安排。

服务端插桩增加monotonic／聚合及少量锁，会影响排程，observer effect尚未量化。`write`耗时是Python socket交付调用，不是对端已接收；粗略write间隙也不能证明物理线路供给。客户端save／fsync计时存在嵌套，A校验在区间外、B校验在区间内，不能直接把差值全归于写盘。

准备稿严格检查max_active＝4：若已取消probe短暂与四条range重叠形成5，即使只有四个payload worker，也先保留原JSON并报harness形状不匹配；不会自动等待／改参数让结果“通过”。300秒watchdog仅止自身直接孩子及当前launcher，不猜其他PID；总超时保留锁供人工核对，不能自动删锁重跑。任何未覆盖准备风险保留为诊断工具限制，不升级为已证产品漏洞。
