# v0.26 并行实施接口与所有权

## 本轮最新收尾范围（覆盖下面历史v0.38范围）
用户现明确要求按审查建议多路修复并完成v0.26交付，创建最新版桌面快捷方式和可分发测试包；本轮完成v0.26即停止。完整审计回归仍适用于v0.26，v0.25免整轮是历史。先保存了全部现有未提交/未跟踪现场；本轮各修复者使用新独立worktree，源树验收期间冻结。任务与所有权以v026-finalization-plan.json及本轮代理消息为准，下面旧代理ID只作历史。

## 最新授权
用户要求原生深度整合BTSOU全部资源库规则与Clash订阅管理，左侧明确“抓取/资源搜索/下载”，右键资源直接由本软件限速下载；完成后全量审计回归自动修复，再以真实改进推进后续大轮，最高v0.38。不再沿用v0.25限定回归或停v0.26指示；旧版/失败证据保留。不碰真实账号/Cookie/日常profile、不改系统代理、不绕过平台限制、不推送。独立实施功能与接口，不复制未知许可BTSOU代码/DLL/素材。

## 公共DTO（主代理独占 resource_models.py）
`omnigrab.core.resource_models`：ApiMapping、ResourceSource、ResourceHit、SearchPage、SearchOptions、FetchResponse、Catalog、ResourceAdmission。所有功能组先读该文件，不能自行重定义或修改公共DTO。ResourceHit.key为规范化BT身份，downloadable只在存在有效hash时真；未知大小/日期保留未知；不以标题猜v1/v2别名。

## 模块合同
- resource_rules.py：`parse_catalog(text: str, api_text: str='')->Catalog`；`load_builtin_catalog()->Catalog`；`build_search_url(source, keyword, page)->str`。真实公开规则已在Temp/og/v026-btsou-public-rules-a，版本化来源/摘要必须保留，不读取config.ryx个人值。禁止导入即联网。
- resource_parsers.py：`parse_page(source: ResourceSource, text: str, page: int=1, url: str='')->SearchPage`；`parse_detail(source,text,url='')->tuple[ResourceHit,...]`，HTML/JSON真实解析，有限输入/节点/条目，未知字段诊断；不执行网页脚本。
- resource_results.py：`merge_hits(hits)->tuple[ResourceHit,...]`；`filter_hits(hits,keyword,options)->tuple[ResourceHit,...]`；正则需有界实现/单独安全执行，不能在GUI无界re；保持来源和选择身份，排序标“已加载结果”。
- resource_store.py：`ResourceStore(path=None)`惰性创建新独立DB；`save_favorites(hits)->int`、`favorites(query='')->tuple[ResourceHit,...]`、`remove_favorites(keys)->int`、`save_sources(sources)->None`、`sources()->tuple[ResourceSource,...]`、`close()`。resource_export.py `export_hits(hits,path,format='json')->int`、`import_hits(path)->tuple[ResourceHit,...]`，明确CSV公式/凭据边界。
- resource_transport.py：`fetch(url, *, stop=None, deadline=None, proxy_url=None, allowed_origins=(), allow_loopback=False)->FetchResponse`，异常 ResourceFetchError/ResourceCancelled/ResourceRateLimited（retry_after）。生产无全局socket或requests monkeypatch。实际连接DNS绑定、重定向、大小/解压/超时受控；长阻塞通过自有worker进程限界。
- gui/resource_search_controller.py：QObject，signals `changed(object)`（状态快照dict）、`page_ready(object)`（SearchPage）、`finished()`；constructor `(sources, parent=None, fetcher=None, proxy_provider=None)`；`start(keyword, options=None)`、`pause()`、`resume()`、`load_more()`、`cancel()`、`close()`；`.hits`为tuple，`.state`为str，`.sources`为tuple，`set_sources(sources)`。关闭/换词/暂停不取消已提交下载；物理槽等实际调用退出才释放。
- gui/resource_search_dialog.py：可嵌入QWidget `ResourceSearchWidget(parent=None, *, store=None, controller=None)`；signals `download_requested(object,int)`（选中ResourceHit tuple，0普通/正整数KiB限速）、`proxy_requested()`；`shutdown()`；保留详情/复制/收藏/导出/二维码/转种子入口，不碰主窗输入。右键默认“限速下载（256 KiB/s）”且可调整。
- core/proxy_subscriptions.py、proxy_store.py、proxy_secrets.py、proxy_core.py与gui/proxy_manager_dialog.py由代理组独占。入口 `ProxyManager(parent=None, core_path=None, work_dir=None)`，`endpoint`属性str|None、`start(node)`、`stop()`、`shutdown()`、`select(node)`；`ProxyManagerDialog(parent=None, manager=None)`。安全YAML/节点预览、DPAPI、明确刷新、官方固定core+许可；节点仅影响搜索，不能使用BTSOU附带RoamingHelper、不上传订阅、禁TUN/系统代理/配置穿透。
- core/resource_bt.py：元数据-only探测/转种子；core/resource_qr.py：标准QR矩阵生成；gui/resource_qr_dialog.py：显示/保存。准确能力与错误，不伪造二维码或用真实下载当metadata-only。
- gui/workspace_shell.py、mw_layout.py、main_window.py由三分区shell组独占；主代理不同时改。提供 `set_workspace('capture'|'resources'|'downloads')`，资源页惰性构造调用主代理 `self._create_resource_search_widget(parent)`；抓取/下载复用原对象，主窗输入引用/状态和退出治理不得丢失。

## 主代理独占旧文件
mw_input.py、mw_tray.py、core/settings.py、core/models.py、__main__.py、__init__.py、OmniGrab.spec/build.ps1/NOTICE、当前范围与交接文件。按真正回执接入Scheduler.admit/readmit_done/BulkQueue，限速意图保留在可选BT配置中，不能被refresh_bt_spec清掉；更严格全局/任务限额继续优先。

## 设计简案及复核
这是Windows/PySide6下载工作台，不是网页宣传页。沿用系统中文字体（Segoe UI/微软雅黑），正文9–10pt、分区标题12–14pt，数字不滥用等宽。概念色：纸白#FFFFFF、雾蓝#EDF3F8、墨蓝#16283B、航标青#127C8A、完成绿#287A56、警示琥珀#A75A18；实际实现以主题palette兼容深浅色，不全局硬编码。左侧三项稳定导航，内容区明确标题/主动作，右键动作回填真实队列状态。避免重复卡片、渐变、满屏动画；只对用户触发的切换/展开做120–160ms轻过渡，减少动画设置/离屏测试下禁用，表格批更新节流不逐行动画。

## 协作与验收
各组只改明确拥有的新文件及自己的test_v026_*模块，不提交/切分支/安装依赖/运行真实平台，修改公共合同先联系主代理。全部开发测试在导入应用前隔离USERPROFILE/HOME/APPDATA/LOCALAPPDATA/TEMP/TMP，loopback/native BT都要限定本机；不读用户Clash订阅/历史。不得同时重跑整个旧suite；分组定向通过后主代理统一全量审计回归，保原断言、期限和失败。真实28条规则解析、fixture运行、实际在线可用分别标记，不把名称按钮算整合。
