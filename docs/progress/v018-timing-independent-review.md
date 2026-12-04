# timing-G3两项修复的独立只读审查

状态：**只读审查完成；没有重新测试、实现或修改产品／测试／工具。** 当前完整链functional-C→timing-B→functional-D→timing-C由父代理执行，本记录不替代其结果。

## 结论

在读取的源码、正式反证和原始E2E证据中，**未发现这两项修复本身仍有已证实的阻塞问题**：订阅保存恢复了专用“最后一次移除前备份”的既有语义，同时仍经过原durable写入与只读／损坏保护；批量启动通知用完整快照去重，相同快照不重复发布，真实变化、单批恢复和空后新保持仍能更新。

原升级1F4P不能删掉或叫偶发通过。它失败于后续硬编码pending数量，与之前允许的第六条IG状态存在分支不一致；目前改成依赖该已验证状态的精确数量，最终5P与轨迹相符。此结论不等于证明两种调度分支都已有完整flow JSON，也不代表整个项目发布验收已过。

## 实际读取的来源

- `docs/progress/v018-timing-g3.md`。
- 产品`core/subscriptions.py`、`gui/mw_bulk.py`；另读`core/durable.py`、`core/bulk_dispatch.py`／`bulk_queue.py`、`gui/notice_bar.py`及相关订阅界面调用点以核对真实语义。
- 正式新增`tests/test_v018_timing_g3_review.py`12项、修改后的`test_v018_subs_durable.py`，以及旧完整升级E2E的相关行断言、claimed清零、重启及回退／前滚断言。
- `C:/Users/lvgua/AppData/Local/Temp/og/v018-g3-v016-complete/bulk.log`、`upgrade.log`，对应`bulk-workers/master-56416.jsonl`、`upgrade-workers/master-65776.jsonl`及trace。
- `C:/Users/lvgua/AppData/Local/Temp/og/v018-g3-v016-upgrade-recheck/upgrade.log`、`workers/master-42180.jsonl`、trace及`flow.json`。
- 文档中的`evidence/...`是相对`docs/progress/`，真实位置为`docs/progress/evidence/`。本代理初次误按workspace/evidence读取，得到不存在，随后定位并实际比较了五份快照；未把未读到文件当作无变化。

当前三个文件的SHA与G3交接一致：

| 文件 | SHA256 |
| --- | --- |
| core/subscriptions.py | 1dd51500220917e3673e4c3f5d700d118e1cfb76294fed1c5eaebf648fa71e3d |
| gui/mw_bulk.py | 6e506922cb63b9e2bd31c51ab6f4dfcf13dbb8daf91c50d8626ba838f0a3a08e |
| test_v018_timing_g3_review.py | 6f40e287a559a3defa023e970b0729fbb8fecb961642642a89eddf87754df496 |

## 一、订阅专用备份与durable保护

### 变更实际做了什么

`SubscriptionStore._write`仍调用`durable.atomic_write_text(f, serialized_items)`。省去`keep_bak=0`后，该参数使用既有默认`None`，只是**不把被替换的当前文件自动复制到同名.bak**。没有退回直接覆盖主文件，也没有换掉durable实现。

实际写链仍是同目录临时文件→write→flush→`_sync/fsync`→有界占用重试的`_replace/os.replace`；失败清临时文件并向上抛OSError，save记录save_failed并返回False。durable原有“不支持fsync时警告、满盘异常仍抛出”的具体语义没有因本改动变强或变弱，不能概括成已验证任何硬件断电保证。

`.bak`由`_write_backup`显式保存移除前items；remove先调用它，再修改内存／保存主文件。普通save、rename、undo和重启后的编辑不再轮转该文件。这正是原`BACKUP_SUFFIX`注释、GUI“移除前列表”及U2旧断言的语义，修正前的普通轮转会在undo替换主文件**之前**先破坏该专用备份，即使主文件替换随后失败也无法挽回。本修复移除了这一破坏步骤。

### 保护链逐项核对

