# v0.18 旧版本往返与精确格式

## 合成数据往返

`tests/test_v018_upgrade_roundtrip.py` 从git实际导出v0.17.0/a1f8978、v0.16.0/51a023a、v0.15.0/6c76890，各自在新子进程运行原版MainWindow和正常退出，再以当前代码打开同一临时配置。

- 所有3个任务、2个订阅及批次均暂停，禁用健康探测、自动更新、剪贴板监听；只操作合成媒体/数据库，无真实账号或平台请求。
- 验证任务ID/链接/暂停状态、两种平台的订阅名称、原媒体SHA256、资料库收藏/标签、批量行号与待处理数量保留。
- **3 passed /39.76秒**。逐版本原始结果在 `docs/progress/evidence/v018-upgrade/`。
- 旧版会丢弃 `site_cooldown`，新平台节奏键可能被忽略，当前重开时恢复默认值。因此测试结论是暂停数据可以往返保留，不能解释为旧版可以安全自动续跑新平台。新平台、保护标记和待确认恢复应使用当前版本。

## 精确格式声明

- `tasks.json`仍是列表；新增 `tasks_restore_pending.json`为 `{"needs_review":true,"version":1}`。从备份恢复后一直保留，显式继续且成功清除标记才可自动恢复；备份/搬迁应用配置时应一并保留该sidecar。
- 正常settings字段不变；只有未确认的默认恢复增加 `settings_reset_pending:true`，自动保存不消除，用户明确保存后才移除。只读/损坏原件未保全时不覆盖。
- bulk_items增加site及原计划部分索引；bulk_batches增加invalid_reasons TEXT NOT NULL DEFAULT '{}'和undecided INTEGER NOT NULL DEFAULT0；bulk_ops增加batch_updated REAL NOT NULL DEFAULT0。原字段/默认/状态和v0.17 schema方法返回值不变。
- UI仅增加明列的订阅/平台几何、作者包含匹配和v0.18一次通知键。未知附加键仍使契约失败。
- 新精确格式测试 **13 passed /2.05秒**，包括旧列逐项不变、新列类型/NULL/default/主键、迁移幂等与sidecar不改原任务列表。
