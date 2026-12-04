# OmniGrab 平台引擎审计报告（v0.5.0 @ 2cbd5b0）

> 只读代码审计，日期 2026‑11‑01。范围：`omnigrab/engines/*.py`、`core/router.py`、`core/models.py`、`core/scheduler.py`（错误分类/重试关键字）、`core/worker.py`。
> 环境：gallery-dl 1.32.18、yt-dlp 2026.10.26、Python 3.12.10；审计机器时区 UTC+9（用于验证日期前缀的时区问题）。
> 实时请求：仅 1 次 yt-dlp 元数据请求（B 站 BV1xx411c7mD，不下载）+ 1 次离线 `strftime_or_none` 验证；其余全部为代码阅读与离线脚本。

---

## 0. 结论速览（Top‑10，按严重度与影响范围排序）

| # | 级别 | 问题 | 位置 |
|---|------|------|------|
| 1 | **high** | B 站日期前缀/日期过滤用**机器本地时区**（`time.localtime`），而文件名 `%(upload_date)s` 与 `_generic` 的 yt-dlp `daterange` 用 **UTC**：同一 BV 的封面与视频日期前缀可能差一天；`--from/--to` 在 space 列表与 list/番剧链接含义不同；北京时间 00:00–08:00 发布的视频全部"错日" | `bilibili_engine.py:355-359` vs `:41`、`:836`；`ytdl_runner.py:204` |
| 2 | **high** | 限流/截断被静默吞掉 + 增量停止 ⇒ **永久漏洞**：微博 `_api` 不看 HTTP 状态/429，瀑布流/图片墙失败只打 debug 日志、任务仍"完成"；IG 中途 `RateLimited` 的提示让用户"稍后重跑会继续"，但勾了「只补新内容」后重跑会在前 N 条已存在处停下，永远补不到缺口 | `weibo_engine.py:134-149, 463-498`；`instagram_engine.py:164-168`；`base.py:624-649` |
| 3 | **high** | 增量停止语义不一致：原生引擎按**作品**计数（`ExistingStreak`），gallery-dl 引擎（X、TikTok、IG‑Cookie）用 `skip: abort:N` 按**文件**计数。默认 N=10：一条 10 图 TikTok 图集或 3 条 4 图推文就触发停止 | `gdl_runner.py:157`；`gallery_dl/job.py:680-682` |
| 4 | **high** | IG Cookie 模式（`_run_gdl`）**静默忽略** `captions` 与 `date_from/date_to`（未传 `caption=` / `date_field=`） | `instagram_engine.py:303-334` |
| 5 | **medium** | 错误文案与调度器关键字错配：TikTok 通用失败文案含"账号不存在"⇒ 任何失败都被判永久、不重试、不触发平台改版检测；IG `LookupError` 文案同样；B 站"风控"、抖音空响应不被识别为限流；IG 429 → `NeedLogin` ⇒ 状态 NEED_LOGIN，既不重试也不触发平台冷却 | `tiktok_engine.py:96`；`instagram_engine.py:112,123-127`；`scheduler.py:59-61,492-510` |
| 6 | **medium** | IG/Threads 的 DASH 视频路径（`_dash_job`/`_fetch`）绕过 `MediaDownloader`：无限速、无断点、无分段、无镜像；两处 ~70 行近乎逐字重复 | `instagram_engine.py:227-300`；`threads_engine.py:103-160` |
| 7 | **medium** | 单个异常作品会中止整个主页：IG/Threads/微博/抖音的列表循环没有 per‑post `try/except`；多处无保护深层索引（`ig_api.py:75,129`、`weibo_engine.py:475`）；B 站 `wbi_key` 的 `KeyError` 在 `get()` 的 `try` 之外，直接炸出 | `instagram_engine.py:142-161`；`threads_engine.py:222-264`；`weibo_engine.py:409-427`；`douyin_engine.py:336-365`；`bilibili_engine.py:119-126,165` |
| 8 | **medium** | 重试叠加（retry storm）：B 站 `BiliApi.get` 3–5 次 × yt-dlp `retries 5`/`extractor_retries 3` × `YtdlRunner.download` 2 次 × 直连失败→yt-dlp 再来一遍 × 调度器自动重试；IG `graphql` 在 worker 内阻塞 30+90 s 后才抛 | `bilibili_engine.py:153-188,628-641`；`ytdl_runner.py:259-284`；`ig_api.py:221` |
| 9 | **medium** | 日期语义分裂：日期前缀时区 UTC（IG/Threads/X/TikTok）/ 北京（微博）/ 机器本地（B 站、抖音）；"置顶"启发式 5 种实现（前 3 条、`is_pinned_to_profile`、`is_top`、gallery-dl `pinned`/`isPinnedItem`、`OLDER_STREAK=3`）；应收敛为 base 的 `DateGate` | 见 §1.2 |
| 10 | **medium** | 抖音把低清晰度 gear 当"镜像"追加，慢节点切换会静默降质（base 以"文件大小不同"重新下载低清版）；文案在未排任何媒体时也写；文案 `平台:` 字段 7 个引擎 5 种写法；`_Done` 标记与 `core/library.py` 双份真相；死代码 `YtdlRunner.extract`、`register_webid`、`include_reposts` | `douyin_engine.py:80-107,457-464`；`base.py:367-371`；`bilibili_engine.py:362-404` |

---

## 1. 语义一致性

### 1.1 一致性矩阵

✅ 符合统一语义 ⚠️ 部分/有差异 ❌ 缺失或错误

