# v0.18 发布验证的捕获、期限与来源证明

## 已观察的问题与处理

第三轮功能回归真实0.18版本分支暴露新平台hint覆盖恢复动作的故障；其中一个worker实际误开模态设置并在180秒超时后退出。媒体用例还有一份真实临时SQLite被FFmpeg原生日志覆盖，原文件与SHA仍保留。详见 `v018-new-platform-hint.md`、`v018-media.md`。没有把这些问题记成偶发后仅重跑，也没有因此修改用户数据库。

默认pytest捕获改为sys：FFmpeg静态CRT缓存Windows stderr HANDLE，阶段性fd捕获关闭旧HANDLE后，Windows可能复用给另一个文件。G1同DLL释放/保留HANDLE的独立子进程提供阳性/阴性因果对照；原整轮没有逐HANDLE轨迹，所以没有宣称复原当时具体分配。

G3只读审查发现execnet启动worker时将fd1、Windows fd2重定向NUL，因此仅sys不能保证保留原生输出。证据插件现于worker configure、收集测试之前，将fd1/2重定向到该worker固定 `.native.log`，明确设置64位Windows标准HANDLE，原始文件及fd副本保持进程生命周期。execnet协议使用此前独立dup出的管道，不被这次fd1重定向改变。串行运行原生输出保留在外层 `pytest.log`。当前时序检查显示QtMultimedia导入还未加载avutil，首次构造QMediaPlayer才加载，晚于sink配置。未来若插件在configure之前构造播放器，需要重新审查该边界。

正式双worker反证用4个故意失败的微型case，每worker两项：核对Python失败报告、os.write(1)、os.write(2)、真正avutil输出全部可找到，且各worker两次原生HANDLE不变。与原证据插件超时/报告及同DLL因果回归组合 **6 passed／5.64秒**。G1额外独立诊断2 passed／9.02秒，含session_finish仍能写native日志。Python capsys不被sys全局捕获取消；目前全库没有capfd/capfdbinary。未来显式fd夹具必须子进程隔离，不能假定sys保护它。

## 全流程期限与结果

`--og-case-timeout=180`针对setup/call/teardown逐阶段保存真实文件堆栈并失败退出，不涵盖controller/collection。新增 `tools/run_validation_phase.py` 为每阶段整个pytest命令增加默认1800秒外层总期限，保留stdout/stderr、退出码、是否超时以及源码/17项锁定依赖前后快照。超时只结束自己持有Popen句柄的进程树，不按进程名结束，不重派worker、不扩大核心吞吐/取消/看门狗断言。

包装器拒绝复用已有输出目录；pytest非零、外层超时或源码/依赖变化均使命令失败。外层真实失败与停滞子进程回归 **2 passed／1.91秒**：保留失败码7，60秒停滞被1秒测试期限结束，原输出保留。该测试的小期限仅验证包装器，正式pytest整个命令仍1800秒，case仍180秒，原业务时限不变。

发布命令详见 `tests/README.md`，每步检查LASTEXITCODE，失败不被最后一次快照成功掩盖。原gates-1关于上游自动重派spin的能力不宣称已修；发布固定max-worker-restart=0，独立合成crash验证待G3补证。

## 分阶段与目录隔离

functional/timing按同一collection中模块stem互补选择；19个串行模块存在且无同名冲突，核心时限未放宽。刚完成收集集 **6317=6179+138**、重叠0遗漏0，证据 `evidence/v018-phase-final-collection.json`。后续添加正式回归后需重做，此数字不是最终全套通过数。

独立soak脚本不导入pytest conftest，原来只隔离APPDATA。此次补齐其USERPROFILE/LOCALAPPDATA到work/profile及系统Fonts，保持BT仅loopback。新增真正子进程Qt/Python位置探测，确认六个位置都在临时work；完整fast_soak单元 **27 passed／2.19秒**。首次新增测试误导入tests.conftest导致同进程重复隔离与根目录比对失败，已删除此导入，改为真正独立子进程探测；失败没有牵涉真实用户目录。

全套、最终截图与浸泡尚需实际结果，以上基础设施专项不替代发布完成。

## 功能A结束后的修正

最终收集为 **6320=6182+138**（证据 `evidence/v018-release-collection.json`）。功能A完整跑完6182项：6 failed、6108 passed、62 skipped、6 xfailed、7 warnings／350.83秒；无外层超时，源码与锁定依赖前后无变化。10个worker收集列表一致，每项有teardown，未漏执行；汇总 `evidence/v018-functional-a-summary.json`。原媒体删除和四种备份恢复路径本轮实际通过，38视觉像素项也实际通过。

六项失败都是证据工具自检：串行子pytest继承父worker环境变量，被误作真正worker，错误启用native sink/捕获限制。现改用xdist的 `config.workerinput`；串行嵌套进程即使保留 `PYTEST_XDIST_WORKER=gw_inherited_parent` 也记录master、不接管其输出；真正worker行为不变。没有通过删除父环境变量规避判别错误。

修后证据、crash、外层runner及媒体因果回归以**双worker、真实证据插件**组合运行：9 passed／6.16秒；旧单进程自检通过不能代替此并行上下文验收。本轮结果依然是失败记录，下一轮完整检查必须重做。G2正在对已确认未销毁测试主窗的4个旧模块做最小清理与原像素断言回归，尚未写作完成。
