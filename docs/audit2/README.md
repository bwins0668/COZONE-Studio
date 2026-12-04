# OmniGrab v0.7.0 第二次审计（2026-11-01 / 02）

只审 v0.6 / v0.7 新增代码，两份报告：

| 报告 | 范围 | 发现 |
|---|---|---|
| [core.md](core.md) | 调度器（暂停 / 优先级 / 中断标记）、健康探测、订阅退避、设置与代理策略、Cookie 解析、清理与诊断包、索引分页与迁移、引擎 dry-run / DASH | 高 2 · 中 3 · 低 20 · 信息 2 |
| [gui.md](gui.md) | 主窗口任务控制 / 归档 / 菜单、已下载内容分页与网格、缩略图线程、维护 / Cookie / 平台状态 / 订阅 / 设置对话框、线程生命周期 | 严重 1 · 高 2 · 中 6 · 低 11 |

> **状态（v0.7.1）**：两份报告的 严重 / 高 / 中 全部修复；低 除以下外全部修复，并各有回归测试：
> core E2（分块 ETag 放宽的设计取舍，保留）、core X1 的 gallery-dl 端显式事件（调度器已直接解析其日志行，无需再发事件）、core F5 的 `.part` 自动清理（已由维护窗口的手动清理覆盖，且排除未完成任务目录）、
> core F11 签名服务空闲内存（0.94 GB，属 QtWebEngine 常驻开销，待下一轮评估更短的空闲退出时间）；
> gui 维护窗口“打开即统计”改为可取消而非惰性加载；gui C8①（同秒同大小替换文件后缩略图不刷新）只在文档中说明。
> 修复分四个包并行完成：A（scheduler / task_state / subscriptions / settings / health）、B（cleanup / diagnostics / library / cookies / engines）、G1（主窗口 mixin / task_model / app / notice_bar）、G2（各对话框 / thumbs / settings_dialog）。

同轮完成：`main_window.py` 与 `scheduler.py` 的结构拆分（docs 见 README 结构一节）、界面收口（docs/screenshots 零违规）、第二次 soak（docs/soak/2026-11-02-soak2.md）。