| 引擎 / 路径 | 增量停止 | 日期范围 | 文案 .txt | max_items | 命名 `日期_ID_序号` / 作者目录 | NeedLogin 判定 | 镜像&分段 | 限速 | 代理 |
|---|---|---|---|---|---|---|---|---|---|
| **IG 匿名** | ✅ 按作品 | ✅ UTC；前 3 条当置顶 | ✅ 无 extra | ⚠️ 无媒体/被过滤的作品也计数（`posts += 1`） | ✅；embed 兜底为 `_embed/{code}_{n}` ❌ 无日期 | ⚠️ 429/重定向登录页 → NeedLogin（应为限流） | ⚠️ 图片/普通 mp4 走 MediaDownloader；DASH 走私有 `_fetch` ❌ | ⚠️ DASH 路径不限速 | ✅ |
| **IG Cookie (gallery-dl)** | ⚠️ `abort:N` 按**文件** | ❌ 未传 `date_field` → 日期被忽略 | ❌ 未传 `caption` | ✅ `post-range` | ✅ `{post_date}_{post_shortcode}_{num}`；快拍用 `{date}_{media_id}` | ✅ `status&16`/LOGIN_HINTS | ❌ gallery-dl 自带下载器 | ✅ `downloader.rate` | ✅ |
| **Threads** | ✅ 按作品 | ✅ UTC；`is_pinned_to_profile` 或前 3 条 | ✅ 转发标记 | ✅ 仅含媒体作品 | ✅ `_repost` 后缀 | ⚠️ 429 被 `ApiError` 吞成 warn，不上报 | ⚠️ 同 IG（DASH 绕过） | ⚠️ DASH 不限速 | ✅ |
| **X gallery-dl（主路径）** | ⚠️ 按文件 | ✅ UTC；`pinned` 键 | ✅ 含点赞/转发 | ✅ | ✅ `{date}_{tweet_id}_{num}` | ✅ | ❌ gallery-dl 下载器 | ✅ | ✅ |
| **X 原生（单推/ syndication 兜底）** | ❌ 无 | ⚠️ 仅 syndication 时间线有 | ⚠️ 无 extra（与 gdl 文案字段不同）；`平台: x` | ⚠️ 仅 syndication | ✅ | ✅ | ✅ MediaDownloader | ✅ | ✅（fxtwitter/vxtwitter 第三方也经代理） |
| **微博** | ✅ 按作品 | ✅ **北京时间**；前 3 条当置顶 | ✅ 转发原文 | ✅ 仅含媒体作品 | ✅ `_rt`/`_live` | ⚠️ 任何 `_show` 失败 → None → 匿名时 NeedLogin；限流无识别 | ✅ | ✅ | ✅ |
| **B 站 直连（space/合集/收藏夹/单视频）** | ⚠️ 用 `.og_done.txt` 标记，按视频 | ⚠️ **机器本地时区**；`OLDER_STREAK=3` 连续更早才停 | ✅ 标签/时长 | ✅（多 P 时 max 被复用为 P 数） | ⚠️ `%(upload_date)s_%(id)s_%(title).60B`（**UTC**，含标题） | ✅ 连续 5 个需登录才抛 | ✅ 分段+backupUrl 镜像 | ✅ | ✅ |
| **B 站 yt-dlp 兜底 / `_generic`** | ❌ 无（仅 yt-dlp overwrites=False 逐文件跳过） | ⚠️ yt-dlp `daterange`（UTC） | ✅ caption_hook | ✅ playlistend | ⚠️ 同上 | ✅ `_raise_for` | ❌ yt-dlp 下载器（有 http_chunk_size） | ✅ `ratelimit` | ✅ |
| **抖音** | ✅ 按作品 | ⚠️ **机器本地时区**（naive `fromtimestamp`）；`is_top` 或前 3 条；合集只过滤不停止 | ⚠️ 未排媒体也写；`平台: douyin` | ✅ n_works | ✅ `_1.mp4`/`_n_live.mp4`；目录=昵称（易变） | ✅ | ✅ 但"镜像"含低清 gear → 降质 | ✅ | ✅（DyClient/浏览器/CDN 三处都设） |
| **TikTok (gallery-dl)** | ⚠️ 按文件（图集易误触） | ✅ UTC；`isPinnedItem` | ✅ 含音乐/点赞 | ✅ `tiktok-range` + `post-range` | ⚠️ `{date}_{id}[_NN]_{title}`：带标题、单文件无 `_1`、两位序号 | ⚠️ 非 16 的非零 status 文案含"不存在" | ❌ gallery-dl 下载器 | ✅ | ✅ |

### 1.2 具体分歧

**(a) 增量停止计数单位**（high，#3）
- 原生引擎：`ExistingStreak.update(n_files, n_existing)`（`base.py:640-649`）以**作品**为单位，且"全部文件都存在"才算一次。
- gallery-dl 引擎：`config.set(("extractor",), "skip", f"abort:{N}")`（`gdl_runner.py:157`）。gallery-dl `handle_skip` 对**每个文件**累加 `_skipcnt`（`job.py:680-682`）。设置默认 `stop_on_existing=10`（`settings.py:82`）：TikTok 一条 ≥10 图的图集（图片+音频各 1 文件）就 abort；X 3 条 4 图推文即停。
- B 站：既不走 `ExistingStreak` 也不走 gallery-dl，用 `_Done`（`bilibili_engine.py:553-570`）按视频计数，但只认 `.og_done.txt` 里登记过的 BV；磁盘有文件但没登记（旧版本下载、手动复制）会打断 streak → 全量重扫（逐文件 skip，不丢数据但慢）。
- X 原生 syndication 兜底、B 站 `_generic`：无增量。
- **修复**：给 `run_gallery_dl` 加一个按 `post`（kwdict 的 tweet_id/id）去重的 skip 计数器（`handle_skip` hook 记录 `(post_key)`，连续 N 个"整帖全 skip"时抛 `StopExtraction`），不要用 `abort:N`。

