# v0.28.1 音乐与电子书实际可用性修复

## 当前权威状态：D已实际本地交付，恢复待后置执行

2026-11-15最终D源`daf3dd79fa96d9b58a212d80e363f2b908e3f421`、tag对象`36bd1df69b9298ec6e4d0fa29fdd062411442d24`已完成八角色接受及独立placement读回。Programs184文件，桌面双COM目标／工作目录均v0.28.1，便携严格四件。实际typed3913跨六HEAD，D114P（旧交93／新21），fresh full／lite资源32P，冻结18P＋原公网1skip。A／B／C从未分发，历史待验收文字仅是当时阶段记录，不是当前待重跑指令。

完整结果见[实际交付清单](../handoff/2026-11-15-v0281-sources/DELIVERY.md)和[回执索引](../handoff/2026-11-15-v0281-sources/post-delivery-receipts.json)。CP尚未执行，必须在后置文档提交后生成桌面`v0.28.1-完成回执.json`和`v0.28.1-独立核验回执.json`；不预测成功或自身提交hash。匹配外部回执为恢复最终权威。恢复后继续0.29—0.38，全部现行全套和正式0.38产品目标仍未完成；OWN候选见[v029-v038-candidate-ledger.json](v029-v038-candidate-ledger.json)。

## 以下为按发生顺序保留的早期阶段记录

本文是最终交付前的阶段草稿，记录截至 Root `d67531d16672f1d75eed1b45c3871341e34e6bce` 的已整合功能及已有证据。版本为 `0.28.1`；最终源码门禁、公网 Main 验收、成品构建、桌面放置和恢复尚待实际结果，不能据本文宣称交付完成。完成后须用实际清单和回执补齐文末交付栏。

## 当前授权与停止条件

用户报告音乐和电子书均无法正常配置、正常下载，要求主动全网寻找来源并在软件内配置好，默认优先无需账号，同时提供可选登录来源。不得用名称、目录、地址解析或连接检查代替实际文件。事件0151覆盖0150中暂缓账号连接的早期策略；“没有账号/API”不代表可以把工作交回用户自行寻找接口。

最新用户指令将终局目标扩大到0.38正式发布，覆盖0151及旧scope中0.28.1交付后停止的要求；详见新增事件0152。0.28.1继续作为音乐／电子书真实可用性的基础修复，完成必要验收、实际包和断点后接续0.29至0.38十轮实质改良，不以空升版本代替结果。保留模块须按需可用，真实可下载内容的右键动作在后台取得必要信息并入队，不要求用户先手工解析；补齐有用预览、整理UI并按证据清理冗余失效旧模块。最多64个独立就绪子任务并行，Root集成核验，每轮自动审计修复。每版仍须实际更新并读回桌面最新版及版本快捷方式，生成便携四件、详尽交接和恢复断点；最终0.38完整适用测试及全面审计通过后正式本地发布。BT移除继续有效，不把新右键目标解释为恢复不可用的内置BT。

不访问真实账号、已有浏览器Cookie、日常配置或用户下载记录。测试只用全新六环境变量隔离目录、受控原创夹具、新建目录中的公开文件。未安装依赖、修改系统代理、运行参考APK／外部脚本或远程推送；不绕过登录、付费、DRM、验证码及站方限额。BT下载继续移除，原35个资源搜索源保留。

旧0.28发布源码`c0cfd45d145f1b7e7e2f0952ffcd53c3886c808c`、tag及后置文档`d6e5a832c47d3e0d03a26a3c96c70f4fe066b569`保持原样。桌面在新版本实际placement前仍指向0.28.0；旧包和回执不重标为0.28.1。

## 预配置来源与实际范围

Root冷构造实际清单为音乐6条／书籍7条，其中默认启用的公开下载源6+6，诊断为空；Z-Library书目条目默认停用。该检查禁止网络及日常profile访问，只证明默认配置可构造，不等于12次文件下载或最终GUI验收。权威阶段报告为`BASE/v0281-builtin-inventory-a.json`，BASE=`C:/Users/lvgua/AppData/Local/Temp/og`。

