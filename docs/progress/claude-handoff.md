# 交接文件

这份文件记录 v0.16 起每一步做了什么、改了哪些东西、验证到什么程度、还剩什么。
接手的人（或别的 AI 工具）只读这一份，再加上它指到的文件，就能接着做。
每完成一步就更新一次（用户 2026-11-12 的要求：「把所有改动详尽写入交接文件，以后每一步都要这样做」）。

## 0. 先看这里

- 仓库：`C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab`（git main，**从不推送**）。
- 用户日常用的程序：`%LOCALAPPDATA%\Programs\OmniGrab-v0.15.0\OmniGrab\OmniGrab.exe`。之后每个大版本都装在 `%LOCALAPPDATA%\Programs\OmniGrab-v<版本>\`，桌面快捷方式叫「OmniGrab v<版本>」。旧版本和旧快捷方式不删。
- 用户的数据：`%APPDATA%\OmniGrab`。开发、测试都**不碰**它（测试用临时 APPDATA）。程序也不要替用户启动，启动新版本会升级这份数据。
- 用户的要求，按时间排：
  1. 2026-11-11：全面审计后做 v0.16（筛选、现代外观、进度条从左往右），批准语「四组一起做」。
  2. 2026-11-12：之后每轮自己出方案、自己执行、不问用户，围绕稳定、使用便捷、粘贴链接后自动换行、平台拓展。
  3. 2026-11-12：「先完成实现任务，先写，复查门禁马克好以后再做」。复查和门禁类的工作记进 `docs/复查待办.md`，以后补做。
  4. 2026-11-12：每个大版本都要在桌面建最新版本的快捷方式。
  5. 2026-11-12 约 18:00：「完成0.18就停，全面审计修复并收尾，多路并行」；「把所有改动详尽写入交接文件，以后每一步都要这样做」；「先把实现写完，等待测试的事情码住以后再补，没有时间」。
- 安全规矩（一直有效）：
  - 不登录任何账号，不读本机浏览器的 Cookie，从不请求 Instagram（用户的 IP 被限流）。
  - 测试 0 次真实网络请求，只用 127.0.0.1 上的假站点。
  - 不装新包，不抄 GPL 代码。
  - 不硬删用户文件，只进回收站。
  - 界面文字一律中文。

## 1. 怎么干活

- 测试环境：`C:\Users\lvgua\AppData\Local\Temp\og\venv-test\Scripts\python.exe`，命令行加 `-X utf8`，并设 `PYTHONPATH=<仓库根>`。
  - 全套测试：`python -X utf8 -m pytest tests -q -p no:cacheprovider`。pytest.ini 默认 10 个 xdist 进程，机器空闲时约 5 分钟，满载时 7 分钟。
  - 单个文件：加 `-n 0`。
- 代码检查：`python -m ruff check --config ruff.toml omnigrab tests run_omnigrab.py`；改动行另外跑 `--isolated --select E,F,W,B --line-length 120`。
- 换行：所有 .py 都用 LF。README.md、`docs/真机核对清单.md`、`tests/README.md` 在工作区里是 CRLF；提交时 git 会规范化。
- 行为对比门禁（以后补做）：`PYTHONHASHSEED=0 python -X utf8 tests/tools/behaviour_diff.py --ref <上一版提交> --driver disk|marker|finish`。现在 RELEASE_REF 还是 6c76890（v0.15.0）。
- 打包、安装、建快捷方式：仓库根目录的 `ship.ps1`，一条命令，从提交的干净副本打完整版，过程不联网。
  `powershell -NoProfile -ExecutionPolicy Bypass -File ship.ps1 -Version 0.17.0 -Commit <sha>`
  步骤：`git archive` → build.ps1 `-Full -OutRoot og\pack<NNN>`（`PIP_NO_INDEX=1`）→ 解压到 `%LOCALAPPDATA%\Programs\OmniGrab-v<版本>\` → 桌面快捷方式「OmniGrab v<版本>」。
  - 已经装过的版本，脚本拒绝覆盖。
  - 脚本从不启动 exe，也从不删除旧版本。
- 多代理工作流的脚本，副本在 `C:\Users\lvgua\AppData\Local\Temp\og\workflows\`：
  - round_plan.js：侦察 → 规划 → 批评 → 修订；
  - round_impl.js：契约分块 → 契约合并 → 四组并行 → 合并；
  - round_integ.js、v016_integ.js：集成；
  - v016_release.js：文档、审查、修复、打包，以后补做复查时用；
  - make_handoff.py：重新生成本文件；dump_any.py：把工作流日志转成可读文本；wait_journal.py。
  这些 .js 只能在 Claude Code 的 Workflow 工具里跑。它们产出的报告都在 `C:\Users\lvgua\AppData\Local\Temp\og\` 下，以 `v016_*`、`v017_*`、`v018_*` 开头；每个代理的笔记在 `og\v0NN_<名字>\NOTES.md`。
- 重新生成本文件：先把这一步写进 `og\handoff_log.md`，再运行 `python -X utf8 -I og\workflows\make_handoff.py`。

## 2. 现在的状态（自动生成于 2026-11-12 21:02）

最近的提交：
```
a1f8978 v0.17.0: 粘贴就走、回来有数、坏了能救、其他网站也能下（实现提交；复查与门禁待做）
51a023a v0.16.0: 看得清、筛得快、跑得稳（实现提交；发布前复查、打包和浸泡待做）
6c76890 feat: add durable bulk imports for v0.15.0
78a9018 v0.14.1: 修正 Instagram 匿名主页错误诊断与分页完整性
328b6f3 v0.14.0: YouTube 与 BT 下载，修复最终回归并完成发布验证
64574b0 v0.13.0: 下得全、看得清、不白跑：B站 图文与引用帖也下全，截断先降温，资料库网格不跳、看原图、收藏不怕丢，第一次保存小号登录先把关
```

工作区里没提交的改动：60 个文件。

## 3. 步骤记录（按时间，新的在后）

- **2026-11-11** 第三次全面审计（v0.15.0，16 个方向、366 条发现）→ 报告在 `docs/audit3/`。用户选了外观方向 A（Windows 11 Fluent），用「四组一起做」批准 v0.16 计划（`og\v016_plan_dump.txt`）。
- **2026-11-11 20:00 → 11-12 01:45** v0.16 契约步骤（工作流 wf_e77e863a-0fa）：
  - 平台注册表 `core/platforms.py`、显示状态 `core/task_display.py`；
  - 主题、图标、筛选条、防误触组件 `gui/theme.py`、`icons.py`、`facets.py`、`guards.py`；
  - 平台暂停、任务优先级档、批量接口；
  - 行为对比门禁的基准移到 6c76890，加 15 项固定项，加 `check.ps1`。
  - 报告：`og\v016_contracts_result.txt`；给四组的交接：`og\v016_for_groups.txt`。
- **2026-11-12 01:58 → 11:20** v0.16 四组开发 + 各自评审 + 测试框架排查（工作流 wf_3279607e-f40；04:29 会话重启后从断点续跑）。
  - 主窗口、Instagram 安全、批量接管、登录与「我使用的平台」四组。
  - 排查代理找到 xdist 工作进程崩溃的两个原因，并给出补丁。
  - 报告：`og\v016_build_result.txt`；勘误清单：`og\v016_errata.txt`。
- **2026-11-12 11:35 → 14:43** v0.16 集成（工作流 wf_f3cd5911-9f2）：勘误和测试框架补丁、Instagram 安全端到端、批量与主窗口端到端、与 v0.15.0 的升级 / 回退 / 再升级，最后总集成。
  - 全套测试 4747 passed 两遍；对 6c76890 和 64574b0 全量行为对比 0 处未声明差异；截图 118 张 0 个问题。
  - 报告：`og\v016_integ_result.txt`；文档素材：`og\v016_docs_notes.txt`。
- **2026-11-12 12:15 → 14:45** v0.17 规划（工作流 wf_138d6edb-461，在 v0.16 构建时的冻结副本上并行进行）：6 个侦察 → 规划 → 批评 → 修订。计划：`og\v017_plan_dump.txt`。
- **2026-11-12 14:45** 用户：「先完成实现任务，先写，复查门禁马克好以后再做」。发布前审查、完整文档、打包、浸泡改为以后补做，记进 `docs/复查待办.md`。
- **2026-11-12 15:00** 提交 **v0.16.0 = 51a023a**（版本号、README 简要小节、`docs/notes/v0.16-变更笔记.md`、`docs/复查待办.md`）。提交前全套测试 4747 passed。没有推送。
- **2026-11-12 15:05** 启动 v0.17 实现（工作流 wf_de4186ba-b36）：契约三块 K1 平台与路由、K2 界面接缝、K3 写盘与调度并行 → 契约合并 → 四组并行 → 合并。
- **2026-11-12 16:36 → 17:27** v0.17 契约完成。
  - 第一次合并在 17:06 用户切换模型时中断，工作流自动改用 Opus 接手，接手的代理按前任的笔记继续。
  - 合并后全套测试 5111 passed、1 failed：BT 回环计时测试 test_v014_e2e_bt_stop t3，机器满载时出现，单独跑能通过。
  - 四组的文件归属见 `og\v017_for_groups.txt`。
- **2026-11-12 17:27** 用户：每个大版本都要在桌面建最新版本的快捷方式。
- **2026-11-12 17:29** v0.16.0 打包完成，解压到 `%LOCALAPPDATA%\Programs\OmniGrab-v0.16.0\OmniGrab\OmniGrab.exe`，桌面快捷方式「OmniGrab v0.16.0」。
  - 做法：完整版，从 51a023a 的 `git archive` 干净副本打，`PIP_NO_INDEX=1`。
  - 自检 0.16.0 / full；BT、JS 原生探针通过；zip 228 MB，在 `og\pack016\release\`。
  - 精简版和 exe 实测还没做。
  - 这一版的已知问题（v0.17 修）：订阅窗口「修改链接」换账号、「文件夹改名」时报内部错误；「补齐不完整」会永久关掉那一行的「只补新内容」。
- **2026-11-12 17:30** 启动 v0.18 规划（工作流 wf_dfd33fee-bfa，在冻结副本 `og\v018_tree` 上，与 v0.17 开发并行）。
- **2026-11-12 17:59** v0.17 第一组（粘贴就走）完成，详见 §4。
- **2026-11-12 约 18:00** 用户：「完成0.18就停，全面审计修复并收尾，多路并行」；「把所有改动详尽写入交接文件，以后每一步都要这样做」；「先把实现写完，等待测试的事情码住以后再补，没有时间」。从这里起建立并维护本文件。
- **2026-11-12 18:05** 建立本文件（`交接文件.md`），生成脚本是 `og\workflows\make_handoff.py`，步骤记录在 `og\handoff_log.md`。
  - 工作流和辅助脚本复制到 `og\workflows\`，打包脚本放进仓库根目录的 `ship.ps1`。
  - 规则改为只做到 v0.18：之后不开新的大版本，转入全面审计、修复、收尾。
- **2026-11-12 18:10** v0.17 四组全部完成，报告全文在 `og\v017_impl_result.txt`，摘要见 §4。
  - G1 粘贴就走：P0 全部完成；P1 做了 2 项，即焦点不在文本框时按 Ctrl+V，和给已暂停平台加链接时的提示。
  - G2 回来有数：P0 全部完成，P1 大部分完成。
  - G3 坏了能救：P0 全部完成，另做了 P1 的调度循环健康。
  - G4 其他网站：P0 全部完成，另做了 P1 的 Bluesky 内置平台。
- **2026-11-12 18:11** 停掉原工作流里的合并步骤（它刚开始约一分钟），换成限时合并（工作流 wf_ef65b12d-be5，脚本 `og\workflows\merge_only.js`）。
  - 限时规则：最多两遍全套测试，只修明显、快速能修的失败；其余写进 `docs/复查待办.md`，带测试编号，不反复等。
  - 原因：用户说「先把实现写完，等待测试的事情码住以后再补，没有时间」。
- **2026-11-12 18:12** 核对：那个忙着的分叉会话「项目全面审计 (fork)」在 G 盘的 CocoCode 项目里，和本仓库无关。
- **2026-11-12 18:56** v0.17 合并完成（工作流 wf_ef65b12d-be5；报告 `og\v017_merge_result.txt`；笔记 `og\v017_merge2\NOTES.md`）。
  - 应用了三条交接事项。拒绝了一条：G1 想让 `sites.route` 对解析不了的链接返回 None，但冻结的契约测试要求相反；已记进复查待办。
  - 全套测试第一遍 2 个失败，都是本轮新测试的先后顺序问题，只改了测试；第二遍 5537 passed / 61 skipped / 6 xfailed。
  - 离屏启动主窗口再退出正常；ruff 干净；128 个改动的 .py 都是 LF；版本 0.17.0。
  - 新文件 `docs/notes/v0.17-变更笔记.md`；README 加了 v0.17 小节；`docs/复查待办.md` v0.17 一节加了 45 条具体复查项。
  - 关掉 Bluesky（OG_V017_NO_BLUESKY=1）的全套测试没跑，已记进待办。
- **2026-11-12 18:58** 提交 **v0.17.0 = a1f8978**（139 个文件，+18126 / −661；含 `交接文件.md` 和 `ship.ps1`），没有推送。
  - 提交说明里列了契约三块、四组的内容、验证结果、没做的事和窄改的旧测试。
  - 提交说明全文：`og\v017_commit_msg.txt`。
- **2026-11-12 19:00** 第一次运行 `ship.ps1` 失败。原因：Windows PowerShell 5.1 把没有 BOM 的脚本按系统代码页（日文 CP932）读取，脚本里的中文仓库路径变成乱码，git 找不到目录。
  - 修法：脚本改存为带 BOM 的 UTF-8，打包目录名统一为 `og\pack017` 这种格式。
  - 改过的 `ship.ps1` 会跟 v0.18 一起提交。然后重新运行。
- **2026-11-12 19:09** v0.17.0 打包完成，解压到 `%LOCALAPPDATA%\Programs\OmniGrab-v0.17.0\OmniGrab\OmniGrab.exe`，桌面快捷方式「OmniGrab v0.17.0」。v0.16.0 的快捷方式保留。
  - 自检 0.17.0 / full；BT、JS 原生探针通过；zip 228 MB，在 `og\pack017\release\`。
  - `ship.ps1` 又修了两处：
    - Windows 自带的 tar.exe 解不出中文文件名，改用 `git archive --format=zip` 再按 UTF-8 解压。
    - PowerShell 5.1 在 `$ErrorActionPreference='Stop'` 下会把 PyInstaller 写到 stderr 的 INFO 行当成错误，第一行就中断打包。改为经 `cmd /c` 重定向输出，只看退出码。
  - 修好的 `ship.ps1` 随 v0.18 提交。
- **2026-11-12 19:07** v0.18 规划的初稿出来了（主题「平台随手加、链接贴得准、网站各管各、多了也看得清」；契约四块 K1–K4；四组 G1–G4）。批评者在核查。
- **2026-11-12 19:40** 用户：「为什么每次都要等九分多钟，时间很宝贵」。
  - 原因：那是每次检查的上限，有结果就立即返回；但等 v0.18 规划的「批评 → 修订」确实耽误了时间。
  - 做法：停掉修订（工作流 wf_dfd33fee-bfa），直接用初稿加批评意见启动 v0.18。批评意见是 17 条问题、8 处文件重叠、6 条遗漏，写在 `og\v018_plan_dump.txt` 末尾的「CRITIQUE - NOT APPLIED YET」一节，各 agent 在自己负责的部分落实。
- **2026-11-12 19:42** 启动 v0.18 实现（工作流 wf_8c52ea47-635，脚本 `og\workflows\round_impl.js`，参数 `og\v018_impl_args.json`）。
  - 契约四块并行：K1 平台描述与四个新条目、K2 路由分派与零差异语料、K3 新平台引擎套件与离线服务器、K4 调度 / 存储 / 界面接缝。
  - 之后契约合并 → 四组并行 → 限时合并。
- **2026-11-12 19:45** 并行启动 v0.17.0 的只读审计（工作流 wf_697f71b6-db4，脚本 `og\workflows\final_audit.js`，audit_only）。
  - 在 git worktree `og\audit017_wt`（a1f8978，detached）上做，不碰正在开发的工作区。
  - 9 个方向：ig、bulk、main、input、data、platforms、dialogs、lifecycle、gates（补跑行为对比门禁、固定项、截图、全套测试）。每个方向配一个怀疑者。
  - 结果留给 v0.18 之后的最终修复阶段。
- **2026-11-12 20:16** v0.17.0 只读审计的中间结果（`og\audit017_partial.txt`，怀疑者还在复核）。三条「高」排在最终修复的最前面：
  - dialogs-1：「退出登录」解除了 Instagram 的人工验证保持，但任务仍带着 cookies.txt 或浏览器登录。
  - data-1：login_guard.json 启动时被占用，就没有任何验证保持，备份里的保持被丢掉。
  - data-2：subscriptions.json 启动时被占用会被当成损坏，「重新开始」会覆盖完好的列表。v0.18 的 G3 计划修这一条。
  - 中等的有：归档写失败丢记录；两次快速启动出现两个实例；内核「恢复内置版本」一直是灰的；批量 CSV 一行坏就整批失败；200 条以上的粘贴把「其他网站」链接当成无法识别丢掉；「其他网站」同名直链被当成已存在等。
- **2026-11-12 20:58** v0.17.0 只读审计完成（工作流 wf_697f71b6-db4，17 个代理，约 75 分钟）。
  - 全文 `og\audit017_result.txt`；复核确认的清单 `og\audit017_confirmed.json`，最终修复阶段的输入。
  - 怀疑者复核后确认 78 条：1 条高、19 条中等、58 条低。初审标为「高」的 dialogs-1、data-1、data-2，复核后降为中等。
  - **唯一的高（ig-1，最终修复的第一项）**：带登录的 Instagram 任务「改用匿名模式」重试时，其实带着登录 Cookie。
    - 原因：`instagram_engine.py:146` 的 `make_session(spec)` 会装入 spec.cookies。
    - 它会把 Instagram 的 401「请稍等」再重试两次（30 秒、90 秒），最后记成 TRANSIENT：不冷却、不限速、不挂起验证，还会计入「平台多次失败」，触发内核自动更新。
    - 根源：gallery-dl 1.32.18 把资料查询的 401 / 400 checkpoint / 429 都变成「Requested user could not be found」。
    - 这个问题在用户正在用的老版本里也有。修法见该条的 suggested_fix。
  - ig-2（中等）：带登录的 gallery-dl 运行固定每 3 秒请求一次，覆盖了 gallery-dl 自己给 Instagram 定的 6–12 秒随机间隔。
  - 门禁补跑（gates 方向）：在 v0.17.0 上跑了多遍全套测试，满载下有计时类失败，串行重跑能过，详见报告。精简版打包通过（lifecycle 方向）。
- **2026-11-12 21:01** v0.18 契约合并完成。
  - 报告 `og\v018_impl_partial.txt`，交接 `og\v018_for_groups.txt`。
  - 应用了 K1–K4 提出的疑问；接上了四处没人负责的接缝：ETA_PLATFORMS 由描述符派生；新平台出错不触发内核自动更新；`updater.recorded_versions()`；退出时先停自检计时器。
  - 化解了批评者列出的 8 处文件重叠，另外又发现 3 处。
  - 全套测试最后一遍 3 个失败，都与负载有关，单独重跑通过。
  - 四组开始开发。
- **2026-11-12 21:05** 提前修复（工作流 wf_5f1d8ddc-c0e，脚本 `og\workflows\prefix.js`），在 `og\audit017_wt` 里做，与 v0.18 开发并行。
  - 修的是审计确认、且所在文件 v0.18 不碰的问题。分三路：
    - ig：ig-1 的主体，只改 instagram_engine / ig_api / base；
    - life：lifecycle-1 / 3 / 4 / 5；
    - dlg：dialogs-2 / 3 / 7 / 10、input-6、main-9。
  - 修完用 `git diff` 导出补丁，v0.18 提交后用 `git apply --3way` 打到 main。
  - 另外 68 条涉及 v0.18 正在改的文件，留到 v0.18 之后（`og\audit017_fix_later.json`）。


## 4. 各轮的详细改动

### v0.16.0「看得清、筛得快、跑得稳」（提交 51a023a）

逐项变更、已知限制、回退到 v0.15 时的差别都在 `docs/notes/v0.16-变更笔记.md`（136 条，界面文字照抄代码）。提交说明里有摘要和窄改的旧测试清单：`git show 51a023a --stat`。

### v0.17「粘贴就走、回来有数、坏了能救、其他网站也能下」

- 计划：`C:\Users\lvgua\AppData\Local\Temp\og\v017_plan_dump.txt`（可读版），JSON 在 `C:\Users\lvgua\AppData\Local\Temp\og\v017_plan.json`。
- 实现工作流：wf_de4186ba-b36、wf_ef65b12d-be5（C:\Users\lvgua\.claude\projects\C--Users-lvgua-OneDrive-Desktop------\4fecfb25-c493-4559-a423-70405a170055\subagents\workflows）。契约交接：`C:\Users\lvgua\AppData\Local\Temp\og\v017_for_groups.txt`，契约报告：`C:\Users\lvgua\AppData\Local\Temp\og\v017_contracts_result.txt`。

#### 契约（共享接口，已落地）

The v0.17 contract merge is finished, and nothing is committed (HEAD is still 51a023a). The work of the three contract agents (platforms and routing, GUI seams, durable writes and the scheduler) is joined in the tree, and the changes their doubts asked for are applied.

The merge also added:
- A safety default: settings that are only the defaults now hold the queue at start-up.
- The C9 file formats: notices.json constants, the four bulk tables, and format checkers for the groups' tests.
- The C10 tool items: qtbase_zh_CN in the screenshot bootstrap and --scale in shots_v014.
- Two contract test files: test_contracts_v017_formats.py and test_contracts_v017_merge.py.
- An ownership split for G1-G4, checked with grep, and the binding handoff at C:\Users\lvgua\AppData\Local\Temp\og\v017_for_groups.txt.

Whole suite: 5111 passed and 1 failed. The failure is a loopback BitTorrent timing test (test_v014_e2e_bt_stop t3) that passes when run on its own. No BitTorrent code changed this round.

Ruff is clean in both configurations, and the 68 changed or new files show no CRLF or invisible-character differences from HEAD.

The merge was done in two sittings. The first was cut off after the format tests; its record is in C:\Users\lvgua\AppData\Local\Temp\og\v017_merge\NOTES.md.

C1, C11, the screenshot checks (g)(h)(i), the harness agent and every gate, pin, mutation and benchmark were not done, as the user's instruction says. The full report is at C:\Users\lvgua\AppData\Local\Temp\og\v017_contracts_result.txt.

接口：
- platforms.PlatformInfo: the 12 v0.16 fields, then since=17, limit=1, sleep=3.0, bulk=None, min_cooldown=0.0, net_host='', engine='', folders='none', named='', colors=None, hosts=(), domains=(), short_hosts=(), rules=(), gdl_modules=(), ytdl_modules=(), failure_notice=True
- platforms.LinkRule(pattern, kind, ident_group=1, url_template='', tab='', lower=True); BLUESKY_BUILTIN (env OG_V017_NO_BLUESKY=1 switches it off); NEW_IN_V017; owners(kernel) -> dict; host_owner(host) -> str
- models.Platform.SITES; Platform.BLUESKY exists only while BLUESKY_BUILTIN; models.platform_folder_of(parts, root=None); models.NEW_FOLDERS
- relocate.platform_of / _is_platform_folder / _platforms_above(folder, root=None); busy_reason(folder, running, root=None); rename_folder(lib, old_dir, new_dir, running=None, prepare=None, root=None); both GUI callers pass root
- router.extract_urls(text) -> list[str]; router.safe_classify(url) -> Route; router._by_rules(url, host, parts, q)
- sites.VERDICTS; SiteMatch(url, verdict, site='', kernel='', kind='single', owner='', reason='').label(); registrable_domain(host); match(url) / match_cached(url) / loaded() [stubs: undecided]; route(url, m=None) -> Route | None; child_reason(url) -> str; is_meta(host); ytdl_allowed() and ytdl_match_filter(info) [raise NotImplementedError until G4]
- documented for G4: gdl_runner.run_gallery_dl(..., child_guard: Callable[[str], str] | None = None); SitesEngine and BlueskyEngine are stubs raising PermanentError(IN_DEVELOPMENT); worker._sites_route(spec, route); worker.UNKNOWN_LINK; worker.SITES_REFUSED
- durable.atomic_write_text(path, text, *, encoding='utf-8', keep_bak=None, retries=2, max_wait=0.15); fsync_replace(tmp, path); read_json(path, *, expect=dict, retries=8, max_wait=2.0) -> ReadResult(data, source, set_aside, bak_mtime, error); set_aside(path); WriteHealth(threshold=3).record(what, ok, exc=None)
- settings.atomic_write_text(path, text) (now durable); Settings.load_recovered; Settings.read_only; Settings.save raises OSError(SETTINGS_LOCKED) while read_only; Settings.defaults_only() -> bool (new in the merge)
- Scheduler.retry(task_id, hold='', *, full_scan=False, options=None, priority=None); Scheduler.on_health(state, text); scheduler.HEALTH_STATES; failure_notice(platform); WAITS_V017_KEYS = ('rest_until', 'pace_session')
- mw_selfcheck.SelfCheckMixin hooks _selfcheck_startup(), _on_sched_health(state, text), _write_failed(what, exc), _write_ok(what) [log-only stubs for G3]; _settings_unread() and _hold_unread_settings() [complete]; SETTINGS_LOCKED_KEY = 'local:settings-locked'; SETTINGS_UNREAD, SETTINGS_RESET, HEALTH_STATES, WRITE_KINDS
- main_window: _Bridge.health = Signal(str, str); start-up hook order _selfcheck_startup, _safety_startup, _bulk_startup, _facets_refresh; _prune_thread = task_state.prune_logs_async()
- mw_tasks: restore_bak_text(n, bak_mtime, now=None); RESTORE_BAK_KEY; TASKS_LOCKED / TASKS_LOCKED_KEY; TASKS_DAMAGED; TASKS_KEEP_BAK_S = 600; SAVE_BACKOFF_S = (3, 30, 60); _tasks_readonly
- bulk_input.LinkInput.files_dropped = Signal(list) -> InputMixin._dropped_files(paths) [stub]; bulk_input INPUT_PLACEHOLDER / INPUT_TIP / PASTE_TIP / GO_TEXT / GO_TIP
- mw_layout.GO_SHORTCUTS = ('Ctrl+Return', 'Ctrl+Enter'); INPUT_MAX_LINES = 7; mw_bulk._bulk_add_text(text, *, force=False) -> bool; _bulk_import_file(path) -> bool
- theme.toolbar_ext_style(tb); theme.NEUTRAL_PLATFORMS; icons.icon_button(btn, name, *, role='text'); icons.label_lead(text, font=None)
- notify_policy.NOTICES_FILE / NOTICES_VERSION = 1 / NOTICES_KEEP_DAYS = 14 / NOTICES_WRITE_GAP_S = 2.0 / NOTICE_ENTRY_KEYS; notices_file()
- BulkQueue.ensure_v017_schema() -> tuple[str, ...]; schema_v017() -> dict; V017_TABLES; BULK_OPS; OP_CHUNK_ROWS = 5000 (not called by the product yet)
- diagnostics.never_bundled(name); fault_inject.hold_open(path, *, share_delete=False, share_write=True, share_read=True), damage(path, mode), disk_full(monkeypatch, folder)
- test helpers: test_contracts_v017_platforms has declared_append, unknown_link_v017, is_v017_host, link_ends_declared; test_contracts_v017_formats has notices_problems, waits_problems, bulk_schema_problems

四组的文件归属：
- G1 粘贴就走：链接输入、设置窗口与错误日志：omnigrab/gui/bulk_input.py, omnigrab/gui/mw_input.py, omnigrab/gui/subscriptions_dialog.py (添加 box only), omnigrab/gui/settings_dialog.py, omnigrab/gui/app.py (install_exception_hooks / run_gui), omnigrab/__main__.py (--worker start-up), omnigrab/core/logsetup.py, tests/gui_scripts/scenes/input.py, tests/gui_scripts/scenes/dialogs.py, tests/test_v017_paste.py, tests/test_v017_input.py, tests/test_v017_settings_rows.py, tests/test_v017_hooks.py (new), old tests, narrow edits: test_audit2_g1.py, test_contracts_v013.py, test_v014_e2e_youtube.py, tests/gui_scripts/gui_features.py, test_gui_v014_input.py, test_bulk_input_integration.py, test_quality_settings.py, test_gui_v014_settings.py, test_settings_dialog_validation.py, test_subscriptions.py (add-box / preview tests only), tests/test_contracts_v017_gui.py::test_stub_dropped_files_imports_torrents_and_refuses_the_rest
- G2 回来有数：主窗口反馈：omnigrab/gui/main_window.py, omnigrab/gui/mw_tasks.py, omnigrab/gui/mw_layout.py, omnigrab/gui/notice_bar.py, omnigrab/gui/mw_tray.py, omnigrab/gui/mw_safety.py, omnigrab/gui/mw_dialogs.py, omnigrab/core/task_display.py, omnigrab/gui/task_model.py, omnigrab/core/notify_policy.py (not the frozen NOTICES_* part), omnigrab/gui/status_strip.py (new), omnigrab/core/run_summary.py (new), omnigrab/gui/task_archive.py (if needed), tests/gui_scripts/scenes/main.py, tests/gui_scripts/scenes/safety.py, tests/test_v017_run_summary.py, test_v017_notices.py, test_v017_statusbar.py, test_v017_retry_scope.py, test_v017_complete.py, test_v017_log_append.py, test_v017_shutdown.py (new), old tests, narrow edits: test_v016_g1_filters.py, test_tray_restore.py, test_need_verify.py, test_notify_policy.py, test_contracts_local_gui.py ('run:' prefix line only), test_gui_v014_tasks.py, test_gui_v014_exit.py, test_v016_g1_layout.py, test_v016_g1_delete.py, test_task_archive.py
- G3 坏了能救：写盘、重启与批量：omnigrab/core/durable.py (implementation), omnigrab/core/settings.py, omnigrab/core/login_guard.py, omnigrab/core/scheduler.py, omnigrab/core/bulk_queue.py (not the frozen v0.17 schema part), omnigrab/core/bulk_dispatch.py, omnigrab/gui/mw_bulk.py, omnigrab/gui/bulk_dialog.py, omnigrab/gui/mw_selfcheck.py, omnigrab/core/task_state.py (not the _url_key / prune_logs_async signatures), omnigrab/core/cleanup.py, omnigrab/core/worker_proc.py (_kill_tree only), omnigrab/engines/accounts.py (the one fsync_replace), omnigrab/core/userdata.py (the one fsync_replace), omnigrab/engines/th_api.py (P1), tests/gui_scripts/scenes/bulk.py, tests/tools/bulk_queue_bench.py, tests/test_v017_damage.py, tests/test_v017_g3_*.py (new), old tests, narrow edits: test_login_guard.py, test_worker_watchdog.py, test_v016_g2_scheduler.py, test_bulk_dispatch*.py, test_bulk_queue.py, test_bulk_run_*.py, test_bulk_dialog.py, test_v016_g3_*.py (not test_v016_g3_rollback's reference), test_maintenance.py, test_scheduler*.py, test_settings_unattended.py, test_xhs_settings.py, test_first_login_gate.py, test_userdata.py, test_author_folders.py, test_diagnostics_*.py (expectations only), tests/test_contracts_v017_gui.py::test_stub_selfcheck_hooks_only_log
- G4 其他网站也能下：平台拓展：omnigrab/core/sites.py (implementation), omnigrab/engines/sites_engine.py, omnigrab/engines/bluesky_engine.py, omnigrab/engines/gdl_runner.py, omnigrab/engines/ytdl_runner.py (only if SitesEngine needs it), omnigrab/core/platforms.py (bluesky and sites entries, BLUESKY_RULES), omnigrab/core/worker.py, omnigrab/engines/gdl_compat.py, omnigrab/engines/__init__.py, omnigrab/core/subscriptions.py, omnigrab/gui/mw_subscriptions.py, omnigrab/core/relocate.py, omnigrab/gui/library_dialog.py (P1), omnigrab/core/library.py (P1, author list with counts only), tests/fixtures/sites/, tests/fixtures/bluesky/, tests/test_sites_match.py, test_sites_engine.py, test_sites_children.py, test_v017_gdl_bytes.py, test_v017_platform_wiring.py, test_bluesky_engine.py (new), old tests, narrow edits: test_gdl_*.py, test_route_table_v014.py (unknown-link text / Bluesky rows, through the frozen helpers), test_library_*.py, test_relocate*.py, test_engines*.py, test_worker*.py except test_worker_watchdog.py, test_subscriptions.py (sites / Bluesky subscription tests only), tests/test_contracts_v017_platforms.py::test_the_contract_stub_answers_undecided_and_loads_nothing and ::test_the_two_engine_stubs_end_a_task_at_once

冻结的文件：tests/conftest.py、tests/qt_helpers.py、pytest.ini、ruff.toml、check.ps1、build*.ps1, *.spec, requirements*.txt、tests/gui_scripts/screenshots.py、tests/gui_scripts/shots_v014.py、tests/gui_scripts/scenes/__init__.py、tests/tools/behaviour_diff.py and tests/tools/diff_categories/、tests/tools/v014_pin_probe.py, tests/tools/v016_pin_probe.py、tests/tools/fault_inject.py、omnigrab/core/models.py、omnigrab/core/router.py、omnigrab/core/diagnostics.py、omnigrab/core/facets.py、omnigrab/gui/theme.py、omnigrab/gui/icons.py、omnigrab/gui/mw_health.py、omnigrab/core/cookies.py、omnigrab/gui/login_dialog.py、omnigrab/gui/cookie_dialog.py、omnigrab/core/updater.py, omnigrab/gui/update_dialog.py、omnigrab/gui/maintenance_dialog.py, omnigrab/gui/health_dialog.py and any file no group owns、omnigrab/core/durable.py (interface only; implementation G3)、omnigrab/core/sites.py (interface only; implementation G4)、omnigrab/core/platforms.py (field names, the 10 old entries, owners / host_owner / NEW_IN_V017 / BLUESKY_BUILTIN / LinkRule; G4 may change only the bluesky and sites entries and BLUESKY_RULES)、omnigrab/core/notify_policy.py NOTICES_* constants and notices_file() (the rest is G2's)、omnigrab/core/bulk_queue.py ensure_v017_schema / schema_v017 / V017_TABLES / BULK_OPS / OP_CHUNK_ROWS (the rest is G3's)、omnigrab/core/task_state.py _url_key and prune_logs_async signatures (the rest is G3's)、tests/test_v014_pins.py, tests/test_v016_pins.py (narrow declared updates only)、every tests/test_contracts_v0*.py, except the four named stub tests (test_stub_selfcheck_hooks_only_log -> G3, test_stub_dropped_files_imports_torrents_and_refuses_the_rest -> G1, test_the_contract_stub_answers_undecided_and_loads_nothing and test_the_two_engine_stubs_end_a_task_at_once -> G4)

契约没做、留到以后的：
- Deferred by the user's instruction: C1 (RELEASE_REF / V015_REF, diff_categories restructure), C11 (tests/test_v017_pins.py, v017_pin_probe.py, the paste and notices probes), C10 checks (g)(h)(i) and CHECK_KEYS, the HARNESS section, the behaviour-diff gate, pins against v0.16.0, mutation checks, benchmarks, screenshot baselines.
- Left to the groups by the plan: everything behind the stubs (sites.match / match_cached / ytdl_allowed / ytdl_match_filter, SitesEngine, BlueskyEngine, the mw_selfcheck notices, _dropped_files' .txt/.csv rules), G3's settings .bak and write-back, wiring ensure_v017_schema, and G4's run_gallery_dl child_guard (only the signature is documented so far).
- K2's optional exact glyph placement for the icons mw_tasks._set_paused and mw_dialogs._set_update_badge set later: those are G2's files and look-8 is G2's P1, so it is left to G2.
- K1 and K2 could not write REPORT.md (the harness refuses report files from subagents); their NOTES.md files hold the record.

契约分块 K1：K1 (platforms and routing) is finished: C2, my part of C3, C4, the contract half of C5, C14 and task_state.prune_logs_async are implemented, with three new contract test files; nothing is committed. The descriptor fields K2 and K3 build on keep the agreed names (limit / sleep / bulk / min_cooldown / colors / since / failure_notice) and both agents already use them, as well as the declared_append helper. Tests are green for everything I ran; the whole suite, the behaviour-diff gate and the timing-sensitive bulk e2e files were not run. One requested thing is missing: C:\Users\lvgua\AppData\Local\Temp\og\v017_k1\REPORT.md could not be written (the harness refuses report files from subagents); C:\Users\lvgua\AppData\Local\Temp\og\v017_k1\NOTES.md holds the on-disk record instead.

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\platforms.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\models.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\router.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\sites.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\worker.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\relocate.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\task_state.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\__init__.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\accounts.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\gdl_compat.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\sites_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\bluesky_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\mw_subscriptions.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\library_dialog.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_platforms.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_k1_router.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_k1_confirm.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v014_pins.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_pins.py (also edited by K3)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_route_table_v014.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v016_core.py (also edited by K3)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v014.py (also edited by K3)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_gui_v014_settings.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_gui_v014_tasks.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v014_e2e_upgrade.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_e2e_safety.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_e2e_upgrade.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_g4_dialogs.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_g4_safety.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_subscriptions.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v012_e2e_folders.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v012_app_integ.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v012_e2e_upgrade.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v012_regr3.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v012_regr4.py
- C:\Users\lvgua\AppData\Local\Temp\og\v017_k1\NOTES.md (scratch record; base\ there is a read-only git archive of 51a023a)

契约分块 K2：K2 (GUI seams) is finished: every C8 seam, the theme part of C3, the product and scene part of C10 and the GUI contract tests are in the tree, and my tests pass. HEAD is still 51a023a; nothing was committed, stashed or built, and no network was used.

Three things differ from the plan's wording; the reasons are in doubts 1-3:
- **`toolbar_ext_style`** uses one style shared by all toolbars and owned by the QApplication, not one per toolbar.
- **`icon_button`** does not centre the glyph in a fixed 22x16 box. Qt starts a label 2 px after the icon box, not 4, so a centred glyph gives 5-9 px. The box is now sized per glyph and the ink is placed for the label.
- **The toolbar** got the same treatment (icon box 20x16 -> 22x16), so its buttons land in the same range.

Measured on the real main window (dark, hidden windows):

| | v0.16.0 | now |
|---|---|---|
| glyph-to-label gap at 100 % | 2-5 px | 7 px (the two 日志 buttons: 8) |
| glyph-to-label gap at 150 % | 3-7 device px | 9-11 device px |
| toolbar overflow button | 12 px wide, ink 7x5 device px at 150 % | 24 px wide, ink 20x18 at 150 % |
| toolbar sizeHint | 918 px | 942 px |

Visible task rows are 16 / 14 / 11 at 100 % and 22 for the maximised 150 % window (the plan's v0.16 figures). The scenes render with 0 findings of the existing checks (a)-(f): all of them at 150 % dark, main and input also at 100 % in both themes.

REPORT.md could not be written: the harness refuses a report file from a sub-agent. Its content is in this an

改动的文件：
- omnigrab/gui/mw_selfcheck.py (new)
- omnigrab/gui/main_window.py
- omnigrab/gui/mw_tasks.py
- omnigrab/gui/mw_layout.py
- omnigrab/gui/mw_input.py
- omnigrab/gui/bulk_input.py
- omnigrab/gui/mw_bulk.py
- omnigrab/gui/mw_health.py
- omnigrab/gui/theme.py
- omnigrab/gui/icons.py
- tests/gui_scripts/scenes/__init__.py
- tests/gui_scripts/scenes/input.py (new)
- tests/gui_scripts/scenes/main.py
- tests/gui_scripts/scenes/dialogs.py
- tests/test_contracts_v017_gui.py (new)
- tests/test_contracts_v017_k2_theme.py (new)
- tests/test_contracts_v016_gui.py (narrow edit)
- tests/test_notify_policy.py (narrow edit)
- tests/test_v016_g1_delete.py (narrow edit)

契约分块 K3：K3 (durable writes and the scheduler) is done, implementation and its own tests only; C1, C11 and every gate / pin-probe / mutation / benchmark run were left for later as instructed. C0 was checked read-only against 51a023a first and written to C:\Users\lvgua\AppData\Local\Temp\og\v017_k3\REPORT.md (317 lines, C0 + interfaces + notes + doubts). C0 result: every "expected closed" item is closed in v0.16.0; bulk hold_at is confirmed (not reported by ensure_v016_schema); the _confirm shadowing regression is still open in 51a023a (K1 has since fixed it as C14); of the "expected open" items one is already closed (the cooldown notice no longer counts bulk rows: mw_safety._platform_waiting) and LO-12 (3) is not as described (the restore hint counts QUEUED only); the plan's line numbers are re-located (28 product files differ between og\v017_tree and the commit, e.g. mw_subscriptions 1890/2033 -> 1893/2036, mw_tasks 1882 -> 1981). Written: core/durable.py (complete first version of C6), settings (atomic_write_text delegates to durable with the same signature; Settings.load through read_json with load_recovered / read_only / SETTINGS_LOCKED; the three default tables take the new platforms from K1's descriptors), scheduler (retry with full_scan / options / priority, on_health, failure_notice, RATE_MIN_COOLDOWN from the registry, the two reserved scheduler_state keys documented), diagnostics (never_bundled: notices.json, *.bak, *.bad), tests/tools/fault_inject.py (hold_open / damage / d

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\durable.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\settings.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\scheduler.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\diagnostics.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\tools\fault_inject.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_core.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v014.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v016_core.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_pins.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_xhs_settings.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_first_login_gate.py

#### G1
All of G1's P0 work is in, plus two of the five P1 items: Ctrl+V when no text box has the focus, and a notice when links are added for a paused platform. The other three P1 items move to the next round.

Every way into the link box now goes through one routine, LinkInput.place_links / paste_at_end: Ctrl+V, Shift+Insert, the context menu's 粘贴, a drop on the box, the 粘贴 button, the clipboard watch, dropped .txt/.csv files and drops on the window. It keeps only the links, one per line, and never splits an existing line. Afterwards the cursor sits on a fresh line. Each paste is one undo step. Repeats are found with task_state._url_key, and a notice says how many were removed.

The 识别到 preview now gives a count first when there are two or more links. Warnings come first and the first 50 links are listed in the tooltip. The bulk import is chosen by link count (200 or more) or size (over 64 KB). Malformed links no longer raise (safe_classify). 其他网站 links are judged in a background thread (FnWorker) and become 'sites' tasks.

The settings save in 开始下载 now runs after the visible feedback, and a failure goes to _write_failed('settings'). The subscription window's 添加 box is now a LinkInput. The settings window's default height fits all 11 platform rows and the BT 下载 page, cell controls have 3 px padding and the BT rows have 8 px gaps. Qt warnings and exceptions raised in __del__ now go into app.log, and the --worker process turns on faulthandler.

完成：
- [P0] LinkInput unified paste: place_links(text, cursor=None, *, keep=None) -> PasteResult(links, dup, big, refused) and paste_at_end(text, *, keep=None); insertFromMimeData rewritten (Ctrl+V / Shift+Insert / paste() / drop on the box). Rules: links only, one per line in order; never splits a line (below a line that has text before the cursor; at a line start the rest moves down); a selection is replaced first; cursor ends at the start of the line after the last link; one edit block (one Ctrl+Z / Ctrl+Y); no links = Qt's own paste; >=200 lines or >64 KB = inserted as-is on its own lines; MAX_PASTE_LINES/CHARS checked on the whole box after the paste (_fits)
- [P0] Other entries go through it: the 粘贴 button (end of box, focus into the box, 「剪贴板里没有链接」 and nothing written when there is no link; Explorer-copied files go the drop way); _append_input(text)->int keeps its signature and now uses paste_at_end with built-in links only (the editing cursor stays put); after 开始下载 the text left in the box is unchanged, the cursor goes to the end and the focus back to the box
- [P0] Drops: _dropped_files(paths) implemented. .torrent -> torrent import; .txt/.csv (UTF-8 / BOM / UTF-16 BOM / GBK; .csv split into cells) of <=64 KB and <=200 links -> into the box; otherwise _bulk_import_file(path) with 「已交给批量导入：约 N 行」; one file at a time, the rest told; folders / other files -> 「只能拖入链接、.torrent、.txt 或 .csv 文件」. LinkInput emits files_dropped for local files (drop and Ctrl+V of Explorer files) and accepts URL-only drags (canInsertFromMimeData). A window drop with a non-torrent local file goes to _dropped_files; torrents plus links keep v0.14's combined notice
- [P0] Repeats judged by task_state._url_key (trailing slash, www, x.com/twitter.com and case count as the same; a prefix does not); repeats inside the paste and against the box are counted; 4 s notice 「已去掉 N 个重复的链接」 / 「这个链接已经在输入框里了」; when the box has more than 200 lines the bulk import dedupes
- [P0] Clipboard watch: ignored while ownsClipboard(); built-in platform links only (never 其他网站); text over 64 KB ignored silently; a log of 250+ lines only contributes its links, never its lines; told only when a link was really added (a repeat is not told)
- [P0] 识别到 preview, counted first: 1 link keeps the detailed label; 2 or more -> 「识别到 N 个链接（⚠ a 个不支持 · b 个已在队列中 · c 个重复会合并）：Instagram 主页 8 · …」, warnings in front, the first 50 links in the tooltip; no short-link resolving above 6 links; >=200 links or >64 KB -> the bulk line, and _add_tasks uses the same rule (goes_to_bulk) to call _bulk_add_text(text, force=True) without a question; 30 links spread over 233 lines take the normal path; unsupported links stay in the box after 开始下载
- [P0] All 7 classify calls in mw_input are now router.safe_classify; 'http://[x' never raises; such a link is shown as 「⚠ 无法解析的链接」 and listed in 「部分链接无法识别」 (is_parsable guard)
- [P0] 其他网站: the preview uses sites.match_cached; a link not judged yet shows 「其他网站·判断中…」 and goes to a FnWorker batch (at most 20 per run; the preview is redrawn when results arrive); 开始下载 makes 'sites' tasks for ok/undecided links via sites.route, and lists the refused ones with the matcher's reason, keeping them in the box
- [P0] Keys and focus: Shift+Enter is a plain line break (no U+2028); focus returns to the box after 开始下载; the box tooltip names Ctrl+Enter (main and keypad)
- [P0] STAB-03, the GUI half: self.s.save() moved after the visible feedback into _save_input_choices(), wrapped in try; a failure calls self._write_failed('settings', exc) and success calls _write_ok('settings'); the box is still cleared and unknown links still listed
- [P0] Subscription window 添加 box: now a LinkInput (two pastes each get their own line; glued links become two subscriptions); the setPlainText calls at 1012/1052 go through _set_box (one undo step), the one at 1327 through _append_box; files dropped on the box import the first .txt
- [P0] Settings window: default height = what the three platform tables need with all 11 rows shown plus the BT 下载 page (default_height(): measured from sizeHint after polishing every page), at most 90 % of the available screen height and never below 560; cell_box gives each control in the four platform tables 3 px above and below; the BT 保存位置|浏览… and DHT|PEX|本地发现 rows have 8 px spacing; compact_rows now also covers the cookie table. Measured: 720x630 at 1.0 offscreen; at 1.5 on a 2560x1600 screen nothing scrolls
- [P0] Hooks: logsetup.qt_message_handler (warning and above into app.log, the same text at most once per 60 s; fatal writes crash.log first; Qt's previous output is forwarded; only appends to files, never calls Qt), installed by app.install_qt_message_log() from run_gui; sys.unraisablehook -> app.log (install_exception_hooks, restored by remove_exception_hooks); --worker calls logsetup.enable_worker_faulthandler() (faulthandler on stderr, which the scheduler merges into the event stream -> task log)
- [P1] Ctrl+V when no text box took it: InputMixin.keyPressEvent (the window's only override) pastes at the end of the box and gives it the focus; the search box keeps its own paste
- [P1] Adding links for a paused platform: 「已添加 3 个 Instagram 任务；Instagram 已暂停，它们会等着」 with a [继续本平台] button (one button per platform, labelled 继续 <平台>, when several are paused)
- Stub test test_contracts_v017_gui.py::test_stub_dropped_files_imports_torrents_and_refuses_the_rest rewritten to cover the real rules
- Scenes: tests/gui_scripts/scenes/input.py drops its old workaround of adding the trailing newline by hand (pastes now end on a new line themselves); rendered input + settings at 1.5 dark: 20 PNGs, 0 findings, looked at

没做 / 挪到以后：
- [P1] Re-paste of a link downloaded before -> sched.retry(id, options=, priority=) plus the 「以前下过（只补新内容）」 preview mark: moved to the next round as a whole block (it changes the scheduler row semantics; the plan's fallback allows it)
- [P1] 150 ms preview debounce above 200 links plus the Instagram ig_pacing time estimate: moved as a whole block (debouncing breaks old tests that read the preview right after setPlainText, e.g. test_bulk_input_integration)
- [P1] Settings remembering tab and geometry in ui_state.ini, plus number boxes sized to their content: moved as a whole block (the remembered geometry would leak the 1280x800 size of the screenshot scene's FULL shots into the @default shots, and into tests that close dialogs)
- Deferred by the user's instruction: benchmarks under the lock (100k-line paste < 0.6 s, place_links 300 lines <= 10 ms, 200-link preview <= 15 ms), the screenshot gate checks (g)(h)(i), behaviour_diff, pins, mutation checks, docs/真机核对清单.md (no docs edits)

用户能看到的变化（原文）：
- Every paste (Ctrl+V, Shift+Insert, right-click 粘贴, drag onto the box, the 粘贴 button, the clipboard watch) puts only the links into the box, one per line, and leaves the cursor on a new empty line; share-text words are dropped
- Notice (4 s): 「已去掉 N 个重复的链接」 / 「这个链接已经在输入框里了」
- 粘贴 button with no link in the clipboard: 「剪贴板里没有链接」 (nothing written)
- Dropped files: 「从 links.txt 读到 3 个链接，点「开始下载」」, 「links.txt 里的 3 个链接都已经在输入框里了」, 「links.txt 里没有链接」, 「已交给批量导入：约 N 行」, 「批量导入没有开始（另一个导入正在进行，或批量队列不可用）：big.csv 稍后再拖进来」, 「读不了 <名字>：<原因>」, 「一次只导入一个文件，其余 N 个（a.txt、b.txt 等）请导完后再拖进来」, 「N 个文件没有导入（只能拖入链接、.torrent、.txt 或 .csv 文件）」, 「只能拖入链接、.torrent、.txt 或 .csv 文件」
- Preview for 2 or more links: 「识别到 30 个链接（⚠ 2 个不支持 · 1 个已在队列中 · 3 个重复会合并）：Instagram 主页 8 · X / Twitter 6 · 抖音 主页 5 · 其他网站 2」; the tooltip lists the first 50 links as 「<标签>  <链接>」 and then 「…还有 N 个」
- Preview for bulk input: 「识别到 N 个链接：点「开始下载」转入批量导入（后台整理、去重，可在批量管理暂停）」 and 「批量输入：约 N 行；点「开始下载」转入批量导入（后台整理、去重，可在批量管理暂停）」; 开始下载 then goes to the bulk import without a question
- Preview labels: 「其他网站·<网站>」, 「其他网站·判断中…」, 「⚠ <原因>」, 「⚠ 无法解析的链接」
- 开始下载: refused links stay in the box and are listed under 「部分链接无法识别」 → 「以下链接不属于支持的平台：」 as 「<链接>（<原因>）」; 其他网站 links become tasks
- Paused platform: 「已添加 3 个 Instagram 任务；Instagram 已暂停，它们会等着」 with the button 「继续本平台」 (「继续 <平台>」 when several platforms are paused)
- Ctrl+V while the task list (or no text box) has the focus pastes into the link box
- Shift+Enter is a normal line break
- Link box tooltip (INPUT_TIP): 「粘贴链接，每行一个（每次粘贴都另起一行，重复的链接自动去掉）；也可以直接粘贴 App 里的分享文案，\n或把链接、.torrent、.txt / .csv 文件拖进窗口。\n支持：Instagram、X(Twitter)、Threads、微博、B站、抖音、TikTok、小红书、YouTube，以及磁力链接 / 种子；其他网站的链接也可以试试。\n主页链接 → 下载该用户全部图片和视频；作品链接 → 只下载这一条。\nCtrl+Enter 开始下载（主键盘和小键盘的 Enter 都可以）；Enter 只是换行」
- Subscription window 添加 box: each paste on its own line; status 「只能拖入链接或 .txt 订阅列表（每行一个链接）」 for other dropped files
- Settings window: taller by default (about 720x630 at 100 %, capped at 90 % of the screen) so 11 platform rows and the BT 下载 page fit without scrolling; controls in the platform tables no longer touch the row edges
- app.log gains lines 「WARNING omnigrab.qt: Qt：<消息>」 (each text at most once a minute) and 「无法抛出的异常（Exception ignored in <对象>）：<回溯>」; crash.log gains 「==== <时间> Qt 致命错误：<消息>」; a worker's native crash traceback appears in the task log

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\bulk_input.py：place_links / paste_at_end / move_to_end / PasteResult / pasted signal / canInsertFromMimeData / insertFromMimeData rewrite / Shift+Enter keyPressEvent / helpers (_plain, _around, is_big_text, links_per_line, link_key, goes_to_bulk, SMALL_CHARS); INPUT_TIP text extended
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\mw_input.py：every entry goes through paste_at_end; _dropped_files implemented; dedupe notices; clipboard rules; count-first preview with 其他网站 judging (FnWorker); safe_classify everywhere; sites tasks; is_parsable guard; save after the feedback + _write_failed; focus handling; keyPressEvent (P1); paused-platform notice (P1); read_link_file / csv_cells / count_lines / is_builtin_link helpers and string constants
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\subscriptions_dialog.py：添加 box is a LinkInput; _set_box / _append_box / _dropped_files; QTextCursor import; QPlainTextEdit import removed
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\settings_dialog.py：cell_box, full_table_height, available_height, default_height(), DEFAULT_WIDTH / MIN_DEFAULT_HEIGHT / SCREEN_SHARE / CELL_PAD / ROW_GAP, bt_scroll attribute, compact_rows also on ck, BT row spacing
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\gui\app.py：install_exception_hooks adds sys.unraisablehook; new install_qt_message_log() called from run_gui; remove_exception_hooks restores both (falls back to _plain_qt_output because qInstallMessageHandler(None) drops every message in PySide6)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\__main__.py：--worker start-up calls logsetup.enable_worker_faulthandler()
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\logsetup.py：qt_message_handler, _qt_level, _append_crash, unraisable_hook, enable_worker_faulthandler, QT_REPEAT_S, CRASH_FILE
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\gui_scripts\scenes\input.py：removed the manual trailing-newline workaround
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_gui.py：G1 stub test rewritten (only that test)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_gui_v014_input.py：narrow: elision test uses one long magnet; per-link labels read from the tooltip; dropped link ends with a newline
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_bulk_input_integration.py：narrow: 205 links -> 「转入批量导入」 in _preview_full
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v013.py：narrow: refused-list preview now counted, labels checked in the tooltip
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_audit2_g1.py：narrow: 7-link preview starts with 「识别到 7 个链接：」, tooltip starts with the full line
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v014_e2e_youtube.py：narrow: 「识别到 2 个链接：YouTube 2」 with the labels in the tooltip
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_subscriptions.py：narrow: only test_input_preview_names_the_target_of_a_short_link (counted preview, labels in the tooltip)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\gui_scripts\gui_features.py：narrow: preview starts with 「识别到 3 个链接」
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_quality_settings.py：narrow: default size is 720 x default_height() >= 560 instead of 720x560
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_gui_v014_settings.py：narrow: row height bound <= 27 + 2*CELL_PAD
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v017_paste.py：new
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v017_input.py：new
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v017_settings_rows.py：new
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v017_hooks.py：new

新增的测试：
- tests/test_v017_paste.py (21): the paste rules from r4_proto as standing pins (empty box / second paste, cursor inside a link, middle / start of a line, mixed separators and glued links, three share texts, selection replaced, emoji before the cursor, a paste without links, repeats and other spellings and prefixes, a malformed link, Shift+Enter, 300 lines inserted as-is, place_links on 150 share lines, box limits counted on the whole box), Shift+Insert and paste(), a drop on the viewport (text / browser drag / files), paste_at_end leaving an editing cursor in place, the 粘贴 button then Ctrl+V with the three notices, the clipboard watch adding on its own line, the subscription 添加 box pasted into twice and glued links
- tests/test_v017_input.py (20): text and browser drags on viewport and window; dropped files on both (.torrent, .txt of 3 links, repeat, GBK, BOM .csv, .csv of 500 links -> bulk, >64 KB -> bulk, folder, .docx, mixed drop); busy bulk import; Ctrl+V of Explorer files; clipboard watch (QueuedConnection, ownsClipboard patched: own copy, Ctrl+X, 250-line log, >64 KB silent, 其他网站 refused, prefix, repeat not told); preview pinned for 0 / 1 / 2 / 30 links with warnings in front; 30 links in 233 lines; 200 links -> bulk line and force=True with no question; no short-link resolving above 6 links; malformed link never raises; 其他网站 judged in batches of 20 with a fake matcher; 'sites' tasks and refused links kept in the box; built-in links load no extractor; settings.json held via fault_inject.hold_open -> box cleared, _write_failed('settings'); a raising save; P1 Ctrl+V outside text boxes; P1 paused-platform notice + 继续本平台
- tests/test_v017_settings_rows.py (6): 11 rows without a scroll bar on the three tables, BT page without a scroll bar plus 8 px gaps, default height follows the screen (1400 / 640 / unknown), cell controls >=2 px from row edges on all four tables, 我使用的平台 lists the new platforms, a 150 % child process on a 2560x1600 offscreen screen (configfile) where nothing scrolls
- tests/test_v017_hooks.py (5): handler rate rule with a fake clock (warning / critical / debug / info / fatal -> crash.log, forwarding), a broken forward / crash path never raises, child process: qWarning -> app.log once per text, __del__ exception -> app.log, removal restores Qt's output, a fake --worker through omnigrab.__main__.main dumps a faulthandler traceback that parse_line turns into log events, enable_worker_faulthandler True/False

测试结果：New G1 tests, serial: test_v017_paste 21 passed, test_v017_input 20 passed, test_v017_settings_rows 6 passed, test_v017_hooks 5 passed. Broad related run with -n 4 (the new files; test_contracts_v017_gui / _core / _k1_router / _k1_confirm / _merge / _formats / _k2_theme; test_gui_v014_input; test_bulk_input_integration; test_audit2_g1; test_contracts_v013; test_v014_e2e_youtube; test_quality_settings; test_gui_v014_settings; test_settings_dialog_validation; test_subscriptions; test_tray_restore; test_v014_review_gui; test_v016_pins; test_v014_pins; test_contracts_v016_gui; test_contracts_v014; test_logsetup; test_dry_run): 803 passed, 1 failed. The failure is test_audit2_g1.py::test_task_change_does_not_map_the_selection_on_every_event: the log pane does not show a new log line, which matches G2's in-progress log-pane work (_log_stale in mw_tasks.py); it is not a G1 file. Earlier run of 16 more input-related files: 250 passed, 3 failed; all three were the planned preview-text assertions, now narrowed. test_audit2_core, test_logsetup and test_v016_g4_children: 65 passed. A settings group: 128 passed, 1 failed: test_first_login_gate.py::test_go_on_as_usual_resumes_the_paused_tasks hit 'table blocked_keys already exists' in bulk_queue.claim (G3 mid-edit). ruff --config ruff.toml omnigrab tests run_omnigrab.py: all checks passed. ruff --isolated E,F,W,B at 120: every remaining E501 is on lines already there in v0.16. All touched .py files are LF; the only zero-width character is the ZWSP literal already in app.py at v0.16. Screenshots (input, settings) at 1.5 dark: 20 PNGs, 0 findings, looked at.

改了别组或共享文件的地方：
- tests/test_contracts_v017_gui.py: only test_stub_dropped_files_imports_torrents_and_refuses_the_rest, which is assigned to G1
- omnigrab/gui/app.py remove_exception_hooks (the test-only undo of install_exception_hooks) also restores sys.unraisablehook and the Qt message handler; it is the pair of the two functions G1 owns, and adds a module-level helper _plain_qt_output

要合并时处理的事：
- No change is needed in G2's mw_layout.py: LinkInput.pasted is wired lazily by InputMixin._wire_paste_notices() (from _preview_links / _paste / _place_at_end / _on_clipboard). Optional alternative: in mw_layout next to `self.input.files_dropped.connect(self._dropped_files)` add `self.input.pasted.connect(self._input_pasted)` and `self._paste_wired = True`
- G4 (sites.py implementation): sites.route(url) should return None for a link urlparse cannot read or that has no host (e.g. 'http://[x'); today route() builds a SITES route from safe_classify's UNKNOWN fallback. mw_input already guards with is_parsable, but the worker path (worker._sites_route) may want the same rule
- G4: the preview calls sites.match_cached (non-blocking, None = not judged) on the GUI thread and sites.match from a FnWorker thread in batches of 20; the 47 MB load happens there. With only built-in links nothing is loaded (test_built_in_links_only_load_no_extractor)
- G2 (mw_tray.notify) signature used: notify(text, level=..., timeout_ms=..., actions=[(label, callback)]); paused-platform notice uses actions and _resume_platform from mw_tasks
- G3: _add_tasks now calls self._write_failed('settings', exc) on a failed save and self._write_ok('settings') on success (both hooks of SelfCheckMixin)
- Observed failures in other groups' areas: test_audit2_g1.py::test_task_change_does_not_map_the_selection_on_every_event (log pane, G2's _log_stale change); test_first_login_gate.py::test_go_on_as_usual_resumes_the_paused_tasks ('table blocked_keys already exists' in bulk_queue.claim, G3)

以后复查要先看的：
- bulk_input.place_links: the cursor arithmetic (before / after on the line, the suffix rule, NextBlock), the selection case and the big-text path; insertFromMimeData's fallback to Qt's paste goes through _fits
- mw_input._preview_links runs extract_urls and link_key for every link on each keystroke up to 64 KB: not timed under the lock (plan targets: 200 links <= 15 ms; place_links 300 lines <= 10 ms; 100k-line paste < 0.6 s blocking). The only numbers are the tests' loose bounds (300-line paste < 2 s, 150 share lines < 1 s)
- The real Windows clipboard was not exercised: async dataChanged and ownsClipboard after the box's own Ctrl+C / Ctrl+X were only simulated (QueuedConnection plus a patched ownsClipboard); in offscreen ownsClipboard seems to return False always
- Not checked here: drag of a .txt from Explorer; pastes from Chrome's address bar and from WeChat / QQ (CRLF, HTML clipboard); the box height after a paste and the new settings default size on the user's 150 % screen
- SettingsDialog.default_height measures with temporarily raised minimum heights plus QApplication.sendPostedEvents(LayoutRequest) inside __init__; check it does not flicker or misbehave on a real display, and that a 1000x640 screen can still shrink the dialog
- Qt message handler: forwarding to the previous handler; PySide6 drops every message after qInstallMessageHandler(None), hence _plain_qt_output in remove_exception_hooks. In the packaged windowed exe stderr may be None, so only app.log gets the line. Not verified in the frozen build (packaging step, temp APPDATA)
- enable_worker_faulthandler uses all_threads=True on sys.stderr; with _ensure_stdio's StringIO fallback it returns False silently
- _dropped_files reads up to 64 KB on the GUI thread and counts the lines of a big file in 1 MB chunks on the GUI thread too (a multi-GB file dropped by mistake would block while counting)
- Sites judging: _sites_busy is cleared only when results arrive; if sites.match raises for every link the preview keeps 「判断中」 and judging is retried at the next text change

疑问：
- availableUndoSteps: the plan says it should grow by exactly 1 per paste, but QTextDocument counts every command inside an edit block. A paste with line breaks therefore adds several steps even though one Ctrl+Z restores it. The tests check that it grows and that one Ctrl+Z gives the old text back and Ctrl+Y redoes it
- Preview grouping wording: platform plus kind when all links of that platform share one kind (「Instagram 主页 8」), the platform alone when kinds are mixed (「YouTube 2」), never a kind for BT and 其他网站. Repeats and 「已在队列中」 are counted only among supported links
- sites.route as delivered (stub, and likely G4's version) makes a 'sites' task for 'http://[x'. mw_input refuses such links itself with is_parsable before calling it
- The clipboard watch ignores repeats silently (no 「这个链接已经在输入框里了」), so a link already in the box gives no feedback
- Unsupported links now stay in the box after 开始下载 (plan: 「不支持的链接留在框里」); bad magnets and refused torrents keep v0.16's behaviour (not kept)
- Drops on the box's viewport follow the paste rules at the drop point: a drop at the start of line 1 puts the links before it, which is correct by the rules but may surprise someone
- The settings default height is computed before the dialog is shown (after ensurePolished of every page). With a real Windows screen at 150 % the screenshot shots were 711 / 685 logical px depending on the opening tab, before the ensurePolished fix; not re-rendered after it

#### G2
All seven G2 P0 items are implemented and each has its own test file; the 35 new tests pass. Most P1 items are done too; one is left (the restore notice does not yet count paused tasks separately). The P0 items: the end-of-run summary (pure core/run_summary.RunTracker, notice key 'run:summary', one tray balloon, idle tray tooltip), the notice history on disk (notices.json) with the 「通知 N」 button, the reduced status bar (new gui/status_strip.py), 「重试失败」 that only re-queues tasks that can work now (task_display.retry_skip / retryable plus 「仍然全部重试」), 「补齐不完整」 through Scheduler.retry(full_scan=True), an append-only log drawer, and an exit path where each step runs on its own. The machine was at 100 % CPU (48 python processes from other agents), so I could not run the whole 92-file set of importer tests as one batch. I ran it in two parts: 24 failures in the second part (68 files). I fixed the ones my changes caused and re-ran most of the rest on their own or in smaller batches; the ones still failing come from other groups' files that are being edited, and one (test_audit2_g1) needs the integration note below.

完成：
- [P0] Run summary: new omnigrab/core/run_summary.py. RunTracker.observe(now, tasks, states, events, *, queue_paused, skip) -> Summary | None, pure. A run starts when a manual task starts. It keeps going while a manual task runs or a queued one will start by itself (platform free or full, cooldown, rest, download window, retry wait). It ends once only stopped tasks are left (queue paused, platform paused, verification hold on a login task, disk/root wait) for RUN_QUIET_S = 5 s. Only priority tier 'manual' counts, and the window's automatic-update ids are skipped. The summary lists counts, new files (ok_run), end time, platform events (cooldown / soft block / auto pause, collected in mw_safety._on_platform_state through _run_event) and what is still waiting. Wiring is in mw_tray (_run_observe, called each second from _update_status; _run_finished): notice key run:summary, sticky when something needs handling, otherwise 15 s, buttons [查看需要处理（N）][打开下载目录]. A balloon pops when the window is not active and 托盘气泡提示 is on; clicking it (route 'attention') opens the window filtered to 需要处理. The idle tray tooltip says 上次 HH:MM 结束.
- [P0] 「通知 N」 button: notify_policy adds 'run:' to IMPORTANT_KEY_PREFIXES and gets notices_doc / parse_notices. NoticeBar.attach_store reads notices.json through durable.read_json: earlier runs come back as .restored (never mixed into .history); a damaged file is set aside; a locked file means no writes this run. New: seen / unread / mark_read / clear_history / all_entries / all_lines / flush and a history_changed signal. Writes happen at most every 2 s through a QTimer, and flush runs at the exit and at the Windows session end. HISTORY = 20 and push / drop / retext are unchanged. The status bar's rightmost button 「通知 N」 (grey 「通知」 at 0) opens the history menu with 全部标为已读 and 清空; closing the menu marks everything read.
- [P0] Status bar (gui/status_strip.py + mw_layout._build_statusbar + mw_tasks._update_status): status_label and status_text are unchanged. A new reason_label sits right after the counts (idle_reason: queue paused / platform paused / rest / cooldown / window / verification / retry wait / local wait; the most common first, at most 2, then 等). state_label's visible text now holds only items that need the user, shortened (full text stays in the tooltip). 「需要处理 N ›」 is styled as a link and does the same as clicking the 需要处理 chip. Icons are created fresh each time, never detached.
- [P0] 「重试失败」 only re-queues tasks that can work now: task_display.retry_skip(st, logged_in, *, held, cooling) / retryable(). _retry_failed(tasks=None, everything=False) skips private, deleted, unsupported, an unsolved verification, a soft block while the platform cools down, and 需要登录 when the platform has no login. The notice names what was skipped and offers [仍然全部重试]. The toolbar, the 更多 menu and the chip menu all go through it; right-click 重试 and the first-login gate are unchanged.
- [P0] 「补齐不完整」 now uses sched.retry(id, hold=note, full_scan=True) and no longer writes stop_on_existing = 0 into the task (B14).
- [P0] Log drawer appends only new lines: _render_log redraws in full; _follow_log appends only the new lines and redraws when the task, 显示详细日志, the header or the start of the log changed (cut or cleared). It no longer calls _selected() on every event. A closed drawer marks itself stale and draws once on open (_log_catch_up). The 4,000-line cap is unchanged.
- [P0] Exit path (mw_tray._shutdown): every step runs in its own try and is logged (stop bulk, timers, health probe, sched.shutdown, bulk checkpoint, save tasks, then _exit_saved is set, save waits, platform pauses, notice history, indexer, Douyin service, tray).
- [P1] Table keys: QShortcut objects on the table (WidgetWithChildrenShortcut). Enter/Return opens the folder (like a double click), Ctrl+F jumps to the search box, Esc clears the filter when one is on. The search and 清除 tooltips mention the keys.
- [P1] Tray: a single click opens the window. The menu gains 暂停队列/继续队列 (the toolbar's own action) and 需要处理（N）. TRAY_START_HINT and the first-close balloon now say 单击或双击托盘图标….
- [P1] One-time window resize to 80 % of the screen (_migrate_window_v017; writes window/migrated_v017; the three conditions from the plan).
- [P1] Small items: the restore notice gets a [继续队列] button; the empty-list hint shows right after start; 清除完成 is disabled in the 需要处理 view with a tooltip explaining why; the 「我使用的平台」 hint waits at most 3 minutes (HINT_TRIES = 3); the cooldown count of bulk rows was already fixed in v0.16.0 (K3 report).
- [P1] Overflow button: shows the ⋯ 'more' glyph with the update red dot (mw_dialogs._set_ext_glyph, called from _set_update_badge and after the toolbar is built).

没做 / 挪到以后：
- [P1] Restore notice counting queued and paused tasks separately: not done. Changing RESTORE_HINT would break old tests that pin RESTORE_HINT.format(n=...) and that this group does not own; left for the next round.
- Deferred by the user's instruction: the pixel / screenshot gates, mutation checks, the soak QObject check, benchmarks under the lock, and tests/tools/diff_categories/v017_g2.py.
- Run summary 'exactly one balloon': when a task of the run ends with 需要登录, the existing v0.16 login notice still pops its own balloon during the run. The summary itself pops exactly one. Folding those balloons into the summary was not done (it would change mw_safety login-notice behaviour).

用户能看到的变化（原文）：
- Run summary notice / balloon: 「本次下载完成：28 个任务，成功 25 · 不完整 1 · 失败 2 · 需要登录 1；新文件 1,234 个；04:12 结束」, plus 「；Instagram 冷却 2 次 · 跳回首页 1 次」「；已自动暂停 Instagram」 and 「；还有 120 个 Instagram 任务等「继续本平台」」 / 「还有 N 个任务等「继续队列」」 / 「还有 N 个 X 任务等「处理验证」」 / 「还有 N 个任务等磁盘空间」 / 「还有 N 个任务等下载目录」. Counts are labelled 成功 · 不完整 · 部分失败 · 失败 · 需要登录 · 需要验证 · 已取消 · 未完成. Buttons 「查看需要处理（N）」「打开下载目录」. Balloon title 「本次下载完成」. Idle tray tooltip 「上次 04:12 结束：完成 25 · 需要处理 3」.
- Status bar reasons: 「队列已暂停」「Instagram 已暂停（右键平台芯片继续）」「Instagram 休息至 12:32（节奏保护）」「Instagram 冷却至 14:32」「Instagram 等待验证（右键任务「处理验证」）」「等待下载时段 02:00–07:00」「Instagram 同时下载数已满」「自动重试于 14:32」「等待磁盘空间」「等待下载目录」「等待网络恢复」, fallbacks 「Instagram 休息中（节奏保护）」「Instagram 冷却中」, and 「等」 when there are more than 2. Right side is now short: 「队列已暂停」「批量已暂停」「N 个需要登录」「N 个需要验证」「X 需要人工验证」.
- 「需要处理 N ›」 link, tooltip 「N 个任务需要处理（失败、需要登录 / 验证、不完整或部分失败）：点一下只看它们」. 「通知 N」 / 「通知」 button, tooltips 「最近的通知（N 条新的）：点开查看，点一条复制」 / 「最近的通知：点开查看，点一条复制」, menu items 「全部标为已读」「清空」「（还没有通知）」.
- 重试失败 notice: 「已重新排队 12 个；跳过 3 个（私密 2 · 已删除 1）、1 个需要登录（右键「登录 Instagram 并重试」）」 or 「没有可以直接重试的任务；…」, button 「仍然全部重试」. Skip labels: 私密 / 已删除 / 不支持 / 待验证 / 冷却中.
- 补齐不完整 no longer changes the task's 「只补新内容」 (the existing question text is unchanged).
- Tray: a single click opens the window. The menu gains 「暂停队列」/「继续队列」 and 「需要处理（N）」. Start hint 「OmniGrab 已在后台启动：单击或双击托盘图标打开窗口，右键菜单「退出」才会关闭。」; first-close balloon 「OmniGrab 仍在后台运行：单击或双击托盘图标恢复窗口，右键菜单「退出」才会关闭。」
- Table keys: Enter opens the folder, Ctrl+F jumps to search, Esc clears the filter. Tooltips 「搜索链接、用户名、状态（在任务列表里按 Ctrl+F 跳到这里）」 and 「清除搜索和筛选条件（在任务列表里按 Esc）」.
- 清除完成 is disabled in the 需要处理 view, tooltip 「「需要处理」视图里不清除：这些任务还要你处理（重试、登录或补齐）；切到「全部」或「已完成」再清除」.
- The restore notice 「恢复了 N 个未完成的任务，队列已暂停…」 gets a 「继续队列」 button; the empty-list hint shows right after start; the 「我使用的平台」 hint shows within 3 minutes.
- A window saved at 1180×760 grows once to 80 % of a large screen. The toolbar's overflow button shows ⋯ and the red update dot.

改动的文件：
- omnigrab/core/run_summary.py：new: RunTracker / Summary / stopped_by / category, texts
- omnigrab/gui/status_strip.py：new: idle_reason, StatusStrip (reason label, 需要处理 link, 通知 N button + menu)
- omnigrab/core/task_display.py：retry_skip / retryable / RETRY_SKIP_LABELS appended
- omnigrab/core/notify_policy.py：'run:' important prefix; notices_doc / parse_notices (frozen NOTICES_* untouched)
- omnigrab/gui/notice_bar.py：history on disk: attach_store, restored, seen, unread, mark_read, clear_history, all_entries/all_lines, flush, history_changed
- omnigrab/gui/mw_layout.py：status strip wiring, notices.attach_store, log drawer catch-up on open, table QShortcuts, window migration, ext glyph call, search/clear tooltips
- omnigrab/gui/mw_tasks.py：_update_status (reason, short right side, attention, run observe, idle tray tip), _short_states/_attention_count/_show_attention, scoped _retry_failed + notice, 补齐 via full_scan, append-only log, 清除完成 off in 需要处理 view, restore notice button
- omnigrab/gui/mw_tray.py：_shutdown step by step, run summary notice/balloon, attention balloon route, tray single click + menu entries, hint texts, notices flush at session end
- omnigrab/gui/mw_safety.py：_run_event in _on_platform_state; HINT_TRIES 10 -> 3
- omnigrab/gui/mw_dialogs.py：_set_ext_glyph (overflow ⋯ + red dot)
- omnigrab/gui/main_window.py：_update_filter_count() at the end of start-up (empty hint at once)
- tests/test_v016_g1_filters.py：2 补齐 assertions: interrupted, options kept
- tests/test_need_verify.py：held NEED_VERIFY now needs 仍然全部重试
- tests/test_notify_policy.py：'run:' in prefixes
- tests/test_contracts_local_gui.py：'run:' prefix line only
- tests/test_gui_tray_filter.py：tray menu list (unowned file)
- tests/test_task_control.py：更多 → 重试全部失败: NEED_LOGIN without a login goes through 仍然全部重试 (unowned file)
- tests/test_v016_e2e_bulk.py：m6: 补齐 asserts interrupted instead of stop_on_existing == 0 (unowned file)

新增的测试：
- tests/test_v017_run_summary.py (8)
- tests/test_v017_notices.py (8)
- tests/test_v017_statusbar.py (8, includes the P1 table keys / tray / window size tests)
- tests/test_v017_retry_scope.py (5)
- tests/test_v017_complete.py (1)
- tests/test_v017_log_append.py (3)
- tests/test_v017_shutdown.py (2)

测试结果：New G2 tests, serial: 35 passed in 11.8 s; run_summary + retry_scope + statusbar with OG_V017_NO_BLUESKY=1: 21 passed. My tests plus touched old tests plus the v0.17 contract tests (gui, merge, formats, core, k2_theme), -n 4: 216 passed. Broad importer run, part 1 (24 files: my own and touched old tests, the v0.16/v0.17 GUI contract tests, but none of the core v0.17 contract tests), -n 4: 318 passed, 3 failed. The 3 were test_gui_tray_filter::test_tray_icon_and_menu (fixed) and two in G4's test_v017_gdl_bytes.py. Part 2 (68 files, -n 4, machine at 100 % CPU): 1335 passed, 24 failed, in 893 s. Among those 24, mine were fixed: test_task_control::test_more_menu_batch_operations, test_v016_e2e_bulk::m6. On re-run (alone or in small batches), the gate, upgrade, bulk e2e and first-login tests pass (load flakes). Still failing, not caused by my code: test_contracts_v017_platforms x2 (G4 stubs being filled); test_v016_g3_gui::test_with_resume_on_start_the_batches_go_on_without_a_notice (bulk rows already dispatched before _safety_startup, so the 「我使用的平台」 hint shows; G3's mw_bulk is mid-edit). test_audit2_g1::test_task_change_does_not_map_the_selection_on_every_event fails because of my change (a closed drawer no longer draws); it needs the one-line integration note below. ruff --config ruff.toml omnigrab tests run_omnigrab.py: clean. ruff --isolated E,F,W,B at 120 on new and changed lines: clean (the remaining E501 lines were already there in 51a023a or belong to the contract or other groups). LF: all my files have 0 CRLF and no zero-width characters. Screenshots: main scenes at 1.5 dark, 7 PNGs, 0 findings, and I looked at them.

改了别组或共享文件的地方：
- tests/test_gui_tray_filter.py::test_tray_icon_and_menu: the expected tray menu list gains 暂停队列 and 需要处理（0） (unowned file, broken by the planned tray P1)
- tests/test_task_control.py::test_more_menu_batch_operations: 重试全部失败 leaves a 需要登录 without a login; 仍然全部重试 then queues it (unowned file, broken by the retry-scope P0)
- tests/test_v016_e2e_bulk.py::test_m6 line ~685: asserts interrupted instead of stop_on_existing == 0 (unowned file, broken by the B14 P0)

要合并时处理的事：
- tests/test_audit2_g1.py (G1's file), test_task_change_does_not_map_the_selection_on_every_event: since v0.17 a closed log drawer draws nothing until it opens. Insert before the line `    shown.logs.append(("00:00:01", "info", "hello-from-b1"))` a new line `    w._set_log_open(True, save=False)                      # (v0.17: a closed drawer draws nothing until it opens)`.
- omnigrab/core/scheduler.py (G3), optional wording fix in _run: when the full scan comes from Scheduler.retry(full_scan=True) (补齐不完整), the log line 「上次运行被中断：本次忽略「只补新内容」做一次完整扫描」 is misleading. Suggestion: keep a runtime flag set by retry(full_scan=True) and log 「补齐：本次忽略「只补新内容」做一次完整扫描」 for it. tests/test_v017_complete.py only checks the substring 「本次忽略「只补新内容」做一次完整扫描」, so either wording passes.
- G3: test_v016_g3_gui::test_with_resume_on_start_the_batches_go_on_without_a_notice now fails: with bulk_resume_on_start, bulk rows are already in sched.tasks when _safety_startup runs (tasks=3 at the hint), so the 「我使用的平台」 hint becomes sticky. Probably from the mw_bulk changes in progress; G3 or integration should check.

