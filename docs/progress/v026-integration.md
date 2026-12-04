# v0.26 当前实施现场与后续自治范围

## 最新范围
用户要求完成BTSOU原生搜索及内置Clash订阅、左侧抓取/资源搜索/下载三区、资源右键本机限速下载，然后全量审计回归自动修复；继续有实质性能/直觉交互/易读性/动画改进，最高推进v0.38，不再沿用停0.26或排除本轮全回归。确切授权在 current-user-scope.json；v0.25原范围与失败仅作历史保留。

开发基线HEAD `5f942ddca152bf751337f3b66cc7aa009da04b94`；v0.26代码目前是未提交实施现场，不是已发行版本。旧v0.25标签/Programs/桌面包/完整断点未覆盖。真实账号/Cookie/日常profile、系统代理、远程推送均不触碰；开发测试先隔离六环境和BT loopback，不执行BTSOU原EXE/DLL。

## 已实际落地
- 公共DTO resource_models、BTSOU 28源公开规则/1个API映射及HTML/JSON解析、结果合并/过滤、独立SQLite收藏和安全导出。
- 匿名受控HTTP子worker、真实物理槽/代次/暂停分页/后台有界正则及主程序三种新worker入口；资源工作台、详情/复制/二维码/收藏/右键默认256KiB限速。
- 原MainWindow三分区shell，保原input/options/table/model等对象；MainWindow已接ResourceSearchMixin，主代理负责真实Scheduler/BulkQueue回执与保持限速意图，不消费抓取输入。
- Clash订阅/节点预览、DPAPI、严格Job代理进程与多epoch租约；官方core曾在自有Temp、loopback合成节点端到端验证，无系统代理或作者上报。
- MIT PyYAML/Nayuki vendor，原17锁/Qt环境未安装或升级。QR已有开发独立ZXing oracle（非产品依赖）验真。

## 实际结果（不是最终全项目通过）
- 主代理资源限速接收+原input flow：54P，`Temp/og/v026-primary-admission-a`。
- 首次全部新模块集成：156P/1F/1skip/29subtests，`Temp/og/v026-new-modules-a`；失败是controller新增refilter字段时读到编辑中间态的精确合同不一致，原件保留。不能改称全绿，也不能把各组计数相加当最终套件。
- 各组真实targeted：规则6P、结果存储后续11P、controller后续67P、shell10P及DPR检查、资源UI4个真实Qt主题/DPR子进程、代理已扩42P、BT/QR后续9P/0skip。均各自范围，后续仍需同源冻结集成与完整F/T。
- 二维码oracle路径 `C:/Users/lvgua/AppData/Local/Temp/og/v026-qr-oracle-unpacked-pl78mlec`，官方wheel SHA `29f98a91148171460b47a942d137ecc90c4b8097636f23cca65263a56bb025d3`；运行统一回归需显式 `OG_TEST_QR_ORACLE_DIR`，不安装进venv/产品。

## 正在补齐的实质缺口
1. 列表只有详情链接的源：controller.resolve_details与UI“读取后按原cap下载”接线、同页多磁力不自动全下、origin_keys保持逻辑选择，正跨组实现；首次真实工厂预览读到UI编辑中间态缺方法，已保存 `Temp/og/v026-workspace-preview-sRXlIFds/light`，不可删除或称从未发生。
2. 动态Web2源：独立受控渲染helper正在实现，不能用永久unsupported提示算整合完成；父__main__入口待接。
3. 公开源规则不等于在线可用。尚无28站全通声明，需要逐源离线响应/协议证据和明确阻断结果，不绕过验证/限流。
4. 限速端到端与大批回执需要真实主窗+BT loopback集成，不只看信号或设置字典。现新可选BT键resource_down_kb经refresh保留并取更严格down_kb；旧无此键任务格式不变。
5. 完整审计/回归、性能基线、full/lite编译与交付尚未完成。

## Native core来源/分发
原官方v1.19.34 EXE SHA `5a0231811a80b27477ebdee15684b41946d01afbd2114534e9a4b256125ca147` 与tag revision一致但dirty，尚不能假称tag源码精确对应。已取得119/119嵌入Go模块源码，h1全匹配。资产组随后用固定干净tag+官方Go1.26.11、CGO0/with_gvisor、纯file GOPROXY自建成功：`Temp/og/v026-rebuild-a16/mihomo-selfbuilt.exe` SHA `8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905`。root源1050文件构建前后相同，119依赖元数据吻合，未运行该自建EXE。对应源码材料正在封装；主代理与proxy owner功能复验并统一新pin之前，不擅改distribution_ready或混用两二进制。source/selfbuild/dependency锁在assets/native/mihomo/，原官方dirty事实保留。

## 当前单写所有权与智能体
- 规则/解析 `aa3945b4d847acabf`：resource_rules/resource_parsers/catalog与两test；正补详情多磁力。
- 结果/存储/导出 `a340b0cd0fed38f01`：resource_results/store/export/regex_worker与其tests；正补origin_keys CSV兼容。
- 网络/controller `a0e816ad50e4e0922`：resource_transport/fetch_worker、resource_search_controller与其tests；正补详情。
- 资源UI `a7f5006d10bf5be99`：resource_search_dialog/model/sources_dialog+UI test；正补详情意图，完成后通知preview。
- shell/预览 `af825e3cb81669fde`：workspace_shell/mw_layout/main_window及shell/preview tests，等UI冻结再跑真实工厂。
- BT/QR `af0db116d35698dcf`：resource_bt/resource_qr/qr_dialog+tests，已就绪。
- 代理 `a91a663d871c5dc4b`：proxy_*、proxy_manager_dialog+tests，正扩现代Clash/URI。
- vendor/native源码 `ab6a448d8ebecd5d2`：_vendor、assets/native、native工具与test，正封装自建材料。
- 动态浏览器 `a9f9453802ae8a673`：resource_browser/resource_browser_worker+test，新任务进行中。
- 主代理独占现有mw_input/mw_tray/input_experience、settings/models/__main__/__init__、bulk_dialog接线、公共DTO/合同、打包/NOTICE、范围和交接；新mw_resource_search/resource_admission和主接收tests。

不把旧agent名当可复用能力；恢复会话先查看实际文件/任务状态。不要多个写者同时修改一文件。当前很多targeted属于编辑中间态，正式全量前必须所有owner冻结、记录源码/依赖/节点/时限、保留所有失败。

## 管理工具
既有解释器固定 `C:/Users/lvgua/AppData/Local/Temp/og/venv-test/Scripts/python.exe`，不是PATH python。`Temp/og/v026-run-targeted.py` 是新阶段runner：新空out、六环境、保180s case时限、owned suspended+Job+真实wait/reap/close；依赖按SHA固定的v025生命周期底层而非伪填其旧合同。首次新模块有skip，后续需显式记录独立oracle环境并用-rs核真实原因。