**(b) 日期前缀时区 & 日期过滤含义**（high #1，medium #9）

| 引擎 | 日期前缀时区 | 来源 |
|---|---|---|
| IG / Threads | UTC | `instagram_engine.py:54-58`、`threads_engine.py:31-35` |
| X | UTC | `x_engine.py:100-119`；gallery-dl `date` 亦 UTC |
| TikTok | UTC | gallery-dl `{date:%Y%m%d}` |
| 微博 | 北京（`created_at` 自带 +0800） | `weibo_engine.py:65-73` |
| B 站（列表/封面/过滤） | **机器本地** `time.localtime` | `bilibili_engine.py:355-359` |
| B 站（文件名/`_generic` 过滤） | **UTC**（yt-dlp `strftime_or_none` → `compat_datetime_from_timestamp` UTC，已离线验证：ts=1761757200 → `20251029`，北京为 10‑30） | `bilibili_engine.py:41`、`ytdl_runner.py:139-141,204` |
| 抖音 | **机器本地** naive `datetime.fromtimestamp` | `douyin_engine.py:123-127` |

  后果：B 站同一 BV 的封面（`_covers`，`bilibili_engine.py:539`）和视频文件日期前缀可能不同；`_select` 用本地日过滤、`_announce` 用 UTC 日再过滤一遍（`ytdl_runner.py:204`，只在 `_generic` 开启）；用户按"北京时间"填 `--from 20261030` 时，space 列表（UTC+8 机器）正确、但 list/番剧链接按 UTC 过滤会多/少一天。审计机器 UTC+9 上，B 站与抖音前缀既不是 UTC 也不是北京。
  **修复**：base 提供 `ymd(ts, tz)`，每个平台固定一个时区（建议中文平台=Asia/Shanghai，海外平台=UTC），B 站 outtmpl 改用自定义字段（在 `info_hook` 里写入 `info["og_date"]`，outtmpl `%(og_date)s_…`），`_generic` 的 `DateRange` 用同一时区换算。

**(c) 置顶/newest‑first 停止启发式**（medium #9）
- IG：`seen <= 3`（`instagram_engine.py:147`）；Threads：`is_pinned_to_profile or len(seen) <= 3`（`:240-242`）；微博：`seen <= 3`（`:416`）；抖音：`is_top or seen <= 3`（`:439`）；X：gallery-dl `locals().get('pinned')`（`x_engine.py:42`，已核实 twitter.py:577 只在置顶时设键）；TikTok：`isPinnedItem`；B 站：`OLDER_STREAK=3` 连续更早（`bilibili_engine.py:45,479`）。
- Threads 的 `len(seen) <= 3` 以**去重后的帖子**计，而 IG/微博以列表位置计（含被 reels/日期过滤掉的）——语义微异。
- **修复**：base 增加 `class DateGate(options, pinned_slots=3)`，`check(day, is_pinned=False) -> 0/1/-1`，统一日志文案。

**(d) max_items 计数**
- IG：`posts += 1` 在 `_queue_post` 后无条件执行（`:155`）→ 关闭图片时纯图帖也占配额；Threads/微博只对 `n_files>0` 计数；抖音 `n_works` 对所有排队作品计数（包括 0 文件）；B 站单视频把 `max_items` 当"前 N P"（`:735,749-750`）——同一选项两种含义。
- **修复**：统一为"排入 ≥1 个文件的作品"。

**(e) 文案字段/触发**
- `平台:` 字段：`Instagram`、`Threads`、`微博`、`x`（spec.platform）、`bilibili`、`douyin`、`tiktok`。应统一用 `PLATFORM_LABELS`。
- X gallery-dl 文案有 `点赞/转发` extra，X 原生无；author 格式一致。
- 抖音在 `_queue` 开头写文案（`douyin_engine.py:457-464`），即便 `images/videos` 都关、或作品无可用地址也会落 .txt（其他引擎都在 `n_files>0` 后写）。
- IG Cookie 模式完全无文案（#4）。
- 微博长文二次 `statuses/show` 取全文（`:287-297`）——每条长文多 1 次请求，且 `_full_text` 对转发原文再取一次：文案开启时请求数可翻倍，受 `sleep` 管控（`_show` 不 sleep）❗ 建议在 `_show` 后统一 `time.sleep(self.sleep)`。

**(f) 命名 / 作者目录**
- IG embed 兜底：`_embed/{code}_{n}.ext`（`instagram_engine.py:105-107`）无日期、目录错；库索引 `parse_stem` 会把 `code` 当日期槽失败。
- TikTok：`{date}_{id}{num:?_//>02}_{title}`，单文件无序号、多文件两位序号、带标题（`tiktok_engine.py:23`）；B 站带标题。其他引擎都是 `日期_ID_序号`。库索引能容忍（`library.py:61-74`），但"跨来源跳过已存在"（X 原生 vs gdl 一致 ✅）在 TikTok/B 站之外不成立。
- 作者目录用**显示名**：抖音昵称、微博昵称、B 站 UP 名、IG/Threads/X 用户名。昵称类改名后会生成新目录 → 重复下载 + 增量失效。建议目录名 `昵称_稳定ID` 或在目录内写 `.og_author.json` 以便改名时迁移。

---

## 2. 错误分类

### 2.1 与调度器关键字的匹配（离线脚本实测）

