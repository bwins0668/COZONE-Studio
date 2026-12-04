# v0.18 完整带宽门禁：真实结果

2026-11-13，隔离临时profile、本机HTTP模拟线路与loopback BT；未访问真实平台、账号或BT网络。原门槛、三run取median和6GiB BT载荷未改，运行期间无其他重负载。

外层session16839已exit1，实际928.328秒；原始目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-final/bandwidth`，`raw.log` SHA256 `8226a4f5556685d7e1ce4d75798269273a287398e2dcc49f570268d94778535a`。`bandwidth.json`与`launcher-result.json`保存全部结果和环境。前后558文件、锁依赖、HEAD保持不变；此后才修改router空白fastpath及其反证，不能把该后续代码说成运行时已有。

| 门禁 | 实测 | 原门槛 | 结论 |
| --- | --- | --- | --- |
| 1GiB稀疏预分配 | median0.0007s，三次0.0052/0.0007/0.0007 | <0.1s | 通过 |
| HTTP四分块2GiB | median87.4MiB/s，87.4/84.9/94.8 | ≥90MiB/s | 未达标 |
| B站子请求上限 | 各512个4MiB子请求，0超过上限 | ≤4MiB | 通过 |
| 5MiB/s任务限速 | 5.0MiB/s | ±10% | 通过 |
| YouTube两流2176MiB | median93.8MiB/s，96.4/93.8/87.0 | ≥90MiB/s | 通过 |
| BT S2，16做种节点 | median104.6MiB/s，67.3/109.0/104.6 | ≥114MiB/s | 未达标，原工具标磁盘受限 |
| BT S5，上传限速相对吞吐 | capped118.9 / uncapped91.9，ratio1.294 | ≥0.95 | 通过 |

S5比值仅是规定的三run中位数比较，不证明限速会让下载更快。S2三次disk_probe82.4/94.5/120.5MiB/s，均有磁盘提示、rc0且errors=[]；这是本机观测，不是已证明所有吞吐差额都来自存储。HTTP全机平均busy3.7/4.3/3.5%也不能排除单线程、供给调度或等待瓶颈。

HTTP生产base和原benchmark与HEAD及v0.14逐字节相同，参见 `v018-bandwidth-diagnosis-plan.md`。两阶段诊断初次实际执行于 `Temp/og/v018-bandwidth-diag-run-8a33d958c41c4aeaa52f041e8e60c08a`，22.171秒、exit1/harness_error，所有自有进程已清理、锁已释放。A已经完成2GiB，513请求/512个4MiB均正确，但总handler max_active5被诊断的新校验拒绝，B未启动；不能称完成诊断或性能通过。

原始时间轴后续独立复核表明：取消的probe在首块后CAP等待，第二次write才发现连接关闭，与四个尚在等待响应头的媒体handler短暂重叠；排除probe后实际媒体lane最大4，每lane最大1。原门禁仅记录总max_active，没有要求它恒等4。下一诊断应明确区分probe和媒体请求，保留总5及其完整事件，不能简单删校验、改117/40/20ms/4MiB/2GiB参数或90门槛。

本机现有Python3.12.10实测clockinfo为monotonic=GetTickCount64/resolution0.015625，perf_counter=QueryPerformanceCounter/resolution1e-7，time=GetSystemTimeAsFileTime/resolution0.015625。原server仍用monotonic安排约2.14ms的256KiB/LINK时间片。量化是待验证的调度因素；当前不得据此宣称87.4的唯一原因。修订诊断只用高分辨率时钟观察耗时，原排程不变，待root统一执行；原两个未达标项继续开放。

此次只证明上述定义的本机模拟负载。完整门禁整体仍exit1，不能以五项通过、单次94.8或诊断采集替代原失败。浸泡、冻结包与正式交付另行验收。

## r2两阶段诊断：实际完成，原门禁失败继续保留

root于2026-11-13顺序执行session63542，exit0。目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-bandwidth-diag-run-0997b0206144486386e4a8daf9475982`；外层43.562秒，`status=diagnostic_complete`、`budget=null`、`not_a_gate=true`、`cleanup_errors=[]`、未超过300秒界限。这里的complete只表示诊断完整，不是带宽pass。两个client均exit0；server_exit1来自launcher在收证后对自身server执行的终止，server原生日志为空、无额外异常或timeout记录。

独立复核只读取既有JSON／native日志／冻结源码，未重跑下载、读取2GiB payload或改产品／测试／benchmark。诊断保留117MiB/s共享、40MiB/s每连接、20ms请求延迟、256KiB读取、4MiB子请求、四lane、2GiB，以及open-ended `bytes=0-`读取响应头后关闭的探测。每阶段使用新server与独立profile，属于与原三run复用server不同的有意诊断隔离。

### 完整性与并发证据

