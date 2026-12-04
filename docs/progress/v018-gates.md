# v0.18 行为门禁与独立固定项

## 授权与原要求

- 父代理在实现收尾后明确恢复原计划 GATE_AND_PINS，覆盖最初“先实现、门禁延后”的时序限制。
- 原计划：v0.17.0（a1f8978）disk 四个 profile 各20,000、marker 2,000、finish 全17,820；另外对 v0.15.0（6c76890）与 v0.13.0（64574b0）旁证。旧固定项继续锁原引用，MUTANTS 不改。
- 当前 `RELEASE_REF=a1f8978`、`V015_REF=6c76890`、`V013_REF=64574b0` 正确。此任务不再修改产品源，只改测试门禁、独立固定项及本记录。

## 模型边界

- disk 驱动旧平台磁盘/网络/盘符门；marker 只驱动 IG/抖音/TikTok 的列表与标记；finish 固定 B站单次任务结果。它们不创建站点订阅/网站批量导入、不画 Qt、不执行四个新引擎或路由与短链请求。
- 原15项声明中大部分不应冒充 disk/marker/finish 的“允许变化”。将给它们明确 `pin` 驱动、独立 JSON 双子解释器记录和窄谓词；模型若有真实差异，必须另有输入/字段受限谓词，不能用 pin 类别遮掉。
- 独立 pins 覆盖 registry、routes/keys/extract、短链请求数、folders、settings roundtrip、scheduler state、subscriptions、bulk DB、worker、wait parser、gdl_hints/gdl_x_tt/ig_429/progress、paste/notices。

## 步骤 1：完整模型已启动

- v0.17 disk：四 profile ×20,000，jobs6，examples0，结果输出 `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_disk_v17.json`。
- v0.17 marker/finish：2,000 +17,820，jobs4，examples0，结果输出 `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_marker_finish_v17.json`。
- 两个分片合计最多20个模型子进程，未并发第二套大规模模型；父代理暂不跑全套。

## 步骤 2：完整 v0.17 模型结果

- disk：mix/many/fill/mix2 各20,000，**80,000 完全相同，0未声明，543.7s**。marker：**2,000 完全相同，142.1s**。
- finish 首轮17,820中有1,080条差异，全部是 need_verify + watchdog，其他字段不变，只补验证 warn 和通知。回放保存 `Temp/og/v018_finish_review/example.json`、`more.json`。
- 新增真实模型类别 `v018-verify-before-watchdog`：只能在固定 watchdog error 之后插入精确 B站 warn；验证通知按 history+1 次插在原通知前。其余状态、计数、重试、冷却、标记、历史等字段均严格相同。不能简单“只要logs/notices改变就允许”。
- 完整 finish 复验：**17,820例，16,740完全相同，1,080精确声明，0未声明，81.8s**，报告 `Temp/og/v018_gate_finish_v17_final.json`。
- 给门禁报告新增整棵产品源码运行前/后 SHA256、驱动hash、seed/profile记录。finish 报告唯一中途变化为 G3 的 bulk_queue.py，finish 固定B站、不调用bulk队列，scheduler/task_state等实际驱动文件稳定。首轮disk/marker启动前尚未具备manifest，明确不追溯冒充已锁定hash；后续引用结论限上述覆盖模块，不隐含覆盖后改bulk/UI/router。

## 步骤 3：独立 pins 与窄类别

- 新 `v018_pin_probe.py`：同一驱动分别运行 a1f8978 和候选树，独立子解释器、独立APPDATA/LOCALAPPDATA/USERPROFILE，禁止DNS/连接；Qt用系统字体，不读取用户账号。旧v016 probe只复用输入驱动，不复用预期结果。
- 新 `v018_pin_rules.py` 与 `diff_categories/v018_g1…g4.py`：原15项均为真实谓词；不属于三模型的声明使用独立 `pin` 驱动，CLI模型不会用它们放行。额外显式声明 generic URL identity、设置平台默认值、bare archive安全保留。
- registry比较所有旧字段；LinkRule仅允许追加三个空默认字段；旧平台新九字段按固定要求检查，四个新平台字段由手写契约表判断；展示路径/支持范围/引擎文案已逐项读过，独立JSON夹具固定，测试运行不从候选生成预期。
- routes覆盖现有harvest旧主机及独立 scout 表，旧键除通用URL身份外严格相同。短链观察实际请求序列而不只看最终URL；worker观察真实事件及引擎是否被构造。wait parser、durable waits/subscriptions、bulk schema和数据、设置双向读写、paste/undo、notice history均作JSON比较。
- 每个pin可保存输入/驱动hash、候选前后源码hash和old/new输出。目录 `Temp/og/v018_pin_evidence`；变异树证据使用独立文件名，不覆盖正常输出。
- 原v014/v016的MUTANTS未修改；新v018专属表实际复制候选产品并只改一行，覆盖描述符、base64分界、短链请求、等待解析、网站冷却、保守等待、订阅只读、内核更新、未知页面、worker拒绝文案、archive包装、语义颜色。

## 步骤 4：门禁找到的真实缺口

- bare archive：`web.archive.org/web/2024/https://www.instagram.com/p/AbCdEfGhI/` 候选会提取内层真实IG链接。父代理明确批准仅此边界产品修复。先用IG/X两例确认 **2 failed**，再在router提取前只给literal archive外层补scheme，保留整体，未请求任何网站；**44项回归通过**（含旧14/16文本语料）。
- 包装声明采用独立frozen splitter并用哨兵保护literal archive，检查去重和其他所有URL，不能为过pin放出内层live链接。
- 旧v0.17对无效magnet会吞掉分隔符后的独立http链接；声明只移除没有xt urn头、frozen splitter也拒绝的无效前缀，保留其他源文本，由独立解析器推导恢复URL，不可凭空新增/丢链接。
- subscriptions只读反证：文件未写，但add仍改内存；交G3修所有后端写入口。G3现已修复，新pin保持count=2的原严格预期，不降低到实际错误的3。