`scheduler.py:59` `_NO_RETRY = ("不存在","找不到","无法识别","已删除","没有可下载","没有找到","无法从链接")`；`:61` `_RATE_LIMIT = ("429","too many requests","rate limit","限流","频繁")`。

| 引擎文案 | permanent? | rate‑limited? | 评价 |
|---|---|---|---|
| TikTok `下载失败：未获取到任何文件（…账号不存在…）`（`tiktok_engine.py:96`） | **True** | False | ❌ 网络/风控失败也被判永久（#5） |
| IG `找不到 Instagram 用户 @x（…可能是匿名访问被暂时限制…）`（`:123`） | **True** | False | ❌ 文案自己承认可能是限流 |
| B 站 `B站风控拦截了投稿列表请求（HTTP 412）`（`:775`） | False | **False** | ⚠️ 应按限流冷却，现在只走普通 20 s 退避 |
| IG `Instagram 暂时限制了匿名访问（HTTP 429）` | False | True | ⚠️ 但以 `NeedLogin` 抛出 → 状态 NEED_LOGIN，`_finish` 只对 FAILED 算 `rate_limited`（`scheduler.py:510`）→ 无冷却、无重试 |
| Threads `ApiError: HTTP 429 请求过于频繁` | – | True | ⚠️ 在 `_profile` 内被 catch 成 warn（`threads_engine.py:275-290`），任务"完成" |
| 抖音 `抖音接口请求失败: HTTP 403` / 空响应 | False | False | ⚠️ 空响应=风控，但无关键字 |
| 抖音 `无法获取作品 123: 作品不存在、已删除或仅作者可见` | True | False | ✅ |

**修复**：(1) 引擎抛专用异常（`NotFound`, `RateLimited`, `Temporary`）而不是靠文案关键字，worker 把类型映射为事件字段 `{"t":"error","kind":"not_found|rate_limited|…"}`，调度器按字段判定；(2) 过渡期至少把 TikTok/IG 的提示语里的"不存在"改写（如"账号可能不存在"→ 不含关键字）并给 B 站风控/抖音空响应文案加"限流"。

### 2.2 NeedLogin 可靠性

- **过度映射为需要登录**：IG 429/重定向（`instagram_engine.py:112,126,168`）、微博任何 `statuses/show` 失败（`:337`）、微博匿名零结果（`:440`）、X 任何匿名失败（`:228`）、Threads 分页接口零结果（`:202`）。用户看到"需要登录"但真因是限流/不存在/网络。
- **过宽的正则**：`gdl_runner.py:40-45` `LOGIN_HINTS` 含裸词 `cookies`、`log in`；`ytdl_runner.py:28-30` `LOGIN_RE` 含 `account`、`private`、`会员`。任何含这些词的 WARNING（如 gallery-dl 建议"use cookies"）+ 零下载 ⇒ NeedLogin（`gdl_runner.py:272`）。X 主页在日期范围内无媒体 + 任一 cookies 提示 = 误报需登录（`x_engine.py:316-323` 虽先判断 `_gdl` 返回 False，但 `run_gallery_dl` 已在内部 raise）。
- **B 站**：`_download_items` 要连续 5 个 `login_problem` 且全程零文件才抛（`:582`），其余只记 fail —— 合理。`_raise_for` 正则 `login|登录|仅限|charge|付费`（`:844`）合理。
- 抖音：`CaptchaRequired → NeedLogin`（`:421`）语义可接受（需要人工浏览器）。

### 2.3 吞异常 / bare except

- 无 `except:` 裸句（grep 确认）；但 `except Exception` 后仅 `em.log(..., "debug")` 的"静默降级"很多：微博 `_iter_waterfall/_iter_imagewall` 接口失败只 debug（`:473,489`）→ 列表被截断，任务显示"完成"；微博 `_visitor` 失败只 warn 然后继续（`:131`）；`th_api.Client.cached_doc/_store_doc` 吞所有异常（可接受）。
- `ig_api.py:380` `except Exception: pass` 吞掉 `web_profile_info` 的 JSON/网络错误后直接判 `RateLimited("无法获取用户 ID")`。
- `gdl_runner._EmitterLogHandler.emit` `except Exception: return`（`:57-59`）可接受。

---

## 3. 对平台响应变化的鲁棒性

