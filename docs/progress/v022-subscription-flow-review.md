# 0.22 订阅体验候选流程

状态：G3只读评估，未实施、未运行反例。当前候选基于实际代码入口，不把0.18专用移除备份或0.19接收流程重复算作新成果。

1. 首次添加前看范围与生效选项。subscriptions_dialog.add_links/_add_entries直接添加后才_report_add范围扩大等notes；mw_subscriptions._sub_effective_text及_sub_schedule已有真实选项与个人周期/全局关闭/暂停解释。提供有界预览，逐项区分新建/已有/扩大范围/不支持，说明给子页却订阅整频道的情况及添加不等于更新；显式添加或添加并手动更新，取消无store/task副作用。YT子页、全局自动关闭但个人24h、已有订阅扩范围、短链迟到与写失败验收。

2. 每项真实更新阶段。_queue_subscriptions已有paused/backed_off/held/gated/cold Sites等分支，_last_queue仅总量；旧public返回(added,skipped)，dialog._update却将全部skipped说“已在队列中”，route None也可走skipped，cold后台warm没有逐项待判定事实。新增固定keys+generation的观察结果，区分queued/existing/paused/backoff/verifying/gated/resolving/refused/failed；只重试本次未受理keys并重验，不重复已创建任务。保旧tuple入口、auto优先级、个人暂停和账号冷却root保护。用fakeclock+loopback覆盖各分支与晚回，不将“下次即将检查”说成已经下载。

3. 从本次结果准确进入文件与新内容。record_subscription_run已有ok/partial/failed、连续失败与本机问题分开；_open_sub_new已有sub_key过滤，不能重算新功能。补本次task IDs/错误事实/仅本次失败操作与文件数解释。旧单独更新mark_new=False，全部更新mark_new=True，先明确文案与scope，不静默改旧合同。验证一帖多文件、部分失败有新文件、零新增、旧未读作品、移除/重加及账号重连；新N是作品、last_new是文件，不混用、不靠完成自动已读。

4. 批量编辑与导入失败恢复。edit_override共同输入后只用首项override_text描述全部；import_from仍GUI同步stat/read/decode，拒绝按URL聚合无物理行定位；core set_override/remove/undo_remove先改内存再save，数量不表达durable结果，部分dialog状态未附_save_warning。候选为后台有界导入预览、原文/行号/逐项原因、有效值前后差异，以及已保存/仅内存待保存/未执行反馈。保原输入、重试未保存部分；undo遇同key后来重加不覆盖新对象。保0.18 last-removal .bak，不扩滚动备份。锁定/只读/编码错/短链晚到/取消/混合继承值/保存失败关闭重开与同key重加反证后才可确定实现语义。

全部现状来自静态审查，不预先宣称用户真实数据发生过上述故障。开工时先定精确schema/API与旧版降级边界，仍不触真实数据或账号。
