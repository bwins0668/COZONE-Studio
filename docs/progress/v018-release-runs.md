# v0.18 完整发布检查记录

最新执行：原92843链在timing-D的测试file-worker导入失败处停止，未启动G/E。只修测试bootstrap与隔离环境后13P，root验证工具补显式PYTHONPATH并记入JSON，现有工具2P。当前链**71172：functional-G → timing-E → functional-H → timing-F**；6368项重新收集互补无漏，559映射`852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`，新证明`evidence/v018-release6-collection.json`。G与H两次功能阶段均实际6162P62skip6xf6warn，分别409.22s/621.91s、exit0；root已启动最后timing-F，完整链结论等待其结束及逐项对账。

状态：session43736的D/B和E/C两个完整同源轮次在当时558文件快照上成功。随后窄修输入空白前缀扫描、新增23项反证；03矩阵的输入三项四组合均达标，7列绘制仍未达严格门槛。新语料暴露的独立声明规则孔洞已窄修，定向557项通过；原559快照功能F通过后timing-D因测试worker导入失败停止；测试bootstrap与验证runner修复后，当前852e7f80映射的功能G/H已成功，最后timing-F已由root启动，完整链结论待其结束与最终对账。百万容量和200驻留已通过；完整带宽928.328秒exit1，7项中5过2未达；浸泡与构建尚未执行，尚未发布。全部先前失败保留。

## 当前冻结与执行链

- 功能B当时的最新产品变化是NoticeBar初次布局回调绑定控件生命周期；对应真实先红后绿2例。当时收集6322，functional6184、timing138，重叠0遗漏0，见 `evidence/v018-release2-collection.json`。
- 功能B的session12085已exit0，输出 `C:/Users/lvgua/AppData/Local/Temp/og/v018-release-functional-b`。
- session93434原本只在B完整成功时顺序启动 timing-A → functional-C → timing-B；实际已在timing-A非零处停止，C未启动，没有自动重跑或覆盖旧输出。
- 各阶段独立使用 `tools/run_validation_phase.py`，完整命令、PID、日志、worker证据、源码/依赖前后快照和结果在各自新目录。功能10worker、timing全局-n0；每phase180秒、整个pytest命令1800秒。执行链本身不改变这些业务时限。
- 原计划两个轮次未成功，不能计连绿。timing-A后新增了启动保持幂等与专用移除备份修复、新12例及旧测试窄迁移；需重新收集后另排两个完全同源完整轮次。当前G1两完整模块已7P，G3正在顺序重验两完整模块，源码/测试/工具再次冻结。

session10443原排functional-C→timing-B→functional-D→timing-C，实际在C唯一新pin错误oracle处停止，后面三步未启动。C为1F6127P62skip6xfail／333.69s，6196项全部有teardown、源码/依赖无变；结构化汇总 `evidence/v018-functional-c-summary.json`。普通save无remove时不应有专用.bak，规则此前错误期待True；产品实际old/new均False、readonly保护正确。

G1只改新v018规则/类别说明/主pin三文件，probe、产品和旧GOLDEN/MUTANTS不动：备份维度严格与旧版同为False，只有readonly拒写三字段可差异，rows及其它字段严等，8类负例拒绝。整个新pin模块37P21.03s、12个真实mutants均被杀死，558文件/依赖/HEAD前后不变；见 `v018-pin-subs-correction.md`。

现在新链session43736：**functional-D → timing-B → functional-E → timing-C**。两轮分别D/B和E/C，产品/测试/工具重新冻结；仍是实际重收集6334=6196+138，重叠0遗漏0，新证明 `evidence/v018-release4-collection.json`。D已实际启动，后步只有前步完整成功才启动。

进入本链前：G1两个完整模块3P34.81s＋4P62.57s；G3完整bulk6P68.81s，升级首次1F4P37.25s保留、窄迁移后新完整5P33.91s。新升级运行实际第六行pending，精确D3/E2和通知5；旧运行failed分支的D2/E2有raw日志，但没有保存完整Flow JSON，不把它说成修后重新跑过该分支。各模块558文件/dependencies/HEAD前后不变。详见 `v018-timing-g1.md`、`v018-timing-g3.md`。