| 位置 | 问题 | 触发 | 修复 |
|---|---|---|---|
| `ig_api.py:75,80,129` | `max(cands,...)["url"]`、`cands[0]["url"]`、`versions[0]["url"]` 无 `.get` | 候选缺 url | 过滤 `c.get("url")` 后再取（th_api 已这样做） |
| `ig_api.py:64,139(th_api)` | `_ALPHABET.index(ch)` 对非法字符抛 `ValueError: substring not found` | IG `/share/reel/<随机码>/` 被 router 当 shortcode（见 §3.1） | 校验字符集，抛 `ValueError("无法识别…")` |
| `ig_api.py:33-36`, `th_api.py:32-36` | 硬编码 doc_id | 必然腐烂 | ✅ 两者都有 JS bundle 再发现；IG 的 `_discover_doc_ids` 最多拉 700 个 JS（`:290`）无并发、无缓存（Threads 有 8 线程 + temp 缓存）；建议共用并缓存到 `app_dir` 而非 `tempfile.gettempdir()` |
| `instagram_engine.py:142-161`, `threads_engine.py:222-264`, `weibo_engine.py:409-427`, `douyin_engine.py:336-365` | 列表循环无 per‑post try/except | 任一作品结构异常（`KeyError/TypeError`）整任务失败 | 包一层 `try: … except Exception as e: em.warn(f"跳过 {id}: {e}")` |
| `weibo_engine.py:475` | `int(st.get("mid") or st.get("id"))` 两者缺失 → `TypeError` 中止 heap 合并 | 瀑布流返回广告/直播卡片 | 跳过无 mid 项 |
| `weibo_engine.py:125` | JSONP 以 `index("(")`/`rindex(")")` 切 | 返回 HTML 错误页 | 已 catch，但随后匿名请求必败且只 warn（见 #2） |
| `weibo_engine.py:134-149` | `_api` 不检查 `status_code`（除非 JSON 失败）；414/403/418 等限流无识别 | 微博限流 | `r.status_code in (403,414,418,429)` 或 `d.get("ok")==0 and "频繁" in msg` → `raise RateLimited` |
| `bilibili_engine.py:119-126` + `:165` | `j["data"]["wbi_img"]` 无保护，且 `self.sign(p)` 在 `try` 外 → `KeyError` 直接冒泡为 `KeyError: 'data'` | nav 接口风控/改版 | 把 sign 移入 try，或 `wbi_key` 自己 catch 并抛 `RiskControl` |
| `bilibili_engine.py:109,46-49,142-144,207,213` | hmac 密钥 `XgwSnGZ1p`、`MIXIN` 表、固定 GPU 指纹字串、`web_location 333.1387`、`attribute == 156`（隐藏合集魔数） | B 站更新 | 文档化 + 单测；指纹字串随机化/多套 |
| `bilibili_engine.py:304` | 收藏夹失效判断 `title == "已失效视频"` 字串匹配 | 文案变化 | 以 `attr` 位为主 |
| `dy_sign.py:158-170` 与 `:714-730` | `version_code 290100 / update_version_code 170400 / version_name 29.1.0` 等硬编码，**两份重复** | 抖音 Web 版本升级 | 单一常量；或从首页 `RENDER_DATA` 读取 |
| `dy_sign.py:72,408-424,426-440` | 依赖中文 UI 文本 `登录后查看更多作品`/`暂时没有更多`、CSS `[id^="login-full-panel"]`、`验证码` 标题 | 抖音改文案/改 DOM | 多模式匹配 + 以网络层信号（has_more、空页）为主 |
| `dy_abogus.py` | 纯 Python 复现 a_bogus/SM3/RC4 | 算法更新 | 保留浏览器兜底 ✅（已有） |
| `x_engine.py:70-72` | syndication token 算法硬编码 | X 更改 | 有 fxtwitter/vxtwitter/gallery-dl 四级兜底 ✅ |
| `x_engine.py:252-299` | 依赖第三方 `api.fxtwitter.com`/`api.vxtwitter.com` | 隐私：把用户要下载的推文 ID 发给第三方（UA 自报 `OmniGrab/1.0`） | 设置项允许关闭第三方源 |
| `gdl_runner.py:212-214` | `self.current.rsplit("\\", 1)` 只认 Windows 分隔符 | 非 Windows/正斜杠路径 | `os.path.basename` |
| `th_api.py:72-83` | `preloader` 用 `rfind('{"actorID"')` 定位 JSON | 字段顺序变化 | 退化为 `sjs_blobs` walk 查 `queryName` |
| `weibo_engine.py:210-242` | `page_info.type in ("video","11","5")` 魔数 | — | 注释说明 |

### 3.1 router 边角（离线验证）
- `instagram.com/share/reel/_abc123/` → `SINGLE ident=_abc123`（`router.py:72-73`）：share 码不是 shortcode，应归为 `SHORT` 并 `resolve_short`；`instagram.com/share/p/abc/` 同理。
- `space.bilibili.com/123/dynamic` → PROFILE（下载的是投稿而非动态）——应提示。
- `douyin.com/user/self` → PROFILE "self" → 引擎才报错，router 可直接判 UNKNOWN。
- `weibo.com/ttarticle/p/show?id=` → UNKNOWN（文章不支持，见 §4）。
- 其余（x.com/i/web/status、threads /t/、weibo /tv/show、b23.tv、v.douyin.com、tiktok /t/）✅。

---

## 4. 媒体质量与完整性

| 平台 | 做得对 | 缺口 |
|---|---|---|
| IG | 图片取 w×h 最大候选；视频 DASH 最高 + 音轨 ffmpeg 合并，无 ffmpeg 退 progressive；轮播内视频 ✅（`media_items`） | embed 兜底无视频；`has_audio=False` 判断依赖字段存在（`ig_api.py:134`） |
| Threads | DASH > 720p progressive 时才合并 ✅；转发/引用策略清晰 | `include_reposts` 读自 `spec.options`（`threads_engine.py:210`），但 `TaskOptions` 没有该字段、GUI/CLI 都不设 → **永远 False，死选项** |
| X | 图片 `name=orig` ✅；视频按 bitrate 最高、过滤 m3u8 ✅；GIF 作为 mp4 ✅；gallery-dl `size: orig…` ✅ | 引用推文媒体不下（gallery-dl `quoted` 默认 False）；原生路径不处理 `card`（投票/链接卡片）——可接受 |
| 微博 | `largest` 原图 ✅；Live Photo `_live.mov` ✅；视频 `quality_index` 最高且排除 m3u8 ✅；混合媒体 `mix_media_info` ✅；>9 图补拉 `statuses/show` ✅ | **文章（头条/ttarticle）不支持**；`page_info` 非视频卡片（文章、投票）直接忽略；多次转发同一原创会重复下载（`_rt` 以转发 mid 命名）—可按原创 mid 去重 |
| B 站 | 匿名 1080P、H.264 优先 ✅；多 P ✅；`backupUrl` 镜像 ✅；仅图片模式下载封面 ✅；充电/大会员：单视频 fail 不影响其余，连续 5 个才 NeedLogin ✅；`premium member` 提示降级 ✅ | 直连下载完全依赖 yt-dlp 选格式；`format_sort ["res","vcodec:h264","fps"]` 下 1080P60（需大会员）自然不可见 ✅；收藏夹的"已失效视频"跳过 ✅ |
| 抖音 | `/play/?ratio=1080p` 无水印 ✅；图文 + 实况（`images[].video`）✅；bit_rate 按 w×h/h264 排序 ✅ | **降质风险**：`best_video_urls` 把所有 gear（含 540p）接到同一文件的 URL 列表（`douyin_engine.py:93-96`）；`MediaDownloader` 慢节点切换到下一 URL 时发现大小不同 → `state["expected"]=None` 重新下载（`base.py:367-371`），最终文件是低清版且无提示。应只把**同一 gear 的 url_list** 当镜像，低 gear 放到独立 fallback 层并在使用时 `em.warn` |
| TikTok | gallery-dl 图集 + 背景音乐 ✅；无水印 `bitrateInfo` ✅ | `audio: bool(o.images)`（`tiktok_engine.py:64`）：关闭图片就没有音乐，开视频关图片时图集音乐也丢；语义应独立 |

