# v0.18 构建与冻结包实际记录

尚未发布。执行计划见 `v018-packaging-execution-plan.md`；准备脚本存在或AST通过不代表构建、烟测、安装成功。

## 候选A：依赖预检停止

2026-11-13，root实际启动 `Temp/og/v018-run-candidate-a.ps1`，顺序为full/lite `-SkipDependencies -NoZip`构建、手工native/GUI、冻结pytest。第一步full在0.516秒exit1，整个链立即停止；lite、PyInstaller、原生及GUI烟测均未开始，没有安装依赖。

原始目录：`C:/Users/lvgua/AppData/Local/Temp/og/c018-20261113-a/launcher-evidence`。`full.raw.log` SHA256 `8b4681c6f85d0961c11f2963fcaf2f487c860acee37a8ed18c0cc5d6e67e825b`。日志实际记录Python `SyntaxError: unexpected character after line continuation character`，正则的引号已从命令参数中丢失；不是锁版本不匹配或产品运行失败。失败结果及完整源清单保留，不重用该OutRoot。

原因是Windows PowerShell 5.1通过原生`-c`参数传内嵌Python源码时改写双引号。root保全旧脚本到 `Temp/og/build-v018-before-stdin.ps1`（SHA `84855897cb83fb09e4c07760ee44c4cecd4c12f99c0872be96d27f9f944bdbbb`），将唯一调用改为把现有ASCII Python源码送stdin、锁路径仍作两个独立argv；版本校验和拒绝安装行为保持。G1正在为真实PS5分支准备定向反证与修后检查，结果尚未完成。

这次只改变构建脚本及其专门回归，产品117个Python/JSON文件没有改变。此前G/E、H/F双轮6368项和百轮soak的来源仍保留各自完整原始映射；不能声称修改后的全部构建/测试文件与852e快照字节相同。后续将单列脚本回归、实际构建和冻结产物来源，不以重新运行未受影响产品全套代替构建验证。

正式干净Git归档、双ZIP、安装与新快捷方式尚未执行。

## PS5窄修定向通过，候选B待执行

真实PS5四个控制位于 `Temp/og/v018-build-dependencies-branch/{old,new}-{match,mismatch}-2`，stdout.bin/stderr.bin完整保留。旧调用两项均因SyntaxError判红；新调用匹配环境真实显示Validated17并exit0，错误版本exit1且完整记录 `requests: installed 2.34.2, required 0.0.0`。不是把任意非零当作错误版本校验通过。AST只执行原分支3条statement、1个原生Python调用，禁止pip/venv/子构建动作；没有执行构建或安装。

G1增加2项并保留原11项，`tests/test_build_environment.py`完整模块 **13 passed /5.38s**，外层5.844s/exit0；Ruff及diffcheck通过。模块原始日志、JSONL与快照在 `Temp/og/v018-build-dependencies-branch/module-green`，raw SHA `457d320e709cc67c07cbc76d607bace2d4021ec45cf444952e0bb37ed1eb9aa2`。

与852e映射仅两文件不同：`build.ps1`从84855897…变为1cd1676f061e0bbd0f1da5031b2a89b6a6484c20c86f740156db1a33fdc85902，`test_build_environment.py`变为b1a4b515f0b47e6c63bb07d6df2bc3a8d6666782df663dc99cb2b4c8561a9d23。117产品文件逐项相同，17锁依赖/HEAD相同；定向前后559映射均 `f2201cebea0d0103d67fb926d8e049bf7653fe0043aae8f9d7ddbca0fc82c27c`。旧双轮6368与新2项专门回归分别记录，不编造新全套通过总数。

root随后使用新目录 `Temp/og/c018-20261113-b` 执行完整候选链，A目录保留。此段写入时B尚未开始。

## 候选B整链实际通过