| 类别 | 默认公开来源 | 实际支持边界 |
|---|---|---|
| 音乐 | Wikimedia Commons | 实际公开音频、版本、许可与格式 |
| 音乐 | Internet Archive | 条目实际公开原件及衍生版本，按录音分组 |
| 音乐 | Incompetech | 作者公开目录和完整MP3，保留许可／署名；不冒免费付费WAV |
| 音乐 | 哔哩哔哩 | 公开上传视频实际音轨；M4A／AAC通常有损，不冒母带或CC0 |
| 音乐 | 网易云音乐 | 官方明确公开免费、完整、非试听的曲目，不冒全部曲库／会员权益 |
| 音乐 | ccMixter | 目录实际可取得文件及许可，不只音质标签 |
| 电子书 | Gutenberg | Gutendex独立索引，Gutenberg列出镜像的RDF及实际acquisition地址 |
| 电子书 | Standard Ebooks | 完整公开HTML目录检索，修复仅最新15条的旧范围；有界检索与分页 |
| 电子书 | Internet Archive | 当前条目实际公开PDF／EPUB，损坏衍生文件仍拒绝 |
| 电子书 | 维基文库 | 中文作品检索及实际EPUB导出；不冒全书库／所有章节均已测 |
| 电子书 | OpenStax | 公开教材目录和实际PDF |
| 电子书 | 书格 | 公开古籍目录及实际PDF，尊重当前格式大小策略 |

旧来源记录、启停、明确删除和自定义配置保留；新就绪预置按容量加入，不覆盖原记录。每类上限64，重复ID、单个坏配置、旧格式迁移及诊断采用真实可恢复状态，不因一个provider构造异常阻断其余来源。诊断为固定有界安全信息；Controller在成功结果前发非致命警告，不用成功后的失败信号清空已选详情。

## 页面与来源管理修复

音乐默认最高可用并优先无损，“仅下载无损”默认False；显式True仍严格拒绝有损或试听。已解析详情在开关切换时保留并重新计算可选项，先筛选可保存候选再排名；application/ogg与常见真实格式归一。每个录音分别选择，不因一个最高值丢掉同专辑其余曲目。只有编码、采样率、声道等已知且可比较时，才在同一层使用有损码率比较，不跨编码或按FLAC压缩码率虚构音质。

电子书默认先原始文件，再EPUB／PDF；用户显式格式和手动选择优先。没有匹配格式时不跨格式兜底。该默认顺序修复Archive存在好原PDF却优先选坏衍生EPUB的实际问题，未降低文件验证标准。

来源管理分推荐来源与高级配置。推荐公开源排在前，提供“启用推荐来源”“一键检查推荐来源”“保存并应用”。检查走实际搜索、详情及候选协议，不声称已经下载完整文件。声明式JSON和OPDS有预览／草稿／保存边界，取消不落盘；缺少专有availability字段的真实公开API可在明确配置策略后使用，任意auth／preview／DRM等负面事实优先，不能靠字段名或同URL绕过。

音乐、电子书及来源管理只发固定预置ID；Main负责实际会话和队列。普通公开保存仍沿原Controller、一次PlainText确认、Scheduler和标准CLI。确认后重验页面、选择、代际、来源与设置快照；既有任务保持原保存位置和设置。未批准、过期、取消或上下文已变时不建任务。

## 可选账号来源与同一下载队列

五个固定会话为Internet Archive音乐、Wikimedia Commons、Musopen、Internet Archive电子书、用户指定Z-Library。前两类公开文件不要求账号；Musopen／Z-Library需要使用者本人连接。`z-lib.id`身份未独立确认，不称官方站点或已验证账号下载。

完整版使用独立、off-record Qt profile，Cookie不进入TaskSpec、SourceStore、参数或日志。实际文件地址只留内存，普通匿名传输仍不接受任意Cookie／Authorization。仅代码中的固定来源／文件CDN策略可用；Archive官方子域及Commons上传域明确允许，不从导入配置扩权。

浏览器下载请求先取消为候选。用户明确确认并获原Scheduler队列位置后，标准Popen／Emitter／CLI通过每次运行独立HMAC命名管道领取短期文件lease。管道与nonce只进本次child环境，普通worker清除继承键。Scheduler精确绑定attempt、spec、epoch、队列成员、运行及取消状态；Main处理worker早于ack、admit后通知失败和重复任务，重复仅释放新grant，不伤旧任务。