---

## 5. 限流与礼貌性

- `options.sleep` 全部引擎都用到 ✅：IG `pause(max(sleep,2))`、Threads `max(sleep,1)`、微博 `sleep or 1.0`、B 站每请求 `sleep` + 翻页 1–2 s + 每视频 0.8–1.8 s、抖音 `max(sleep,1)`、gallery-dl `sleep-request`、yt-dlp `sleep_interval_requests`。但微博 `_show`（文案全文/>9 图/图片墙展开）与 `_iter_anonymous` 的 `min(sleep,0.5)`（`:515`）比主循环更激进；B 站 `_covers`/`_season/_series/_favlist` 固定 0.8 s 不读 `sleep`（`:261,284,313`）。
- **平台并发假设**：`settings.limits` 按平台限制同时任务数，但每个任务是独立进程，引擎间无共享限速器/令牌桶：IG 两个任务各自 `pause(2)`，对站点是 2× 频率；抖音有共享签名服务 ✅（唯一有跨任务协调的平台）。
- **重试叠加**（#8）：
  - B 站：`BiliApi.get` 3–5 次（`:158`）→ `yr.download` 内 yt-dlp `retries 5 / fragment 5 / extractor 3`（`ytdl_runner.py:127-129`）→ `TRANSIENT_RE` 再 2 次 × 6/12 s（`:279-284`）→ 直连失败后再整段 `yr.download(url)`（`bilibili_engine.py:641`）→ 调度器 `auto_retry`（默认 1，退避 20 s）。极端下单视频几十次请求，且 412 风控越重试越重。
  - IG：`graphql` 遇 401/429 内部等 30 s + 90 s（`ig_api.py:221`）阻塞 worker 2 分钟，之后再 `NeedLogin`——调度器对该平台既不冷却也不重试（见 2.1）。
  - 抖音：`get_json` 3 次（换 msToken/ttwid）+ `share_detail` 3 次 + 浏览器 `get_json` 3 次；合理但 `_single` 失败路径会把三者串起来。
- **429 关键字一致性**：IG（`RateLimited`→NeedLogin）、Threads（吞）、微博（无识别）、B 站（"风控"）、抖音（"空响应（风控）"）——**没有一个**引擎的失败文案稳定命中 `_RATE_LIMIT`，调度器的平台冷却功能实际只对 gallery-dl/yt-dlp 原文（"429"/"Too Many Requests"）生效。
- gallery-dl twitter `ratelimit: wait` ✅（等到 reset，≤15 min）。

---

## 6. 重复与死代码

**应上提到 `base.py` 的重复**
- `_day()`（IG `:54-58` ≡ Threads `:31-35`）、`_date()`（B 站 `:355`、抖音 `:123`）→ `ymd(ts, tz)`。
- `_dash_job`/`_fetch`/临时文件清理/ffmpeg 合并（IG `:227-300` ≈ Threads `:103-160` ≈ B 站 `_merge :688-709`）→ `MediaDownloader.fetch_and_mux(video_urls, audio_urls, path)`，顺带获得限速/断点/镜像。
- 置顶前 3 条 + 日期停止逻辑（4 份）→ `DateGate`。
- URL 解析：IG `_parse`+`_RESERVED`（`instagram_engine.py:31-51`）复制了 `router.classify`/`IG_RESERVED`；B 站 `run()`（`:421-448`）、抖音 `parse_target`、TikTok `_normalize` 各自再解析一遍。应让 router 产出 `Route(sub_kind=…, params=…)` 供引擎直接用，微博已用 `spec.kind` ✅。
- `dy_sign.py` 两套 `base_params`（`:158-170` / `:714-730`）。
- CREATE_NO_WINDOW 常量 `0x08000000` 字面量（IG `:250`、B 站 `:698`）vs `getattr(subprocess, "CREATE_NO_WINDOW", 0)`（Threads `:146`）。

**死代码 / 死选项**
- `YtdlRunner.extract`（`ytdl_runner.py:242-244`）无调用。
- `dy_abogus.register_webid / gen_webid_local / WEBID_URL`（`:323-362`）：`DyClient.webid` 恒为 `""`（`dy_sign.py:114`），从未注册。
- `threads_engine` `include_reposts`（`:210`）无人设置。
- `base.Engine.name` 无人读取。
- `_Done`（`bilibili_engine.py:362-404`）与 `core/library.py`（SQLite 索引，已知 `DONE_MARKER`）两套"已下载"真相；库索引只在 GUI 进程写入、worker 不读，因此 `_Done` 目前仍必要——但应计划统一（worker 启动时由调度器把该作者已完成的 ID 集合随 TaskSpec 下发）。

