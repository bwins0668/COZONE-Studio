# OmniGrab v0.26 最终本地交付

生成时间：2026-11-14T18:10:24.995192+09:00

发布源码为 `2460f75c0a021d99e32b4c5c7a5ee35c4dc74e90`，本地 annotated tag 为 `v0.26.0`。最终交接是其后置文档提交；产品代码不变。

## 已完成的交付

- 运行目录：`C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.26.0`。
- 桌面测试目录：`C:\Users\lvgua\OneDrive\Desktop\OmniGrab 便携测试包\v0.26.0`，严格四件：完整版 ZIP、对应原生依赖源码 ZIP、测试说明、三项校验值。分发时四件一起保留。
- 明确最新版：`C:\Users\lvgua\OneDrive\Desktop\OmniGrab 最新版.lnk`；版本快捷方式：`C:\Users\lvgua\OneDrive\Desktop\OmniGrab v0.26.0.lnk`。
- 两个快捷方式已 COM 读回：target=`C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.26.0\OmniGrab\OmniGrab.exe`，workdir=`C:\Users\lvgua\AppData\Local\Programs\OmniGrab-v0.26.0\OmniGrab`，arguments为空；未启动日常程序。
- 完整发行八件在 `C:/Users/lvgua/AppData/Local/Temp/og/v026-delivery-2460f75-a`，最终开发断点会持久复制这八件。

## 验证与实际范围

- 新冻结完整收集8326=6997F+1329T，8259P/0F/67原始setup skip，45个typed子测试通过；无新增未知skip、call skip或xfail。F361.45秒，T1387.53秒，原180秒case/1800秒phase/restart0保持。
- 新v026为35模块（8F/27T），753个parent用例加45typed子测试通过，零skip/xfail。原TAIL80定义与两个hard-P通过；17项生产METADATA稳定。
- 原validation map830文件；它不含pyi_hooks。完整Git源码2735文件、hook+rthooks.dat独立Gitblob证明、构建整树前后比对及真实冻结浏览器检查补足该范围。
- 正式full/lite构建单次101.672秒，原Job退出0/活动进程0/句柄闭合，未安装或升级依赖。
- 正式资源18/18；原smoke17为16P+1明确network setup skip，helper80P，kernel4P/8phase，full/lite native正常退出。全量进程与原始wire/请求/输出由不同reader复读。
- 发行8件已独立检查四ZIP的CRC/SHA/路径、全部源码Gitblob、13个原生运行输入与648成员native companion。

## 重要修复

解析深度/节点/字节/期限与父级排除上下文；日期排序和未知日期稳定置后；28规则离线目录及用户自定义/删除合并；取消/关闭/模态返回后的owner和代次检查；终态pending与槽位释放；代理状态回收与Qt回调线程；实际长输出路径；三分区显式导航、字幕浮层central归属；冻结浏览器在隔离环境建立后登记Qt配置；原进程及Job生命周期。

YouTube字幕默认不下载，显式读取元数据后展示该视频实际提供的全部语言，可多选或取消，原VTT参数/源端行为已离线核验。冻结字幕诊断覆盖人工154-track对话框/选择契约；未使用真实YouTube视频或账号宣称在线下载全链通过。站点在线可用性以实际结果为准。

## 复现和断点边界

最终原件目录：`docs/handoff/2026-11-14-v026-final/release-evidence-2460f75`，806文件/131182544B，index SHA256 `7408cae090c805af6b3fbd1885c1c898b69db8fa2398b4c727f15e4727111abc`。所有原始路径不改写；多origin即使同SHA也保持其variant/PID身份。受控wire/stdin/marker是测试metadata，不含live profile、Cookie、DB、媒体或SDK payload。

主运行ZIP SHA256：`adee2b2eba5709716a2fb686aa3f8aeb5832ee4436f97003249bc461a9b33571`。
native companion：336198773B / `f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b`，仅源码/许可材料，无需解压运行；Go编译器等固定外部前提见材料说明，不声称打包完整SDK或全库可移机立即重跑。

断点权威目录：`C:\Users\lvgua\OneDrive\Desktop\OmniGrab 开发断点\v0.26.0`。本提交之后创建的 `checkpoint.json` 与 `SHA256SUMS.txt` 记录真实bundle/restore/十二文件结果；不要凭本Markdown预判未来创建成功，也不要在该JSON验证完成后重复创建或启动新版本。

v0.25整轮回归保留用户明确排除的历史；本次v0.26是新冻结源实际完整离线回归。没有读取真实账号/Cookie/日常OmniGrab配置，没有修改系统代理，没有远程push或向他人发送文件。完成最终断点后停止于v0.26。