文件进入owned stage，依然执行格式／结构、严格无损完整解码、身份和SHA复核，再独占发布；不另起隐藏下载队列。会话使用系统网络，应用代理或无法精确实施的限速设置按真实支持状态拒绝／说明。跨域SSO、保护借阅或无实际文件的站点不能假成功。lite构建没有WebEngine，须真实显示不支持会话，公开下载仍可用。

已有实际整链报告`BASE/v028-connection-full-workflow-a/result.json`（30,406B，SHA256 `3fc88ce9427ab3c52ef6c4e1e6872873199e580954e99479e994eef070a6e86b`），原HEAD `f25b6a6f64904b5cbc1f58884afb53d056a7ed51`，3P／0skip：受控站HttpOnly登录→原生候选→Manager明确确认→实际Scheduler／标准CLI／认证管道→PDF410B；真实Commons浏览器官方CDN→同路径→FLAC587565B严格全解码；拒绝为零任务／零accept／零文件。最后Job、线程、profile、服务均清理。该报告不是production Main QMessageBox全窗口证明，也不是真实Z-Library／Musopen账号证明；新的Main整链验收仍待实际结果。

## 传输、文件验证和已修实际故障

公开Bili访客策略仅固定第一方端点及内存白名单Cookie，不使用SESSDATA等真实账号Cookie；网易云仅固定官方只读、无Cookie POST检索／详情／播放地址解析，实际文件仍沿普通媒体传输下载。继续逐跳DNS固定、数值TLS／SNI、代理边界、取消、deadline及owned-child清理。临时URL在实际任务启动／重试前按稳定provider／item／option重新解析，选项和已知音质不降级，不回退旧过期地址，不改TaskSpec.id。

聚合元数据IO空闲预算20秒、总期限25秒；普通fetch_metadata原默认3秒仍保留。聚合payload空闲预算10秒，普通抓取仍3秒。慢响应使用受控真实header/body RED→GREEN证明因果；后续缓存公网快速成功不能倒推其为超时因果证明。

PDF验证上限1GiB，EPUB仍512MiB；早期admission、响应大小、实际读取使用同一格式策略。没有实际下载688MB文件的证据，不把放宽格式上限称作其下载通过。EPUB只允许标准IDPF／Adobe字体混淆，未知加密、真实DRM、外部引用或混合情况仍拒绝，ZIP／XML预算保留。

严格无损支持FLAC、可靠线性PCM WAV及有界单音轨、独立自包含、非fragmented ALAC MP4／M4A布局。ALAC解析核对参数和sample table，native解码固定mov／alac，禁外部data reference和绝对路径，限file,pipe；原FLAC／WAV参数不变。生产发布核对完整解码及实际样本总数，AudioQuality.verified单独只表示头参数；独立PCM hash是自制夹具的测试oracle，并非下载文件的母带证明。16／24位和moov前后四个自制实际编码样本通过；FFmpeg公共参考只有1MiB、声明约46MB，是截断文件，正确拒绝，不能冒公网ALAC正例。

跨层审计实际发现`PUBLIC-SESSION-CLEANUP-01`：公开session将MediaCleanupError包装成普通传输错误，丢失cleanup_uncertain及owner，可能把部分详情当成功。测试叶`cd1ea8aaf85722fdc4b2bbea5bd870d69b2615ee`真实6F／4控制项通过；修复叶`dbc020e2dea85b4754a47c3aea55090ca062705d`仅两处按原对象重抛，保留owner／cause，不改变普通安全错误消息。组件GREEN274P；原RED、修复和独审保留，Root已通过integration ledger合并，最终Root跨层复验尚待记录。

Archive的`pandp12p2.epub`（381830B，SHA256 `347ba89e6fa69fd95f22064302e5a7756c09a11ae6df46a3273b9fd173b4f908`）确实缺必需dc:title／dc:language，原验证正确拒绝，未重包或放宽。对应原PDF实际下载通过；默认优先原件解决误选，而显式坏EPUB仍应失败。

## 12个默认公开来源的真实完整文件证据

以下为各自原HEAD的实际文件执行，全部使用新隔离目录，无真实账号。它们证明选定文件确实取得，不代表整个曲库／书库、不代表同一最终Root执行，也不能把组件计数相加为最终唯一测试数。完整原HEAD、报告SHA、文件SHA及执行范围见同阶段`public-facts-v2.json`；最终需要以生产字节／接口差异承接和新代表性Main验收绑定到发布源。