**日志级别不一致**
- 微博列表接口失败 `debug`（用户看不见）；Threads 分页失败 `warn`；B 站风控 `debug`→`warn` 混用；IG 文案失败 `debug`。建议：影响完整性的事件（列表截断、限流）一律 `warn` 并进 `message`。

---

## 7. 分段下载 / 镜像 / 限速 / 代理覆盖

| 路径 | 下载器 | 断点续传 | 分段 | 镜像/慢节点 | 限速 | 代理 |
|---|---|---|---|---|---|---|
| IG 图片 / progressive 视频 | MediaDownloader | ✅ | ✅(≥8MB) | 单 URL | ✅ | ✅ |
| IG / Threads DASH 视频 | 私有 `_fetch`（裸 `session.get`） | ❌ | ❌ | ❌ | **❌** | ✅（session） |
| Threads 图片 | MediaDownloader | ✅ | ✅ | 单 URL | ✅ | ✅ |
| X gallery-dl | gallery-dl | gallery-dl 自带 .part | ❌ | ❌ | ✅ `downloader.rate` | ✅ |
| X 原生 | MediaDownloader | ✅ | ✅ | 单 URL | ✅ | ✅ |
| 微博 | MediaDownloader | ✅ | ✅ | 单 URL | ✅ | ✅ |
| B 站 直连 | MediaDownloader.fetch | ✅(+chunk map) | ✅ | ✅ backupUrl | ✅ | ✅ |
| B 站 yt-dlp 兜底 | yt-dlp | ✅ continuedl | http_chunk_size（串行） | ❌ | ✅ ratelimit | ✅ |
| 抖音 | MediaDownloader | ✅ | ✅ | ⚠️ 含低清 gear | ✅ | ✅ |
| TikTok | gallery-dl | ✅ | ❌ | ❌ | ✅ | ✅ |

- 限速是**每个 MediaDownloader 实例**一个令牌桶：B 站 `_covers` 新建实例（`:531`）、X `_download_tweets` 新建实例（`:385`）、B 站直连 + yt-dlp 兜底各有限速器——同一任务内串行使用时无叠加，但 B 站 `_downloader()` 与 yt-dlp 并不会同时跑 ✅。跨任务无全局限速（设置里是"每任务"，符合文档）。
- `MediaDownloader.add()` 的 `file_exists` 判定在**排队时**（`base.py:265`）：同一次运行内两条作品引用同一文件名时第二次会报 skip，正确。

---

## 8. 实时验证

1. yt-dlp 元数据（1 次请求）：`BV1xx411c7mD` `timestamp=1252458549` → `upload_date=20090909`，北京 09:09 → 三种时区同日，不触发；随后离线用 `strftime_or_none(1761757200)` 得 `20251029`（北京为 10‑30）确认 yt-dlp 用 UTC；用 2026‑10‑30 01:00 北京的时间戳跑 `bilibili_engine._date` 得 `20261030`（机器 UTC+9），yt-dlp 得 `20261029` —— **#1 成立**。
2. 离线脚本验证了 §2.1 的关键字匹配结果与 §3.1 的 router 分类。
3. 未做 `--max 1` 下载（代码证据已充分，避免对平台产生请求）。

---

## 9. 做得好的地方

- `MediaDownloader`（`base.py:198-547`）：Range 续传 + `.part.json` 分段表精确恢复、镜像轮换、慢节点切换、每任务连接上限 16、令牌桶限速并在限速时禁用慢节点判定、`_NoRange`/`_Mismatch` 的边界处理——设计完整、注释清晰。
- 事件协议 `Emitter`（`events.py`）简单稳健，第三方 stdout 噪音自动降级为日志；`worker.py` 把 `NeedLogin` 与其他异常分流。
- 共享助手 `ExistingStreak / date_check / write_caption / ext_from_url / safe_name` 已经存在且被 5 个原生引擎一致调用（只是 gallery-dl/B 站路径没接上）。
- IG：匿名 GraphQL + doc_id 自动再发现 + 预取 JSON + embed 三级兜底；Threads：doc_id 发现 8 线程并缓存。
- X：四级来源（syndication → fx → vx → gallery-dl）、`name=orig`、文件名与 gallery-dl 对齐使跨来源可去重。
- 微博：访客 Cookie 流程、`heapq.merge` 合并视频瀑布流与图片墙、`mid` 解码时间避免无谓 `statuses/show`、>9 图补拉、Live Photo。
- B 站：WBI/dm_img/bili_ticket 浏览器指纹、风控时切 `recArchivesByKeywords`、`extract_formats` 补丁保留 `backupUrl`、充电视频优雅跳过、`.og_done.txt` 标记避免重复解析。
- 抖音：纯 Python a_bogus、分享页免签名取详情、共享签名服务、页面滚动捕获列表、Captcha → NeedLogin；精简版有清晰提示。
- 调度器：指数退避、限流平台冷却、同类失败触发内核自动更新再重试、每任务日志文件。
- `__main__ --cli` 便于单引擎测试；`tests/` 覆盖下载器/分段/限速/调度策略/抖音滚动/库索引。

---

## 10. 全部发现（按文件）