以后复查要先看的：
- mw_tasks._follow_log: the redraw check (first log entry identity, length, header) and the closed-drawer deferral; scroll behaviour on a real screen at 150 %.
- RunTracker run boundaries over a real night (download window, retry waits, BT tasks counted as manual), and whether one summary is right when manual tasks run alongside an automatic update. Not verifiable here: real tray balloons on Windows 11 (focus assist), a real Instagram night.
- NoticeBar persistence: write frequency in old tests (every notify now writes notices.json in the test appdata within 2 s), and the 1 ms timestamp nudge in push so an entry told after the last look counts as new.
- Status bar crowding at 150 % on a narrow window: state_label has Ignored size policy and elides first, but reason_label plus the two permanent buttons were not measured on a real screen.
- _update_status now also calls held_platforms(), _local_gate_parts() and a RunTracker pass over all tasks every second; cost with thousands of bulk rows was not measured (benchmarks deferred).
- The overflow-button glyph may be reset by Qt after a theme or style change (QToolBarExtension sets its own icon); only checked in the 1.5 dark screenshot.
- Not done: the soak QObject check and the screenshot checks (a)-(i) at 1.0 and in light theme (only main@1.5 dark rendered: 7 PNGs, 0 findings).

疑问：
- Run summary: a 需要登录 task in the run still pops the v0.16 login balloon during the run, so the user can get 2 balloons in total. The summary pops exactly one, and my test counts only summary balloons.
- retry_skip: login_expired with a cookie still configured counts as logged in and is retried; it may fail again.
- Soft block after an auto pause and then a cooldown: the soft_block event uses pause.since in one path and rec.at in the other, so one soft block could be counted twice in the summary text in that rare sequence.
- The plan's log wording 「本次忽略只补新内容做一次完整扫描」 comes from the scheduler (G3's file), which still prefixes it with 「上次运行被中断：」 — misleading for 补齐. See integration notes.
- omnigrab/gui/app.py (G1's file) failed my CRLF / zero-width-character check during the final sweep; G1 should look at it.

#### G3
All of G3's P0 work is in place, and so is the scheduler-health P1 block. settings.json keeps a .bak at every save and is written back at once after a load from the backup. A damaged login_guard.json is read on the safe side: Instagram, every platform in the backup and every key still readable in the damaged file are held, and the file is rewritten at once. A login_guard.json that another program holds is left exactly as it is. mw_selfcheck now shows the real notices: settings restored from backup or held, guard damaged (with 确认并继续) or held, settings write failed, tasks.json failed 3 times, scheduler loop failing. Pacing rests and sessions are now saved in scheduler_state.json, so they survive a restart. The bulk dispatcher now writes and reads back the v0.17 tables (pacing, breaker runs, batches already told). Cancel, delete and retry run in chunks of up to 5,000 rows, record their place in bulk_ops so they continue after a kill, and send progress events that the bulk manager shows (「正在取消：x / y」). retry is one set-based UPDATE per chunk, and the dispatcher thread keeps one connection. Also done: bulk import uses safe_classify; .og_account and the user-data snapshot go through fsync_replace; _kill_tree has a 10 s timeout; prune_logs handles each folder separately; cleanup recognises settings.json.bad-<time> and never lists a .bak. New tests: 61. The related old tests (about 1,286) pass after one narrow fix.

完成：
- P0 settings backup/restore: Settings.save keeps settings.json.bak every time (SETTINGS_KEEP_BAK=0, durable keep_bak); a 'bak' load writes settings.json back at once (_write_back); 'none' keeps v0.16's load_errors line; 'locked' stays read-only (contract). cleanup.py lists settings.json.bad and settings.json.bad-YYYYmmdd-HHMMSS[-n], never *.bak
- P0 login_guard on the safe side: reads through durable.read_json. Damaged: set aside, then hold SAFE_SIDE ('instagram') + the backup's holds + platform keys still readable in the damaged file, and write the new file at once (keep_bak=0). Never fewer holds; anonymous tasks still run (blocks() unchanged). Held by another program (OSError): the last state stays, nothing set aside, held or released, re-read every LOCKED_RETRY_S=5 s. A hold that could not be written is merged into the file once it can be read (_pending). New damage_report() / is_locked(). Every save keeps a .bak
- P0 mw_selfcheck notices: settings from backup 「设置文件损坏，已从 MM-DD HH:MM 的备份恢复（坏文件另存为 …）」 / missing-file variant; settings held but read from its backup -> SETTINGS_LOCKED (sticky, local:settings-locked); damaged guard -> sticky key verify:instagram with 「确认并继续」 (login_guard.release + sched.release_verify); held guard notice; settings write failure told once per run of failures; tasks.json failure sticky from the 3rd in a row (durable.WriteHealth) with 「打开文件夹」, dropped at the next save that works. The 3 -> 30 -> 60 s backoff is the contract's (mw_tasks)
- P0 Instagram safety state across restarts: export_waits writes rest_until (only rests still running) and pace_session {since, last_end} (within SOFT_BLOCK_KEEP). import_waits takes rests over like cooldowns (never longer than what was left, REST_WAIT_MAX 24 h, never shortens one running here, on_platform_state told) and recent sessions. Checked with waits_problems()
- P0 bulk memory across restarts: the dispatcher's _prepare calls ensure_v017_schema and reads back bulk_runtime (last start + gap; a clock set back never blocks), bulk_streak and bulk_told. note_start writes the runtime row and the day's count in one transaction; settle(streak=...) writes the breaker run in the transaction that settles the row; mark_told on 「批量下载完成」; clear_streak when a hold is lifted, a login is saved or the breaker fires
- P0 bulk fast write path: the dispatcher thread keeps one connection (BulkQueue.keep_connection/drop_connection; closed when _run ends); BulkQueue.close() closes the reader (called from mw_bulk._checkpoint_bulk once the dispatcher has stopped). begin_op/step_op/run_op/unfinished_ops: cancel (batch set 'canceled' first, so claims stop), delete (cancel phase, then delete rows chunk by chunk, batch row last, the paste source removed), retry (UPDATE OR IGNORE per chunk; conflicting rows keep the v0.16 note). Each chunk is at most OP_CHUNK_ROWS rows in one transaction, bulk_ops records the cursor, and an operation cut short continues at the next start. The dispatcher runs chunks for OP_SLICE_SECONDS=0.15 per pass between settling and claiming and sends {'op': {...}} progress events (at most every 0.5 s, plus one when finished); the bulk manager shows them. cancel_batch / delete_batch / retry_failed keep their signatures and run to the end at once. Without the v0.17 tables an operation is one transaction, as in v0.16
- P0 bulk import: the import loop uses router.safe_classify (and a guarded key()); a bad link is one 「无法识别」 (1,000 good + '[https://www.instagram.com]' + 'http://[x/oops' -> accepted 1000, invalid 2)
- P0 fsync: engines/accounts.add_key (.og_account) and core/userdata._write (snapshot) use durable.fsync_replace
- P0 small fixes: task_state.prune_logs handles each folder separately, logs a failure and returns the count; worker_proc._kill_tree gives taskkill KILL_TREE_TIMEOUT=10 s, then proc.kill()
- P1 scheduler loop health (done): after LOOP_HEALTH_AFTER=20 failed passes in a row _loop calls on_health('loop_error', last line), and on_health('ok','') at the next success; the window shows/drops a sticky 「下载队列调度出错，可能已经停止：…（详情见 logs\scheduler.log）」. _tick looks at each task in _tick_one: a task that raises 3 passes in a row (TICK_STRIKES) fails with 「调度这个任务时出错（…），已停下；…」; 3 tasks raising in one pass (TICK_SYSTEMATIC) re-raise as a loop error. Queued tasks of a paused or resting platform lose a stale 「平台限流，等待 N 秒」 note (v0.16 safety note 9)
- Stub test test_contracts_v017_gui.py::test_stub_selfcheck_hooks_only_log rewritten for the filled-in hooks
- Bulk scene: new shot bulk_canceling (progress line 「正在取消：120,000 / 1,000,000」); rendered at 1.5 dark, 6 png, 0 findings, looked at

没做 / 挪到以后：
- P1 bulk_queue.db damage recovery (rename to bulk_queue.damaged-<time>.db, new empty queue, 「重新导入」): moved to the next round as a block (the user has 0 batches now; risky to do without review)
- P1 bulk notice fixes (breaker key per batch, 「继续批量下载（N 条待处理）」 counting only rows that will continue, breaker without v0.16 tables only logs, Threads doc-id cache in %LOCALAPPDATA%\OmniGrab\cache with atomic write in th_api.py): moved to the next round
- P1 successful single-work bulk rows appending one line to the batch log instead of their own log file: moved to the next round
- Deferred by the round's rules: benchmarks (bulk_queue_bench at a million rows, fsync timing of tasks.json / scheduler_state), the rollback check with v0.16.0 (git archive), the gate / pins / mutation checks

用户能看到的变化（原文）：
- 设置文件损坏，已从 {MM-DD HH:MM} 的备份恢复（坏文件另存为 {settings.json.bad…}）
- 设置文件不见了，已从 {MM-DD HH:MM} 的备份恢复
- 设置文件被其他程序占用，本次的设置改动不会保存；关闭占用它的程序后重启 OmniGrab (the contract's SETTINGS_LOCKED, now shown at start when read from the backup, and on a save attempt)
- 验证状态文件损坏，已先暂停 {Instagram、…} 带登录的任务；确认账号没事后点「确认并继续」 with button 「确认并继续」
- 验证状态文件被其他程序占用，本次不会改动它；关闭占用它的程序后重启 OmniGrab
- 设置没能保存（文件被占用或磁盘已满）：{原因: 磁盘已满 / 文件被其他程序占用或没有写入权限 / error}
- 任务列表无法保存：{原因} with button 「打开文件夹」 (sticky from the 3rd failure in a row, goes away on success)
- 下载队列调度出错，可能已经停止：{最后一行}（详情见 logs\scheduler.log）
- Task note: 调度这个任务时出错（{异常类型}），已停下；详情见 logs\scheduler.log
- Bulk manager progress line: 正在取消：120,000 / 1,000,000 · 正在移除：x / y · 正在重试：x / y; when finished: 已取消 {n} 条待处理的链接 / 批次记录已移除 / 已重新排队 {n} 条失败的链接
- Bulk import: a malformed link counts as 无法识别 instead of failing the whole batch
- Queued tasks of a paused or resting platform no longer show a stale 「平台限流，等待 N 秒」
- After a restart, Instagram rests, the 3-hour session, the bulk pacing gap and the breaker count carry on; a cancel/delete/retry cut short by a crash continues

改动的文件：
- omnigrab/core/settings.py：SETTINGS_KEEP_BAK; save() via durable with keep_bak=0; _write_back after a 'bak' load
- omnigrab/core/login_guard.py：read_json-based _read/_load: damage on the safe side and written back, held file left alone and retried, pending merge; damage_report(), is_locked(), SAFE_SIDE, LOCKED_RETRY_S, KEEP_BAK
- omnigrab/gui/mw_selfcheck.py：the four hooks filled in (notices and texts listed under user_visible); helpers _selfcheck_settings/_selfcheck_guard/_selfcheck_release/_selfcheck_health/_selfcheck_open_app_dir; _hold_unread_settings kept unchanged
- omnigrab/core/scheduler.py：export/import of rest_until and pace_session (_export_sessions, _import_rests, _import_sessions, REST_WAIT_MAX); _loop health (LOOP_HEALTH_AFTER, _health); _tick_one/_tick_failed (TICK_STRIKES, TICK_SYSTEMATIC, TICK_TASK_FAILED, COOL_TEXT_PREFIX); _tick_strikes
- omnigrab/core/bulk_queue.py：safe_classify in import; _open/_kept/keep_connection/drop_connection/close; temp table blocked_keys reused per connection; begin_op/step_op/run_op/_cancel_chunk/_delete_chunk/_retry_chunk/unfinished_ops; cancel_batch/retry_failed/delete_batch on top of them; settle(streak=); bulk_state, note_start, mark_told, clear_streak, _v017; RETRY_CONFLICT. The frozen v0.17 schema part is untouched
- omnigrab/core/bulk_dispatch.py：_prepare_v017, kept connection in _run, _begin_op/_run_ops/_op_progress (OP_SLICE_SECONDS, OP_EVENT_SECONDS, OP_WORDS), streak in settle (_run_after), clear_streak, mark_told, note_start
- omnigrab/gui/mw_bulk.py：op events passed to BulkDialog.show_operation; store.close() after the dispatcher stopped (_checkpoint_bulk)
- omnigrab/gui/bulk_dialog.py：show_operation(info) + OP_WORDS/OP_PROGRESS/OP_DONE texts in the progress line
- omnigrab/core/task_state.py：prune_logs handles each folder separately, returns the count; _log added (signatures of _url_key / prune_logs_async unchanged)
- omnigrab/core/cleanup.py：settings_bad category includes settings.json.bad-<time>[-n] (_SETTINGS_BAD_RE), never .bak
- omnigrab/core/worker_proc.py：_kill_tree: taskkill timeout KILL_TREE_TIMEOUT=10 s, then proc.kill()
- omnigrab/engines/accounts.py：add_key: durable.fsync_replace instead of os.replace
- omnigrab/core/userdata.py：_write: durable.fsync_replace instead of os.replace
- tests/gui_scripts/scenes/bulk.py：new shot bulk_canceling
- tests/test_contracts_v017_gui.py：only test_stub_selfcheck_hooks_only_log rewritten (the G3 stub test)
- tests/test_login_guard.py：test_corrupt_file_holds_nothing_and_is_replaced_by_the_next_hold: a damaged file now holds instagram and is written back
- tests/test_scheduler_reliability.py：test_settings_load_coerces_and_falls_back: with the backup the values come from .bak; the 'none' path checked after removing .bak/.bad
- tests/test_v016_g3_gui.py：test_with_resume_on_start_the_batches_go_on_without_a_notice: start with last_seen_version=__version__ (the once-per-upgrade 我使用的平台 hint could be the notice when rows are already in the list before the start-up hooks run)
- tests/test_v017_damage.py：new: the damage matrix + exclusive holds at start
- tests/test_v017_g3_core.py：new
- tests/test_v017_g3_gui.py：new
- tests/test_v017_g3_bulk.py：new

新增的测试：
- tests/test_v017_damage.py (28): settings/tasks/login_guard x zero/truncate/garble x with/without .bak (tasks also x unattended); damaged guard holds instagram + the backup's holds + readable keys, a re-read keeps them, 确认并继续 releases them; anonymous tasks still run; each of the three files held exclusively at start: nothing set aside, reset, held or overwritten, notices correct
- tests/test_v017_g3_core.py (15): settings .bak and write-back, missing file + backup, held settings never written; held guard changes nothing and is re-read; unsaved hold merged later; damage_report; rest + 3 h pacing session survive export->JSON->import (fake clock, waits_problems clean); old/overlong saved rests ignored; on_health loop_error/ok; one task raising stops alone, several re-raise; stale cooldown note cleared on a paused platform; cleanup bad-<time> listed and .bak kept; prune_logs per folder with a held file; _kill_tree timeout; fsync_replace used for .og_account and the snapshot
- tests/test_v017_g3_gui.py (5): settings write failure told once per run with exact text, SETTINGS_LOCKED case; tasks notice from the 3rd failure with 打开文件夹 and dropped on success; self-check texts with time; loop notice comes and goes; BulkDialog.show_operation texts
- tests/test_v017_g3_bulk.py (13): one bad link = one invalid; chunked cancel with consistent counters after each chunk; cancel and delete cut short continue from bulk_ops (and the mid-delete state is what v0.16 can delete); delete still refuses a ready batch; set-based retry with a link active elsewhere; no v0.17 tables = one transaction; two dispatcher rounds: 5th refusal after restart breaks, a success clears the saved run, the first paced row after restart waits its remaining gap, told batches remembered; dispatcher slices a 10,000-row cancel with progress events; the dispatcher thread opens one connection and drops it at stop, close() closes the reader
- tests/test_contracts_v017_gui.py::test_stub_selfcheck_hooks_only_log (rewritten)

测试结果：New G3 tests: 61 passed (damage 28, core 15, gui 5, bulk 13); also 90 passed with OG_V017_NO_BLUESKY=1 (the four new files + test_contracts_v017_gui.py). Broad run, -n 6: test_scheduler*, test_v016_g2_scheduler, test_worker_watchdog, test_login_guard, test_need_verify, test_settings_unattended, test_xhs_settings, test_first_login_gate, test_userdata, test_author_folders, test_maintenance, test_diagnostics_*, test_bulk_*, test_v016_g3_*, test_contracts_v017_*, test_contracts_v016_*, test_contracts_v014, test_v016_pins, test_tray_restore, test_gui_v014_exit, test_v013_unattended, test_task_control, test_v016_g2_instagram, test_v013_e2e_sched and the new files. Result: 1 failed, 1285 passed, 2 skipped. The one failure, test_v016_g3_gui::test_with_resume_on_start_the_batches_go_on_without_a_notice, was then narrowed (see files_changed); that file + test_v017_g3_gui + test_bulk_queue + test_v017_g3_bulk: 64 passed. Earlier, test_notify_policy::test_problem_due_and_important_keys failed because of G2's 'run:' prefix (not G3). ruff --config ruff.toml omnigrab tests run_omnigrab.py: all checks passed. ruff --isolated E,F,W,B @120 on G3 files: only the 7 E501 lines v0.16.0 already had in bulk_queue.py and 2 old ones in task_state.py; none on new lines. 0 CRLF in all changed .py files (checked with Python). Screenshot of the bulk scene at 1.5 dark: 6 png, 0 findings. The whole suite was not run (other groups are mid-edit).

改了别组或共享文件的地方：
- （无）

要合并时处理的事：
- No change is needed in frozen files or other groups' files
- For G2 / integration: tests/test_notify_policy.py::test_problem_due_and_important_keys fails on G2's 'run:' prefix in IMPORTANT_KEY_PREFIXES (G2's file to narrow, not G3)
- mw_selfcheck uses mw_tray.notify(text, title, level, timeout_ms, tray, actions, route, key, sig, counted) and notices.drop(key) as frozen; the new notice keys are local:settings-bak, local:guard-locked, local:settings-write, local:tasks-write, local:scheduler-loop (all important by prefix) and verify:instagram for the damaged guard
- BulkDispatcher on_update events gain {'op': {'batch_id','op','done','total','finished'}}; mw_bulk._bulk_updated forwards them to BulkDialog.show_operation before refresh(auto=True)
- Settings.save() now writes settings.json.bak on every save. A test that deletes settings.json and expects defaults must delete settings.json.bak too (same trap as tasks.json)

以后复查要先看的：
- bulk_queue kept connection (_connection/_kept): the dispatcher thread reuses one sqlite connection. Check that nested use never happens (an AST check found none today), that per-connection state (the blocked_keys temp table) is reset, and that dropping the connection on non-lock DatabaseErrors behaves well
- Chunked op semantics vs v0.16: the intermediate states (a canceled batch with pending rows; a canceled batch with fewer rows) and the rollback with v0.16.0 code: not run (deferred). Also the _cancel_chunk rescan from cursor 0 when a row goes back to pending behind the cursor
- Not measured: the 1M-row cancel with concurrent settles (target < 1 s, at least one progress event per second), and the fsync cost of tasks.json (1.5 MB) and scheduler_state.json
- login_guard: _sig handling after a locked read, and the _pending merge, which can bring back a release that could not be written (on purpose, the safe side)
- Scheduler _tick refactor into _tick_one (per-task logic moved; behaviour should be identical apart from the isolation and the stale cooldown text on paused/resting platforms)
- Settings._write_back runs inside Settings.load(), which run-time callers also use (cookies.py, updater.py, login_dialog.py): a recovery can be written from those threads too
- dispatcher _prepare_v017 changes startup timing: bulk rows can be in the list before the start-up hooks (that is why test_v016_g3_gui needed last_seen_version)
- Not verifiable here: a real power cut, antivirus or sync software holding files, the clock after sleep

疑问：
- login_guard.json held exclusively at start: following the plan literally (「不挂起」), this run starts with NO holds. The backup's holds are not used even though read_json returns them. If the real file had a verification hold, it is not applied until the file can be read again (re-read every 5 s). The safer alternative would be to use the backup's holds
- A missing login_guard.json with a readable .bak brings the backup's holds back (durable's 'bak' source for a missing file). Deleting login_guard.json by hand no longer clears holds unless the .bak is deleted too
- 取消 / 移除 now set the batch 'canceled' first and turn its pending rows 'canceled' chunk by chunk. 移除 also marks a paused/complete batch 'canceled' while its rows are being deleted. The bulk manager shows it as 已取消 for a moment
- A platform-specific retry (platform chip 「重试」) gets no bulk_ops mark (the table has no platform column). Each chunk is complete on its own; if the program is killed mid-way, the rest stays failed and is not continued at the next start
- A full-batch 重试失败 now clears bulk_told for that batch (and _told_done), so a batch that finishes again after a retry is told again. In v0.16 it was never told twice within one session
- _tick isolation: a task that raises in 3 passes in a row is set FAILED directly (not through _finish: no retry, no failure history). If 3 tasks raise in one pass, it is treated as a broken pass and becomes a loop error, as before
- The tasks.json write notice uses WriteHealth threshold 3 per window; the settings notice is told at the first failure of a run (failures == 1) and dropped at the next success

