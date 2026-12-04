# v0.18 剩余14项正式反证方案

本文只准备反证，不创建测试、不改产品、不执行额外测试负载。主代理功能阶段session30699正在运行，基线为 `evidence/v018-functional-before.json`。只有未来实际执行、观察到失败并经协调修复后，才允许迁移审计账状态。评级沿原JSON的verified_severity：gates-1中，其余13项低。

## 共同规则

- 正式测试必须可由正常pytest收集，使用会话隔离profile、合成文件和本机loopback；不能把单独probe脚本当最终回归。
- 不接触真实剪贴板内容、账号、下载目录、注册表或运行中的用户实例。剪贴板接口用替身；注册表FakeWinreg分路径；种子必须本地生成或使用现有合成夹具。
- 不以最终状态替代中途事件。每例保留输入原文、notice history、spec.url、settings盘面或窗口像素中的相关证据。
- 期望先从原需求确定，再对当前源码执行。未失败可记未复现，不能倒改断言制造“已修”；失败分清产品、夹具和环境。
- 产品/测试冻结期间只准备方案。实际确认中高风险先报告主代理停止快照；低项交主代理决定是否本轮纳入或留v0.19，不悄悄写入运行快照。

## 逐项可收集方案

| id | 当前只读线索 | 隔离动作及应观察证据 | 最小验收与边界 |
| --- | --- | --- | --- |
| main-8 | theme.py已有扩展按钮QSS及toolbar_ext_style，不能凭源码断言仍是Qt原符号 | 实际MainWindow缩到700px，查qt_toolbar_ext_button，浅/深主题各取其icon pixmap；与当前主题生成的toolbar_more图标比较，保留截图 | 扩展按钮可点、图标是当前主题资源，切换主题会更新；FacetBar菜单图标测试不能代替它。若全通过记未复现。 |
| main-12 | 状态原因省略修复未等于主窗总结尾部可达 | 1000/1280逻辑px、1.0/1.5x、两主题，构造长总结且后缀含真实等待动作；截状态栏和summary，记录第一个前景文字像素/按钮矩形 | 状态首文字距左边至少8px；行动入口可操作，完整原因有tooltip/accessibility或展开入口。不能因实现省略就要求所有全文同时展示。 |
| input-2 | _link_file无keep的paste_at_end可能因物理行数量走原文路径 | 合成150URL+100注释TXT、120URL带表头/名称CSV，各首次/二次_link_file；再用300物理行仅5URL的QMimeData窗口drop | 框内只有目标链接，首次数量按链接而非物理行；重复不增长且有准确重复提示。保留网站链接，不借修复变成仅内置站点。 |
| input-3 | dropEvent已去text+urls重合，但n=0最后还可能覆盖重复反馈 | 同一真实QMimeData分别text+urls、urls-only、新URL、已存在URL；收集notify调用与最终history/current | 新URL只报新增1、不产生虚假重复；已存在明确重复。不能只验输入未增长，因为反馈本身就是本项。 |
| input-4 | 预览用QTextDocument字符数，开始走Python len；emoji口径不同 | 构造一URL且>200物理行，精确65536和65537 ASCII字符；另构造Python len<=65536但UTF16>65536的emoji文本。显式触发预览，stub仅_bulk_add_text记录分支 | 同一内容预览和开始是否bulk一致，边界定义必须在断言中明示；无需创建数万真实任务。不得把链接数>=200混进字符边界例。 |
| input-8 | _on_clipboard在_last_clip相等时提前return | 用fake clipboard替代QGuiApplication.clipboard，ownsClipboard=False：同URL第一次入框→再事件不增长→clear→再事件；再跑实际_add_tasks清空后事件 | 未清空时仍去重；clear/开始清空后同URL可重新进入。监控开关关闭、应用自己复制仍不接收。 |
| input-10 | bulk分支在普通保存分支前return；batch快照不是已保存默认 | 新隔离Settings，关视频、切文案、max=7、200个合成URL，_bulk_add_text仅stub成功接收；_add_tasks后从磁盘重新Settings.load | 新Settings与UI选择一致；失败或忙拒绝导入时是否记住选择需先确定产品规则；不以window.s内存或batch defaults代替盘面。 |
| input-11 | _import_torrents逐文件_append_input，每个可能独立undo块 | 本地两份有效不同hash torrent，经实际窗口drop或_dropped_files；另torrent+URL同一QMimeData，随后一次Ctrl+Z | 同一次用户drop对应一次撤销、原有输入恢复；坏文件不阻止其余有效文件，已存torrent对象不由撤销擅删。一次Undo语义不等于删除下载任务。 |
| platforms-7 | 站点归属pin经过，但bilibili.tv实际拒绝文案未单列 | 真实sites.route/match缓存替身提供明确内置归属，调用预览/添加后的_unknown_line，使用bilibili.tv与bilibili.com对照 | 文案不把两服务当可替换账号域，不暗示直接改成.com即可；是否支持该服务另由注册表决定。不得修改冻结Route.key来修文案。 |
| lifecycle-6 | autostart只读写Run；未读取StartupApproved | FakeWinreg按key分开返回Run命令和StartupApproved REG_BINARY：03/07、02、missing、拒绝、短/空数据、错误类型；记录全部写入调用；真实设置对话框读取替身 | 区分已注册与系统禁用；禁止写StartupApproved。异常显示unknown而非谎称系统允许。UI提示可达系统设置路径，取消不改Run。真实注册表不参与测试。 |
| lifecycle-8 | 两个BT超时模块已在timing_proc并被纳入独立timing阶段 | 收集所有nodeid并比较all=functional∪timing且两者交集为空；检查test_v014_e2e_bt/_stop每个节点只归timing，timing -n>0被拒绝 | 真正执行timing -n0并保存原t3结果；模块名单存在只能算源码证据，不能算负载通过。收集核对由主代理统一做，避免重复大跑。 |
| gates-1 | 本次禁重派且有180秒dump，未等同解决重派分配 | 在独立微型pytest工程里启动2个worker，单个合成用例主动结束当前worker，其余写各自执行记录；区分restart=0必须失败退出、restart>0若支持需余项继续。观察child总时间与stderr栈 | 门禁不能挂到无限；crashed项显式失败，未执行项明确报告，不能以worker重派掩盖崩溃。dump只诊断不终止，应另有外部watchdog；不在主测试worker里直接调用os._exit。 |
| gates-2 | 原升级断言与瞬时current notice竞争；本轮无独立失败 | 读取并运行原v014 upgrade u1，确定其真正需求是更新已完成/可见；在合成run summary同tick进入notice时收集badge/history和更新worker结束事件 | 以持久业务结果和history可达验收，不要求所有不相关通知永远不替换current；先保留当前原用例结果，修改测试须说明原断言为何过强。 |
| gates-4 | 新分阶段功能已源码确认，整阶段结果待主代理 | 两阶段收集并集核对、所有进程退出、功能+timing各输出、optional skip清单、源文件前后hash；再按发布要求重复一次相同快照 | 不漏选、不重复误算，10worker功能+独立-n0 timing均完成；两轮应完整同口径，不能用旧定向结果拼成连绿。失败不得无证据扩deadline。 |

## 次序与上报

先收主代理门禁自然产生的lifecycle-8/gates-1/2/4证据，避免重复。UI低项按输入链input-2/3/4/8/10/11→系统开关lifecycle-6→主窗像素main-8/12→服务文案platforms-7执行。只有观察到具体失败才写明操作、期望、实际、隔离范围与日志位置；没有执行就保持待证据。

本轮只读没有新增中高实际漏洞；以上源码线索均不是当前复现结论。