### base.py / gdl_runner.py / ytdl_runner.py
- **medium** `gdl_runner.py:157` `abort:N` 按文件计（见 1.2a）。
- **medium** `gdl_runner.py:40-45,272` `LOGIN_HINTS` 含 `cookies`/`log in` 裸词，零下载即 NeedLogin。修复：只认 `AuthenticationError|AuthorizationError|401|login required`，并仅在 ERROR 级触发。
- **low** `gdl_runner.py:212-214` 反斜杠切分。
- **low** `gdl_runner.py:216-237` 带日期过滤时自定义 `pred_post` 计数——实现正确，但 gallery-dl 内部 `post-range` 已被 `post-filter` 弱化的说明依赖版本行为，建议单测锁定。
- **medium** `ytdl_runner.py:28-30` `LOGIN_RE` 含 `account|private|会员`：B 站"视频已私密/account suspended"等归为需登录可接受，但 `account` 过宽。
- **low** `ytdl_runner.py:242` `extract()` 死代码。
- **low** `base.py:572-598` `write_caption` 既不覆盖也不比较内容——作者改文案后永不更新（设计选择，需文档）。

### instagram_engine.py / ig_api.py
- **high** `:303-334` Cookie 模式无文案、无日期过滤。
- **medium** `:111-112,125-127,164-168` 限流→NeedLogin。
- **medium** `:227-300` DASH 私有下载。
- **medium** `:142-161` 无 per‑post 保护；`:155` `posts` 计数含无文件作品。
- **medium** `:123-124` 不存在文案含"不存在"但真因可能是限流。
- **low** `:102-108` embed 兜底命名/目录。
- **low** `ig_api.py:75,129,64` 无保护索引/字符集。
- **low** `ig_api.py:277-307` doc_id 发现最多 700 个 JS 串行请求无缓存。

### threads_engine.py / th_api.py
- **medium** `:103-160` DASH 私有下载（与 IG 重复）。
- **medium** `:274-290` 429/ApiError 吞为 warn；page 0 失败退化成"仅内嵌前几条"而任务成功。
- **medium** `:222-264` 无 per‑post 保护。
- **low** `:210` `include_reposts` 死选项。
- **low** `th_api.py:49` doc 缓存放在系统 temp（多用户共享、可被清理），应放 `app_dir`。

### x_engine.py
- **medium** 增量按文件（gallery-dl）。
- **low** `:397-402` 原生文案无 extra、`平台: x`。
- **low** `:252-299` 第三方 API 隐私；UA 自曝。
- **low** `:341-379` syndication 兜底无增量、`e.get("pinned")` 字段假设。

### weibo_engine.py
- **high** `:134-149,463-498` 限流无识别，列表静默截断（配合增量=永久缺口）。
- **medium** `:409-427` 无 per‑post 保护；`:475` `int(None)`。
- **medium** `:337,440` 任何失败→NeedLogin。
- **medium** 文章不支持；多次转发重复。
- **low** `:287-297` 文案长文补拉无 sleep。
- **low** `:125` JSONP 解析脆弱。

### bilibili_engine.py
- **high** `:355-359` vs `:41,:836` 时区分裂。
- **medium** `:119-126,165` `wbi_key` KeyError 逃逸。
- **medium** `:153-188,628-641` + `ytdl_runner.py:259-284` 重试叠加。
- **medium** `:775` 风控文案不含"限流"。
- **low** `:362-404` `_Done` 与库索引双份；`files_for` 用 `_{bvid}` 子串匹配。
- **low** `:261,284,313` 固定 0.8 s 不读 `sleep`。
- **low** `:735,749` `max_items` 复用为 P 数。
- **low** 硬编码密钥/魔数（§3）。

### douyin_engine.py / dy_sign.py / dy_abogus.py / dy_service.py
- **medium** `:80-107` 低清 gear 当镜像→静默降质。
- **medium** `:336-365` 无 per‑post 保护。
- **medium** `:123-127` 本地时区 naive。
- **low** `:457-464` 文案先写；`平台: douyin`。
- **low** `dy_sign.py:158-170/714-730` 重复硬编码版本号；`:408-440` 中文 UI 文本/选择器。
- **low** `dy_abogus.py:323-362` webid 死代码。
- **low** 目录=昵称。

### tiktok_engine.py
- **high** 增量按文件（图集一帖即停）。
- **medium** `:96` 失败文案含"不存在"→永久；应区分 gallery-dl 状态位 4(HTTP)/8(NotFound)/16(Auth)。
- **low** `:64` 音乐绑定 `images`；`:23` 文件名风格不同。

### router.py
- **low** IG `/share/…` 误判；`/user/self`；`space…/dynamic`。

---

## 11. 建议的修复顺序

1. B 站/抖音日期时区统一（`ymd(ts, tz)`；B 站 outtmpl 用自定义日期字段；`_generic` DateRange 换算）。
2. `run_gallery_dl` 增量改为按帖计数；IG Cookie 路径补 `caption=`/`date_field=`。
3. 引擎抛类型化异常（`NotFound/RateLimited/Temporary/NeedLogin`），worker 以字段上报，调度器弃用关键字；微博/Threads/IG/B 站的限流统一走 `RateLimited`→FAILED+冷却。
4. 增量停止的"完整性保护"：只有上次该作者任务**完整结束**（`complete=True`）才允许 streak 停止；中途限流时写 `.og_incomplete` 标记并在日志里明确"下次将全量扫描"。
5. `MediaDownloader.fetch_and_mux` 收编 IG/Threads/B 站的 DASH+ffmpeg 路径。
6. 列表循环加 per‑post try/except；修补无保护索引。
7. 抖音镜像仅同 gear；低 gear 作为显式降级并 warn。
8. B 站重试预算收敛（`BiliApi.get` 遇风控不重试直接上抛，让调度器冷却）。
9. `DateGate` + 文案 `平台:` 标签统一；清理死代码。
10. router 补 IG share 短链、`self`、`dynamic` 提示。