root在收集前还补齐未来standalone benchmark的LOCALAPPDATA/fonts隔离及复用已验证end_process；fast_soak PREPARE显式关auto_update_kernel，避免只关闭GUI版本检查却留下内核更新许可。fast_soak现27P1.78s，全项目Ruff/diffcheck通过；实际容量/带宽/浸泡尚未执行，不以该unit结果替代它们。

| 阶段 | 输出目录（均在Temp/og） | 当前证据 |
| --- | --- | --- |
| functional-A | v018-release-functional-a | 6F6108P62skip6xfail，350.83s，源/依赖无变；六项为新证据插件误用继承的worker环境标记，现已修并行9项通过 |
| functional-B | v018-release-functional-b | 6116P62skip6xfail／884.86s，exit0，源码/依赖无变，6184项全部有teardown，10worker与master均成功 |
| timing-A | v018-release-timing-a | 6F131P1skip／432.55s，138项全有teardown，exit1，源码/依赖无变；链已停止 |
| functional-C | v018-release-functional-c | 1F6127P62skip6xfail／333.69s；唯一新pin错误oracle，链正确停止 |
| functional-D | v018-release-functional-d | 6128P62skip6xfail／294.02s，exit0、6196项全teardown、source/依赖不变 |
| timing-B | v018-release-timing-b | 137P1skip／425.44s，exit0，138项全teardown，与D完整558源文件/依赖/HEAD完全同 |
| functional-E | v018-release-functional-e | 6128P62skip6xfail／395.31s，exit0，6196项全teardown、与D源/依赖/HEAD完全同 |
| timing-C | v018-release-timing-c | 137P1skip／426.56s，exit0，四阶段源/依赖/HEAD全同；43736正常exit0 |

## 失败历史与来源

原始functional-1为32F6034P62skip6xfail／550.59秒；一自有视觉worker被核对身份后人工终止，不能记自然崩溃。functional-2仅xdist自定义参数发现路径错误，0测试/exit5，未混入产品失败数。functional-3为13F6070P62skip6xfail／420.62秒，12项由新平台hint覆盖反馈/恢复动作（含1次误开modal而180秒超时/退出），另1项为FFmpeg旧原生HANDLE复用污染临时测试库。见事件0009及专项文档，原始日志没有删除。

functional-A新增真实native日志与外层期限后完成全部6182项，原媒体删除和四种备份恢复本轮均通过，但新增诊断工具6项失败仍使整轮失败。插件改用xdist真实config.workerinput，保留继承环境做反证；不是清环境规避。随后4个测试模块真实窗体清理又暴露NoticeBar迟到布局回调，已正式修复并加入两例，因此B的收集比A多2。

最终仍需核对两轮阶段collect并集、每项实际结果、进程退出、source/dependencies不变及原始告警，不以百分比或缺少FAILED行代替完整成功。

功能B正式复核见 `evidence/v018-functional-b-summary.json`：10份collection完全一致且等于选择证明；6184项均有teardown，failed0，各worker都有exit0和unconfigure，master exit0，各trace文件直接读取均为空。外层总时885.484秒，无超时、源码/依赖无变化。长尾来自主题fixture准备与清理，绘制断言仍通过；此整套时长不充当用户界面性能基准。

timing-A进行时已保留3项实际失败：`test_v014_e2e_bt` T1/T2模拟setPlainText之后只processEvents便读取预览，未等待0.18的150ms防抖；`test_v014_e2e_upgrade` U3旧断言把平台下拉文字当无计数名称，实际为“BT / 磁力（2）”。G1只读准备两文件的窄迁移，保留原语义/任务/文件/BT断言；本轮未退出前不修改源码或另跑测试。功能B仍是其实际快照上的成功，不能把待修测试版本说成已被B检验。修后重新安排同源完整轮次，现93434链不得越过失败继续C。

完整timing-A还有M5旧熔断文案、U1启动保持通知×2、U2撤销后.bak从3项变2项，共6失败。后两项是真实产品回归，分别来自启动hook/dispatcher双源发布同快照，以及新durable普通保存轮转覆盖专用“移除前备份”。G3已先红后修小反证，仍在补旧矩阵与新边界，未获得修后完整E2E结果。G1已仅迁移两处预览求值和下拉身份/真实作品计数，lint通过，等待产品冻结再运行两个完整模块。