| 来源 | 已取得完整文件 | 原执行范围 |
|---|---:|---|
| Commons音乐 | FLAC 587565B，16bit／44.1kHz／双声道 | 原生产run_worker；另有旧d6 Main／CLI公开基线 |
| Archive音乐 | FLAC 3015744B，24bit／44.1kHz／双声道 | 原生产run_worker，原件校验及完整解码 |
| Incompetech | MP3 615563B，完整约15秒作品 | 原生产run_worker，587帧／15.333秒，不称独立CLI |
| Bili | M4A 2327203B，约95.318秒上传音轨 | 原生产run_worker；主CDN失败保留，实际公告备用可用 |
| 网易云 | MP3 7994558B，320kbps／199.811秒 | 原生产run_worker，官方免费非试听及publisher MD5／size |
| ccMixter | MP3 2492753B，约155.533秒 | 原生产run_worker，publisher SHA1及全解码，不称独立CLI |
| Gutenberg | EPUB 609138B，《Pride and Prejudice》 | 原provider／admission／独立生产CLI |
| Standard Ebooks | EPUB 871201B，《Sir Nigel》 | 原d6实际Main／单次受控确认／Scheduler／独立CLI |
| Archive书籍 | 原PDF 1030779B | 原provider／admission／Scheduler／独立标准CLI |
| 维基文库 | 中文EPUB 25105B，《靜夜思》 | 原生产worker；动态生成，最终不硬码此旧SHA |
| OpenStax | PDF 13076311B | 原独立生产CLI，实际文件和完成事件独立闭合 |
| 书格 | 中文PDF 56908173B，《钦定授衣广训》 | 原独立生产CLI完整文件，约123秒 |

旧`public-source-evidence-inventory.json`的12项包含额外`commons_json_public`而漏列Archive书籍，不能直接用作默认6+6清单。新事实清单排除额外适配器样例并补入实际Archive PDF，旧报告不改。OpenStax原wrapper误检查`file.op`而非`file.status`，其ok=false保留；实际CLI exit0、file.status=ok、done1及物理PDF的独立闭合另列，未重复下载来抹掉原失败。

## 青听参考研究与外部配置

本轮被动核实参考最新版青听1.4.1（发布于2026-11-14 16:45:47 UTC），未运行或安装APK。主／备用配置为2170／2174B、7条目录线路和14个回调名称，不含可直接调用的HTTP媒体接口；先前六条是旧时点事实，不覆盖新版本。

已选Kw／Kg／Mg／Tx／Wy详情分支取得元数据／歌词，媒体地址由独立解析来源提供；不能泛称所有线路如此，Bili有平台特定音频路径。Kuwo单引号对象不是严格JSON，不能eval；QS一次HTTP200正文为空，不能算可用来源。CC0检索词或作者名不等于独立许可验证。

可复核研究结论为`BASE/v0281-intake/qing-protocol-static-final-b.json`及其curated findings。只归档自写结论、摘要和限定证据ID，不归档APK、提取JS／HBC／DEX、完整REA导出或不透明原响应，不把参考研究当下载验收。

## 集成与最终验收状态

原始组件提交到Root映射为`BASE/v0281-root-integration.jsonl`；包括格式、provider、Registry、JSON／OPDS、页面、来源管理、Main、Scheduler／worker、公开session、短链刷新、ALAC及认证完整链。保留各组件具体HEAD和重叠说明，不把所有GREEN数字求和。

早期Root `141ac4d4f443684177f2bf28260fac03416fa36f`已实际运行353P／0skip，报告`BASE/v028-v0281-public-ui-core-integrated-a/result.json`（681041B，SHA256 `d39d09dee3101ecb8483754c0f82b4ffaef4179f09976e74302bd87db23568b7`）。它早于本轮Auth／Main／ALAC最终整合，不能称最终Root已通过。

最终源码runner采用清除外部继承`OMNIGRAB_COLLECTION_*`的新v2工具，保留六env隔离、源map、16个生产锁、34个已装分发、native身份及owned Job检查。最终公网Main工具使用真实TaskSpec.kind，旧错用mode的工具已撤销保留，不把其预检错误当产品故障。

