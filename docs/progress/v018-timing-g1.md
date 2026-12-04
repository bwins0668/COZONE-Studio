# v0.18 timing-A：旧BT预览及资料库下拉断言迁移

timing-A完整失败后才修改，运行中保持只读。只接 `test_v014_e2e_bt.py` 和 `test_v014_e2e_upgrade.py`；G3的两处产品修复冻结后再顺序复验，未并发重型检查。

BT T1/T2原来setPlainText→processEvents便立即读 `_preview_full`，没有等待v0.18声明的150ms防抖。两处明确调用 `_preview_links()` 求当前预览；精确文字、Tracker、真实任务、下载与文件断言保留。T2真实drop后预览原来已通过，不改该路径或公共helper，仍验证真实拖放接线；没有睡眠、扩大deadline或改产品timer。

Upgrade U3的旧精确无计数下拉文字已不适用。Flow增加前后itemData/text及真实BT作品记录；严格核对旧作品为“封面／正片”两项，唯一data=bt条目文字恰为“BT / 磁力（2）”，计数来自真实作品而非读取下拉自证；重建后验证bt身份消失。原跨版本、索引、文件与重建断言全部保留，没有改contains/startswith模糊匹配。

两文件Ruff和diffcheck通过。实际顺序完整模块结果：

| 模块 | pytest结果 | 外层时间 | 日志SHA256 |
| --- | --- | --- | --- |
| test_v014_e2e_bt.py | 3 passed／34.81s | 35.375s | 54d168001906cb1870539a6e5e00ca26a883e58f31370f2fe8209578bb3a27e5 |
| test_v014_e2e_upgrade.py | 4 passed／62.57s | 63.156s | 53552d09cdcd9acccab862c2ab5af0657df209b8a87bf62921df9a820747a9f6 |

各自 `-n0`、default sys、禁worker重派，记录原始合并日志及独立JSONL/trace。558份产品/测试/工具文件映射前后无变化；映射规范JSON的SHA为 `6b5b9e580f3b3275d6fd942c18c08b0f22185b7964c1c8622b75871806a5eacf`，依赖映射SHA为 `eafc4f906a90af7d3c8de3a1a2c8e6df6961fc747f79cbb1586997cba5356040`，HEAD均为原a1f89784...。此为文件SHA映射的证明，不宣称Git归档行尾与工作区原始字节相同。

所有日志、before/after快照、result.json、verification.json及12产物SHA清单在 `C:/Users/lvgua/AppData/Local/Temp/og/v018-g1-timing-recheck-20261113`，session29440已exit0、无遗留任务。此7项不当作整体timing通过；父代理已接续放行G3两个完整模块，之后仍需新源码完整两轮。