| 检查 | A 原MediaDownloader | B 不写payload文件的排空对照 |
| --- | --- | --- |
| 数据请求 | 513＝1 probe＋512 media | 同左 |
| 有效Range | 唯一512个、每个4194304B，完整覆盖2GiB | 同左 |
| lane分配 | 4 lane各128请求，实际线程og-chunk-0至3 | 4 lane各128请求，实际线程drain_0至3 |
| client精确并发 | media峰值4、每lane峰值1，全部close后归零，other0 | 同左 |
| server精确并发 | handler及pending media峰值均4、每lane峰值1，最终全零 | 同左 |
| 原server total max | 实际4，原值保留 | 实际4，原值保留 |
| 顺序事件 | server1538、client1026，序号完整 | 同左 |
| 有效body／内容验证 | 写入并逐字节核对2147483648B，8192块，验证在fetch区间外 | 接收并逐字节核对2147483648B，8192块，验证在读取区间内 |

server每阶段均有513个start、513个end、512个最后body发送后／最终CAP前的独立事件；独立离线逐事件重放后，server总数／kind／lane／pending及client生命周期计数逐项一致，并独立核对512个Range无缺口、无重叠。512个media row均成功写完4MiB，无error。probe各成功向socket写出256KiB，第二次写识别`ConnectionAbortedError`，符合客户端只读头后关闭，不能把探测当额外完整载荷。父进程与client保存的server-metrics JSON逐字节相同。client聚合与生命周期已在shape断言前保存在`client-metrics-before-shape.json`，没有重演首稿聚合因assert而丢失的问题。

首稿run-8a33d958c41c4aeaa52f041e8e60c08a的exit1／totalmax5及B未运行完整保留。r2这次total4不回写首稿5。原稿可见5区间是取消probe与四media重叠；原粗时间戳不能排除同tick内更短重叠，因此r2用锁内计数与顺序事件证明本次并发，未将旧区间粗略重扫说成精确微秒证据。

### A／B观测结果

| 指标 | A | B |
| --- | ---: | ---: |
| 原first→返回口径 | 20.780568s／98.553611MiB/s | 20.631589s／99.265256MiB/s |
| QPC fetch墙钟 | 20.804183s | 20.655125s |
| client CPU | 1.890625s | 1.203125s |
| 验证区间 | 额外0.836501s，区间外 | 包含在读取区间内 |
| 最后收到body→返回 | 26.390ms | 0.310ms |

B本次快0.711645MiB/s、约0.72%，fetch少0.149059s。只有顺序各一次，服务端／消费者都存在观察器成本；A验证区间外、B验证区间内，不能把这0.149秒当作生产写盘开销的因果估计或上界，也不能称差异已有统计稳定性。单次A超过90只表明这次诊断条件下达到了该数值，**不替代原87.4／84.9／94.8三run、median87.4<90的失败**。

### 供给与消费的具体开销

以下“累计”是同类调用的线程时间之和，包含并行／部分嵌套；不能相加当整个下载墙钟，不能直接除以4声称每项贡献。

| 观测位置 | A累计／最大 | B累计／最大 | 可支持的判断 |
| --- | --- | --- | --- |
| server media响应延迟512次 | 10.387697s／20.936ms | 10.380752s／20.959ms | 规定的20ms逐请求延迟实际存在，四lane会重叠 |
| server LINK计划等待8192次 | 65.863308s／17.094ms | 65.574239s／17.094ms | 共享排程预约等待，117是上限，不是保证实际交付速率 |
| server LINK实际等待 | 68.003294s／17.895ms | 67.760059s／17.902ms | 两阶段均以同一供给排程等待为主要观测量 |
| server LINK超过计划等待 | 2.139986s／1.579ms | 2.185820s／0.907ms | QPC可见等待耗时；不能拿这些跨线程累计量直接解释原三run差额 |
| server CAP实际等待 | 2.120884s／10.286ms，504次 | 2.292293s／12.643ms，551次 | 每连接上限仍起作用，不是已关闭CAP的空线路对照 |
| server socket write | 1.011972s／39.453ms | 0.891981s／1.049ms | A有一次较长局部写调用；无对应逐block因果时间线，不能直接归因磁盘或fsync |
| client响应头513次 | 10.683596s／21.933ms | 10.718960s／44.683ms | 包含规定延迟与请求处理，不是纯网络吞吐 |
| client iter_content next | 66.620547s／26.555ms | 70.656453s／31.051ms | 主要在等读取完成；也包含协议／socket处理，不能全称server idle |
| client part.write8192次 | 1.186796s／33.409ms | 无payload写盘 | 显示局部写成本，未显示持续压倒供给等待的消费者成本 |
| client part.flush8193次 | 13.744ms／0.069ms | 无 | 本次flush观测较小，不据此推广到其他存储 |
| client fsync20次 | 71.959ms／31.283ms | 无 | 有局部耐久保存延迟，保留产品保障，不支持删除fsync |
| client chunkmap.save | 节流调用8192次94.679ms；force6次4.314ms | 无 | 包含fsync／sidecar等嵌套，不能再次累加 |
| client sidecar写26次 | 15.383ms／0.948ms | 无 | 含原子replace；os.replace指标27次含26次sidecar与一次成品命名，不是27次成品改名 |
| client clear_sparse | 23.619ms | 无 | 与A最后body→返回26.390ms相符，是本次小的完成尾部 |
| client纯字节比较 | 168.269ms，区间外 | 252.638ms，读取区间内 | B也有真实消费者工作，不能称完全零成本的线路上限 |

