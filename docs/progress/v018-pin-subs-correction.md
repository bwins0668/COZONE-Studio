# v0.18 订阅新 pin 的普通保存备份纠正

functional-C 完整结束后，经父代理授权仅修改新 pin 的三处：`tests/tools/v018_pin_rules.py`、`tests/tools/diff_categories/v018_g3.py`、`tests/test_v018_pins.py`。没有修改产品、probe、旧 v14/v16 GOLDEN/MUTANTS 或既有显式移除/Undo 备份测试。

## 原错误与窄修正

`subscriptions18` 只执行 add Alice、add Bob，再置 read_only、add Charlie、save；没有 remove。专用 `.bak` 应仅由显式移除创建，因此 old/new 均 False 是正确结果。此前新声明期待普通保存产生 backup=True，把已纠正的 rolling 假设固化成了错误 oracle；此次不把该纠正记作产品新能力。

谓词要求旧结果 backup 严格 False、save_result 严格 True、read_only_unchanged 严格 False、两条 rows、最终 count=3。新结果只允许 read_only_unchanged=True、save_result=False、count=2 三字段差异；完整 rows、backup 和全部其他字段必须与旧结果严格相等。类别说明同步改为无普通保存备份。

主 pin 明确核对两侧 backup 均 False，添加六类新结果反例（rolling backup、丢 row、改 row、count=3、save=True、仍写入）及两类错误旧基准反例（backup=True、save=False），均必须被声明拒绝。保留原真实单行 mutant：去掉 add 的 read_only 护栏。

显式移除备份另由未改的 `test_v018_timing_g3_review.py` 三条真实反证、`test_v018_subs_durable.py` 占用/损坏/只读矩阵，以及 v16 移除/Undo/升级测试覆盖；本次没有将它们弱化或改成普通保存场景。

## 完整模块验证

完整 `tests/test_v018_pins.py`：**37 passed / 21.03s，exit0**。使用测试 venv、`-X utf8 -n0`、默认 sys、禁重派；未运行其他重型 E2E。全部 12 个真实单行 mutants 均实际执行，旧参考/旧 MUTANTS 冻结检查亦通过。三个修改文件 Ruff 和 diff check 通过。

保存的实际 probe 输出：

| 输出 | backup | count | read_only_unchanged | save_result | rows |
| --- | --- | --- | --- | --- | --- |
| 旧参考 | False | 3 | False | True | 2 |
| 正常新产品 | False | 2 | True | False | 2 |
| 去掉 readonly-add 护栏的新 mutant | False | 3 | True | False | 2 |

正常新产品严格命中声明；mutant 因只读内存 count 仍增为 3 被拒绝。没有用“正常产品也不通过”的错误谓词冒充杀死 mutant。

证据目录：`C:/Users/lvgua/AppData/Local/Temp/og/v018-g1-pin-subs-recheck-20261113/`。包含二进制原始 `pins.log`、worker JSONL/trace、正常/变异 old/new JSON 及每次产品/probe SHA manifest、before/after 快照、`result.json`；汇总 `manifest.json` 记录 121 份产物 SHA。

运行前后 558 个源/测试/工具文件映射完全一致，依赖及 HEAD 相同：

- canonical 文件映射 SHA256：`ebd866213a2b08d860ee92b18205e7ef0333c4dc6201bd1dbf33a1bc8a87701a`。
- 未改 probe SHA256：`9bc750baa5bf7995933b68a27516eba59cf5d2ee591dc5e32399cfe86272b113`。
- 原始日志 SHA256：`122294844c9dd0e4362d5f383252703a7aa9bd63b1b9a30573caa7fd7bc32104`。

该结果是完整新 pin 模块验证，不能代替父代理后续两轮同源整体功能/串行时限验收。测试已冻结，无运行中验证进程。
