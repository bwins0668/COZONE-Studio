# v0.18 timing-A：启动保持重复通知与订阅移除备份回归

## 来源与授权

timing-A完整结束为6 failed、131 passed、1 skipped／432.55s，源码／依赖未变，发布链已停且后续C未启动。本组只接v0.16批量M5与升级U1/U2相关失败；G1负责v0.14节点，未交叉编辑。A运行中只读，结束后主代理批准两处真实产品修复和窄文案迁移。

本轮不运行 `test_v016_e2e_bulk.py`、`test_v016_e2e_upgrade.py` 两个完整重型模块。冻结后由父代理安排G1模块→本组模块顺序复验，避免负载互扰。以下结果只是unit／Qt定向，不能当作升级E2E已过。

## M5：只迁移已声明的稳定文案

旧M5要求“还有595条已暂停”，与已声明gates-3稳定无数字通知相冲突。仅改该精确字符串为“Instagram 需要登录：这批（粘贴链接）的后续链接已暂停”。实际 `(failed,pending,held,starts)==(5,595,595,5)`、三项动作、一次通知、无多余登录通知及登录后恢复原断言全保留。

## U1：真正的同快照重复发布

源码调用链是主窗startup hook调用 `_bulk_startup`，同时BulkDispatcher._prepare发 `startup_held` 快照，GUI `_bulk_updated`又调用 `_bulk_startup`；顺序可以相反。相同key被notify两次，默认counted=True，最终历史显示“还有3条待处理。 ×2”。这不是允许startswith就能忽略的变化。

新增正式 `tests/test_v018_timing_g3_review.py` 使用真实NoticeBar＋BulkMixin的轻量Qt容器，记录每一次实际notify调用；不依赖把counted关掉隐藏双发。

最小产品修复：

- `_bulk_startup`保存完整的有序 `(batch_id, rows)` 快照签名；相同快照不再发布，即使启动hook与事件先后调换也只有一次。
- 实际快照改变时仍发布，并更新真实待处理数和继续动作。签名含batch id，不只比较合计；用户关闭后相同快照不擅自把通知带回来。
- 空快照、继续全部、单批resume都会刷新／重置签名；只恢复一个批次时立即更新剩余数量和动作，后来真正再出现的保持可以重新告知。
- 文案自身含数字，真正幂等基础上另用现有 `counted=False`，避免合法状态刷新在历史跨重启后出现误导×N；按现有NoticeBar序列化只写count=1，没有新增counted键或改变通知schema。

## U2：本组前阶段引入的错误，恢复原备份语义

**这不是需求变化。** `subscriptions.json.bak` 从既有v0.16文档、常量和界面开始就承诺“最后一次移除前的列表”。本组前阶段把主订阅保存改成 `durable.atomic_write_text(..., keep_bak=0)`，错误地让每次普通保存都轮转同一个专用备份，且新测试还把这个错误固化为“每次保存保留上一份”。

实际破坏过程：显式remove先写3项备份，主文件变2项；undo将3项写回主文件前，keep_bak=0把旧主文件2项覆盖到专用.bak。即使undo主文件replace失败，这个预先轮转也已经毁掉3项移除前备份。因此U2原 `subs_after_undo==bak==3项` 是正确断言，不能改成当前的2项结果。

本轮纠正：主文件仍调用原 `durable.atomic_write_text`，保留临时文件、flush/fsync、原子replace、占用重试和失败回报，但不自动轮转此专用.bak。只有显式remove的既有 `_write_backup` 刷新它；普通save、undo、重启后编辑不覆盖。只读、损坏原件另存、坏文件不得覆盖和有效备份恢复继续既有规则。没有新增rolling备份路径、marker、字段或格式，也没有移除显式备份功能。

原本组 `test_v018_subs_durable.py` 的必要同步纠正：

- create夹具改用真实add first→remove first→undo→add second，合法构成专用bak1项／main2项，保留所有损坏、占用、readonly和原文件保全矩阵的原期望。
- 原“每save轮转1→2”的首测改为严格核对显式移除备份字节保持不变，随后主列表确有3项且可重读。不是删除测试或把失败条件变宽。

## 正式反证与修后验证

首9例 **9 failed／0.80s**，均为真正产品失败，无夹具误用：

- 两种先后顺序都重复发布。
- 真实数量变化后重复刷新仍再次发布。
- 空／继续／resume后新的相同保持被重复发布（三例）。
- undo覆盖移除前备份、普通save覆盖该备份、失败undo保存仍覆盖备份（三例）。

最小修后首9例 **9 passed／0.77s**。随后补3条保护：用户关闭后不复活但不同batch同总数可告知；单批resume更新剩余动作；真实NoticeBar flush后重读不出现×N且文件只存既有count键。

包含新12例、旧订阅／移除撤销／GUI批量小回归的组合先 **76 passed／9.67s**；加上同步纠正后的整个durable占用／损坏／readonly矩阵，最终 **88 passed／9.23s**。