唯一skip是 `test_youtube_speed::test_throughput_on_an_emulated_1_gbps_line` 的既有 `OG_YT_BENCH=1` opt-in（需静机、每次2.2GB）；不是漏执行，将在独立bandwidth gates里开启。结构化汇总 `evidence/v018-timing-a-summary.json`，外层433.031秒、无超时，来源/依赖无变；93434以异常明确停止，没有启动C。

## 两个当前源码完整轮次的最终证明

`evidence/v018-two-rounds-summary.json`与四份阶段summary保存逐项对账：每轮6334项，功能6196+串行138互补无遗漏；每轮6128+137＝6265 passed，63 skipped、6原有strict KNOWN xfail。D/B分别294.02s／425.44s，E/C分别395.31s／426.56s；每个阶段实际exit0、无超时，全部被选项均有teardown，四阶段8份source-before/after逐文件558映射、17项依赖及HEAD完全相同。43736已打印完成标记并exit0，没有后台全套任务。

后续首GUI性能矩阵在新的Temp输出中实际运行，但4个子进程均exit2为harness错误：把preview_source返回的QTextDocument block数硬写成100000，未考虑place_links追加尾空块；构造器mode=none/临时缺失cookie文件检查也被过宽guard记成内容读取。日志/报告保留 `C:/Users/lvgua/AppData/Local/Temp/og/v018-perf-results-01/gui`，产品源始终未变；G1已获授权仅修Temp采集脚本、准确记录路径/模式和真实非空100000行、6行摘要与实际原文，仍禁止真实凭据/剪贴板/外网/下载，不放宽性能预算。根代理仅给Temp启动器补CREATE_NO_WINDOW。该轮尚无完整性能结论，不能记pass；共享benchmark锁已释放。

## 559 文件最新冻结版本：功能 F 只读复核

session92843 第一阶段 functional-F 实际完成 **6162 passed、62 skipped、6 xfailed、5 warnings / 412.59s**，外层413.094s、exit0、未超时。原始目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-release-functional-f`；逐项对账、各进程生命周期及原始哈希见 `evidence/v018-functional-f-summary.json`。G1只读解析完成证据，没有执行测试、导入产品或启动新负载，不轮询后续阶段。

`evidence/v018-release5-collection.json` 实际收集 **6368=6230 functional+138 timing**，集合无重叠、无遗漏、无重复。三个原始collector JSONL的collection排序后与证明文件逐项相同（证明清单已排序，原始收集顺序不同），各自exitstatus0/unconfigure，且没有setup/call/teardown或report测试执行事件。F的10个worker原始collection互相连顺序都相同，并精确匹配功能集；本次无需去xdist组后缀（移除0次），保留参数中的所有 `@` 字符。

6230项各有且只有一次setup及teardown，全部teardown report为passed，worker分配无重复/遗漏。setup报告6168通过/62跳过；call报告6162通过/6跳过，与控制台6 xfailed对应；没有failed。插件未序列化wasxfail，摘要保留该证据字段边界。worker报告的nodeid/阶段/outcome/duration多重集与master精确一致，不能把master副本重复计数。

10个worker与master均各有一次configure、session_finish(exitstatus0)、unconfigure，末两事件顺序正确；11份trace实际read_bytes均为空，而非仅看文件名或缺少报错。10份worker原生日志均保留并重算SHA。5条告警为3次urllib3/SSL选项弃用及2次已有Qt drag/drop API弃用，raw日志保留完整文案。本轮功能成功不充当用户操作/绘制预算通过证明，03七列cold/max失败结论不变。

F前后与collector前后共4份快照的完整559文件对象、17项依赖对象、HEAD完全相同；17项installed均等于锁定required，HEAD=`a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`。真实工作树由文件映射证明，不能只拿HEAD说明。相同files对象有两种明确的序列化哈希：compact `json.dumps(files,sort_keys=True,separators=(',',':'))` 是 `f9190baf08621205d0b492e822609b92858725608d2ed846ac8d71e2ec9b0c8a`；collector默认分隔符 `json.dumps(files,sort_keys=True)` 是 `f12f8b55a55ea2e788c480b848132f3ca887516a020c6dc9b2d72c0d40efdc3f`。两者均独立重算一致，是序列化差异，不是源码漂移。

raw `pytest.log` 共11234字节，重读SHA256=`1a388a7c82c2d4f9622fea3f043ea931c9ada3d0b52f6955b6eae8bd47b2a367`；全部JSONL、trace、native、result和before/after快照哈希在summary。串行timing-D已由root自动启动；这里只证明F完成，不提前声称第一完整轮次或后续阶段成功，也不把原558文件两轮成功移用到559文件新版本。

## session92843 在 timing-D 实际失败后停止

2026-11-13追加实际结果，保留上述历史运行中状态：timing-D已结束，**5 failed、132 passed、1 skipped、6230 deselected／513.83s**，外层514.203秒、exit1、未超时。session92843按非零停止，原定functional-G／timing-E未在该链启动；本轮不能计新版完整轮次通过。F在该存档559文件版本的6162P成功仍有效，不改为失败，也不把F单阶段成功扩写成F/D整轮成功。

原始目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-release-timing-d`；逐项、生命周期、六份存档快照比较和原始哈希已独立只读写入 `evidence/v018-timing-d-summary.json`。