| 边界 | 当前真实路径 | 正式证据／范围 |
| --- | --- | --- |
| 被占用只读 | load的locked→read_only；save、显式备份、restore、start_over均拒绝；相关编辑也有read_only守卫 | durable测试真实Windows共享锁，分别有／无备份，主文件字节不变、无.bad |
| 主文件损坏且备份有效 | durable先另存损坏原件，再load备份；只有原件成功保留或主文件不存在时才写恢复的主列表 | 损坏模式×备份有／无矩阵，核对.bad字节与恢复数 |
| 无法另存损坏原件 | result保留原路径；store.damaged指向主文件，save拒绝；start_over与restore也拒绝覆盖 | 正式set_aside失败反证；不是把另存失败当成可直接重建 |
| 坏主文件且备份被占用 | durable返回locked，不移动两个文件 | 代码路径仍在；本次没有新执行该组合 |
| undo主写失败 | 内存可恢复，主文件仍是移除后的原子旧版本；save_failed非空；专用备份仍是完整移除前字节 | 新正式test_a_failed_undo_save_cannot_destroy_the_pre_removal_backup |
| 手动restore写失败 | 恢复原items和damaged标记，返回-1；不声称写回成功 | durable正式test_a_failed_manual_restore... |

本轮没有在私有_write里新增保护检查，但它只作为save与_write_backup的内部原子写方法；两个公开写入口的read_only／damaged保护仍在，不能因为原子helper自身可写就推断公共UI绕过保护。

### 反证的强度与有限边界

- 新三条备份反证不是只比较订阅个数：直接核对移除前备份字节、undo后主字节、跨普通保存／重启后的备份字节，并在真实durable._replace失败时核对主／备份各保留哪个版本。
- durable夹具改成真实add→remove→undo→add，合法构造bak一项／main两项；随后损坏、占用、readonly原矩阵仍保留。首测从“每次save滚动”改为严格“显式移除备份不变”，是纠正错误测试合同，不是隐藏数据丢失。
- **能力边界**：没有发生过显式移除时，普通保存不会新建这份专用.bak；最新普通修改也不保证进入它。损坏后它可能恢复到最后一次移除前的列表。这是明确的恢复来源语义，不能宣传为“每次保存都有最新滚动备份”；本轮未新增另一个滚动备份路径。
- **未扩大为已验证的UI保证**：失败undo正式反证允许内存返回1且save_failed，同时主文件不变；现有GUI.undo_remove随后写UNDO_DONE，没有在该分支拼接_save_warning。本代理没有重跑失败写入的真实UI，因此只记录“本组证据不能证明撤销写失败的可见反馈已完善”，不将它升级为已复现的新漏洞或备份修复阻塞。核心字节保全已经有独立正式反证。

## 二、批量启动保持快照幂等

### 同快照只发一次，真实变化仍可见

`_bulk_startup`对正数held计算`tuple(sorted(held.items()))`，签名含**批次ID与各自数量**，不是只比总数。只有成功走到notify调用后才记签名；dispatcher未初始化时提前返回，不会消耗一次发布机会。

相同签名再次来到直接返回，解决启动hook和dispatcher.prepare快照两入口双发；用户关闭当前提示后，同签名也不会擅自复活。不同批次即使总数相同仍是新签名；同批次的数量真的变化会重新发布精确数量和对应继续动作。

空快照将签名清为None。正常事件入口`_bulk_updated`在空后drop旧HELD_KEY；继续全部先清held并刷新签名，再把真实resume交给dispatcher并drop旧提示；单批resume先pop该批，立即调用_bulk_startup更新剩余数量，最后一个批次消失则drop旧提示。因此不把一个布尔“启动提示过了”永久挡住后续实际保持。

### ×N不是靠关闭计数掩盖双发

新增正式Qt测试记录真实notify调用数：两种先后顺序都只允许一次；数量变化只多一次；相同刷新不再多发。之后对合法新状态使用counted=False，让文案已自带的真实数量不再叠“×N”。NoticeBar仍可在内存保存内部次数，但显示history_lines按counted省去×N，flush按既有schema将这类entry的count保存为1；重读默认counted=True也不会凭旧count显示×N。

测试还核对持久文件无新增counted键，不能把此处描述成通知格式扩展。既有常规通知／错误通知的计数机制未修改。

### 正式用例与集成边界

12项新正式测试涵盖：启动／事件两种顺序；真实数量更新；用户关闭后不复活；不同batch同总数；单批恢复后剩余动作；真实NoticeBar.flush再读；empty／continue／resume后重新出现同一保持；三个专用备份反证。

