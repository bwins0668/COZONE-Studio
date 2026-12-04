# v0.18 功能阶段 G1 / 资料库 / 严格固定项收尾

## 实际失败与边界

- 父代理首轮 functional：6034 passed，32 failed；本组只接资料库/quote重贴/旧路由与参数pins/v012身份/Sites依赖名断言，不碰visual或MainWindow输入实现。
- 已读完整失败段：YouTube资料库下拉增加数量；quote helper只找新ID，不能看见v18复用DONE行；旧v14/v16 routes未接入已独立验证的通用URL大小写身份声明；v14 dry-run参数pin多了精准 `_DryFinish/after_video`；v012 alias把运行身份与冻结Route.key混在一起；Sites依赖清单追加IE_NAME。
- 不改 Route.key / legacy_key，不改旧MUTANTS，不用当前产品函数生成预期值。

## 执行中

- YouTube库下拉由findData('youtube')定位，准确断言`YouTube（6）`再选；quote helper接受同一TaskState对象/ID重试，同时spy真实worker_command并要求每次启动次数=链接数。四个quote变体+YouTube E1 **5 passed，16.91s**，不是旧DONE状态假通过。
- 旧v012仍检查冻结Route.key/legacy_key的旧值，只把sub_key/_url_key的generic URL身份交给独立参考urlsplit规则；不改GOLDEN或Route实现。
- identity谓词只更新旧记录中已经存在的url_key/sub_key，不给v16探针虚增缺失字段；其余route/key/legacy/section等必须原样。
- v14 historical probe在完整corpus会有cached Sites拒绝：只接受unknown→unknown，旧`不是支持的平台链接`精确变为`其他网站的这个链接暂不支持订阅`，加已有generic身份变化，其余字段不许变。新增真实双解释器全corpus正例及key/legacy/拒绝文案反例。
- dry-run实际观测不只新PP：旧v13 `skip_download=True`没有simulate，候选增加`simulate=True`与唯一`['_DryFinish','after_video']`。新谓词只准这个skip-download模式（case须同名、其余全部参数不变），正常下载不能通过；针对trim_file_name=119、simulate=False和PP错阶段均有负例。
- 部分case叫everything但实际skip_download=True，所以按真实参数界定，不靠case名字猜运行模式。
- Sites依赖断言只追加真实所用IE_NAME，并精确验证category/subcategory；继续检查缺名与“没有进入内核更新TABLES”。
- helper另修两个独立声明漏项：bare archive旁的原generic整行链接不得丢；archive后粘连另一http链接必须保留独立，不能把它一起包进archive。源文本哨兵按canonical SHA区分，reference splitter处理其余文本；不调用候选extract_urls当oracle。
- 第一轮核心组合 **148 passed**（仅余历史v14的两项），随后修准完整差异后相关historical pins/独立正反例 **5 passed，11.69s**。
- 本组十文件完整定向：**263 passed，98.44s**。包含旧v14/v16 pins所有原MUTANTS、新37项、独立新增3项、v012全表、Sites依赖名契约、完整library e2e及YouTube E1。
- 独立dry-run正例又加“旧矩阵每个skip_download=True行必须具备新hook”的强制检查，不能候选整体退回旧行为后靠零差异过关；不改变兼容pin的其它正常行要求。
- 本轮没有任何产品代码修改；Route.key/legacy_key/GOLDEN表、旧MUTANTS保持冻结。现有Ruff和本组新文件严格E/F/W/B@120均通过，diff --check无错误。