- collection精确138项，唯一nodeid与release5 timing集完全相同；与6230功能集互补，共6368项，无遗漏／重叠。本次没有删参数或去xdist后缀。
- 138项各一次setup及teardown，全部138份teardown report通过；setup为137P／1skip，137份call为132P／5F。唯一skip是既有YouTube带宽opt-in，不是五个失败被跳过。所有失败均为call阶段，teardown完成不能当作测试通过。
- 单串行master证据中的configure PID为31060；configure、session_finish(exitstatus1)、unconfigure各一次，末两事件顺序正确。`result.json`另记录launcher所等待的PID62496、exit1／timed_out=false；只分别保留两个原始PID，不凭这些文件推断其进程关系。138项全部teardown先于session_finish。
- `master-31060.trace.log`实际read_bytes为空；单master的native_log字段为null，外层二进制`pytest.log`保留。没有声称取得每个file worker的完整独立stderr或OS退出跟踪。最长报告约45.42秒，未触发每phase180秒或命令1800秒界限。
- D前后、F前后、collection前后共六份**已存档**快照的559项files对象、17项dependencies对象、HEAD及Python逐项相同；所有installed等于required。compact files SHA仍`f9190baf08621205d0b492e822609b92858725608d2ed846ac8d71e2ec9b0c8a`，默认分隔符SHA仍`f12f8b55a55ea2e788c480b848132f3ca887516a020c6dc9b2d72c0d40efdc3f`，HEAD仍`a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`。比较的是存档映射，未拿即将修订的live树冒充本次版本。

五个失败为 `test_v018_e2e.py` 的E1／E2／E3／E4／E7，均记录file worker启动后意外exit1／process_lost；E7中的`fixture finish exception`是该场景刻意注入并被日志捕获，不另造第六失败。root已定位此次总启动没有传`PYTHONPATH=root`，而文件bootstrap没有自行插入ROOT，属于测试环境独立性缺口；G1正在独立保存一次无PYTHONPATH的最小file-worker完整trace并只修helper／World，产品不变。**这段原因来自root定位，原D日志并没有完整的`ModuleNotFoundError`末行**：原断言只带`TaskState.logs[-5:]`且repr被截断，原`pytest.log`中该字面出现0次；JSONL保存的是同一个测试失败表示，不是额外完整子进程原生trace。不把G1后续probe或修后结果倒写为本轮已有证据。

D raw `pytest.log` 15046字节，重读SHA256=`ca30d5161dbc7e6378d711a985a569e19ce7430e61c655998d9147b3e8c0d944`；JSONL、trace、result及六快照的完整SHA在summary。F raw SHA也重新读取并与F摘要一致。pytest没有warnings summary；captured scheduler WARNING和刻意注入的ERROR与pytest告警数分开保留。这里只做既有文件解析，无测试、产品导入、负载、live快照或源码／测试／工具修改。