为避免只看跨线程累计，另按实际最晚结束lane读取：A lane1的handler跨度20.748794s，其中LINK实际等待17.250361s、响应延迟2.599934s、CAP0.470159s、write0.283362s；相邻handler间正间隙累计0.103887s。B lane0跨度20.638381s，对应LINK17.078454s、延迟2.592561s、CAP0.631345s、write0.223080s、间隙0.073562s。这是各自同一lane顺序观测，表明本次媒体关键路径主要在共享的模拟供给／规定请求等待中，不能等同为原失败唯一根因。

`consumer_gap` A7680次累计1.353831s、B8192次累计0.279816s；A在每个请求完整后break，最后一块yield后的间隙没有再次next记录，而B会迭代到结束，次数并不相同。不得直接相减当完整消费者成本。服务端最大write-start间隙为A27.790ms／B28.567ms，但这个粗指标含预期LAT／请求边界且未标记最大间隙的具体阶段，不能据此宣布存在同等时长的非预期断供。

### 时钟、仍未证明的原因与建议

两阶段的client／server均记录相同clockinfo：GetTickCount64 monotonic分辨率15.625ms，QPC/perf_counter分辨率0.1微秒，time.time使用GetSystemTimeAsFileTime、分辨率15.625ms且可调。r2仅观测时长／细事件使用QPC，原LINK/CAP仍用原monotonic、原first/last仍用time.time；原九条调度／记账AST已静态对照不变。旧观测中“2ms wait实际0”不能当作无等待，r2已得到非零QPC实耗。

**可以确认：** 本次A/B内容、请求形状与四媒体lane正确；不写payload的B没有出现明显高于A的吞吐；生产端有局部写／fsync／完成尾部成本，但本次没有证据显示持续的产品I/O瓶颈，也没有从这组诊断发现必须立即修复的产品正确性缺陷。

**仍不能确认：** 原87.4失败的唯一原因、原模拟器是否在每个时段供给了预期有效带宽、monotonic量化对三run median的净影响、原运行时的存储／系统状态、以及如果更换排程时钟是否改善而保持同一线路定义。没有服务端CPU／逐block完整调度轨迹，write调用也不等于对端实际消费；这些均不靠猜测补齐。

建议保持当前产品／测试／benchmark冻结，不因这一次诊断更换时钟、减少耐久保存或放宽90门槛。若要关闭带宽目标，后续需父代理另行安排相同正式原gate的三run收证；如仍失败，再基于明确的供给调度／消费者因果对照决定修工具或产品。本次不自动重试，不以A98.5536、B99.2653或NULL budget覆盖HTTP未达标；BT S2未达标也未由这次HTTP诊断解决。此判断仅区分“尚无须立即改正确性代码的证据”和“性能目标仍未关闭”，不构成发布批准。

### 原始证据定位

所有路径以下述run目录为根：`C:/Users/lvgua/AppData/Local/Temp/og/v018-bandwidth-diag-run-0997b0206144486386e4a8daf9475982`。

| 文件 | SHA256 |
| --- | --- |
| status.json | `fcf94efcee4ef653c9af71544e0048304fcdcf5dcc3ab3ff42cf2e0340550e8c` |
| manifest-used.json | `a298378e9f26d2e7a721e4fd1f5597c99b34cc21b0c37af838e3eaf45e575f49` |
| production/result.json | `d1b5a3667c12569e895bce84f17215dd8bcdd06ae36bdb9c5d327da2d32930c5` |
| production/server-metrics.json | `cb085acba75abd38a6482411b8832bc41dd710625728b9bca10b90a294ad7ed7` |
| production/client-metrics-before-shape.json | `8a5a29d60863968c0b21375544aca419c54ef75c0ea1539cd51456339127ac9b` |
| drain/result.json | `0559ab90da9d279613593bd4a14473afcea239210a74e6c927ea483d5fdf9d13` |
| drain/server-metrics.json | `d6600deae3374362a75b699bab61215d76ec91abdc16e97f9c62c387e5f44099` |
| drain/client-metrics-before-shape.json | `b87a95e4a558b6e5fcf481fb6d6b5381f13bff06d20d839c9a070a9a3957cb5f` |

诊断manifest所列base／原benchmark仍分别为`0a4d5ad650836ca61be99a6e2d04b3433c68067f82aef5cc83cdf887f133584b`／`e771dbf39977219058e1f73e07946b0988dc5aa4e424854d8865678ce2f1e6f8`；client／server为r2修订稿而非原无插桩gate。该manifest只冻结其五项运行输入，不能冒充原558文件的全源码快照或新的完整两轮功能／计时验收。