## 仍在执行

- 本组的大型进程与定向pytest现均结束。父代理接全套、旧v014/v016固定项及其原变异表。

## 步骤 5：全部完整模型与最终固定项结果

| 引用 | disk 四profile | marker | finish | 未声明 | 耗时 |
|---|---:|---:|---:|---:|---|
| v0.17 a1f8978 | 80,000相同 | 2,000相同 | 16,740相同+1,080精确声明 | 0 | disk543.7s；marker142.1s；最终finish81.8s |
| v0.15 6c76890 | 80,000相同 | 2,000相同 | 16,740相同+1,080精确声明 | 0 | disk955.6s；marker+finish266.9s |
| v0.13 64574b0 | 80,000相同 | 2,000相同 | 16,740相同+1,080精确声明 | 0 | disk960.9s；marker+finish266.8s |

- 最终有效比较规模 **299,460**，未声明差异 **0**。两旧版旁证启用历史 conn-not-platform/rate-cut-wording，但实际没有使用；唯一接受的差异仍是1,080条 need_verify/watchdog 固定提示。
- `test_v018_pins.py` 完整 **35 passed，93.96s**，包括12个真实产品源码单行变异全部被发现；随后追加只读AST检查证明两旧MUTANTS表与a1f8978逐值相同、旧固定项仍分别引用V013_REF/V015_REF，**1 passed，1.22s**；再补v0.17↔候选实际bulk数据库双向读取/领取/暂停恢复，**1 passed，3.87s**。现新模块共37项，父代理功能阶段按实际收集版本记录。
- 边界+archive+old14/16文本语料及新pin联合 **77 passed，329.30s**；该轮期间工具调用层/主机负载明显等待，不把耗时作为产品性能结论。两项审计观测及子页输入独立pin另 **2 passed，5.93s**。
- 框架自己的确定性/磁盘变异/marker变异/类别反例：**4 passed /1 skipped，61.33s**，跳过仅是需要 OG_DIFF_REF 环境变量的可选入口；完整三引用已由上表CLI直接执行，并未跳过正式规模。
- 新增文件和类别均通过严格 `ruff --isolated --select E,F,W,B --line-length 120`；自己文件 `git diff --check` 无错误。

## 源码哈希与覆盖解释

- 两旧版disk有真实的运行前后SHA256差异：scheduler、login_guard、cookies、bulk_queue与部分GUI文件。不能把记录相同误称“运行期间整棵候选没变”。
- 父代理逐项给出且本组grep核对的函数边界：scheduler此次中途改动只新增 `refresh_verify_gates`（data5恢复后的只刷新、不二次release），原 `release_verify` 不变；login_guard增加损坏原件独有key恢复与带条件快照的 `release_damage`；cookies增加GUI显式检查用 `login_check_block` 和IG本地不试列。
- `test_disk_model.py` 只import LG，**没有 LG. 调用**，也没有 damaged guard/新增refresh/login_check API路径，临时guard没有坏文件；这些新分支并非disk模型在测的对象。因此不为未调用的增量API重跑三套80k，也不继承disk结果为这些分支验收；专用验证由父代理的72+14和18项矩阵负责。
- 两旧版marker/finish最后报告的中途变化只有5个GUI文件，实际驱动核心模块稳定。v0.17最终finish只有bulk_queue变动，固定B站结果驱动不调用它。
- 核查时新pin证据69份manifest中，仅一次 no_kernel_update pin遇到4个GUI文件变化；它只驱动Scheduler._may_auto_update，核心hash稳定。之后双向bulk pin另存其证据。每份都有输入hash、probe hash、全产品before/after hash，不因后改GUI而隐含宣称GUI也经过该pin。
- 父代理/G3随后完成的mw_input子页拒绝不吞主页、不同页面DONE不重试旧URL，属于输入专用身份（Route.key/_url_key未动）；编辑器四对子页另有独立双解释器 `v018-paste-subpage-identity`，MainWindow追加接缝由正式 `test_v018_paste_identity_review.py` 的8例守护。重试未知永久错误的“需手动处理”、移除行仍保留汇总计数，已各加真实双解释器窄声明。

## 证据位置

- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_disk_v17.json`
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_marker_finish_v17.json`（原始发现报告，保留1080未声明，不篡改为成功）
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_finish_v17_final.json`（最终0未声明）
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_disk_6c76890.json`
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_disk_64574b0.json`
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_marker_finish_6c76890.json`
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_marker_finish_64574b0.json`
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_pin_evidence/`（old/new、输入/源码manifest，正常与变异输出分开；含输入hash防同probe不同输入覆盖）
- `C:/Users/lvgua/AppData/Local/Temp/og/v018_gate_final_summary.json`（最终只读核对生成：各引用精确选6个parts、三套规模断言、0未声明、每份原报告SHA256；原始失败报告仅选其通过的marker部分，不将初次finish失败改写成通过）

未做全套、打包、真人平台联网、真实账号试下或像素发布门禁；由父代理按总集成流程继续。

父代理随后已启动 `functional -n10 --max-worker-restart0` 功能阶段（session30699），时限/关键E2E/升级会另用全局 `-n0` timing阶段。本组收到冻结指令后只更新本记录和证据，未再修改任何产品或测试文件。