session34022最终exit0并输出 `CANDIDATE_FULL_LITE_NATIVE_GUI_FROZEN_COMPLETE`。full构建38.359秒，lite32.125秒，均 `-SkipDependencies -NoZip`，无安装依赖；构建来源manifest前后相同。full目录171文件、569999784字节（543.594MiB），lite137文件、306081620字节（291.902MiB）。此时release目录为空，没有交付ZIP。

构建内置selfcheck/BT/JS通过后，`c018-20261113-b-manual`又逐版运行三项原生与GUI：均exit0，GUI及quit均真实exit0、无强制清理，批量DB quick_check为ok且没有任务/批次。全程三临时profile、系统代理/剪贴板/自动更新/探测/自启关闭。独立manual来源和产物manifest均前后一致。

`c018-20261113-b-frozen`真实 **16 passed /1 skipped，12.72秒**，唯一skip为未授权的联网CLI。17项collection/setup/call/teardown/report精确对账，master退出0/unconfigure，trace直接读空；source/products/17依赖物理METADATA均前后相同。raw SHA `2a1d79b92502793c463fe309e566b1e27febc1d39dde38b1e2072604d299681e`。

本次来源为当时尚未提交工作树，NoZip候选不能当作干净正式发行包。完成候选后root只整理README/notes及交接文档；正式阶段将从完整提交的Git archive构建并重新验产物，不改产品源码、不复用候选dist。

## 提交前空白检查

第一次暂存后 `git diff --cached --check` 比此前未暂存的检查多覆盖了新增文件，发现9个新增测试末尾各有1个多余LF，命令按exit2停止，尚未执行commit。root保留原始9文件于 `Temp/og/v018-test-eof-cleanup`，仅删共9字节末尾空行，每个文件均证明正文前缀不变、Python AST（不含位置）完全相同；详见 `evidence/v018-test-eof-cleanup.json`。没有产品代码或断言变化，不重跑无关产品全套。清理后暂存与未暂存diff-check均通过。

原 `Temp/og/v018-precommit-a.json` 保留作已作废的清单，不用它映射修订后的提交；最终源码重新保存清单后才提交/归档。候选存档仍保留其旧字节来源，新增的EOF等义证明单列，不回写候选原始清单。

## 正式源码提交与归档

完整952文件在新precommit-b清单后提交为 **15e686db364319b1b6383dc3fe6941a7288007e0**，commit exit0、工作树clean，未推送。最终559验证输入映射为b351d399d211275fc8788c49ad22c67ec2097d34e97c399d09c1892e5905bb58，产品117文件与两轮/soak相同；精确11文件差异见 `evidence/v018-final-source-provenance.json`。

Temp归档校验器初版对Git archive作了错误假设：A的build.ps1与Git blob不同，实际只是显式text/eol=crlf；B又因旧工作树LF的tests/soak/run_soak3.ps1转CRLF停止。两次失败保留；不是仓库内容损坏。仅Temp校验器增加严格可逆的声明行尾映射，既有源码/属性不改，正文/BOM差异仍拒绝。

成功源 `Temp/og/v018-clean-20261113-c`：952路径精确匹配提交树和precommit-b，blob→archive946 exact/6显式CRLF；工作树→archive841 exact/110 CRLF→LF/1显式转CRLF；ship.ps1的UTF8 BOM保留。源码ZIP SHA `559db97bdef64cb0df0d10a52eef2703e25eef33c4b325936cebdde19d54fb2d`，manifest SHA `e2c3d802120262b0c4a892bcc81562f94782e32946a2674cd698e7baea6a00f0`。

session93729已从C的src启动正式构建，输出新 `Temp/og/r018-15e686d-a`，这次生成两个ZIP并重跑manual/frozen；此段记录时仍运行中。后续工作树交付文档不会混入已经固定的构建源，最终区分二进制源码commit和交付证据commit。

## 正式构建与冻结检查完成

