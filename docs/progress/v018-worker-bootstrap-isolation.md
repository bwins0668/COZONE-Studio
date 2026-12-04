# v0.18 E2E 文件入口的测试隔离修复

2026-11-13。只修改测试 bootstrap/fixture，不修改产品、router、断言、下载行为或网络保护。root 的 session92843 第一功能 F 在559文件快照通过；随后 timing-D 实际5F132P1skip/513.83s，外层514.203s、exit1，无超时/源码依赖变化，链正确停止，G/E未启动。不能将它算成成功完整轮次。

## 真实原因与证据边界

5个失败全在 tests/test_v018_e2e.py 的 E1/E2/E3/E4/E7。D 的原始 JSONL 中，真实 worker 状态是 process_lost、exit1，任务日志片段停在 `from omnigrab.core.models import TaskSpec`。原 failure 的 pytest assert repr 把 logs[-5:] 截断，因此该文件没有保留完整异常末行。只读检查本轮临时 appdata 后，tasks.json 与 per-task logs 已由 og_tmp teardown 的 rmtree 清掉；剩余主要是仍被打开的 library.db/-wal/-shm。没有把当前残留 DB 或猜测当作原始完整 traceback。

World.worker_command 原为 `[python,-X,utf8,absolute tests/v018_e2e_worker.py]` 且 cwd=ROOT；该文件没有设置sys.path。文件入口只把tests作为sys.path[0]，cwd并不自动补入仓库根目录；它也没有使用make_child_env的PYTHONPATH补充。scheduler.spawn_worker直接继承os.environ，而产品正常命令是 `python -m omnigrab --worker`，与此测试文件入口不同。root确认新链没设置旧链依赖的PYTHONPATH，承担该启动配置遗漏；没有证据将其归因于输入fastpath或引擎语义回归。

授权后仅复现一次相同无PYTHONPATH实际file-script入口：`C:/Users/lvgua/AppData/Local/Temp/og/v018-worker-bootstrap-import-red`。真实exit1/0.406s，无超时，完整stderr最后一行确为 `ModuleNotFoundError: No module named 'omnigrab'`，调用位置为旧bootstrap第17行导入models，尚未读取HTTP config或进入run_worker/router。stderr原字节SHA256=`2e8cf6dac675e7d1192d4785f3660ba861325ba3b0c6840d34920eb5407126b1`；source/dependency前后不变。该复现明确与被清理的原任务日志区分。

## 最小测试改动

- tests/v018_e2e_worker.py：显式按__file__定位ROOT，将ROOT和ROOT/tests加入sys.path；既能导入omnigrab，也能导入site_server等测试帮助模块。文件入口与-I都不再依赖环境中的pytest路径。
- tests/test_v018_e2e.py：World fixture用monkeypatch.delenv清除PYTHONPATH；其真实worker命令增加-I。完整E2E在隔离模式实际运行，而非只把父环境补回去掩盖依赖。

没有修改任何原断言或网络护栏。SS.local_only、transport rewrite、network_attempts拒绝、平台Cookie来源和节奏检查继续执行；只用loopback HTTP、合成内容和临时三profile。系统Fonts/offscreen仍保留，Settings显式关闭GUI/内核更新。

## 红绿与最终快照

D中这两个完整模块原13项实际为5F8P，13项setup/teardown均通过；原始节点逐项与修后13项相等，作为整体验证红基线。另存一次完整启动红trace后，没有再重复E3/E7原45秒等待来制造同样红结果。

修后两个完整模块顺序 `tests/test_v018_e2e.py tests/test_v018_integration_lifecycle.py -n0 --capture=sys`：**13 passed /19.00s**，外层19.438s、exit0、无超时。新目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-worker-bootstrap-targeted`；原始log、result、source-before/after和JSONL/trace均保留。父pytest只为自身入口设置PYTHONPATH=ROOT；World内部仍强制清空，并以-I启动worker，证明自足性。13项setup/call/teardown均唯一通过，session_exitstatus0/unconfigure，trace直接读取为空。

源559文件、17项依赖、HEAD在定向前后严格相等，未发生中途工具改动。compact source map=`2013ebf9170bd7eedb38ebb528badec4eb6dc78c5d7cd722c679aa9b4939f5b3`；相对D/F快照只有上述2个测试文件变化，全部产品SHA不变。raw pytest.log SHA256=`1e0ab7758aeff75e24b8c296f018bf707413cafa6c6123a23566834bbf80cc57`。Ruff与限定文件diff --check通过。

结构化证据：`evidence/v018-worker-bootstrap-isolation-summary.json`。两个最终文件SHA：

- tests/test_v018_e2e.py: `c517598a7442a7df1bd7c4c5d0922c1f88c2f0b1aea26664fe127c748e6d2dab` → `de4c85f1af156ee6a3987a723d2b022ba063fee3418cb6f779488a880fc56236`。
- tests/v018_e2e_worker.py: `8401f098baa009e1b277dad4274304fa4d433fc9b9f248d9616523c5cc443909` → `353059032e816504afb108683179ce145fff7afb732ecbd2a91610bd777a4233`。

两文件现冻结。root将另行最小修验证runner的显式环境传递并记录路径，之后统一重收集/重排完整两轮；该工具变更不隐含继承本轮source map，也不为它重复跑已完成的13例。当前结果只证明测试隔离启动修复和原13例完整通过，不替代后续完整功能/串行阶段验收。