| 交付门禁 | 本阶段状态／必须回填的实际内容 |
|---|---|
| 最终源码整合 | 进行中；实际HEAD、选择范围、唯一parent计数、skip／失败、原report pin |
| 默认来源保存与公网Main | 进行中；默认非strict音乐完整文件及中文EPUB正文，真实单次确认／Scheduler／标准CLI；动态SHA |
| production Main账号整链 | 待实际结果；受控登录、原Main QMessageBox、真实Manager／Scheduler／CLI、拒绝零任务和物理清理 |
| 最终UI与独审 | 进行中；默认开关、真实来源清单、小屏／缩放、Auth／ALAC跨层及所有P1闭合 |
| 资源自检 | 新connection helper待源GREEN／独审；计划原15+1，full／lite共32，尚非成品通过 |
| 正式构建 | 未执行；最终clean HEAD、full／lite实际新构建、固定锁／native／环境前后身份 |
| 受影响成品验收 | 未执行；原19启动节点、真实32资源项及新进程物理文件复验，原skip如实保留 |
| 交付接受 | 未执行；8角色摘要必须实际齐全，含新connection与public_sources，旧报告不可冒新角色 |
| 本地placement | 未执行；新Programs全文件map、ZIP全成员CRC／SHA、便携四件、双新COM目标／workdir及旧备份 |
| 证据封存 | 未执行；只新／变metadata、精选PNG，短路径≤240、脱敏审查、独立ZIP CRC／逐成员SHA与Git raw blob |
| tag与后置文档 | 未执行；产品源码tag与仅文档后置提交明确区分，交接事件追加不得覆盖历史 |
| 完整恢复断点 | 未执行；11项canonical Gitblob／全refs／managed WT／新mirror与work clone／fsck／ZIP CRC及桌面持久回执 |

最终证据目录计划为`docs/handoff/2026-11-15-v0281-sources`。新metadata采用短名映射，完整原绝对路径写入index，不复制旧0.28的2310文件，不带媒体／profile／SDK／venv。恢复clone使用`BASE/c281a/w`等短路径；旧0.28首次长路径失败保留，不重写旧报告。

当前不宣称0.28.1已完成，也不预写恢复成功。后续Root应在所有必要证据实际通过后填写最终清单、追加交接事件、更新scope及README；恢复结果以文档提交后真实生成的桌面完成回执和独立读回为准。 该里程碑实际交付后继续新授权路线，逐版保存不可变证据；最终停止点为0.38正式发布，详见后续路线草稿。现有0.28.1及更早证明不重标为未来版本通过。

## 2026-11-15 后续实际集成与扩展目标

用户最新明确将正式交付终点扩至0.38；事件0152及current-user-scope为最新范围权威，本文前述0.28.1阶段状态不表示最终停止。新功能继续按独立就绪结果并行，0.28.1基础下载修复、每版便携包／双快捷方式／交接／恢复仍先完成。

Root已逐原始OWN提交合入连接资源自检5叶及20e04挂接，只新增第16 case，原15顺序、v2受控scope及stdio ABI保留。source C真实3P／0skip，报告19382B／SHA256 905c62edddd7f522b22ace55473ae3ef7238ea6db80f9f04a60d2cef710c5eb0；正式独审18096B／SHA256 2e3f32745452c850e5d7a17056542fffad47764111ebce80a63e9da0b99cc8ef。只证明源码原生流程，32项full／lite EXE仍待新构建执行。

d675生产跨层最终窄审0确认P0／P1，报告24405B／SHA256 bbc066fd192cfc4276e14ac6f4d670743b3cf8617ee9bb472db6370c4b4fed43。helper候选另有6639B／SHA256 d6c6d52843abd15b58ca3a7fef6ecd1cce7fbffc7850d38ccf76eabf4dd7d3b2。其结论不代替最终源码或成品执行。

d675整合core A实际2428个唯一parent中2422P／6F／0skip；47个不重叠旧模块实际1438P／0skip，报告2656241B／SHA256 064eb70e985ddaea14e1a8969da3d570cd5dff82f5f71c0e9fa8a652243bb458。六个core失败已定位同一测试隔离污染：Main页面测试重导模块后仅还sys.modules，未还父包子模块属性，使后续注入指向旧对象；产品Controller／Registry及原拒绝fetch断言无须改动。唯一修复OWN21bfbba只改该Main测试并已合入，最小同序列6项5P1F→6P，selfcheck污染pair1P1F→2P，相关66项通过。全58模块将在新clean HEAD实际重跑，不能据窄GREEN把原2428结果改成通过。Root另外451P与core重叠，不相加为独立总数。

