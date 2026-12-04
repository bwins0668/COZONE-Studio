# v0.47.0 · 蓝奏家族网盘分享（抓取补强路线 P2）

日期：2026-11-19/20。前置：P1（AES-128 加密 HLS，已交付验证）。路线：P2 → P3a 夸克/UC → P5 嗅探 → P6 MSE → P3b/c/d → P7（用户已全量授权，P7 动手时单独标注）。

## 范围

蓝奏云（lanzou 家族变体域名）与蓝奏优享版（ilanzou）的**匿名分享**下载：单文件、文件夹、提取码。一个注册平台 `lanzou`（徽标「蓝」），engine 按 host 分派两套协议。不做：登录/个人盘、上传、离线下载、转存（匿名即可下载，无需临时副本）、订阅。

## 新增模块（原创实现；AGPL 参考只取协议事实）

| 文件 | 职责 |
|---|---|
| `omnigrab/engines/netdisk.py` | NetdiskResolver 统一抽象（open_session/list/download_link/cleanup）+ NetdiskFile/NetdiskLink/NetdiskSession + NetdiskHttp（限长读体、手动重定向、取消感知 pacing、任务级 cookie）+ 提取码助手（pwd_from_query/text_pwd）。P3/P4 各盘复用。 |
| `omnigrab/engines/aes_pure.py` | 纯 Python AES-128 ECB/CBC + PKCS#7（零依赖；S-box 程序化生成；仅供小参数，媒体解密仍走 FFmpeg）。测试含 FIPS-197 已知答案与 P1 独立实现互核。 |
| `omnigrab/engines/lanzou.py` | 家族 host 正则/normalize；acw_sc__v2 公开固定变换（40 元素置换+掩码 XOR，不执行页面 JS）；分享页手动跳转（≤8 跳、仅家族 host）；filemoreajax 分页（zt 状态机、频控退避、≤500 页、去重）；iframe 同源校验→ajax downprocess 取参→dom+url 拼跳转→HEAD probe（挑战每 host 一次、「验证并下载」定时确认 2s+POST、Range 0-0 补大小、64KB 上限）；下载头三件套 UA/Referer/Cookie down_ip=1。 |
| `omnigrab/engines/ilanzou.py` | getUuid 设备标识（缓存、409 拒绝）；公共参（devType=6/devVersion=125/timestamp=AES_hex）；query %3A 还原；share/list 分页（fileSize KiB、totalPage 与 <60 双停页、≤1000 页）；file/redirect 不跟随取 Location（downloadId/auth AES 加密，游客 userId=""）；下载头 UA+Referer。 |
| `omnigrab/engines/lanzou_engine.py` | Engine 契约：host 分派、URL 提取码、文件夹递归展开（深度≤12、文件≤2000）、逐文件取链交 MediaDownloader（携带 link.headers）、dry_run/max_items/取消/文案沿既有契约。 |

## 注册与输入

- `core/platforms.py`：描述符 since=47、kernel=own、匿名、并发 1、bulk=(10,20,0)、case_keys=True（分享 id 区分大小写）、颜色 (#53ac9d, #32675e)（CIEDE2000 对全部既有平台 ≥15.45，两主题对比度 ≥5.96，程序化选色验证）；域名按已知形态枚举 124 条（lanzou+单字母后缀/lansou/lanzox/lansox/ilanzou ×4 TLD），engine 内部用完整家族正则校验跳转目标；rules ilanzou 先于 lanzou；开关 V047_ON / OG_V047_OFF（关闭后链接回退「其他网站」）。
- `core/input_analysis.py`：粘贴文案「提取码：xxxx」自动关联为 ?pwd=（仅 lanzou 路由；URL 显式参数优先；行内优先、整段回退；不改变任务身份 key）。

## 契约窄声明（不改旧基线类别）

- `tests/test_contracts_v018_platforms.py`：注册表序/since 范围/case_keys 集合/手写枚举/checklist own-kernel 跳过 SDK 提取器断言/派生表 gdl-ytdl 排除/开关矩阵 +lanzou-off 用例——逐处显式 v0.47 pin（v0.44 BT 复活先例式）。
- `tests/test_v018_route_corpus.py`：v047_host 声明（lanzou-new-hosts）——语料中原本 unknown 的 lanzou 链接合法改路由，其余 2 万余条旧链接逐字段不变。
- 新增 `tests/test_v047_lanzou_platform.py`：v0.47 自己的路由语料/描述符/开关回退/netdisk 助手契约。

## 红线执行

- 不绕过授权：acw_sc__v2 是浏览器 JS 也会做的公开固定计算；滑块/验证码类页面 → NeedVerifyError 明确拒绝；ilanzou 409 访问验证 → 拒绝。DRM/付费墙不涉及。
- pytest 禁网不变：全部协议验证走 SiteServer/rewrite_transport/local_only（127.0.0.1），fixture 手写不录真实响应；WAF/AES 向量程序化构造。
- 凭据不新建存储：匿名会话 cookie（acw_sc__v2/down_ip）仅在任务 session 内存；不读用户登录态。
- AGPL-3.0：只取端点/字段/头部/流程/公开常量，原创 Python 实现。
- 不碰 scheduler/media_transport（P7 范围，届时单独标注授权原话）。

## 验证（真实计数，输出重定向读回）

- 新增五套：**114 passed**（aes_pure 18 项含 FIPS 自检与 P1 互核；lanzou 协议 30 项含请求计数/头捕获/表单字段序；ilanzou 20 项含 AES 参数解密回验；platform 契约+S6；engine 集成 12 项含真实 Emitter/MediaDownloader/落盘字节/dry-run/取消/跳过/文案/ilanzou 分派）。
- v018 平台契约 39 passed；定向回归（v018 router/engines 契约 + 路由语料 + P1 相关 183）302 passed 2 skipped（语料窄声明后复跑通过）；输入流回归 73 passed。
- ruff：全部新增/改动文件 All checks passed。
- 全套门禁：见交付报告（本文档定稿时填入）。

## 未验证 / 已知限制（诚实声明）

- **实网验收待用户真实链接**：单文件、文件夹、带提取码、ilanzou 各一。协议全部来自静态观察，错误文案/阈值/风控实网可能不同；fixture 全绿 ≠ 实网可用。
- 蓝奏文件夹按 Cloudn 语义平铺展开；嵌套子目录若实网出现，明确报不支持，不静默错下。
- ilanzou list 的 data 嵌套/顶层两种形态都兼容（实网形态未确认）；code≠200 统一 TransientError 带 msg。
- 域名枚举覆盖已知变体；全新变体域名需补列（engine 跳转校验用完整正则，不受枚举限制）。
- 直链过期自动换链属 P7；本阶段 MediaDownloader 既有重试/续传生效。

## 待用户决策

- 提交策略（工作区混有 v0.45/46 未提交内容）；ship.ps1 打包需干净 commit，打包/快捷方式/便携 ZIP 待提交决策后执行。