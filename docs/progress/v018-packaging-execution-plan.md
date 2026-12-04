# v0.18 双变体候选、干净归档构建与交付执行计划

状态：**只读审查与待执行步骤；未构建、未安装、未启动冻结包、未改脚本／产品／测试**。当前完整第二轮仍由root统一执行，本文不占用构建或测试负载。仅在root确认整体门禁、快照与交接后执行；不把本文当作已发布证据。

## 1. 本机源码确认的入口与限制

| 入口 | 当前实际行为 | 执行时的结论 |
| --- | --- | --- |
| build.ps1参数 | 有Full/Lite/NoZip/Tag/Venv/OutRoot/**SkipDependencies**；没有NoInstall | 本计划的“NoInstall”指使用现有`-SkipDependencies`。不能传不存在的-NoInstall，也不能以-NoZip替代不安装依赖 |
| -SkipDependencies | 缺现有python即失败；核对runtime/native两个锁文件的安装版本，不创建venv、不pip安装 | 使用现有venv-test绝对路径。缺包／版本不符就保留失败，不能临场联网安装来让候选通过 |
| 默认变体 | 不传Full/Lite时按顺序构建full、lite | 独立OutRoot且不加Tag，便于烟测直接识别dist-full／dist-lite固定布局 |
| PyInstaller | --noconfirm --clean；可能清空目标dist，先检查同路径OmniGrab进程；PATH收敛到venv/Python/SystemRoot | **必须全新、唯一OutRoot**，不重用旧安装、旧候选或仍在运行的dist；不可按进程名清场 |
| spec | 读源码版本；两变体均有QtMultimedia单后端、deno/ejs/libtorrent；full保留WebEngine依赖，lite排除 | 文件存在不代替运行时验证；两变体都要native和GUI烟测 |
| build内置检查 | 文件清单、selfcheck、BT及JS native probe；probe有超时、只结束自身PID树；native probe临时隔离三profile变量 | 仍需外层隔离整个build，以覆盖selfcheck、分析和其它导入；现有内置检查没有完整GUI烟测 |
| ship.ps1 | Git archive指定commit；**仅Full**构建；立即解压到LOCALAPPDATA/Programs/版本目录并创建版本快捷方式；不启动EXE | 不是NoDeploy候选命令，也不是双变体发布命令。不能在候选审查前调用；本计划优先把干净构建和最终交付分开执行 |
| 既有frozen_smoke | 缺某变体EXE会skip；发布文档按bytes对比测试REPO；GUI子进程stdout/stderr=DEVNULL | 执行前强制验证两EXE存在，不能把缺包skip算成功。正式包要从同一archive源码跑测试；另用手工隔离wrapper留GUI原生日志 |

当前审查未证明构建被阻断；以上均为可通过现有入口／外层执行方式解决的真实限制，不因假设改脚本。

本轮额外只读实测：现有venv-test的PyInstaller为6.22.3；ship.ps1有UTF8 BOM、63个CRLF，build.ps1无BOM、304个CRLF，.gitattributes为16个LF。只读取字节／包元数据，没有解析执行构建脚本或验证其构建产物。

## 2. 全过程输出边界与隔离

先在**真实原LOCALAPPDATA**下预先选定新的短输出根，例如`C:/Users/lvgua/AppData/Local/Temp/og/c018-<唯一id>`；正式另用`r018-<commit短号>-<唯一id>`。venv固定为`C:/Users/lvgua/AppData/Local/Temp/og/venv-test`。这些绝对路径要在修改子进程环境之前确定，不能从已重定向的LOCALAPPDATA重新算venv／安装位置。

每一build、变体GUI smoke、native额外smoke使用各自新profile：

```text
APPDATA      = <受管phase-root>/profile/AppData/Roaming
USERPROFILE  = <受管phase-root>/profile
LOCALAPPDATA = <受管phase-root>/profile/AppData/Local
TEMP / TMP   = <受管phase-root>/tmp                 （建议一并隔离）
QT_QPA_PLATFORM = offscreen
QT_QPA_FONTDIR  = <SystemRoot>/Fonts
PIP_NO_INDEX=1 / PIP_DISABLE_PIP_VERSION_CHECK=1
DENO_NO_UPDATE_CHECK=1
OG_BT_LOOPBACK=1
```

只把env字典传给子进程，或在独立包装进程中设置后finally恢复；不要永久修改root调用者环境。新建受管目录是本次构建／smoke输出，不接触既有用户profile。所有递归清理如确需执行，只对已解析且确认在该新输出根下的目标，用单一PowerShell LiteralPath操作；保留失败现场优先于清掉重跑。

GUI smoke在自己的APPDATA/OmniGrab/settings.json显式写：

```json
{"autostart":false,"check_updates":false,"auto_update_kernel":false,
 "health_probe":false,"health_probe_scope":"off","watch_clipboard":false,
 "sub_auto_hours":0,"restore_tasks":false,"bulk_resume_on_start":false,
 "out_dir":"<该profile内的Downloads>","minimize_to_tray":false}
```

不得复制真实settings/tasks/subscriptions/登录文件到该profile。无任务、无订阅，不启动真实平台下载。既有frozen GUI测试未显式写auto_update_kernel，当前加载逻辑会从check_updates=False迁移为False；本次外层手工smoke仍显式写三个False，不依赖这种缺省推导。手工smoke也不启用剪贴板监听、自动更新、健康探测或开机自启。

## 3. 候选双变体：只构建目录，不部署

1. 先保存本轮最终验收源／依赖／HEAD清单、两轮完整结束证据、版本0.18.0与当前dirty/untracked清单。候选可以来自已验工作树，但必须标**candidate，不是clean-commit release**。
2. 只读预检现有venv的python、PyInstaller及runtime/native锁文件版本。build自身核对runtime/native；PyInstaller 6.22.3由requirements-dev.txt声明，也要记录实际版本。缺项则停，不安装。
3. 创建全新OutRoot，在隔离env中执行现有命令（下面是未来命令形状，不在本轮运行）：

```powershell
powershell -NoProfile -NonInteractive -ExecutionPolicy Bypass -File <工作树绝对路径>/build.ps1 `
  -SkipDependencies -NoZip -Venv C:/Users/lvgua/AppData/Local/Temp/og/venv-test `
  -OutRoot <全新candidate-root>
```

4. 使用root已有的原始日志launcher保存完整stdout/stderr和退出码。若通过Windows PowerShell 5.1，沿用ship中已存在的cmd外层重定向方式，避免PyInstaller的INFO stderr被PowerShell ErrorActionPreference误当失败；cmd只用于启动／日志重定向，不串接跨shell删除或移动文件。
5. 默认即full＋lite顺序构建；不要并发抢同venv／磁盘，不传Tag以保持固定布局。保存PyInstaller版本、入口命令、源码清单、目录树与两变体文件SHA256；核对本次新root下的EXE路径，不能误用历史dist。
6. 退出非0或selfcheck/native任一失败就停。检查日志中的真实JSON、原始stderr、自己的超时清理证据，不能只搜到“Built”就继续。build内置selfcheck30秒、native120秒等既有界限不随失败扩大。

候选输出应为`<candidate>/dist-full/OmniGrab/OmniGrab.exe`和dist-lite同形路径；-NoZip不产生交付ZIP，也不会触发脚本删除同名ZIP分支。

## 4. 候选native／GUI与现有冻结包烟测

先用文件清单明确两EXE确实存在，再令`OG_FROZEN_DIST=<candidate-root>`。从**构建候选的同一工作树**使用现有venv跑`tests/test_frozen_smoke.py -q -p no:cacheprovider -n 0 --capture=sys --max-worker-restart=0 --frozen`，按root现有evidence／逐步检查退出码方式留证；不加--network或--network-dry。收集清单必须包含full和lite两组，不把“no full/lite build”skip接受为通过；现有那个实际联网CLI用例保持因未授权network而skip。

此文件当前检查：版本／variant／WebEngine、单媒体后端、原生文件与发布说明、BT loopback≥64MiB且无PySide6／bundle DLL归属、JS solver／deno、import-test真实解题、两变体临时profile GUI启动与quit、bulk SQLite quick_check。执行时以真实收集结果为准，不沿用历史固定通过数。

另为每变体执行一次可审的手工GUI wrapper：

- 使用第2节独立profile与显式False设置；从该变体EXE目录启动自己的EXE，保留Popen／Process对象与PID。后台启动使用Hidden；Qt仍offscreen，不碰真实桌面或浏览器。
- stdout/stderr保存到本次profile外的原始二进制日志；不用现有测试的DEVNULL方式代替这份诊断证据。
- 用**同一个隔离env**启动同一EXE的--quit，只与该APPDATA实例名通信；app.py:instance_name按用户＋APPDATA区分，所以不能撤掉env隔离后发送quit。
- 在既有烟测时限内等自己启动的主进程exit0；检查selfcheck/native原始退出码、GUI stdout/stderr、APPDATA日志、SQLite quick_check。不能仅看quit命令返回0或气泡出现。
- 无响应时只结束自己持有PID及其树，不按OmniGrab.exe名字停用户旧版本；保留现场、失败就停。此wrapper不下载真实媒体、不访问账号平台、不修改Run键。

已有frozen smoke能证明托盘启动／退出与初始化，不等于新包所有真实窗口都已逐像素验证；源级截图证据与冻结包运行证据分别记录，不把前者当后者。

## 5. 正式源：把已验工作树映射到一个干净commit

正式构建前由root完成提交／源清单收口；`git archive`只含已提交文件，未跟踪的新测试／模块不会自动进入包。必须实际核对包含本轮新增模块、pyi_hooks、spec、锁文件、assets、README/LICENSE/THIRD_PARTY_NOTICES、docs/notes与容量报告；不能只比之前558个Python／JSON清单就认为所有发布输入已覆盖。

建议保存三层映射：

1. 已验工作树原始SHA256＋完整文件集合；Git commit完整SHA与`git ls-tree -r`的路径／mode／blob OID。
2. archive中每个文件的实际bytes hash与Git blob内容一致；归档ZIP自身SHA256、解压树SHA256清单。
3. 已验工作树→commit／archive的差异报告，仅接受已说明且验证的行尾归一，不能把缺文件、版本变化、BOM消失或代码差异当成行尾差异。

当前.gitattributes为默认text=auto/eol=lf，ps1/bat/cmd工作树用CRLF，png/ico/jpg/gif/zip/exe/dll/pyd/db为binary。验证时：

- 先保存`git ls-files --eol`与`git check-attr`结果，确认目标文件真按text处理，且没有额外clean filter／working-tree-encoding／ident规则偷偷改内容。
- 二进制必须逐bytes相同。明确文本仅将CRLF替为LF后比较hash；单独CR、BOM、编码和Unicode内容不删不改，不使用strip／全局UTF8重写蒙混通过。
- ship.ps1的UTF8 BOM对PowerShell 5.1中文路径有实际作用；Git归一行尾不得去掉BOM。读取原始前三字节验证，而不是只看编辑器显示。
- 可用真实仓库的`git hash-object --path=<相对路径>`／blob对照辅助检查属性归一，但仍需列明原始与归一hash，不能只给一个“相同”结论。

若出现语义差异，停在源映射阶段，不把干净归档构建宣称等于已验源码。只做行尾归一的接受依据也要入交付清单。

**工具限制**：当前`tools/validation_snapshot.py`内部会在ROOT调用`git rev-parse HEAD`，没有.git的archive树不能直接用它冒充成功的正式快照。由真实仓库侧记录commit／blob，外层只读manifest工具记录archive前后hash，显式携带已核验commit号；不为此临时给archive伪造.git，也不在冻结脚本中暗改工具。

## 6. 正式干净Git archive双变体构建

1. 对选定完整commit SHA执行`git archive --format=zip -o <新staging>/src.zip <sha>`，核对exit0与ZIP hash；按UTF8文件名解压到短路径 `<新staging>/src`。不要用可能破坏中文文件名的临时tar方案。
2. 做第5节完整源映射与版本检查；保存原archive不覆盖旧检查点。正式源码不从工作树copy补文件，不把候选dist混进archive。
3. 从archive源码用现有venv、全新正式OutRoot、三profile隔离运行`build.ps1 -SkipDependencies -Venv <固定venv> -OutRoot <新release-root>`，不传Full/Lite即双变体；正式这次不加NoZip，脚本产出两个标准版本ZIP。新OutRoot避免脚本同名ZIP删除覆盖旧发布。
4. 两变体内置selfcheck/native检查都要exit0；保存source→build→文件树→ZIP映射。时间戳／编译路径会影响二进制，不能假定候选ZIP与正式ZIP字节可复现相同，必须重新验正式产物。
5. 从**archive源码cwd与PYTHONPATH**运行第4节现有frozen_smoke和手工GUI wrapper，OG_FROZEN_DIST指向正式root。尤其发布文档测试按read_bytes比较其REPO，不能在CRLF工作树中对LF归档产物比较后把差异说成旧文档或删断言。
6. 烟测完成后重新核对archive源码未变、依赖版本未变、EXE／ZIP hash未变；输出完整manifest、日志／JSON、native与GUI退出码、允许的skip及未覆盖限制。

## 7. 最终交付：已验ZIP、新目录、新快捷方式，旧版保留

推荐root使用已验证的正式ZIP执行独立最终交付步骤，而非为了部署再次盲目重建：

- 交付full与lite ZIP分别保留标准版本名及SHA256。完整版若部署到真实`<原LOCALAPPDATA>/Programs/OmniGrab-v0.18.0`，先确认该确切路径不存在；存在则停止并报告，不删除、不覆盖、不就地升级。
- 只解压已验full ZIP到上述新目录，核对其中EXE及完整树hash与正式dist一致。lite便携ZIP一并交付；若也部署lite，必须另取新、明确不同目录／快捷方式，不能覆盖完整版目标。
- 桌面`OmniGrab v0.18.0.lnk`仅在不存在时新建，TargetPath／WorkingDirectory／IconLocation均指向新完整版；已有同名快捷方式不改，读取并报告其实际目标，不能仅打印“shortcut”就说新快捷方式已指向正确目标。
- 旧安装目录、旧ZIP、旧快捷方式全部保留。不改Run启动项、不读取迁移用户账号设置，不复制临时smoke profile；不自动启动新EXE进入真实APPDATA。首次真实用户启动由用户决定。

若选择现有ship.ps1作为最终交付命令，要明确它是**full-only重新构建＋立即部署**：会使用固定pack018检查点、拒绝已有checkpoint／安装目录、保留旧快捷方式且不启动EXE。它无法单独表达“先构建两变体、GUI smoke后再部署”的阶段；不得把它当成上述全部步骤已完成。其新构建产物也需最终核对，lite仍要单独交付。无需为本次规划改ship参数或加新审批流程。

## 8. root执行时的完成证据

只有以下证据齐全才记录发布完成：双轮同源测试结果；既有venv版本清单与无安装日志；候选与正式双变体构建日志；工作树／Git blob／archive映射及行尾差异说明；正式两ZIP及树hash；两变体selfcheck/native/import/GUI的隔离env与退出码；无真实APPDATA／Run／账号写入；新安装和快捷方式确切目标、旧版保留清单。某步失败立即停，保留原始日志与现场，不用后一步exit0遮盖前一步失败。

本文只提供后续执行计划，没有生成安装或快捷方式，也没有检查／改动用户真实安装目录。