上述7个原创提交的Root映射终点为c93dafb831029b64536bacbf7819fa380fce1210，完整映射记录仍在BASE/v0281-root-integration.jsonl。两轮公网Main工具预下载失败分别是读取未初始化lazy属性和把自身git观测误计为配置触发worker；原A／B保留，真实公开下载尚须修正工具后执行，不能据配置两次保存成功提前宣称代表链通过。

## 0.28.1 基础后续门禁与实际用户反馈修复

Root79c9实际整合core B全部59个v028模块及resource guard整模块2471P／0skip／0F，报告4784527B／SHA256 31bca55a43a51dcafe153a6081cecd06c2da783a9f71b981b6ca3f30b4ede564；原6个隔离失败逐项setup／call／teardown已过。旧1438项按typed节点去重后另列，不能直接与2471相加。Main真实授权D（独立d675生产base）1P，22162B／SHA256 c39a00cc8223d02e7f5db9c31ec0b97abd6bb528853f04e19b3ef30ff0bd9ddd：No实际native accept0／terminalCancelled／零队列与文件，Yes实际普通CLI取得原创PDF410B并核SHA。Qt取消后仍可能收到已发HTTP响应，原A／B／C错误enum oracle及410B观察保留，不等同应用接受或落盘；不声称零HTTP。该新增测试4原创叶现已合入。

真实79c9原生UI在可控缺WebEngine场景发现P2：错误窗口同步隐藏，原代码只向隐藏status写提示，Main没有可见错误。原3项RED保留，最小修仅Manager异常路径向已连接的notice signal发固定安全文本并检查Qt对象仍存活；新3项及原Manager／Main共57P，报告121523B／SHA256 fd152fba4385b4190a6edccc62c42b086595cb9aee2478decb8be1f544a2f0e5。未混入未来0.33会话复用API，仍需最终Root窄回归及真实lite成品验证。

公开音乐代表C已在79c9原Main实际完成：默认非strict、来源停用保存／启用推荐保存、单PlainText确认、原Scheduler／标准CLI／实际匿名传输，网易云官方公开免费MP3完整7994558B，SHA256 2c8dd7a81eeed7577c25ef1e24ed53edaf0fb122f8c1f81a4ddbb460bebcdf75；全解码7650帧／199.810612秒与来源199.81秒相符，Job48→0。中文书籍C在确认前被工具误判大写EPUB而阻断，文件0／任务0的原RED保留；应用格式归一允许该DTO，不修改产品迎合工具，待修正工具后实际书籍代表D。

后续十轮路线见v029-v038-roadmap.md，具体版本安排会按就绪依赖调整；每轮必须有实际可验收结果，不用版本号代替功能。最终0.38的全部现行测试、真实平台覆盖、失效清理、预览、界面和正式便携交付尚未完成。

## A成品后发现的释放确认竞态

终点仍为用户最新0.38正式发布。0.28.1基础A已完成真实公开音乐／中文书籍和19／32成品检查，但未来长会话测试发现成功文件被误报中断；发布前先修共享Engine释放确认竞态，A证据完整保留，B必须重新构建与成品检查。