session93729实际exit0及最终 `FORMAL_ARCHIVE_FULL_LITE_NATIVE_GUI_FROZEN_COMPLETE`；full构建51.344秒、lite44.093秒。两版build内置selfcheck/BT/JS及独立manual native/GUI均passed、GUI和quit均exit0，source与products存档前后一致。正式frozen **16P/1联网项skip，11.59秒**（外层11.890秒），17项逐节点/退出/空trace完整；source/products/17依赖METADATA在frozen阶段前后一致。raw SHA `57dc54ce30c0504438d30a15b86fd685a529f42d9ad83a2ce9c7f62678344cad`。

正式文件：full ZIP239585480字节，SHA `93842893949e02ef90a35c54497a6ce2c156fe78301622e3d4d01925b56773ad`；lite129828446字节，SHA `d0adb36c08ff65aa2c56d2c9368845928fd566497cb802abc6af55ed39ae169d`。目录full171文件569999140字节、lite137文件306080976字节。逐ZIP成员与目录的完整核验和最终新目录交付仍待下一步，不把已有manifest值冒充完成了逐成员读取。

G3独立读取952实际Git blob而非复用Temp校验器的内容规则，树/原ZIP/提取src/manifest/precommit-b逐项一致；500 Python和1 spec解析成功，内容/BOM/非声明行尾/二进制变异均拒绝。实际952源码49571308字节；源ZIP及111处行尾范围与前述完全相同，后续live交付文档不参与这份来源证明。

## ZIP逐成员与新目录交付完成

验证器A在任何目标创建前误拒.NET ZIP的反斜杠路径：Windows `ZipInfo.orig_filename=OmniGrab\\LICENSE`，`filename=OmniGrab/LICENSE`，没有NUL。root只修正规分隔符等价比较，NUL/越界/设备/空段/ADS/绝对路径/重复别名7个恶意向量仍拒绝，两合法分隔符通过。A结果保留。

B随后完整核验full171/lite137文件，ZIP集合/大小/SHA/CRC与物理dist及build清单严格同一，证据为 `Temp/og/v018-deliver-15e686d-b/{full,lite}-zip-members.json`。B新建全新Programs版本目录并核对171文件，创建evidence/staged.lnk，COM exit0；日志混有CLIXML进度导致直接json.loads失败，因此B整体仍failed，桌面link尚未放置。没有盲目重跑安装或覆盖该新目录。

C为本次自建的B半完成操作单独恢复：再次核对source/阶段/封印及原始ZIP成员清单/171安装文件，日志只接受唯一独立JSON对象，验证staged的Target/WorkingDir/Icon后，用Windows原子无替换rename放到此前不存在的桌面link，之后对**最终桌面link**再COM只读核对、整树SHA再验。`Temp/og/v018-deliver-15e686d-c/result.json`实际passed/exit0；全程未启动app、未改Run、未递归删除或覆盖已有文件，A/B原失败记录原样保留。

正式安装：`C:/Users/lvgua/AppData/Local/Programs/OmniGrab-v0.18.0/OmniGrab/OmniGrab.exe`；桌面新 `OmniGrab v0.18.0.lnk` 的目标、工作目录与图标均读回正确。旧版保留，真实APPDATA账号/配置未读写。没有把fake smoke profile复制进新安装。

最终交付目录 `C:/Users/lvgua/AppData/Local/Temp/og/OmniGrab-v0.18.0-delivery-20261113` 含三ZIP和source-manifest/delivery-receipt/release-manifest/SHA256SUMS共七文件；三个ZIP复制后再次重算SHA。源码ZIP29046784字节，SHA559db97bdef64cb0df0d10a52eef2703e25eef33c4b325936cebdde19d54fb2d。发布清单SHAeb9b5d47497f5ff5a730cc9b8149a85b6bd2684eae0113053e684dbeed1dc619，repo副本为 `evidence/v018-release-manifest.json`。

本地annotated tag `v0.18.0` 实际指向源commit15e686d，未推送。总状态为 `delivered_functional_repair_with_disclosed_performance_limits`，不是all-gates-pass；旧78项低优先待验证、真实平台覆盖及原三个性能目标保持公开。后续文档commit与上述二进制源commit分开。
