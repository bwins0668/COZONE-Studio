# 0.25 既有性能与扫描限制承接

状态：仅只读规划。0.18交付已明确HTTP四分块87.4 MiB/s未达90、BT基础104.6未达114；0.19功能通过不能替代这些原性能门槛。0.26还需原七列首次1ms目标，0.29/0.30复验原百轮资源趋势及其原始/调整后斜率，不删除不利样本。

六项旧model strict xfail中三STALE磁盘轨迹优先0.21（见v021-file-flow-review）；LOWER保留空间下降路径最晚本轮。必须取得生产反例/修复、原断言不降后才迁入REGRESSIONS，不能只移标签。以下两TAIL为G2静态代码评估，尚未运行：

- TAIL-tt-wall：6帖、wall5、S1、反复tail(stop1)。gdl_runner的rate_cut只finish_listing complete=False/reason，无ListDepth；generic aborted相似，模型run_tt镜像该分支。应从真实已列work ID/分页事件取得可靠cut depth，保rate_cut冷却与错误分类，不凭下载文件数猜扫描深度；内核吞页错误且深度未知时仍保守。需真实fake extractor/HTTP+磁盘marker链，不能只给模型run_tt补参数就称生产已修。
- TAIL-ig-wall-no-file-before-it：原5步new/run/new/new/tail(date_to4)，墙前帖子被日期过滤或零文件。instagram._profile区分seen与posts，depth.post(None)虽执行但posts仅有文件时增长；common.listing_interrupted在n_posts<=0时直接raise，可能丢掉已可证明的listed prefix/cut深度，旧墙后欠账继续逼全扫。候选边界是有真实listed prefix但零文件仍记录incomplete cut及周期重查，绝不记成已下载/完整，也不清欠文件记忆。

两条都要保G/GLIM/DEL/TAIL、七天周期重查及新帖变化触发必要扫描。seen==0首拒、unknown depth、本机网络/磁盘错误不得伪造marker；欠文件不得漏、已删除作品不得复活、限流保护不放松。完整过程不请求真实平台或账号。0.29增加重复启停、恢复、长队列与异常组合验收。


## 0.25 独立工作树 TAIL 候选（尚未执行修后测试）

根线程已在独立树 `v025-independent-red-2202f62` 保留真实 `test_v025_tail_runner` 六项生产链红例；与四项 rate debt 红例合计10F。base带宽修后10P属于另一已提交改动，本批不修改base或rate tests，也不把0.21 hard修复重算为0.25内容。主树0.24源与HEAD不受本批影响。

本批只补真实记录与收尾：Instagram已经真实维护seen/ListDepth，零文件但确实看到记录时先保存cut/incomplete，仍抛原错误并保原冷却。TikTok从原SDK成功列表页的稳定work ID顺序收集（不使用stats.listed代替深度），实际文件决策区分已有/新，旧失败记忆仍算旧帖；日期排除/没有所选文件保持未知had，重复ID只列一次，无法识别ID则整个深度不用于计轮。three existing truth gates仍分开：已列元数据不等于下载成功，零文件截断仍有rate/transient error，真正完整全扫才可清marker。所有本机错误/旧登录与限流分支仍先行处理。

`run_tt`模型只接同一个ListedPostDepth与公共cut收尾策略；所有原`test_*`和`execute`函数AST未改，两个原KNOWN strict xfail声明仍保留，当前还没有做KNOWN→REGRESSIONS迁移，也没有宣称修后通过。静态差异记录在外部Temp/og/v025-tail-draft/tail-candidate-static.json。后续必须先实跑原六红、两strict用例保存XPASS证明及旧边界回归，再决定迁移，保留原断言/执行AST及旧新nodeID映射。不得删除xfail隐藏未修问题。