其容器是真实QWidget＋BulkMixin＋NoticeBar，但dispatcher／store动作用轻量替身，因此这些测试单独不能证明SQLite更新及真实调度重启。完整bulk6项和upgrade5项提供真实存储／主窗／子进程链的补充，不能把unit层调用计数冒充E2E。

**有限未覆盖**：本次新测试没有单独制造“用户点击resume后，旧的startup_held异步快照才抵达”的延迟时序。当前事件没有generation字段，代码也没有专门的过期快照拒绝逻辑；但本代理没有复现旧快照确实重现错误提示，完整E2E也没有在这个点失败。因此只列为后续可定向覆盖的事件顺序边界，不断言它构成实际阻塞、绕过账号保持或擅自启动任务。

## 三、原始完整模块结果与首次失败

本代理直接解析worker JSONL的call／session_finish，并读取原始日志及trace，结果与G3文档一致：

| 原始运行 | 实际call | 退出／trace |
| --- | --- | --- |
| complete/bulk | 六个M1–M6均passed，68.81s | session_finish0；trace为空 |
| complete/upgrade首次 | U1、冷却文案、U3前滚与手动暂停四项passed；U2一项failed，37.25s | session_finish1；trace为空，不是超时／崩溃 |
| upgrade-recheck最终 | 五个call均passed，33.91s | session_finish0；trace为空 |

首次U2已经通过“移除前bak三项、undo后main三项且列表一致”断言，也已通过具体行、平台hold、daily等前面的断言；失败位置确为旧895行硬编码restart D3／E2、总5，实际D2／E2。

旧测试更早处已经明确允许第六条IG为pending或failed；前五条均failed，固定pending是移除回批次的B站一条与暂停X一条。当前迁移为`pending_d=2+int(six[2]=='pending')`，再精确要求D=pending_d、E=2和通知总pending_d+2。并非独立允许任意2／3或只用startswith忽略数字。旧测试后来resident集合也本来依赖同一six分支，说明分支合同确实存在。

源测试在记录d_rows前等待claimed=0并再等1秒，后面IG平台hold保留、未调用恢复IG；因而将重启待处理数绑定该已断言行状态有合理依据。它不应被描述为修了新的产品队列数量错误。

### 最终flow实际内容

已读取最终`flow.json`，不是从pass摘要猜测：

- OGD0000–OGD0004为failed；OGD0005为pending。
- 固定B站user_removed行与X行均pending；restart_held精确为D3／E2。
- restart_notices中恰有精确“还有5条待处理”及恢复普通队列的暂停说明，没有×N。
- subs_after_undo与bak均为alpha／beta／B站三项且一致；IG hold=need_login，daily=7。

首次失败原始日志有六次IG需登录终态、restart D2／E2，且先前行断言已过，与第六条failed的允许分支相容。但该次没有flow dump，**不能声称有它的完整逐行JSON**，也不能说本次最终重跑覆盖了failed分支。旧失败log／evidence保留，最终pass没有替换它。

## 四、来源／依赖独立比对

本代理读取`docs/progress/evidence/v018-g3-v016-*`五份JSON，直接比files映射、dependencies和HEAD，不只引用其中changed=[]：

| 比较 | 558源文件映射 | dependencies／HEAD |
| --- | --- | --- |
| before→after-bulk | 完全相同 | 相同 |
| after-bulk→after-first-upgrade | 完全相同 | 相同 |
| first-failure→upgrade-recheck-before | 唯一变化tests/test_v016_e2e_upgrade.py | 相同 |
| recheck-before→recheck-after | 完全相同 | 相同 |

两个产品当前hash与冻结交接一致；失败到最终pass没有混入产品改动。当前两轮完整链仍进行中，不能把这次只读审查或前述11个完整E2E通过直接写成全项目发布完成。

## 最终范围判断

本轮可接受的结论是：两处修复与其声明合同相符，关键durable／只读／损坏原件保障没有因取消滚动专用备份被移除，完整快照幂等也保留真实变更路径；已读取的raw结果支持其定向与完整模块结论。

保留三条清楚边界：专用备份不等于最新滚动备份；写失败的UI反馈未由这组核心备份测试证明；异步旧快照晚到的专门反证与首次failed分支逐行flow尚缺。它们不能凭空升级成已复现阻塞，也不能被写成已经完整覆盖。此文件仅评审／记录，不授权变更冻结源码或启动新测试。