#### G4
All P0 items of G4 are in, and so is the P1 Bluesky block. The matcher in core/sites.py is real now. It asks gallery-dl's extractor.find and yt-dlp's lazy extractors' suitable, never GenericIE. It does not use the network and caches its answers per link. It refuses links that belong to a built-in platform (any part of the module path, or the start of the extractor name), the Meta family, sites that need a login and broken yt-dlp extractors, and it sends unknown sites back with the unsupported text. If a name it relies on is missing, it falls back to undecided. SitesEngine runs gallery-dl first into sites\<site>\<author> and falls back to yt-dlp. run_gallery_dl has a new child_guard parameter (None leaves behaviour unchanged) and a ytdl_opts parameter. The LO-04 byte counting is in, with progress at 0.5 s and the 「视频合并中…」 text while ffmpeg merges. Subscriptions refuse 其他网站 links, updates skip 'sites' subscriptions, and folders inside <下载目录>\sites cannot be renamed. BlueskyEngine is a real engine, so BLUESKY_BUILTIN can stay on. The P1 library author combobox and the 150 % thumbnail fix were not done; they move to the next round as one block.

完成：
- [P0] Matcher (core/sites.py): match / match_cached / loaded / ytdl_allowed / ytdl_match_filter are implemented. child_reason also asks the loaded extractors (gallery-dl find and yt-dlp's owned extractors). Added helpers: kernel_url, ytdl_working, degraded, _reset_for_tests (tests only). The kernels load once, under an RLock, in the calling thread. Cold load about 0.9-1.5 s; median 1.3-2.7 ms per link.
- [P0] Matcher verdicts: 'owned' when any part of the module path, or the start of the category / IE_NAME / ie_key, is in platforms.owners(). The Meta family is refused as a whole (instagr.am and cdninstagram.com are named as Instagram's). Not counted as sites: gallery-dl's generic / recursive / ytdl / noop / oauth, and yt-dlp's GenericIE. 'login' for pixiv, pixiv-novel, fanbox, fantia, patreon, fansly, subscribestar. 'broken' when working() is False. 'unsupported' with the host in the text. If SITES_NAMES is missing a name, every link the matcher would judge is 'undecided'.
- [P0] SitesEngine: judges the link again offline before any request. gallery-dl runs first with directory ['sites', <registrable domain>, author[name]|user[name]|blog[name]|username|uploader|'其他'] and the extractor's own file names. Direct files keep their own name (directlink would add host/path folders). child_guard=sites.child_reason; {'whitelist': ['directlink']} for the site's category; allowed_extractors and match_filter in gallery-dl's yt-dlp raw options. Never cookies.
- [P0] SitesEngine fallback to yt-dlp: when gallery-dl got nothing with status 0 or 8 and yt-dlp has a working extractor for the link. outtmpl sites\<site>\%(uploader,channel,uploader_id|其他)s\%(upload_date)s_%(id)s_%(title).60B.%(ext)s, with allowed_extractors. The sites match filter is chained in front of the runner's own filter.
- [P0] SitesEngine error texts: login -> PERMANENT LOGIN_TEXT; nothing found -> 「没有找到可下载的内容」; 429 -> RateLimitedError; not found -> PERMANENT; other errors -> TRANSIENT. A url_result that yt-dlp could not follow to a built-in platform -> PERMANENT with the 已跳过 text.
- [P0] Child guard in gdl_runner: run_gallery_dl(..., child_guard=None, ytdl_opts=None). With a guard, handle_queue (both the _extractor path and the find path), every ytdl: link and every file link are asked first; a refusal logs 「已跳过指向其他平台的链接（<原因>）：<主机>」. A guard that raises counts as a refusal.
- [P0] LO-04 (gdl_runner _Out): one counter per file. A bytes event at start, cumulative progress across video and audio streams, and a top-up from the real file size on success. ('downloader','progress') = 0.5. A postprocessor hook in raw-options shows 「视频合并中…」 in the 信息 column while ffmpeg merges.
- [P0] Wiring: subscriptions.WHY_SITES 「其他网站的链接暂不支持订阅」 (given when match_cached already says ok; otherwise v0.16's 「不是支持的平台链接」). mw_subscriptions._queue_subscriptions skips platform 'sites'. relocate.rename_folder(root=) refuses folders inside <root>\sites with 「其他网站的文件夹暂不支持改名」. The worker's texts are the contract's (UNKNOWN_LINK, SITES_REFUSED, SITES_BUILTIN). Bulk import still calls unknown links 「无法识别」 (that code is G3's; untouched).
- [P0] Offline tests: tests/fixtures/sites/urls.json (183 hand-written links with verdict / site / kernel / kind / owner / reason as the bundled versions answer them, reviewed by hand), plus test_sites_match.py, test_sites_engine.py, test_sites_children.py, test_v017_gdl_bytes.py and test_v017_platform_wiring.py.
- Rewrote the two G4 stub tests in tests/test_contracts_v017_platforms.py (same names): test_the_contract_stub_answers_undecided_and_loads_nothing and test_the_two_engine_stubs_end_a_task_at_once.
- [P1] Bluesky: engines/bluesky_engine.py calls gallery-dl's Bluesky extractor anonymously (videos=o.videos, quoted False, reposts False). directory ['bluesky','{author[handle]}'], filename GDL_DAY+'_{post_id}_{num}.{extension}', caption per post, date_field 'date' and incremental folder for profiles, post_key_fields ('post_id',). Chinese errors for not found / login-only / 429 / network. Other pages are refused with NOT_A_PAGE. Profiles subscribe under the key bluesky:profile:<handle> (the router already gives it; tested).
- [P1] Bluesky fixtures and tests: tests/fixtures/bluesky/*.json (resolveHandle, getProfile, two getAuthorFeed pages with a cursor, getPostThread; two images, a video, a repost, a reply, a quote) and tests/test_bluesky_engine.py against a fake XRPC server on 127.0.0.1.

没做 / 挪到以后：
- [P1] Library author combobox (QCompleter, counts like 「natgeo（1,234）」, remembered library/author) and 150 % thumbnail scaling: not done, moves to the next round as a block. omnigrab/gui/library_dialog.py and omnigrab/core/library.py are untouched; no GUI scene was rendered because G4 has no visual change this round.
- Deferred by the user's instruction: the pins, the behaviour-diff gate, tests/tools/diff_categories/v017_g4.py, mutation checks and benchmarks under the lock. The plan's timing goals (cold ≤ 1.5 s, median ≤ 5 ms) are asserted only loosely (cold < 6 s, median < 20 ms) in a child process.
- No yt-dlp dry-run test for SitesEngine. With the bundled yt-dlp, skip_download never runs the after_move post-processors, so YtdlRunner's dry run reports the video as failed (see doubts). The gallery-dl dry run of SitesEngine is tested.

用户能看到的变化（原文）：
- Preview / error for a mirror of a built-in platform: 「这是 {label} 的链接（镜像或其他域名），请改用 {home} 的链接」, e.g. 「这是 YouTube 的链接（镜像或其他域名），请改用 youtube.com 的链接」
- Meta family: 「不支持 Facebook 等 Meta 旗下网站的链接」
- Login-only site: 「{site} 需要登录才能下载；其他网站目前只下载不用登录的公开内容」 (paste / refusal); engine: 「这个网站需要登录才能下载；其他网站目前只下载不用登录的公开内容」
- Broken extractor: 「yt-dlp 标记该站点的提取器暂时失效，等内核更新后再试」
- Unsupported: 「不支持的网站：{host}（如果这是分享短链接，请在浏览器打开后复制完整链接）」
- Preview label of an accepted link: 「其他网站·{site}」 (the contract's label())
- Log line for a skipped child link: 「已跳过指向其他平台的链接（{原因}）：{主机}」; the same text is the error when a yt-dlp result points at a built-in platform
- Engine texts: 「其他网站：{site}（gallery-dl|yt-dlp）」 (log), 「gallery-dl 没有找到文件，改用 yt-dlp 再试一次」 (log), 「没有找到可下载的内容」, 「其他网站下载失败：未获取到任何文件（{why}）」, 「其他网站请求失败：网络错误或返回了无法解析的数据，未获取到任何文件（稍后会自动重试）」, 「内容不存在或已删除。」, 「请求过于频繁，网站暂时限制了访问。」, 「其他网站的判定与当前 gallery-dl / yt-dlp 版本不兼容（缺少 {what}），暂时不能下载这个链接」
- Files go to 下载目录\sites\<可注册域名>\<作者>; 「其他」 when there is no author
- 信息 column while ffmpeg merges a video's two streams (gallery-dl's yt-dlp downloader, e.g. Instagram with cookies): 「视频合并中…」; the task's bytes and speed now count files that reported no progress
- Subscriptions: 「其他网站的链接暂不支持订阅」
- 已下载内容 / 文件夹改名 inside 下载目录\sites: 「其他网站的文件夹暂不支持改名」
- Bluesky downloads: bluesky\<handle>\<YYYYMMDD>_<post id>_<n>.<ext> plus a caption .txt; log 「Bluesky: <url>」
- Bluesky errors: 「Bluesky 账号或帖子不存在或已删除。（<API 原文>）」, 「这个 Bluesky 内容只对登录用户可见；OmniGrab 只匿名下载公开内容。」, 「Bluesky 请求过于频繁，暂时限制了访问。」, 「Bluesky 请求失败：网络错误或返回了无法解析的数据，未获取到任何文件（稍后会自动重试）。」, warnings 「Bluesky: 没有找到可下载的内容」 / 「Bluesky: 所选日期范围内没有可下载的作品」, refused page 「暂不支持下载 Bluesky 的这个页面，未下载任何内容（请粘贴主页或单条帖子的链接）」

改动的文件：
- omnigrab/core/sites.py：Matcher implemented: kernels loaded lazily (find looked up at call time), cache, verdict texts, owner rules, ytdl_allowed / ytdl_match_filter, child_reason with loaded extractors; helpers kernel_url / ytdl_working / degraded / _reset_for_tests; route() treats a REASON_BAD_LINK verdict as an engine refusal (keeps the contract test of 'http://[x')
- omnigrab/engines/sites_engine.py：SitesEngine replaces the stub (gallery-dl first, yt-dlp fallback, child guard, whitelist, never cookies, error texts)
- omnigrab/engines/bluesky_engine.py：BlueskyEngine replaces the stub (anonymous gallery-dl Bluesky run, Chinese errors; API_SERVER is a tests-only hook)
- omnigrab/engines/gdl_runner.py：child_guard and ytdl_opts parameters; _Job.handle_queue / handle_url guard; _Out byte counting (start event, cumulative streams, size top-up); downloader progress 0.5; raw-options postprocessor_hooks merge hook (MERGING_TEXT); constants GDL_PROGRESS_S, MERGING_TEXT, SKIPPED_CHILD; docstrings
- omnigrab/core/subscriptions.py：WHY_SITES and _sites_link (match_cached only, never blocks)
- omnigrab/core/relocate.py：WHY_SITES_RENAME: rename_folder refuses folders inside <root>\sites
- omnigrab/gui/mw_subscriptions.py：_queue_subscriptions skips subscriptions of platform 'sites'
- tests/fixtures/sites/urls.json：new: 183 hand-written links with the expected verdicts
- tests/fixtures/bluesky/：new: resolveHandle.json, getProfile.json, getAuthorFeed_1.json, getAuthorFeed_2.json, getPostThread.json
- tests/test_sites_match.py：new (214 tests)
- tests/test_sites_engine.py：new (18 tests; install_site / install_ie fakes reused by the other new files)
- tests/test_sites_children.py：new (8 tests)
- tests/test_v017_gdl_bytes.py：new (4 tests)
- tests/test_v017_platform_wiring.py：new (9 tests)
- tests/test_bluesky_engine.py：new (24 tests)
- tests/test_contracts_v017_platforms.py：Rewrote the two G4 stub tests only
- tests/test_quality_caps.py：test_gdl_runner_sets_downloader_caps: pops the new postprocessor_hooks entry before comparing (no group owns this file)

新增的测试：
- tests/test_sites_match.py
- tests/test_sites_engine.py
- tests/test_sites_children.py
- tests/test_v017_gdl_bytes.py
- tests/test_v017_platform_wiring.py
- tests/test_bluesky_engine.py
- tests/fixtures/sites/urls.json
- tests/fixtures/bluesky/*.json

测试结果：My new files plus tests/test_contracts_v017_platforms.py: 390 passed (-n 4). With OG_V017_NO_BLUESKY=1: 365 passed, 24 skipped (the Bluesky file), 1 failed. The failure is the frozen contract test test_rename_folder_knows_the_new_platform_folders_only_with_the_download_dir; the fix is in integration_notes. Old tests that import what I changed: gdl_compat / gdl_incremental / gdl_media / gdl_visitor 44 passed; 19 files that import gdl_runner (dategate, disk_guard, dry_run, engine_parsers, incremental_tiktok, integ_engines, listing_gaps, marker_model, quality_caps, quotes, router, soak2_findings, v012_e2e_local, v012_e2e_sites, v016_e2e_safety, v016_g2_instagram, v016_g2_reels, v016_pins, ig_profile_recovery) 650 passed and 2 xfailed after the quality_caps edit. A broader set of 22 files (all test_contracts_v017_* except k2_theme, dry_run, net_down_engines, route_table_v013/v014, v012/v013/v014 *_sites e2e, subscriptions, library_relocate, v014/v016 pins, gdl_media, quality_caps, platform_wiring): 836 passed. ruff --config ruff.toml omnigrab tests run_omnigrab.py: all checks passed. ruff --isolated E,F,W,B at 120: clean on new and changed lines. All touched files are LF with no zero-width characters. The whole suite was not run (as instructed).

改了别组或共享文件的地方：
- tests/test_quality_caps.py::test_gdl_runner_sets_downloader_caps (no group owns this file). gdl_runner now always sets ('downloader','ytdl') raw-options with a postprocessor_hooks entry (the 「视频合并中…」 hook). The test pops that entry, checks it holds one callable, then compares the rest as before.

要合并时处理的事：
- Frozen contract test tests/test_contracts_v017_platforms.py::test_rename_folder_knows_the_new_platform_folders_only_with_the_download_dir fails with OG_V017_NO_BLUESKY=1. Then NEW[0] == 'sites', and the planned 「其他网站的文件夹暂不支持改名」 refuses the alice -> alice2 renames inside <root>\sites that the test expects to succeed. It passes with Bluesky on. Proposed diff: right after `new_folder = NEW[0]` insert `if new_folder == "sites":` / `    pytest.skip("inside <root>\\sites nothing is renamed (relocate.WHY_SITES_RENAME, tests/test_v017_platform_wiring.py)")`. Or keep the first two asserts (the <root>\sites and x/sites renames) and move the skip below them.
- BLUESKY_BUILTIN can stay on: BlueskyEngine is a real engine, so the 'switch it off if P1 does not land' line is not needed.
- No change is needed in another group's or a frozen file for G4's P0. Worker texts, UNKNOWN_LINK and the engines.REGISTRY entries are the contract's and unchanged.

以后复查要先看的：
- omnigrab/engines/gdl_runner.py: Instagram goes through this file every day. Check that child_guard=None really changes nothing, and that the new _Out byte counting (start / progress / success top-up) and the always-present raw-options postprocessor_hooks do not disturb Instagram's cookie-mode DASH or the ig_429 / gdl_x_tt pins once the gate runs (declared category v017-gdl-bytes).
- core/sites.py owner rules: review the list of owned yt-dlp IEs (sites._K.ytdl_owned, 40+) and the fixture tests/fixtures/sites/urls.json. Its expected values were produced by the matcher itself and then reviewed by hand; for example twimg.com counts as X's, inv.nadeko.net is unsupported, and the kinds of twitch / kemono links are guesses from extractor names.
- Not measured under the lock: cold load (child process 1.51 s once, 0.94 s in the scratch probe) and median per link (1.3-2.7 ms); the plan wants ≤ 1.5 s / ≤ 5 ms. The GUI process keeps about +47 MB once the matcher has loaded there (not measured here).
- Not verifiable here: real sites, real Bluesky API answers and real 429 RateLimit-Reset behaviour (gallery-dl waits until the reset in-process), real DASH byte counts on Instagram, and yt-dlp IEs that call get_info_extractor directly (match_filter is the second wall). On-device checklist from the plan: a public Bluesky profile and one post, one gallery-dl and one yt-dlp 其他网站 link, one mirror link (expect a refusal), and a logged-in Instagram profile with videos (check speed and traffic).
- YtdlRunner's dry run (see doubts) affects every yt-dlp engine's 试运行 / probe; worth a check against the bundled yt-dlp.
- gallery-dl's process-wide CACHE_MEMORY keeps resolved handles and PDS endpoints for the life of the process. That is harmless for one task per worker process, but any in-process multi-task run would reuse them.
- With OG_V017_NO_BLUESKY=1 one frozen contract test fails until the integration note is applied.

疑问：
- With the bundled yt-dlp 2026.10.26, skip_download runs only MoveFilesAfterDownloadPP, never the 'after_move' post-processors. So YtdlRunner's dry run (its _Finish post-processor) reports every video as 「下载失败」 for every yt-dlp engine (B站, YouTube, 其他网站). tests/test_dry_run.py only calls the post-processor by hand. This is older than this round and was not changed here; G4 does not own YtdlRunner's dry-run path.
- subscribe_problem gives 「其他网站的链接暂不支持订阅」 only once the matcher has judged the link in this process (it reads match_cached, which never blocks). Before that the 添加 box shows v0.16's 「不是支持的平台链接」. G1 could warm the matcher in an FnWorker if they want the new text right away.
- The 'owned' rule matches the start of a name (e.g. any yt-dlp IE whose name starts with 'twitter' or 'youtube'). With the bundled versions it refuses 40+ yt-dlp IEs. pbs.twimg.com direct files count as X's (gallery-dl's twitter extractor takes them), and so does studio.youtube.com. That is the safe side, but a reviewer should look at the owned list.
- gdl_runner's guard covers every Message.Url file link, not only queued and ytdl: links as in the plan's text (stricter, e.g. a cdninstagram file is skipped). It applies only with child_guard set, i.e. to 其他网站 tasks.
- The LO-04 byte counting applies to every platform (gallery-dl's own downloader only: Instagram DASH with cookies, ytdl: links, the 401/403 fallback). Each such file now adds a bytes event at start and one at the end; the plan declares this as v017-gdl-bytes for the pins. The v014 and v016 pin files still pass as they stand.
- gallery-dl's Bluesky API runs authenticate() whenever api-server is set (it skips it only for its default server). In production api-server is never set and no username is configured, so it stays anonymous. The tests stub authenticate and assert that nothing is POSTed.
- SitesEngine without an author falls back to the folder 「其他」. Gallery-dl and yt-dlp may name the author differently for the same site, so the yt-dlp fallback can end up in a different author folder than a gallery-dl run would.

#### 合并
The v0.17 merge is done in the working tree. Nothing is committed: HEAD is still 51a023a. The first merge agent changed no repo file; its scratch folder og\v017_integ holds only "M1: started". M1: three integration notes were applied (G4's skip in the rename contract test when Bluesky is off, G2's log-drawer test, G2's wording of the 补齐 log line in the scheduler plus a test). One note was rejected (G1: sites.route should return None for an unparsable link) because a frozen contract test pins the opposite and the engine already refuses such links offline. The other notes needed no change, or the builders had already applied them. M2: whole-suite run 1 had 2 failures, both caused by test order in tests this round edited. Only the tests were fixed. Run 2 is fully green, and no failing test is left. After run 2, a targeted run with OG_V017_NO_BLUESKY=1 found two tests that hardcode 11 settings rows. They now take the count from the platform list and pass in both modes. The main window starts offscreen in a temp profile and quits with exit code 0, with no errors in app.log. M3: ruff with ruff.toml is clean. The isolated E,F,W,B @120 check shows 0 findings on new or changed lines after 9 lines were wrapped, and all 128 changed or new .py files are LF. M4: the version is 0.17.0. M5: the change notes file is new, the README has a v0.17 section (CRLF kept), and docs/复查待办.md has 45 new unchecked review items plus the test results. 交接文件.md was not touched. M6: the diff since 51a023a has no debug prints, scratch code or new user-facing English, and tests write only to pytest temp folders. Scratch record: C:\Users\lvgua\AppData\Local\Temp\og\v017_merge2\NOTES.md.

应用了：
- G4 integration note 1: tests/test_contracts_v017_platforms.py::test_rename_folder_knows_the_new_platform_folders_only_with_the_download_dir now skips when NEW[0] == 'sites' (OG_V017_NO_BLUESKY=1). The skip sits BELOW the first two asserts (<root>\sites and x/sites renames), which still hold with Bluesky off. Verified: passes with Bluesky on, skips with it off.
- G2 integration note 1: tests/test_audit2_g1.py::test_task_change_does_not_map_the_selection_on_every_event calls w._set_log_open(True, save=False) before the hello-from-b1 line, because since v0.17 a closed log drawer draws nothing until it opens. Verified passing.
- G2 integration note 2 (scheduler wording): new Scheduler._completing set. retry(full_scan=True) adds the id under the lock, and _run pops it in its Popen lock block. A 补齐 attempt now logs 「补齐：本次忽略「只补新内容」做一次完整扫描」; a real interruption still logs 「上次运行被中断：…」. tests/test_v017_complete.py asserts the exact line and that no 「上次运行被中断」 line appears. test_worker_watchdog, test_audit2_core and test_v013_e2e_sched (the interrupted wording) still pass.
- Checked against the code, already done by the builders: G2-3 / G3 (test_v016_g3_gui narrowed with last_seen_version), G3-2 (test_notify_policy 'run:' prefix narrowed by G2), G1-6 (the test_first_login_gate blocked_keys failure is gone after G3's per-connection temp table). All pass in both suite runs.
- Checked G2 doubt 5 (app.py CRLF / zero-width characters): 0 CRLF, and the only U+200B is the literal v0.16 already had. eol.py over all 136-139 changed files: 0 differ from HEAD in CRLF / invisible characters (only README.md, which stays CRLF in the working copy as before).

没应用：
- G1 integration note 2 (sites.route(url) should return None for an unparsable link such as 'http://[x'): REJECTED. The frozen contract test tests/test_contracts_v017_platforms.py::test_sites_route_is_a_sites_route_keyed_by_the_link (line ~913) asserts sites.route('http://[x').platform == Platform.SITES, 'the engine refuses it', and G4 implemented exactly that. Both paths already refuse the link before any request: mw_input guards with is_parsable, and the worker path goes worker._sites_route -> SitesEngine -> sites.match -> 'unsupported' / REASON_BAD_LINK -> PermanentError. Changing it is a contract decision, written into docs/复查待办.md.
- G1 integration note 1 (optional: wire LinkInput.pasted in mw_layout): not needed. InputMixin._wire_paste_notices() wires it lazily, and the paste tests pass.
- Info-only notes needing no edit: G1-3/4/5 (match_cached / FnWorker use, mw_tray.notify signature, _write_failed('settings') - G3's hooks handle it), G4-2/3 (BLUESKY_BUILTIN stays on; no frozen-file change), G3-1/3/4/5 (none needed; notice keys; op events; .bak trap for tests).

修复：
- Order-dependent check (this round's test, not a product bug): tests/test_v017_input.py::test_sites_links_are_judged_in_the_background compared sys.modules with a module-level _preloaded taken at collection time. Any earlier test in the same xdist worker that calls the real sites.match loads gallery_dl (confirmed: sites.match(tumblr) -> 'gallery_dl' in sys.modules). FIX: loaded_before is taken at the test's start and _preloaded is removed. TEST: the reproduced order (the contract stub test first, -n 0) passes, and the whole file passes.
- Borderline elision text (narrow update of a test G1 edited this round): tests/test_gui_v014_input.py::test_the_preview_is_elided_at_1000x640_with_the_whole_text_in_its_tooltip used '很长的名字' * 14, which is 1068 px against a 980 px label (measured offscreen) - 9 % headroom. A smaller font left by another test kept it from eliding in the whole suite. FIX: '很长的名字' * 30 (2028 px). The assertions are unchanged. TEST: file passes; suite run 2 green.
- Bluesky-off counts (found after run 2 by a targeted OG_V017_NO_BLUESKY=1 run): tests/test_v017_settings_rows.py hardcoded 11 rows in test_the_platform_tables_show_eleven_rows_without_a_scroll_bar and test_at_150_percent_nothing_scrolls. FIX: the rows are counted from settings.PLATFORMS (assert len(PLATFORMS) == 9 + len(PF.NEW_IN_V017)). TEST: 6 passed with and without the switch.
- Misleading log line for 补齐 (product, G2's note): Scheduler._completing -> 「补齐：本次忽略「只补新内容」做一次完整扫描」. TEST: tests/test_v017_complete.py checks the exact line.
- Lint on new lines: wrapped 4 product comments/docstrings (scheduler.py, worker.py, gdl_runner.py, mw_layout.py) and 4 test lines (test_v017_input x2, test_v017_paste, test_v017_settings_rows docstring). Split an accidentally joined line in tests/test_contracts_v017_platforms.py:895 (G4's stub rewrite). mw_input FILE_UNREADABLE ='...' -> = '...'. All string values are unchanged.

全套测试：
- Run 1 (18:19:09 -> 18:41, before the merge's test fixes): 2 failed, 5535 passed, 61 skipped, 6 xfailed, 4 warnings in 1297.40s (0:21:37). FAILED tests/test_v017_input.py::test_sites_links_are_judged_in_the_background ('gallery_dl' in sys.modules, baseline taken at collection). FAILED tests/test_gui_v014_input.py::test_the_preview_is_elided_at_1000x640_with_the_whole_text_in_its_tooltip (preview text not elided). Both fixed in the tests.
- Run 2 (18:45:21 -> 18:50:49, the last whole run): 5537 passed, 61 skipped, 6 xfailed, 2 warnings in 327.57s (0:05:27). No failures.
- Not whole-suite, after run 2: OG_V017_NO_BLUESKY=1 over tests/test_contracts_v017_*.py, tests/test_v017_*.py, tests/test_sites_*.py, tests/test_bluesky_engine.py gave 736 passed, 51 skipped, 2 failed (test_v017_settings_rows hardcoded 11; fixed -> 6 passed with and without the switch). 15 platform-count-sensitive old files with the switch: 649 passed.
- Offscreen start (C:\Users\lvgua\AppData\Local\Temp\og\v017_merge2\start_offscreen.py via run.sh, temp APPDATA / LOCALAPPDATA / USERPROFILE / OG_TEST_HOME / TEMP, QT_QPA_PLATFORM=offscreen, update check / auto kernel update / daily probe off so no network). Mirrors run_gui without the single-instance pipe. MainWindow built in 0.09 s, title 「OmniGrab 全平台图片视频下载器  v0.17.0」, show_initial, 5 s of events, quit_app(force=True) -> exec rc 0. No exception-hook errors and no ERROR line in app.log, only the offscreen Qt font / propagateSizeHints warnings, which the new Qt handler now logs. crash.log has only its start header. bulk_queue.db upgraded to the v0.17 tables.

代码检查：ruff check --config ruff.toml omnigrab tests run_omnigrab.py: All checks passed. ruff --isolated --select E,F,W,B --line-length 120 on all 128 changed or new .py files since 51a023a: 0 findings on new or changed lines (scratch ruff_new.py compares by line text with 51a023a). The remaining E501 / E702 / B007 findings are on lines that were already there in v0.16.0. 9 new-line findings were wrapped during the merge. Line endings: all 128 changed or new .py files are LF with no new invisible characters. docs/复查待办.md and docs/notes/v0.17-变更笔记.md are LF; README.md stays CRLF in the working copy (690/690 lines; git's blob is LF via .gitattributes, so the diff is 18 added lines).

版本：0.17.0. The version lives only in omnigrab/__init__.py (git grep found nothing else that carries it; tests pin "0.16.0" / "0.15.0" only as fixtures, and other tests read __version__).

写的文档：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\docs\notes\v0.17-变更笔记.md (new, LF): 73 numbered items with destination tags. G1 paste / settings / logs 1-16, G2 main-window feedback 17-29, G3 + contract durability / restart / bulk 30-42, G4 其他网站 / Bluesky 48. 已知限制 49-60 (not_done + doubts), 新的设置键和文件 61-64, 回退到 v0.16 时 65-68 (K3's measured rollback notice; the rest inferred from the code and marked as not tested), 真机核对清单 69-73. Every UI string was checked against the code with an ast extraction of the 313 new Chinese string constants (new_cn_strings.txt).
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\README.md: section 「### v0.17：粘贴就走、回来有数、坏了能救、其他网站也能下」 above the v0.16 one. A first line says reviews, gates, screenshots, the desktop checklist, packaging and soak are still to do, linking docs/复查待办.md and the notes file, and that 其他网站 / Bluesky were tested offline only. 11 bullets. A 验证情况 line: run 2 5537 passed / 61 skipped / 6 xfailed, run 1's two failures were test-only, the Bluesky-off runs pass, the offscreen start is OK, and gate / screenshots / upgrade-rollback / packaging are not done.
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\docs\复查待办.md (v0.17 section, LF): the standing list is kept. Added a note on the two v0.16 known bugs fixed in this round, 45 unchecked review items grouped G1 / G2 / G3 / G4 / contract+merge, and a 合并时的全套测试 paragraph (both runs, the two run-1 failures and why, the Bluesky-off runs, the offscreen start) plus one unchecked item: the Bluesky-off whole suite was never run.

记进复查待办的：
- G1: bulk_input.place_links cursor arithmetic, the selection case and the big-text path; insertFromMimeData's Qt fallback through _fits
- G1: _preview_links cost per keystroke (up to 64 KB) not timed under the lock (targets: 200 links ≤ 15 ms, place_links 300 lines ≤ 10 ms, 100k-line paste < 0.6 s)
- G1: the real Windows clipboard (async dataChanged, ownsClipboard after the box's own Ctrl+C/X) was never exercised
- G1: not checked: Explorer .txt drag, Chrome / WeChat / QQ pastes, box height after a paste, the settings default size at the user's 150 %
- G1: SettingsDialog.default_height measured in __init__ (flicker? can a 1000x640 screen still shrink it)
- G1: Qt message handler forwarding / _plain_qt_output; stderr None in the frozen exe (check while packaging)
- G1: enable_worker_faulthandler silently False with the StringIO stdio fallback
- G1: _dropped_files reads and counts big files on the GUI thread
- G1: sites judging stays on 「判断中…」 when sites.match raises for every link
- G1 note rejected by the merge: sites.route('http://[x') returns a SITES route by contract - decide whether to change the contract
- G2: _follow_log redraw check and closed-drawer deferral; scrolling at 150 %
- G2: RunTracker run boundaries over a real night; manual tasks plus automatic updates; real tray balloons (focus assist)
- G2: run summary - the v0.16 login balloon gives up to 2 balloons; a rare double count of a soft block; the restore notice does not count queued vs paused (deferred)
- G2: notices.json write frequency in old tests; the 1 ms timestamp nudge
- G2: status bar crowding at 150 % in a narrow window
- G2: _update_status cost per second with thousands of bulk rows
- G2: the overflow ⋯ glyph may be reset by Qt after a theme / style change
- G2: soak QObject check; screenshots at 100 % and in the light theme
- G3: bulk_queue kept connection (nesting, blocked_keys reset, dropping on non-lock DatabaseError)
- G3: chunked cancel / delete / retry intermediate states and the rollback with v0.16.0 code (not run); _cancel_chunk rescan from 0
- G3: not measured: a 1M-row cancel with concurrent settles; fsync cost of tasks.json (1.5 MB) and scheduler_state.json
- G3: login_guard _sig after a locked read, the _pending merge; an exclusive hold at start means no holds this run - use the backup's holds instead?
- G3: _tick -> _tick_one refactor; a task failing 3 passes is set FAILED directly (no retry, no failure history)
- G3: Settings._write_back runs inside Settings.load() from run-time callers (cookies / updater / login_dialog); load may wait ~2 s on the GUI thread for a held file
- G3: _prepare_v017 startup order: bulk rows before the start-up hooks -> on an upgrade start with bulk_resume_on_start the 「我使用的平台」 hint shows (test_v016_g3_gui needed last_seen_version)
- Merge observation: settings.json damaged without a backup shows both the sticky 「设置文件损坏，也没有可用的备份：…」 and v0.16's 「设置文件有误」; _report_settings_errors then saves the defaults, so only that one run is held
- G3: stale <name>.<pid>.<tid>.tmp and tasks.json.bad / login_guard.json.bad / notices.json.bad are not cleaned
- K3: Settings.load's generic pass now accepts dataclass fields only (unplanned small change)
- G3: the platform-chip bulk retry is not resumed after a kill; a full-batch retry clears bulk_told (told twice)
- G3: real power cut, antivirus / sync holds, the clock after sleep
- G4: gdl_runner child_guard=None must change nothing; the _Out byte counting and the always-set raw-options postprocessor_hooks vs Instagram cookie-mode DASH and the ig_429 / gdl_x_tt pins (v017-gdl-bytes)
- G4: core/sites.py owner rules (40+ owned yt-dlp IEs) and tests/fixtures/sites/urls.json (hand-reviewed matcher output)
- G4: child_guard sees every Message.Url file link (stricter than the plan), 其他网站 only
- G4: matcher cold load and median per link not measured under the lock; about +47 MB in the GUI process
- G4: real sites, real Bluesky API, real 429 / RateLimit-Reset, real Instagram DASH bytes, IEs calling get_info_extractor directly
- G4: YtdlRunner dry run with the bundled yt-dlp 2026.10.26 may report every video as 下载失败 (older than this round; verify first)
- G4: gallery-dl process-wide CACHE_MEMORY reused across tasks in one process
- G4: 其他网站 author fallback 「其他」; gallery-dl vs yt-dlp author names differ
- K1: light-theme contrast below 4.5:1 for 5 old platforms (unchanged from v0.16)
- K1: the old pin corpora harvest link-shaped strings under tests/ - check before the gate
- K3: Scheduler.retry(options, priority) keeps the FIFO order (next round's re-paste must move_to_back)
- K2: tasks.json held at start -> empty list, nothing written for that run, its new tasks are lost
- Merge: the _completing wording change in Scheduler._run (memory only; after a restart it says 上次运行被中断)
- Merge: the skip added to the frozen rename contract test with Bluesky off
- The whole suite with OG_V017_NO_BLUESKY=1 was never run (only the v0.17 files and 15 old files)

提交说明要写的：
- Old tests narrowed this round, by who and why. K1 (registry +bluesky/sites, router link ends, C14 rename): test_v014_pins, test_v016_pins, test_route_table_v014 (UNKNOWN_LINK text; the glued 'xmagnet:?' case now expects the magnet), test_contracts_v016_core, test_contracts_v014, and platform counts in test_gui_v014_settings, test_gui_v014_tasks, test_v014_e2e_upgrade, test_v016_e2e_safety, test_v016_e2e_upgrade, test_v016_g4_dialogs, test_v016_g4_safety. The C14 patch rename _confirm -> _confirm_sub in test_subscriptions (5), test_v012_e2e_folders (4), test_v012_app_integ (2), test_v012_e2e_upgrade, test_v012_regr3, test_v012_regr4.
- K2: test_contracts_v016_gui (the hue test leaves out NEUTRAL_PLATFORMS; the owners table gains the 4 self-check hooks), test_notify_policy (joins _prune_thread), test_v016_g1_delete (patches durable.atomic_write_text). K3: test_contracts_v014 and test_contracts_v016_core (DEFAULT_LIMITS / bulk_pacing via declared_append), test_v016_pins pin 10 (the per-platform tables may gain only NEW_IN_V017 keys), test_xhs_settings (PLATFORMS tail), test_first_login_gate (a proven race: limits pinned before the dialog's save; no assertion changed). Contract merge: test_subscriptions (three rename fakes take root=None, one asserts it).
- G1 (counted preview, paste rules, taller settings): test_gui_v014_input, test_bulk_input_integration, test_contracts_v013, test_audit2_g1, test_v014_e2e_youtube, test_subscriptions (one preview test), gui_scripts/gui_features.py, test_quality_settings (720 x default_height() >= 560), test_gui_v014_settings (row height <= 27 + 2*CELL_PAD). G2: test_v016_g1_filters and test_v016_e2e_bulk m6 (补齐 asserts interrupted instead of stop_on_existing == 0), test_need_verify and test_task_control (scoped retry needs 仍然全部重试), test_notify_policy and test_contracts_local_gui ('run:' prefix), test_gui_tray_filter (tray menu gains 暂停队列 / 需要处理（0）). G3: test_login_guard (a damaged file now holds instagram and is written back), test_scheduler_reliability (values come from .bak; the 'none' path after removing .bak/.bad), test_v016_g3_gui (last_seen_version = current: bulk rows can be in the list before the start-up hooks). G4: test_quality_caps (pops the new postprocessor_hooks entry).
- Merge's own test edits: test_audit2_g1 (open the log drawer: a closed drawer draws nothing), test_contracts_v017_platforms (skip inside <root>\sites with Bluesky off; split a joined line), test_gui_v014_input (elision text 14 -> 30 repetitions, 9 % headroom was too little), test_v017_input (gallery_dl baseline taken at the test's start), test_v017_settings_rows (rows counted from settings.PLATFORMS), test_v017_complete (exact 「补齐：…」 line), plus line wraps in test_v017_paste / test_v017_input / test_v017_settings_rows.
- Merge product changes: version 0.17.0; Scheduler._completing (log 「补齐：本次忽略「只补新内容」做一次完整扫描」 for a 补齐 attempt); comment / docstring wraps in scheduler.py, worker.py, gdl_runner.py, mw_layout.py; mw_input FILE_UNREADABLE spacing.
- Verification for the message: whole suite 5537 passed / 61 skipped / 6 xfailed (run 2; run 1 had 2 test-only order failures, fixed). The v0.17 files and 15 old files also pass with OG_V017_NO_BLUESKY=1. Offscreen start / quit in a temp profile is OK. Ruff clean, all .py LF. Not done (docs/复查待办.md): reviews, the C1 / C11 gate and pins, screenshot checks g/h/i, benchmarks, the v0.16 upgrade / rollback e2e, packaging, soak.
- Untracked files in the repo root that are not this round's code and were left alone: ship.ps1 (the lead's packaging script) and 交接文件.md (the lead's handoff file, regenerated by the lead). Decide whether they go into the commit.

剩下的：
- Commit (the lead's step; not done here). 交接文件.md is to be regenerated by the lead from this report.
- Everything in the docs/复查待办.md v0.17 standing list: contract and group reviews and mutation checks, cross-group e2e and the v0.16.0 upgrade / rollback tests, the behaviour-diff gate (C1 reference move to v0.16.0, C11 pins / probe), screenshot checks (g)(h)(i) and the full screenshot pass, the HARNESS work, benchmarks under the lock, the pre-release review, packaging and fast soak, the full docs (README formal section, known limits, rollback notes, docs/真机核对清单.md, tests/README.md for the ~30 new test files, screenshots).
- The 45 concrete review items now in docs/复查待办.md (see review_later), including the rejected G1 note (sites.route for unparsable links) and the Bluesky-off whole suite, which was never run.
- Moved to the next round by the builders: G1 P1 (re-paste a downloaded link with options / priority and the 「以前下过」 mark; 150 ms preview debounce + Instagram time estimate; settings tab / geometry memory and number-box widths), G2 P1 (restore notice counting queued vs paused), G3 P1 (bulk_queue.db damage recovery, bulk notice fixes and the Threads doc-id cache, single-work bulk logs), G4 P1 (library author combobox with counts, 150 % thumbnails).
- On-device checks only the user can do (notes file items 69-73): real pastes / drags, the real clipboard, tray single click and the summary balloon, a public Bluesky profile and post, 其他网站 links via gallery-dl and yt-dlp, a mirror link refusal, a logged-in Instagram profile with videos (speed / traffic / 「视频合并中…」).

### v0.18「平台随手加、链接贴得准、网站各管各、多了也看得清」

- 计划：`C:\Users\lvgua\AppData\Local\Temp\og\v018_plan_dump.txt`（可读版），JSON 在 `C:\Users\lvgua\AppData\Local\Temp\og\v018_plan.json`。
- 实现工作流：wf_8c52ea47-635（C:\Users\lvgua\.claude\projects\C--Users-lvgua-OneDrive-Desktop------\4fecfb25-c493-4559-a423-70405a170055\subagents\workflows）。契约交接：`C:\Users\lvgua\AppData\Local\Temp\og\v018_for_groups.txt`，契约报告：`C:\Users\lvgua\AppData\Local\Temp\og\v018_contracts_result.txt`。

#### 契约（共享接口，已落地）

The v0.18 contract merge is finished, and the binding handoff for the four groups is at C:\Users\lvgua\AppData\Local\Temp\og\v018_for_groups.txt. I applied the K1-K4 doubts and wired their parts together. I also landed four small product seams that no contract part owned. (1) gui/task_model.ETA_PLATFORMS now comes from the descriptors' eta field: v0.17's youtube and bilibili stay first, then niconico and Twitch. (2) Scheduler._may_auto_update refuses every platform whose descriptor has auto_update False, so the safety rule "a new platform's failures never update the kernels Instagram uses" already holds. (3) updater.recorded_versions() gives the kernel versions without importing a kernel, for G4's 平台 page. (4) mw_tray's two exit timer lists stop self._selfcheck_timer, G3's coming heartbeat timer, before the scheduler stops. A new contract file, tests/test_contracts_v018_merge.py (16 tests), checks these four and the nine pin anchor lines. Old tests broken by the four new built-in platforms got narrow fixes: NEW_IN_V017 became ADDED in 9 files, DeviantArt replaced Tumblr as the sample 其他网站, and the test_sites_match rows for the four platforms expect the owned verdict while built in. I also fixed one of K2's contract tests: it failed when the whole run used OG_V018_OFF=all. Ownership for G1-G4 is decided and checked by grep. Every overlap the critic named is resolved, plus 3 more I found (test_maintenance, test_library_relocate, gdl_compat.SITES_NAMES). The critic's fixes are written into the handoff as binding corrections, and its 6 missing items are assigned or deferred in docs/复查待办.md. Whole suite: 5766 passed, 3 failed, 61 skipped, 6 xfailed. The 3 failures are wall-clock tests that failed while the machine was loaded by other runs, and all 3 passed when rerun alone. ruff is clean and every file is LF. Why the user waits nine-plus minutes: the session's waiter, og\workflows\wait_any.py, is called with 585 s (9 min 45 s) and returns only when an agent's result lands or that time runs out. On top of that, another workflow (og\final_gates\suite.sh on og\audit017_wt) ran whole suites on this machine at the same time, which made the merge's whole-suite runs take about 22 minutes instead of about 5. The full report is in C:\Users\lvgua\AppData\Local\Temp\og\v018_contracts_result.txt.

接口：
- task_model.ETA_PLATFORMS = ('youtube', 'bilibili') + tuple(k for k in PF.keys(eta=True) if k not in ('youtube', 'bilibili')). Frozen line; today it adds niconico and twitch while they are built in.
- Scheduler._may_auto_update(now, platform) -> bool: False unless platforms.is_known(platform) and info(platform).auto_update; then v0.16's kernel and cooldown rules.
- updater.recorded_versions() -> dict[str, tuple[str, str]]: {'gallery_dl'|'yt_dlp': (version, '内置'|'已更新')}, never imports a kernel; current.json version, else the version module read alone, else '?'.
- mw_tray: TrayMixin._save_long_tasks and _shutdown stop getattr(self, '_selfcheck_timer') with the other timers, before sched.shutdown. G3 names its heartbeat QTimer self._selfcheck_timer.
- tests/test_contracts_v018_merge.PIN_ANCHORS: tuple of (file, line part); each must stay once and verbatim in its file.
- platforms (K1): LinkRule(+host, ident_template, section; kind 'short'), PlatformInfo (+9 fields), V018_KEYS, V018_ON, V018_OFF_ENV='OG_V018_OFF', builtin(key), NEW_IN_V018, ADDED, new_in(minor), keys(..., short_profiles, ascii_links, case_keys, eta, auto_update), BLUESKY_V017_COLORS.
- models.Platform: functional Enum built from the registry; v0.18 members before SITES; a switched-off platform has no member.
- router (K2): ROUTES dict, _owner(host), _CLAIMS, _CASE_KEYS, classify order magnet -> https:// -> _owner -> ROUTES or _by_rules -> UNKNOWN; Route.legacy_key keeps the ident's case for youtube and case_keys platforms.
- gdl_runner.run_gallery_dl(..., guard=False) last; report gains not_found / challenge / auth booleans (K3). YtdlRunner(..., *, refuse_live=False, guard=False).
- site_gdl.GdlSiteEngine and site_ytdl.YtdlSiteEngine with the class attributes and hooks K3 listed; SiteLedger; file_id; constants FFMPEG_MISSING, LIVE_TEXT, LIST_CAP=2000, LIST_CAP_TEXT, LOOP_AT=3.
- tests/site_server: SiteServer, rewrite_transport(monkeypatch, server, hosts), install_ies, local_only, mp4_bytes, hls_files, add_hls, ffmpeg_exe, AES_KEY, AES_IV.
- sites (K4): SiteMatch(..., extractor=''), SITES_NO_SUBSCRIBE, RATE_KEY_PREFIX='sites:', subscribable(url) stub refusing everything (G1 P1 fills it), rate_key(platform, url) complete and pure.
- scheduler (K4): SITE_COOLDOWN_KEY='site_cooldown', SITE_STATES, SITE_COOL_TEXT='平台限流，等待 {secs} 秒（{site}）', import_waits(d, *, source='main') taking every source as before (G3 adds the locked/none rule), site_states(now=None) stub returning {} (G3 fills it).
- bulk_queue (K4): V018_COLUMNS, V018_INDEX (partial index), ensure_v018_schema() not called yet (G3 wires it), SITES_IMPORT=False, accepts_sites(), SOURCES_MANIFEST_KEYS / _VERSION, BulkQueue.sources_manifest(batch_id).
- subscriptions.PROFILE_SHORT_PLATFORMS derived from short_profiles (registry order, only read with `in`).
- SelfCheckMixin._waits_unread(source) stub that only logs (G3 fills it); WAITS_UNREAD_SOURCES=('locked','none'). TasksMixin._load_waits through durable.read_json, unlinking only for 'main'; _save_waits with keep_bak=0.
- theme.SEMANTIC_COLORS[key] == (light token, dark token) for every registry platform.

四组的文件归属：
- G1 链接贴得准：omnigrab/core/router.py (only extract_urls, resolve_short, _follow_until, _trim_link, _trim_magnet, the _GLUE_RE family, and new functions of its own such as the IN18-05 deny-list predicate), omnigrab/core/sites.py (implementation; frozen interface), omnigrab/engines/sites_engine.py, omnigrab/gui/mw_input.py, omnigrab/gui/bulk_input.py, omnigrab/core/worker.py (only the cross-platform short-link guard), omnigrab/engines/x_engine.py (only the deny-list refusal), omnigrab/engines/gdl_compat.py (only SITES_NAMES), tests/fixtures/sites/, tests/gui_scripts/scenes/input.py, new: tests/test_v018_short_links.py, test_v018_link_ends.py, test_v018_unknown_pages.py, test_v018_sites_engine_flags.py, test_v018_big_box.py, test_v018_paste_shapes.py, test_v018_repaste.py, test_v018_html_paste.py, test_v018_g1_*.py, old: test_router.py, test_router_hosts.py, test_route_table_v013.py, test_route_table_v014.py, test_xhs_parse.py, test_sites_match.py, test_sites_engine.py, test_sites_children.py, test_v017_platform_wiring.py, test_v017_input.py, test_gui_v014_input.py, test_bulk_input_integration.py, test_engine_parsers.py (X / TikTok link cases), test_v012_e2e_sites.py, test_v014_e2e_youtube_sites.py, the routes_problems / worker_links / worker_problems parts of tests/test_v014_pins.py and tests/test_v016_pins.py, tests/test_contracts_v018_seams.py::test_stub_subscribable_refuses_every_link
- G2 平台随手加：omnigrab/engines/niconico_engine.py, omnigrab/engines/pinterest_engine.py, omnigrab/engines/twitch_engine.py, omnigrab/engines/tumblr_engine.py, omnigrab/engines/site_gdl.py (bodies), omnigrab/engines/site_ytdl.py (bodies), omnigrab/engines/gdl_runner.py (guard, child release; frozen parts kept), omnigrab/engines/ytdl_runner.py (refuse_live, guard, dry-run fix; frozen parts kept), omnigrab/engines/youtube_engine.py (only the empty .ogtmp removal), tests/fixtures/niconico/, tests/fixtures/pinterest/, tests/fixtures/twitch/, tests/fixtures/tumblr/, tests/site_server.py (add helpers only), new: tests/test_niconico_engine.py, test_pinterest_engine.py, test_v018_runaway_guard.py, test_v018_live_refusal.py, test_twitch_engine.py, test_tumblr_engine.py, test_v018_child_release.py, test_v018_g2_*.py, old: test_gdl_compat.py, test_gdl_incremental.py, test_gdl_media.py, test_gdl_visitor.py, test_v017_gdl_bytes.py, test_dry_run.py, test_youtube_engine.py, test_youtube_errors.py, test_youtube_listing.py, test_youtube_pace.py, test_youtube_change.py, test_quality_caps.py, test_integ_engines.py, test_bili_opus.py, test_bili_visitor.py, test_v013_bili_e2e.py, test_v014_e2e_youtube.py, test_v014_review_youtube.py, tests/test_contracts_v018_engines.py: test_stub_engines and test_a_stub_platform_task_ends_permanent_in_the_worker (drop the implemented engines from the parametrization), plus narrow edits of the base-class body tests
- G3 网站各管各、出错不卡死：omnigrab/core/scheduler.py (frozen parts kept), omnigrab/core/task_state.py (anchor and signatures kept), omnigrab/core/subscriptions.py (PROFILE_SHORT_PLATFORMS line kept), omnigrab/gui/mw_subscriptions.py, omnigrab/gui/mw_selfcheck.py (heartbeat as self._selfcheck_timer, _waits_unread), omnigrab/core/bulk_queue.py (v0.18 schema part kept), omnigrab/core/bulk_dispatch.py, omnigrab/gui/mw_bulk.py, omnigrab/gui/bulk_dialog.py, omnigrab/core/settings.py (expected untouched), P1: omnigrab/core/relocate.py, omnigrab/core/trash.py, omnigrab/core/torrent_meta.py, omnigrab/core/cleanup.py, omnigrab/engines/bt_storage.py, omnigrab/engines/th_api.py, tests/gui_scripts/scenes/bulk.py, new: tests/test_v018_site_cooldown.py, test_v018_finish_guard.py, test_v018_wait_lines.py, test_v018_kernel_update.py, test_v018_subs_durable.py, test_v018_waits_read.py, test_v018_bulk_damage.py, test_v018_bulk_sites.py, test_v018_bulk_recovery.py, test_v018_sites_subs.py, test_v018_sites_rename.py, test_v018_fsync_points.py, test_v018_g3_*.py, old: test_scheduler.py, test_scheduler_bulk_index.py, test_scheduler_cancel.py, test_scheduler_policy.py, test_scheduler_reliability.py, test_worker_watchdog.py, test_throttle.py, test_net_wait.py, test_bulk_dialog.py, test_bulk_dispatch.py, test_bulk_dispatch_workers.py, test_bulk_queue.py, test_bulk_run_kills.py, test_bulk_run_mixed.py, test_subscriptions.py (file read/write cases), test_v016_g2_scheduler.py, test_v016_g3_dispatch.py, test_v016_g3_gui.py, test_v016_g3_queue.py, test_v016_g3_rollback.py, test_v017_g3_bulk.py, test_v017_g3_core.py, test_v017_g3_gui.py, test_v017_damage.py, test_audit2_core.py, test_selfcheck.py, test_maintenance.py, test_relocate*.py, test_library_relocate.py, test_trash.py, test_bt_storage.py, tests/test_contracts_v018_seams.py: test_stub_import_waits_takes_every_source_as_before, test_stub_site_states_is_empty, test_stub_waits_unread_only_logs, test_accepts_sites_is_off_as_delivered, and the cooldown / notice expectations of test_the_window_starts_with_a_held_state_file_and_leaves_it_alone
- G4 多了也看得清：omnigrab/gui/facets.py, omnigrab/gui/theme.py (SEMANTIC_COLORS and tokens kept), new omnigrab/core/platform_matrix.py, new omnigrab/gui/platform_matrix.py, omnigrab/gui/settings_dialog.py, omnigrab/gui/platform_rows.py, omnigrab/gui/mw_tasks.py (not _load_waits or _save_waits), omnigrab/gui/mw_layout.py, omnigrab/gui/status_strip.py, omnigrab/gui/mw_tray.py (not the two exit timer tuples), omnigrab/gui/main_window.py, omnigrab/gui/mw_safety.py, omnigrab/gui/mw_dialogs.py, omnigrab/gui/mw_health.py, omnigrab/gui/health_dialog.py, omnigrab/gui/task_model.py (not the ETA_PLATFORMS line), omnigrab/core/task_display.py, P1: omnigrab/gui/cookie_dialog.py, omnigrab/gui/maintenance_dialog.py, omnigrab/gui/task_archive.py, omnigrab/core/library.py (anchor kept), omnigrab/gui/library_dialog.py, omnigrab/gui/subscriptions_dialog.py, tests/gui_scripts/scenes/main.py, tests/gui_scripts/scenes/dialogs.py, tests/gui_scripts/scenes/safety.py, new: tests/test_v018_facets.py, test_v018_platform_marks.py, test_v018_matrix.py, test_v018_sites_display.py, test_v018_promote.py, test_v018_window_migration.py, test_v018_settings_platform_rows.py, test_v018_statusbar_paused.py, test_v018_platform_cells.py, test_v018_library_sites.py, test_v018_dialog_sizes.py, test_v018_new_platforms_notice.py, test_v018_g4_*.py, old: test_v016_g1_filters.py, test_v016_g1_layout.py, test_v016_g1_delete.py, test_v016_g1_integ.py, test_gui_tray_filter.py, test_tray_restore.py, test_v017_statusbar.py, test_v017_settings_rows.py, test_v017_notices.py, test_gui_v014_settings.py, test_gui_v014_tasks.py, test_gui_v014_exit.py, test_settings_dialog_validation.py, test_quality_settings.py, test_health.py, test_task_archive.py, test_theme.py, test_v016_g4_dialogs.py, test_v016_g4_safety.py, test_v016_e2e_safety.py (settings / 显示全部平台 parts), test_cookie_status.py, test_library.py, test_library_dialog.py, test_library_new.py, test_library_tags.py, test_library_export.py

冻结的文件：tests/conftest.py, tests/qt_helpers.py, pytest.ini, ruff.toml, check.ps1, build*.ps1, ship.ps1, *.spec, requirements*.txt、tests/gui_scripts/screenshots.py, tests/gui_scripts/shots_v014.py, tests/gui_scripts/scenes/__init__.py、tests/tools/ (all: behaviour_diff.py, diff_categories/, v014_pin_probe.py, v016_pin_probe.py, fault_inject.py, colour_delta.py, router_v017_ref.py, benches)、docs/, README.md, 交接文件.md (the final merge writes them)、omnigrab/core/platforms.py (only the final merge changes it, e.g. a V018_ON line), omnigrab/core/models.py、omnigrab/core/durable.py, omnigrab/core/updater.py, omnigrab/engines/__init__.py, omnigrab/engines/accounts.py, omnigrab/engines/bluesky_engine.py、omnigrab/engines/gdl_compat.py except its SITES_NAMES table (G1's)、Frozen parts inside group files: router.py's classify / Route / ROUTES / _route_* / _youtube / _owner / _CLAIMS / _CASE_KEYS / _RULED / _HOST_RX / _by_rules / _host / _is, the safe_classify and unsupported_tab signatures, and the X_RESERVED line、sites.py: the SiteMatch fields, VERDICTS, RATE_KEY_PREFIX, SITES_NO_SUBSCRIBE, rate_key, and the public signatures、scheduler.py: SITE_COOLDOWN_KEY, SITE_STATES, SITE_COOL_TEXT, COOL_TEXT_PREFIX, the import_waits and site_states signatures, _may_auto_update's auto_update test, two anchors、bulk_queue.py: the V018_* constants, ensure_v018_schema shape, SOURCES_MANIFEST_*, sources_manifest, accepts_sites, and the v0.16/v0.17 schema parts、subscriptions.py: the PROFILE_SHORT_PLATFORMS line; mw_tasks.py: _load_waits and _save_waits; theme.py: SEMANTIC_COLORS and the platform tokens; task_model.py: the ETA_PLATFORMS line; mw_tray.py: its two exit timer tuples、gdl_runner.py: run_gallery_dl signature with guard last, the report keys and the RATE_HINTS anchor; ytdl_runner.py: refuse_live, guard and the trim_file_name anchor; site_gdl.py / site_ytdl.py: class, attribute and hook names、Anchor lines: worker.py 识别为 {PLATFORM_LABELS[route.platform]}; task_state.py SHARE_MAX = 0.999 plus the _url_key and prune_logs_async signatures; library.py return parts[0], parts[1] or stem、tests/test_v014_pins.py and tests/test_v016_pins.py, except G1's routes / worker category additions; MUTANTS never touched、tests/test_v017_paste.py (standing pin, never edited)、tests/test_v018_route_corpus.py and every tests/test_contracts_v0*.py, except the named stub tests: 1 for G1, 5 for G3 and 2 for G2, plus G2's narrow edits of the base-class body tests、Helpers: tests/test_contracts_v017_platforms.py, tests/test_contracts_v018_platforms.py, tests/test_contracts_v018_formats.py, tests/test_contracts_v017_formats.py; tests/site_server.py (interface; G2 may only add helpers)

契约没做、留到以后的：
- Deferred by the user's instruction, listed in docs/复查待办.md: the behaviour-diff gate (reference move to v0.17.0, diff_categories/v018_g1..g4.py, full runs, the 15 declared categories), tests/test_v018_pins.py and v018_pin_probe.py, mutation checks, cross-group e2e E1-E8, upgrade/rollback (v0.17.0, v0.16.0, v0.15.0), the new screenshot-gate checks, benchmarks, the harness agent's job, and independent reviews of K1-K4 and of this merge.
- Group stubs are left as K3/K4 delivered them; none raises NotImplementedError, each is a safe no-op. Who fills them: G2 the 4 engines (IN_DEVELOPMENT); G1 the P1 subscribable whitelist (refuses everything now); G3 site_states (returns {}), the import_waits locked/none rule, _waits_unread (only logs), and the SITES_IMPORT flip, ensure_v018_schema wiring and manifest writing.
- No second whole-suite run on a quiet machine. The 3 load failures of the final run passed when rerun alone.
- The whole suite was not run under OG_V018_OFF=twitch,tumblr or OG_V018_OFF=all. Only the 26 count-sensitive files were; the final merge should do the whole suite.
- Not taken: K4's registry order for ETA_PLATFORMS (K1's v0.17-order form taken instead); K1's literal order for PROFILE_SHORT_PLATFORMS (K4's derived tuple kept, only read with `in`, AST-tested); K2's optional TikTok share/video|photo SINGLE route (wrap-up list).

契约分块 K1：K1 is finished, and platforms.py and models.py went in first. Every K1 test passes (38 tests, about 2.4 s), and so do the four old test files I narrowly edited. Nine more old tests outside my files fail, and the exact fixes are in doubts. platforms.py now has the 9 new PlatformInfo fields and the 3 new LinkRule fields from C1. The 12 v0.17 entries write each new field out with v0.17's behaviour, and the line `_p(3, "weibo", "微博", "微",` that a pin anchors on is unchanged. Four new entries (niconico, pinterest, twitch, tumblr) sit between bluesky and sites, using the scouts' rules plus Pinterest's /url_shortener/<id>/redirect/ as a short link. Bluesky now has the sky-blue colour (#019bc2, #016883) and never triggers a kernel update. v0.17.0's purple is kept as BLUESKY_V017_COLORS and the change is marked as a declared visible change of the released version. New switches and helpers: V018_KEYS, V018_ON, OG_V018_OFF, builtin(), NEW_IN_V018, ADDED and new_in(); keys() also filters on the new yes/no fields. models.Platform is now built from the registry and matches a hand-written class in every member, so no fallback was needed. accounts.py gives niconico account keys from its descriptor's account_id. I also added the shared colour-distance helper tests/tools/colour_delta.py, as the critic asked K1 to. Two choices go beyond the draft: Pinterest has ascii_links False (critic fix), and Pinterest, Twitch and Tumblr get www network-gate hosts, which C1 left out. The harness refused the

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\platforms.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\models.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\accounts.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v018_platforms.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\tools\colour_delta.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_platforms.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_core.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_merge.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v017_settings_rows.py

契约分块 K2：K2 is done. router.classify now picks the route by which platform owns the link's host, as contract C3 says. A magnet link is checked first. Otherwise _owner(host) takes the first registry platform whose hosts or short_hosts name the host exactly, or whose domains contain the host or a parent domain of it. It uses _host plus _is's rule, never platforms.host_owner. That platform then routes the link: ROUTES[key] for the 9 older web platforms (v0.17's if-chain branches moved unchanged into _route_<key>; YouTube uses _youtube) or _by_rules for the rest. Anything else is UNKNOWN. _by_rules now reads LinkRule.host, ident_template and section, kind 'short', and named groups. Route.legacy_key keeps the ident's case for YouTube and for case_keys platforms (Twitch). tests/tools/router_v017_ref.py is a verbatim copy of v0.17.0's router (only the imports made absolute). On a 25,074-link corpus the older platforms route exactly as that copy, with 0 differences on every Route field and key function and on worker.tab_error. Only links on v0.18 hosts differ, and v0.17.0 called each of them unknown. The new dispatch is as fast as v0.17's (0.41 s against 0.40 s on 25k links). 210 tests in my files pass. The routes pins and mutant pins of test_v014_pins and test_v016_pins pass. The worker pins of both files fail until two small edits outside my files land; their exact diffs are in doubts. The harness refused to write REPORT.md as a file, so the full report is in this output; og\v018_k2\NOTES.m

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\core\router.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\tools\router_v017_ref.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v018_route_corpus.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v018_router.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v017_k1_router.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v014_pins.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_v016_pins.py
- C:\Users\lvgua\AppData\Local\Temp\og\v018_k2\NOTES.md

契约分块 K3：K3 is finished: the new-platform engine kit and the offline site server are written and pass their tests. Changed: gdl_runner.run_gallery_dl takes a new last parameter guard=False (docs only, G2 implements it), and its report now has three booleans not_found / challenge / auth, set from gallery-dl's own exception class in _Job.dispatch for the link's job and every child job. The status bits are no longer used for this: in gallery-dl 1.32.18 NotFoundError has bit 4. A test checks that the event stream is the same with and without a report. YtdlRunner gets keyword-only refuse_live=False and guard=False; they are stored and documented, G2 implements them. New: engines/site_gdl.py (GdlSiteEngine) and engines/site_ytdl.py (YtdlSiteEngine, plus SiteLedger, a yt_listing.Ledger for non-YouTube ids). Both only configure the runners and write ids with '_' as '-'. Four stub engines (niconico, pinterest, twitch, tumblr) end PERMANENT with IN_DEVELOPMENT; engines.REGISTRY picks them up from K1's descriptors (checked). New tests/site_server.py has SiteServer, rewrite_transport, install_ies, local_only and FFmpeg lavfi media helpers (mp4, HLS, AES-128 HLS). New tests/test_contracts_v018_engines.py: 46 tests in about 3.3 s. The critic fixes that concern K3 are applied: guard semantics follow the critic's version (repeat counted from the 5th time and only for 2xx answers with nothing new; progress means a post id or file URL not seen this run; 2,000-entry cap ends incomplete with its message)

改动的文件：
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\gdl_runner.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\ytdl_runner.py
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\site_gdl.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\site_ytdl.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\niconico_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\pinterest_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\twitch_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\omnigrab\engines\tumblr_engine.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\site_server.py (new)
- C:\Users\lvgua\OneDrive\Desktop\视频全平台\OmniGrab\tests\test_contracts_v018_engines.py (new)

#### G1
（还在开发，或没有结果）

#### G2
（还在开发，或没有结果）

#### G3
（还在开发，或没有结果）

#### G4
（还在开发，或没有结果）

#### 合并
（还没开始或还没结束）


## 5. 还没做的

逐条见 `docs/复查待办.md`（按版本分节，未打勾的就是没做的）。