- 原Engine发送release后立即关闭并返回，worker done可能先让broker owner_guard失效；最小独立9834叶等待既有released ACK，最多2秒并可取消，失败仅固定释放未确认提示，不重发能力、不追加文件错误计数或掩盖原异常。
- 源码只改共享授权Engine及其测试，另合真实BaseMainbeforeclose检查；未来0.29～0.38功能没有混进本基础版。
- 每版快捷方式、便携四件、交接与实际完整恢复要求保持；未做Programs／桌面placement，当前桌面仍是已交付0.28.0。
- 原exact7c62 controlled延迟ACK严格RED报告17747B／SHA256 1d12d40ac288c90fde5ddabfbd383fd455f70ceb9c715108176f2c0f6093ca16；修后127P／0skip，报告252671B／SHA256 d6d290a5333c93a6259c56853aadc447c6d8cc29847406bd4df2fcc7254c701d，独审41b4dc25c9268bd042670fc289a11c1fa3658dbcd40f6cf3f69ffa063515d57d。
- 原Base真MainA单次1P未复现，不能称RED；ACK后同BaseMainB1P，beforeclose无retained／stage／错误提示，独审c822aeff083c802fa17ff7110f4f863502304b76e67c85a7f6362bff79db06ca。未来会话真B确有误提示，单加ACK后真C同登录两文件通过，三者范围分开，不声称当前base出现孤儿进程。
- A build7c62成功（17240B／SHA579995a106bbb245ba0ccbe67fbe0fbc0e2a1be2e372ff59dbdc357bc4ba4cfd），frozen19实际18P与原公网1skip，full／lite32P及独立物理payload复核通过；不能将这些A结果改标B。
- A真实公开代表：音乐网易云7994558B，完整解码199.810612秒；中文维基文库25101B，CRC／OPF／spine3与232汉字正文通过。聚合12字段aa6e5303bf557329e6b543c263d9f1aae17d7d7381bf2561a9f86a6eca7d649b明确music79／book7c原HEAD。
- 新Root冻结后进行受影响ACK／BaseMain／manager／resource helper实际源码回归，按typed节点去重并精确承接既有3874，不声称全部在同HEAD运行。
- 以新冻结HEAD fresh构建B full／lite，重新19／32与实体核验；8角色摘要、接受与placement必须绑定B，不用A EXE替代。
- 实际快捷方式读回、便携包、证据封存／Gitblob校验与完整恢复断点后继续0.29右键下载等已并行候选，最终0.38全现行测试／全面审计／正式交付仍未完成。

## B成品后的双查询文件实际错误与C最小修复

真实Main验证确认同一来源页的两个下载链接仅查询参数不同，旧账号来源身份只取path导致第二文件误判已有而跳过。最小修将完整选中GET定位符与format仅在RAM计算opaqueSHA，不持久原始文件URL；不猜签名参数。A／B未分发，最终C必须新构建／源码与成品验收后再交付，终点仍0.38。

- Manager仅一行身份计算及解释注释，从path+format改完整明确选中URL+format的SHA。查询可能选择不同文件，不能盲目剥离token或猜stable ID；未知签名变化可形成不同option，如实不同定位符。
- 新增组件与真实Main双query回归，保相同精确URL去重及无原始payload URL泄漏；不改变授权允许域、Cookie边界、文件校验或既有ACK修。
- 没有覆盖第一个文件；真实旧第二任务误用旧目标并skip，现两独立文件各自保存，原始RED与中间测试路径oracle纠正都保留。
- 旧exactdb922 BaseMain query A真实1F：两个标准CLI都code0/DONE，但B ok0／skip1、目标与A相同、读出A hash，报告42479B／SHA a076f983de61cd3a78083b5a79fd8a5b67e65378a901ac85780eaac92d5e8ace。
- 仅新增最小身份修后同test字节的真实B1P／0skip：两CLI各ok1／skip0、不同opaque identity／目标、两个原创410B PDF hash均正确，A stat／SHA未变、stage／retained为空、finalprofile／Job／线程回收。报告24266B／SHA 4fc08825e23f50e5bb567128f73a21228926fddbbc84d79ff4d54e1b5ba0b863。
- B轮db922构建成功；fresh full／lite32P及独立物理复核、frozen19=18P与原公网1skip全部保留，不改标C。Root db922受影响源码84P／0skip，typed累计3883跨四个实际HEAD精确去重，非全部同HEAD执行。
- C最小修已组件65P与双query原生链通过；最终Root实际运行、独审、C EXE与实体核验仍须分别记录。
- 冻结新clean C Source HEAD，实际运行query／Manager／Main／ACK与resource helper；更新typed累计与各角色透明binding，不重下未改变匿名路径的两公开文件。
- fresh C构建full／lite与19／32／新进程实体复核；8角色正式接受、noapply预检后才Programs、桌面双COM快捷方式与便携四件。
- 证据归档、详尽交接与实际完整恢复后继续0.29起已并行的直接下载／预览／UI／清理等候选；0.38全现行测试及正式发布尚未完成。

## 标题持久化的实际隐私边界与D修复

交付前限定实测确认：账号来源anchor标题本身为完整／相对带参数下载地址时，旧逻辑会把地址当title写入DTO、TaskSpec和tasks.json。全程只用虚构地址和标记，没有真实账号或公网。局部安全标题选择已修、真实持久化回归通过；A／B／C未分发，最终D重新构建验收后才更新桌面和便携包。