四个产品／新增及迁移测试文件以isolated Ruff E/F/W/B、120列检查通过；相关diffcheck通过。两重型E2E未运行，不改其时限或U1/U2原断言。M5只迁移既有声明文案。

## 冻结交接

产品只改 `core/subscriptions.py`、`gui/mw_bulk.py`。新正式测试 `tests/test_v018_timing_g3_review.py`；迁移本组durable夹具与M5一条字符串。没有新持久格式、路径或依赖，没有网络或真实账号操作。

产品hash：subscriptions.py=`1dd51500220917e3673e4c3f5d700d118e1cfb76294fed1c5eaebf648fa71e3d`；mw_bulk.py=`6e506922cb63b9e2bd31c51ab6f4dfcf13dbb8daf91c50d8626ba838f0a3a08e`。新测试hash=`6f40e287a559a3defa023e970b0729fbb8fecb961642642a89eddf87754df496`。

已向父代理发最终产品／新测试hash，等待其安排串行重型复验。当前产品和测试冻结；不在共享审计账提前写完整升级通过。

## 后续经授权的两个完整模块串行验收

父代理先完成G1两模块，再明确放行本组按bulk→upgrade执行。两次都使用-n0、sys捕获、禁重派、180秒逐phase evidence；父Python直接把child stdout/stderr合并写入二进制日志，未用PowerShell转码，未在运行中改产品／测试／工具。

- before：`evidence/v018-g3-v016-before.json`，558个源文件。
- 完整 `test_v016_e2e_bulk.py`：**6 passed／68.81s，exit0**。原M5实际数量、动作与登录后恢复全部通过。日志 `C:/Users/lvgua/AppData/Local/Temp/og/v018-g3-v016-complete/bulk.log`；`bulk-workers/master-56416.jsonl`六个call通过、session_finish0，trace为空。
- after-bulk：`evidence/v018-g3-v016-after-bulk.json`，changed=[]，另独立比对文件映射、dependencies、HEAD均与before一致，之后才启动upgrade。
- 完整 `test_v016_e2e_upgrade.py`：**1 failed、4 passed／37.25s，exit1**，已立即报告并停止后续。日志为同目录 `upgrade.log`；`upgrade-workers/master-65776.jsonl`保存完整失败、session_finish1，trace为空。不是超时或进程崩溃。
- after-upgrade：`evidence/v018-g3-v016-after-upgrade.json`，558源文件changed=[]；文件、dependencies、HEAD再次全部一致。

U1及U2原“移除前bak3项／undo后main3项”断言现均通过。U2继续到895出现下一处旧期望不一致：前面原断言已允许第6条IG为pending或failed，实际restart_held为D2/E2，而后面仍硬编码D3/E2、总数5。源码在保存d_rows前已等待claimed=0并再等1秒，之后无IG恢复动作；若第6条已failed，真正pending只有被移除的B站1＋暂停X1，因此D2是符合前述允许分支的值。

只读建议是把restart期望严格绑定到此前已验的six状态：D=2+int(six为pending)，E=2，通知总数=D+2；不是独立允许任意2/3或用startswith忽略数量。已发父代理决定；截至此条记录未修改该旧断言，也未重跑或宣称upgrade通过。

## 经批准的分支绑定窄迁移与完整升级重验

父代理批准后仅修改旧U2的这一个下游计数预期：`pending_d=2+int(six[2]=='pending')`，严格比较restart_held为D=pending_d／E=2，通知精确包含pending_d+2。此前对所有具体行、six的pending/failed两个允许形态、daily、主文件与专用bak、旧GUI回退／前滚等断言未改；未改变产品、clock或deadline，也未把数量独立放宽为2/3或4/5。

在全新目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-g3-v016-upgrade-recheck/` 重跑完整 `test_v016_e2e_upgrade.py`：**5 passed／33.91s，exit0**。日志 `upgrade.log` 为stdout/stderr原始二进制合并；`workers/master-42180.jsonl`保存5个call通过、session_finish0，trace为空；通过原有OG_UPG_DUMP入口另存合成轨迹 `flow.json`。

本次轨迹明确第6行 `OGD0005` 为pending，restart_held精确D3/E2、通知精确“还有5条待处理”，main/bak均三项且一致。上一轮原始日志有六条IG需登录终态、restart_held D2/E2；结合原先已通过的行分支与claimed=0／平台hold，可解释为第6条已failed时只剩两条固定pending。上一轮未开启flow dump，故不冒称保存了其完整逐行JSON；保留当时失败log/evidence/快照，不将后一次通过替换旧失败。

来源证明：`evidence/v018-g3-v016-upgrade-recheck-before.json`与after均558源文件，映射完全相同，dependencies与HEAD也相同；从前一失败快照到本次before唯一变化是授权的 `tests/test_v016_e2e_upgrade.py` 断言迁移。产品没有改变，所以按父代理授权不重复已通过的bulk6项。

两模块结果为bulk6P68.81s、upgrade5P33.91s；这是串行完整模块复验，不称整个项目全套已通过。产品／测试／工具继续冻结，待父代理重收集并执行两个同源完整轮次。