修正helper后由root重新收集、冻结和安排当前源码的两完整轮次。旧558文件成功两轮、本559版本F成功与D失败、GUI严格性能未达及完整带宽exit1均保留各自来源，不跨版本拼接成发布验收成功。

## release6 当前冻结版本：功能 G 只读复核

session71172 的 functional-G 已实际 **6162 passed、62 skipped、6 xfailed、6 warnings /409.22s**，外层409.641s、exit0、未超时。原始目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-release-functional-g`；结构化逐项证明为 `evidence/v018-functional-g-summary.json`。G1仅解析已完成证据，未运行测试、导入项目、创建新源码快照或新负载，也未轮询正在运行的timing-E。

基准是新 `evidence/v018-release6-collection.json` 的 **6368=6230 functional+138 timing**，并集完整、重叠0、遗漏0、各清单无重复；三份原始collector collection排序后与证明清单逐项相等，均session_exitstatus0/unconfigure且未执行用例。G的10个worker原始collection连顺序均相同，集合精确匹配6230功能项；没有删改nodeid，也无需移除xdist后缀（0次）。

每项setup/teardown事件各一次，6230 teardown report全部通过，worker分配无重复/遗漏。setup报告6168P/62skip；call报告6162P/6skip，与控制台6 xfailed对应，没有failed。插件未保存wasxfail字段，因此保留“六个call-skipped加控制台六xfail”的实际证据边界；不声称读取了缺失字段。全部worker报告的nodeid/阶段/outcome/duration多重集与master副本严格一致，统计没有重复计算master。

10个worker与master都各有一次configure、session_finish(exitstatus0)、unconfigure，最后两事件顺序正确。11个trace文件逐个read_bytes，实际均为空；10份native日志原字节保留并哈希。6条告警为4次urllib3/SSL选项弃用及2次已有Qt drag/drop API弃用；原始日志保留完整文案。setup长尾不等于用户界面绘制预算，03七列cold/max未达标结论不变。

result中的完整命令实查为functional、-n10、--capture=sys、--dist loadgroup、--max-worker-restart=0、单阶段180秒、全命令1800秒。新增 `pytest_environment.PYTHONPATH` 明确记录绝对仓库根目录，Path.resolve后与本项目ROOT相同；这是runner交给pytest的环境证据，不混同World内部主动清空PYTHONPATH并用-I启动测试worker的独立反证。

G前后与release6 collector前后4份快照的完整559文件对象、17项依赖对象、HEAD全部相同，全部锁定required与installed相符。当前compact映射独立重算为 `852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`，HEAD仍为 `a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`；不拿旧F的f919映射充当当前来源，也不只用HEAD说明工作树内容。

raw pytest.log为11316字节，重读SHA256=`f1aabcc9be2afa66d9cc0b1200c293328e24dda2a5ede1fceb3b6829d6dc9325`。全部JSONL/trace/native/result/源码快照哈希及三份collector原始事件哈希保存在summary。此处只证明G成功；timing-E、H与timing-F由root统一调度，尚不提前计作任一完整轮次或两轮连绿。

## release6 首完整轮次 G/E 已通过，第二轮未在此核验

session71172的timing-E已实际 **137 passed、1 skipped、6230 deselected／422.24s**，外层422.625秒、exit0、未超时。结构化复核为 `evidence/v018-timing-e-summary.json`；合成首轮证明为 `evidence/v018-first-current-round-summary.json`。这仅关闭该冻结来源的首轮功能＋串行验收，不宣称H／timing-F或第二轮通过；本代理没有读取或轮询H。

E的138个实际collection nodeid与release6 timing集严格相同，无删改／归一化；138项setup／teardown各一次，teardown报告全部P。setup为137P／1skip、call137P，唯一skip仍是独立带宽opt-in。master配置PID63536，session_finish(exitstatus0)、unconfigure各一次且顺序完整；trace实际read_bytes为空。外层记录PID50668、wait exit0；两个PID分别保留，不凭此推断进程关系。`pytest.log`实际2486字节，SHA256=`715de0d3028f5038db0d3b0a20418311ce7d6bd78bee18338cce0c71eda9c67a`，全部原始文件及快照SHA在摘要。

原timing-D的五个失败在本次E均有真实setup／call／teardown通过记录：

| 节点 | E call实耗 | call／teardown |
| --- | ---: | --- |
| E1 短链目标身份与错误worker拒绝 | 1.815s | passed／passed |
| E2 niconico／Pinterest实际下载 | 1.047s | passed／passed |
| E3 单站等待让位与重启冷却 | 2.256s | passed／passed |
| E4 Sites升格与旧文件保留 | 0.610s | passed／passed |
| E7 finish异常后下一任务 | 1.958s | passed／passed |

E、G与collector前后六份存档的559个files对象、17项dependencies及HEAD逐项一致，compact映射均为`852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`，所有installed等于required，HEAD仍`a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`。与旧D/F只差两个测试文件及runner，所有`omnigrab/`产品SHA不变；没有把旧f919快照或定向13P当作本次完整轮次。

摘要静态捕获并哈希匹配`tests/test_v018_e2e.py`和`tests/v018_e2e_worker.py`的真实片段：World清除PYTHONPATH、worker命令使用-I；bootstrap在项目导入之前显式插入ROOT与tests。runner给pytest设置PYTHONPATH与World主动清除它是两层证据，不能混同。JSONL没有单独序列化每个child命令，因此不虚构独立子进程命令日志或重跑证明；原D截断日志／真实失败及另存最小red trace各自保留。

首轮集合由G十个worker的实际collection与E实际collection对账：**6368＝6230＋138，交集0、并集与release6 all精确相同；6299 passed、63 skipped、6 xfailed、failed0，6368项全部teardown通过**。G的master没有collection事件，清单来自十份worker原始记录；其报告与master的nodeid／phase／outcome／duration多重集重读一致，11个进程的exit0／unconfigure和11个空trace均复核。E另有完整单master退出证据。原G摘要所有artifact SHA已重新读取核对；六个xfail仍以六call-skipped加控制台结果证明，未假称读取缺失的wasxfail字段。

本次只解析已结束产物与已哈希源码片段，不执行测试／项目导入／新负载，不修改产品／测试／工具。GUI严格预算、HTTP原median87.4<90及BT S2未达标保持开放；首轮通过不是发布批准，也不替代待完成的第二轮和其来源检查。

## release6 当前冻结版本：功能 H 只读复核

session71172 的 functional-H 实际 **6162 passed、62 skipped、6 xfailed、6 warnings /621.91s**，外层622.328s、exit0、无超时。原始目录 `C:/Users/lvgua/AppData/Local/Temp/og/v018-release-functional-h`；完整结构化对账与哈希为 `evidence/v018-functional-h-summary.json`。G1只读解析完成证据，没有执行测试、导入项目、创建新快照或运行负载，未轮询最后timing-F；soak尚未启动。

release6实际收集6368=6230功能+138串行，集合无重叠/遗漏/重复；原始三个collector排序后的nodeids逐项匹配证明，各自exitstatus0/unconfigure，未执行测试。H的10份worker原始collection连顺序都一致，精确匹配6230功能集，xdist后缀移除0次，所有参数字符原样保留。

6230项各有且仅有一次setup/teardown，全部teardown report通过；setup6168P/62skip，call6162P/6skip，对应控制台6 xfailed。failed0，无分配重复或遗漏；worker报告的nodeid/阶段/outcome/duration多重集与master副本精确相等，未重复计数。插件没有wasxfail字段，摘要只结合六个call-skipped与控制台六xfail说明结果，不声称读取了缺失字段。

10worker与master共11份记录均configure一次、session_finish(exitstatus0)一次、unconfigure一次，最后事件顺序正确；11份trace逐个直接读取确实为空，10份native日志原字节保留并重算SHA。6条告警仍是4次urllib3/SSL选项弃用和2次Qt drag/drop API弃用，raw日志保留原文。

最后完成的worker为gw9，末段实际是Qt视觉fixture的setup/teardown：如 `test_row_paint_cost[dark]` setup3.4984s/call0.0434s/teardown3.5125s；最后 `test_info_reads_muted_only_for_rows_that_need_nothing[dark]` setup3.5509s/call0.0013s/teardown3.9005s。summary保留最后12条实际report。不能把621.91s全套时长当作用户界面性能、将fixture清理归因于绘制耗时，或据此推断未测量的CPU/字体根因；03七列cold/max失败结论仍保留。

完整命令参数仍为functional/-n10/--capture=sys/--dist loadgroup/--max-worker-restart=0/单阶段180秒/全命令1800秒；result新增的pytest_environment.PYTHONPATH明确为绝对ROOT并resolve匹配，不依赖旧链环境记忆。

H、G、timing-E与release6 collector各自前后共8份快照，完整559文件对象、17项依赖对象、HEAD全部相同，installed均匹配锁定required。compact映射独立重算为 `852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`；HEAD=`a1f89784f86aab6a3675fb69f6bad96ea1e85bfd`。这里对timing-E仅核对已完成快照来源同一性，不替代其独立逐项结果审查。

raw pytest.log共11286字节，直接重读SHA256=`1352701c57d859502dcfbc6fb6b9131f5015fa396ca341a781afa0d8976ecaa4`。H各JSONL/trace/native/result/源快照、8份来源快照及collector原始事件哈希均入summary。这里只证明H功能完成及来源同一，不提前宣称timing-F、soak或整条两轮链成功。

## release6 当前两完整轮次最终完成

root确认session71172已真实exit0，并输出`TWO_COMPLETE_BOOTSTRAP_INDEPENDENT_ROUNDS_FINISHED`。最后timing-F实际 **137 passed、1 skipped、6230 deselected／422.91s**，外层423.297秒、exit0、未超时。138项setup／teardown各一次，137个call全P、138个teardown全P；原E1／E2／E3／E4／E7在F也均setup／call／teardown通过。配置PID4392的master完整finish0／unconfigure，trace实际为空；outer PID26292单独保留，不推断二者关系。F raw `pytest.log` 2486字节，SHA256=`b7f105521bf10e0b918256137cb887693249a81ae36827fb88fdff2b5f4f267e`。

root已审读并实际执行Temp标准库最终验证器一次，exit0；本次文档更新只读取其已生成产物，没有再次运行验证器或测试。新增证据保持旧摘要不覆盖：

- `evidence/v018-timing-f-summary.json`，SHA256=`a8065fb2f854ecb17575c242e751287e45a80c71738b0ef9770c43b3cdd6e597`。
- `evidence/v018-two-current-rounds-summary.json`，SHA256=`94e05f317aa31b47a59dccae744cf65e5bc039c064f69f4259e992841e09daff`。

| 当前完整轮次 | functional实际 | timing实际 | 完整结果 |
| --- | --- | --- | --- |
| G/E | 6162P／62skip／6xf，409.22s | 137P／1skip，422.24s | 6368项，6299P／63skip／6xf／0F，全部teardown，退出完整 |
| H/F | 6162P／62skip／6xf，621.91s | 137P／1skip，422.91s | 同一6368项与结果，全部teardown，退出完整 |

最终校验以四阶段原始JSONL／result／rawlog及release6原始collector为准，不仅引用三个先前摘要：功能各6230、串行各138、交集0、并集精确6368；每项setup／teardown唯一，worker与master的nodeid／phase／outcome／duration多重集一致，全部进程finish0／unconfigure、各trace直接读取为空。六个call-skipped只在精确原known节点集与控制台六xfail同时匹配时按xfail分类，未新增豁免或虚构wasxfail字段。

四阶段及collector前后十份存档的559文件对象、17项依赖对象、HEAD／Python一致；锁文件SHA与17项required／installed匹配，compact源码映射仍`852e7f80ee1bf10faffa05854e753df5e70a1ab67c2abcdd339c91768e03bf4c`。各result显式PYTHONPATH为ROOT；World清空该环境、使用-I及bootstrap先插入ROOT的固定文件SHA，与已捕获片段及十份来源映射一致。不以live树或旧F/D的f919映射替代当前来源，原timing-D失败及原始日志截断边界保留。

当前两轮证明功能／串行验收完成，**不关闭GUI严格绘制预算、HTTP原median87.4<90、BT S2等性能限制，也不代表浸泡／构建／安装通过或发布批准**。本次只更新本记录和审计账开头来源，原78项未验证结论不变；随后停止仓库写入，由root全repo冻结后另行执行soak。