- Manager仅新增局部安全标题选择helper并在显式offer生成selection时调用；保普通中文友好标题和安全suggested filename，拒绝完整／编码／混入文本／已知相对query定位符及不安全filename回退，无法取得安全标题时显示固定来源文件。
- 完整选中GET定位符仍仅在RAM供浏览器重放／opaqueSHA，不改变option身份、授权允许域、MainStore、worker或schema。没有用写出secret预像来迎合独立验收器。
- README只将两段临时待交付状态换为稳定运行／校验指引，避免未交付文字永久随最终ZIP分发；详细实际交付结果仍由后置清单和外部恢复回执作准。
- 旧3bb真实Manager→原MainYes→pausedScheduler→原_save_tasks(force=True)限定RED2F／1P，报告36409B／SHA 5309a255bebdd568c00b906ca23600be8c9211f9670895cb98751b382598809a；其后无leading slash相对query又实际RED1，原件保留。没有worker／公网／真实账号。
- 最终同d481源新21项与原65项86P／0skip，报告183358B／SHA 8757ee2b8bf77521727ec85ca67b3a59cb872c89b58e85cf1ff0b779bb8d08ff；四个实际Main／真实存档case的URL／虚构query标记在DTO、Spec、tasks.json均不再出现，普通中文与安全文件名保留。
- 同head另有真实受控浏览器／原Main／两标准CLI原创PDF回归1P，报告24596B／SHA 234b9d26ccc5b7a102d0e9e586a702e5a06d5cf80a5e80dbc1ef2d4ecb85557b，两个原始410B文件正确且第一文件stat／SHA未变。独审33577B／SHA b6983ce7506da0a23f4b08920a0f29374843fa2ce93c46cbc385adb0a15d298f。
- C构建及19=18P＋原公网1skip通过；C32前15及第16helper本身通过，但旧reader还独算已废path身份而拒绝，原C不完整结果保。新reader独审仅更新opaque64全链绑定并独立拒旧path digest；不伪写C2通过或暴露随机RAM query来重算预像。
- 新Root D clean HEAD实际执行受影响标题／query／ACK／Main持久化／resource helper，typed去重新增并精确承接原C93与旧3892，不相加冒全部同head。
- fresh D完整／精简build、19／32及实体核验，8角色接受与noapply预检通过后执行真实双COM快捷方式／便携四件／详尽交接与恢复断点。
- 完成基础版后继续0.29至0.38已并行的功能集成、全部现行测试及全面审计自动修复；本事件不表示0.38产品完成。


## D最终执行、发布及后续承接

最终生产差异只涉及账号offer的局部安全标题选择，保持RAM内完整GET定位符opaque身份、ACK、授权域及普通公开路径。D真实114项通过，typed累计3913而非同HEAD3913；原6个测试隔离失败、notice、ACK、query、anchor-title隐私的RED与独审均保留。INFO正向日志断言291b2e是后置独立test-only未合入D，待后续套件维护接续。

D fresh full／lite一次构建，EXE16952213B／SHA256 fe1a658083cc571b3dfb1144309b91eb4db012aad7ed70f56a5b40e622f0848b，原19节点18P＋原公网1skip，32资源项及独立实体核验通过。连接角色实际编译单PDF与lite不支持；公开音乐／中文书籍仍按79c9／7c62真实原HEAD记录，D只做明确窄delta绑定，不冒重新公网执行或真实账号下载。

实际Programs、full ZIP／native／notes／SUMS、双新COM、旧0.28完整程序与versioned／latest备份均通过独立新进程读回。metadata含index2803件、115450126B，原证据stage2819项；证据ZIP20021786B／e1a4eb5b33239bf0a743c35b1281aed489d0c51f578d428d7a913e1453b5522c，原bytes、CRC／SHA和Gitblob核验保持，不把后置文档计入这组冻结计数。

具体权威和外部恢复路径见交付清单。此时仅本地交付与证据完成，CP必须真实执行后方可声明完整恢复。后续十轮原OWN源码、组件结果和临时报告不冒Root合入／成品／交付，refs短冻结只为--all恢复快照；解除后按依赖继续.29—.38，保留每版实际包、双COM、交接及恢复要求。
