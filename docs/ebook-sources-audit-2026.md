# COZONE 内置全本电子书源全量清洗与审计报告（2026）

本文档记录 `cozone/resources/builtin_ebook_sources.json` 内置全本电子书源的五门禁（5-Gate）实网审计、纯声明式零脚本（Zero-JS）规则归一化、三点位全本章节核验、跨分片镜像去重及淘汰原因汇总。

## 1. 总体审计统计摘要

| 指标 | 数值 | 说明 |
| --- | ---: | --- |
| 原始候选书源审计总量 | **456** | 覆盖 12 个并发审计分片（种子源 + 社区书源池全量抽检） |
| 分片级实网初筛通过数 | **70** | 通过零登录、纯声明式规则与三点位正文核验的分片条目 |
| 分片级实网淘汰数 | **386** | 试读截断、VIP 付费墙、WAF/Turnstile 验证码、JS 加解密、劫持与死链 |
| 打包门禁零凭据剔除数 | **1** | `m.zjsw.org`（爪机书屋）搜索接口强依赖 `Cookie` 请求头（`waf_sc` 会话门禁），按零凭据安全契约剔除 |
| 跨分片同站镜像合并数 | **17** | 12 组同域名/同根域迁移镜像按 HTTPS 优先、封面支持、分类数与实测延迟择优合并 |
| **最终内置全本书源发布数** | **52** | 100% 免登录、零 Cookie、零 `@js:`/`<js>`、支持分类直览与全源检索 |
| 传输协议分布（HTTPS / HTTP） | **41 / 11** | HTTPS 占比 **78.8%**（旗舰源 Top 13 为 100% HTTPS） |
| 真实封面验证通过数 | **48 / 52** | **92.3%** 具备 HTTP 200 真实图片魔数（`>600B` JPEG/PNG/WebP）封面；其余 4 个纯文本站由跨源封面回退补全 |
| **实网分类发现入口总数** | **469** | 平均每源 **9.0** 个分类入口，100% 映射至 `STANDARD_CATEGORIES` 标准分类体系 |
| 联合内置开放公版提供器 | **+7** | `EbookHubService` 同时联合维基文库（中/英）、Standard Ebooks、Project Gutenberg、Internet Archive、DOAB、arXiv 共 **59** 个内置源 |

### 1.1 五门禁（5-Gate）与三点位全本章节核验标准

所有入选 `cozone/resources/builtin_ebook_sources.json` 的书源均通过 `cozone/core/ebook_legado_engine.py`（`LegadoSourceEngine`）与 `cozone/core/ebook_hub.py`（`EbookHubService`）的五项硬性门禁：

1. **Gate 1 — 零登录与零凭据（Zero-Login & Zero-Cookie）**：严禁携带 `loginUrl`、`loginUi`、`loginCheckJs`，严禁在 `header` 中硬编码 `Cookie`、`Authorization`、`X-Api-Key`、`X-Auth-Token` 等鉴权头；无需任何账号、手机验证码或人机交互即可匿名访问。
2. **Gate 2 — 三点位全本正文核验（3-Point Full-Book Chapter Verification）**：对实网检索/分类命中的样本书籍完整拉取目录（含 `nextTocUrl` 多页目录拼接），并对 **首章 `Ch[0]`**、**中段 `Ch[min(19, len // 2)]`**、**末章 `Ch[-1]`** 三个点位执行真实章节抓取（含 `nextContentUrl` 多分页自动拼接）：
   - 每个抽检点位清洗后有效中文正文字符数均须达到连贯可读篇幅（实测样本范围 **513 – 21,230 字/章**），剔除广告尾注与重复标题回显；
   - 零 PUA 私有区字体防爬乱码（`U+E000`–`U+F8FF` 占比为 `0`）；
   - 零试读截断墙与付费拦截词（拒绝如番茄小说第 11 章起的 38 字试读截断、商业书城中后段 VIP 订阅锁章或「请登录后继续阅读」伪全本页）。
3. **Gate 3 — 免搜索分类直览（Click-to-Browse Categories）**：每个书源均配置非空 `categories` 列表（单源 **5 – 14** 个实网分类 URL），全部绑定 `STANDARD_CATEGORIES` 标准键并通过 `LegadoSourceEngine(src).list_categories()` 与 `explore()` 实网验证。
4. **Gate 4 — 封面魔数与防盗链校验（Real Cover Verification）**：通过同源 `Referer` 校验封面响应 HTTP 200、字节长度 `>= 600B` 且符合 JPEG/PNG/WebP/GIF 文件头魔数，自动过滤 `nocover.jpg`/`default.jpg` 等占位图。
5. **Gate 5 — 纯声明式零脚本与防 SSRF 安全（Pure Declarative Zero-JS & SSRF Hardening）**：全对象递归零 `@js:`、零 `<js>`、零 `javascript:`、零 `eval()`、零 Rhino/Java 桥接调用，仅使用 `@css:`、Jsoup 选择链、XPath、JSONPath、`##regex##replace` 与安全模板；全部请求经公网 DNS/IP 严格校验阻断内网与回环地址。

### 1.2 标准分类覆盖分布（469 个分类入口）

| 标准分类键 (`standard_cat`) | 展示名称 | 挂载分类入口数 |
| --- | --- | ---: |
| `xuanhuan` | 玄幻奇幻 | 53 |
| `xianxia` | 武侠仙侠 | 52 |
| `dushi` | 都市言情 | 87 |
| `lishi` | 历史军事 | 60 |
| `kehuan` | 科幻悬疑 | 80 |
| `qingxs` | 游戏轻小 | 52 |
| `classic` | 古典国学 | 24 |
| `literature` | 出版名著 | 51 |
| `academic` | 学术技术 | 10 |
| **合计** | **9 大标准体裁** | **469** |

### 1.3 12 分片并发审计统计明细

| 分片编号 | 审计候选数 | 分片初筛通过 | 分片淘汰数 |
| --- | ---: | ---: | ---: |
| `shard_01` | 29 | 6 | 23 |
| `shard_02` | 39 | 3 | 36 |
| `shard_03` | 39 | 7 | 32 |
| `shard_04` | 39 | 5 | 34 |
| `shard_05` | 39 | 8 | 31 |
| `shard_06` | 39 | 4 | 35 |
| `shard_07` | 39 | 4 | 35 |
| `shard_08` | 39 | 5 | 34 |
| `shard_09` | 39 | 8 | 31 |
| `shard_10` | 39 | 5 | 34 |
| `shard_11` | 38 | 7 | 31 |
| `shard_12` | 38 | 8 | 30 |
| **合计** | **456** | **70** | **386** |

## 2. 内置全本书源发布清单（52 个去重全本源）

按 `weight`（`100` 递减至 `50`）排序；旗舰高权源（`#01` – `#13`）均为高速 HTTPS + 真实封面 + 多分类全本源，保障书城首页「全部精选」与各体裁频道首屏秒开。

| # | `source_id` | 书源名称 | 分组 | 域名 | 协议 | 权重 | 分类数 | 封面支持 | 实测延迟 | 核验样本书籍（总章数 / 首·中·末章字数） |
| ---: | --- | --- | --- | --- | :---: | ---: | ---: | :---: | ---: | --- |
| 1 | `legado_wenshuoge` | 文硕阁 | 古籍名著 | `www.wenshuoge.com` | HTTPS | 100 | 11 | 是 | 344 ms | 《红楼梦》（120 章 / 7782·5267·7733 字） |
| 2 | `legado_ttks` | 天天看小说 | 全本小说 | `ttks.tw` | HTTPS | 99 | 10 | 是 | 186 ms | 《斗羅絕世：霍雨浩之邪神傳說》（241 章 / 3761·2435·4504 字） |
| 3 | `legado_luoxiadushu` | 落霞小说 | 出版名著 | `luoxiadushu.com` | HTTPS | 98 | 10 | 是 | 205 ms | 《红楼梦》（120 章 / 6805·5148·7841 字） |
| 4 | `legado_guoxue_wunpu` | 国学经典 | 古籍名著 | `guoxue.wunpu.com` | HTTPS | 97 | 9 | 是 | 372 ms | 《嫌疑犯X的献身》（19 章 / 8266·6570·7492 字） |
| 5 | `legado_lnovel` | 轻说百科 | 轻小说 | `lnovel.tw` | HTTPS | 96 | 7 | 是 | 442 ms | 《一週一次買同學的那些事～兩個人的時間，藉口的五千元～》（133 章 / 4493·6417·3792 字） |
| 6 | `legado_biquge345` | 笔趣阁 345 | 全本小说 | `www.biquge345.com` | HTTPS | 95 | 9 | 是 | 450 ms | 《斗破苍穹》（1652 章 / 2727·1811·5527 字） |
| 7 | `legado_sudugu` | 速读谷 | 全本小说 | `www.sudugu.cc` | HTTPS | 94 | 13 | 是 | 582 ms | 《道诡异仙》（1024 章 / 2492·2137·2248 字） |
| 8 | `legado_fengdu` | 疯读小说 | 全本小说 | `fiction.fengduxiaoshuo.com` | HTTPS | 93 | 8 | 是 | 775 ms | 《重生之资本教父》（278 章 / 2627·2622·3075 字） |
| 9 | `legado_ptwxz` | 飘天文学 | 全本小说 | `www.ptwxz.org` | HTTPS | 92 | 9 | 是 | 847 ms | 《至尊武魂》（4044 章 / 2016·2088·2110 字） |
| 10 | `legado_qb5` | 全本小说网 | 全本小说 | `www.qb5.io` | HTTPS | 91 | 9 | 是 | 858 ms | 《斗罗大陆》（47 章 / 2473·1757·8707 字） |
| 11 | `legado_diancang` | 中华典藏 | 古籍名著 | `www.diancang.xyz` | HTTPS | 90 | 9 | 是 | 1205 ms | 《史记选》（21 章 / 11076·17633·21230 字） |
| 12 | `legado_kuwo` | 酷我小说 | 全本小说 | `appi.kuwo.cn` | HTTPS | 89 | 9 | 是 | 1552 ms | 《斗破之无上之境》（5501 章 / 3200·1067·2048 字） |
| 13 | `legado_midukanshu` | 米读小说 | 全本小说 | `api.midukanshu.com` | HTTPS | 88 | 9 | 是 | 1637 ms | 《剑雨楼》（594 章 / 3401·3681·6637 字） |
| 14 | `legado_xhwx8` | 玄幻文学 | 全本小说 | `www.xhwx8.com` | HTTPS | 87 | 7 | 是 | 238 ms | 《开局敲门鬼，你管这叫治愈系游戏》（43 章 / 2136·1343·1475 字） |
| 15 | `legado_vikbook` | 维克书库 | 出版名著 | `www.vikbook.com` | HTTPS | 86 | 8 | 是 | 256 ms | 《西游记》（101 章 / 6974·6844·6219 字） |
| 16 | `legado_115wx` | 115文学 | 全本小说 | `www.115wx.biz` | HTTPS | 85 | 7 | 是 | 267 ms | 《万古第一神》（7775 章 / 3916·3263·3511 字） |
| 17 | `legado_hwtxt` | 华文小说 | 网络小说 | `m.hwtxt.com` | HTTPS | 84 | 7 | 是 | 295 ms | 《万相之王》（1945 章 / 5503·3174·6331 字） |
| 18 | `legado_dameishuwang` | 大美书网 | 全本小说 | `www.dameishuwang.net` | HTTPS | 83 | 6 | 是 | 336 ms | 《我不是天生欧皇》（350 章 / 2599·2482·2559 字） |
| 19 | `legado_quexs` | 缺小说 | 网络小说 | `www.quexs.xyz` | HTTPS | 82 | 7 | 是 | 338 ms | 《斗破：破境大礼包，开局白虎血脉》（312 章 / 2954·2601·3073 字） |
| 20 | `legado_ijjxsxzw` | 久久小说网 | 全本小说 | `www.ijjxsxzw.com` | HTTPS | 81 | 12 | 是 | 483 ms | 《崩仙逆道》（3985 章 / 3300·3014·2811 字） |
| 21 | `legado_douxsw` | 抖音小说 | 网络小说 | `m.douxsw.com` | HTTPS | 80 | 11 | 是 | 510 ms | 《次神1：诡秘之主，新沪怪谈》（356 章 / 2199·2148·3346 字） |
| 22 | `legado_dbxsn` | 独步小说网 | 全本小说 | `www.dbxsn.com` | HTTPS | 79 | 8 | 是 | 524 ms | 《星武通神》（1538 章 / 3084·3002·2335 字） |
| 23 | `legado_95kxs` | 就爱读小说网 | 全本小说 | `www.95kxs.net` | HTTPS | 78 | 9 | 是 | 617 ms | 《修真界之龟丝逆袭》（50 章 / 4262·1161·540 字） |
| 24 | `legado_isu8` | 五六中文 | 全本小说 | `www.isu8.com` | HTTPS | 77 | 8 | 是 | 656 ms | 《众仙俯首》（1286 章 / 4283·2124·2484 字） |
| 25 | `legado_jyacg` | 鲸云轻小说 | 轻小说 | `jyapi.jyacg.com` | HTTPS | 76 | 5 | 是 | 759 ms | 《反派干部在异世界收集圣女》（60 章 / 3565·3477·3124 字） |
| 26 | `legado_luoxia123` | 落霞读书 | 出版名著 | `www.luoxia123.com` | HTTPS | 75 | 7 | 是 | 790 ms | 《撒哈拉的故事》（14 章 / 1588·4989·17082 字） |
| 27 | `legado_52shuku` | 52书库 | 现代言情 | `www.52shuku123.org` | HTTPS | 75 | 6 | 是 | 790 ms | 《第八道门[西幻]》（1092 章 / 2545·2685·2532 字） |
| 28 | `legado_1001p` | 新小书亭 | 网络小说 | `app.1001p.com` | HTTPS | 74 | 10 | 是 | 825 ms | 《邪神破世》（249 章 / 3543·1752·2422 字） |
| 29 | `legado_bqquge` | 笔趣阁 BQ | 全本小说 | `www.bqquge.org` | HTTPS | 73 | 14 | 是 | 881 ms | 《斗破苍穹》（1663 章 / 2706·1783·5516 字） |
| 30 | `legado_cootek` | 追光阅读 | 全本小说 | `touchlife.cootekservice.com` | HTTPS | 72 | 9 | 是 | 930 ms | 《玄幻之狂暴升级系统》（302 章 / 2738·2129·2544 字） |
| 31 | `legado_xxtxt` | 星星小说 | 网络小说 | `www.xxtxt.com` | HTTPS | 71 | 8 | 是 | 938 ms | 《凡人修仙：从提纯万物开始》（413 章 / 2838·1993·1888 字） |
| 32 | `legado_yueyouxs` | 阅友小说 | 全本小说 | `m.yueyouxs.com` | HTTPS | 70 | 9 | 是 | 949 ms | 《合租医仙》（7360 章 / 2350·2255·6217 字） |
| 33 | `legado_biquluo` | 壁落小说 | 全本小说 | `www.biquluo.la` | HTTPS | 69 | 8 | 是 | 1111 ms | 《剑来》（1313 章 / 3026·3144·1965 字） |
| 34 | `legado_suixkan` | 随心看小说 | 出版与网文 | `m.suixkan.com` | HTTPS | 68 | 13 | 是 | 1222 ms | 《破天》（1436 章 / 2997·2907·1856 字） |
| 35 | `legado_17bxwx` | 笔下文学 | 全本小说 | `www.17bxwx.com` | HTTPS | 67 | 10 | 是 | 1429 ms | 《异仙乱古劫》（63 章 / 2026·2345·2163 字） |
| 36 | `legado_cread` | 中文书城 | 出版与网文 | `cxb-pro.cread.com` | HTTPS | 66 | 14 | 是 | 1833 ms | 《西游机甲》（21 章 / 2532·2128·2194 字） |
| 37 | `legado_midureader` | 米读阅读 | 全本小说 | `api.midureader.com` | HTTPS | 65 | 13 | 是 | 4727 ms | 《镇魂法师》（255 章 / 2912·2211·2042 字） |
| 38 | `legado_51shucheng` | 无忧书城 | 出版名著 | `www.51shucheng.net` | HTTPS | 64 | 10 | 纯文本 | 282 ms | 《三体》（135 章 / 6951·1271·3846 字） |
| 39 | `legado_bgnovel` | 言情书吧 | 现代言情 | `m.bgnovel.com` | HTTPS | 63 | 7 | 纯文本 | 351 ms | 《闪婚撩人：帝国总裁太危险》（170 章 / 3920·3861·1591 字） |
| 40 | `legado_sjks88` | 手机看书 | 全本小说 | `www.sjks88.com` | HTTPS | 62 | 12 | 纯文本 | 582 ms | 《斗破：娶妻曹颖，奖励吞噬祖符》（324 章 / 2486·2723·2136 字） |
| 41 | `legado_zhenhun` | 镇魂小说网 | 都市纯爱 | `www.zhenhunxiaoshuo.com` | HTTPS | 61 | 7 | 纯文本 | 939 ms | 《山河表里》（80 章 / 1600·3938·4203 字） |
| 42 | `legado_2kk` | 爱看小说 | 全本小说 | `m.2kk.la` | HTTP | 60 | 8 | 是 | 202 ms | 《剑来》（1315 章 / 3010·3137·1943 字） |
| 43 | `legado_35ge` | 35中文网 | 全本小说 | `www.35ge.info` | HTTP | 59 | 7 | 是 | 206 ms | 《赤心巡天》（2928 章 / 6429·2570·3448 字） |
| 44 | `legado_rulianshi` | 晚怒小说网 | 全本小说 | `www.rulianshi.cc` | HTTP | 58 | 8 | 是 | 232 ms | 《斗破苍穹》（1914 章 / 2693·1831·1036 字） |
| 45 | `legado_xyetianlian` | 夜天连看 | 全本小说 | `www.xyetianlian.com` | HTTP | 57 | 8 | 是 | 315 ms | 《江湖，江湖》（19 章 / 1692·2471·3113 字） |
| 46 | `legado_23uswx` | 二三中文 | 全本小说 | `www.23uswx.la` | HTTP | 56 | 7 | 是 | 337 ms | 《万相之王》（1838 章 / 5287·3050·7539 字） |
| 47 | `legado_kk169` | 穿越小说网 | 综合与古籍 | `www.kk169.la` | HTTP | 55 | 14 | 是 | 343 ms | 《看见血条的我，选择打爆世界》（1651 章 / 2135·2078·2042 字） |
| 48 | `legado_xbotaodz` | 快眼看书 | 全本小说 | `www.xbotaodz.info` | HTTP | 54 | 12 | 是 | 381 ms | 《琉璃碎：卷帘以身渡苍生》（47 章 / 4102·1873·1777 字） |
| 49 | `legado_8xiaoshuo` | 年代小说 | 网络小说 | `www.8xiaoshuo.net` | HTTP | 53 | 7 | 是 | 385 ms | 《万相之王》（1838 章 / 5251·3014·7503 字） |
| 50 | `legado_quduwx` | 去读书 | 全本小说 | `www.quduwx.net` | HTTP | 52 | 7 | 是 | 566 ms | 《元尊》（1501 章 / 5256·2099·666 字） |
| 51 | `legado_80ge` | 八零电子书 | 全本小说 | `wap.80ge.info` | HTTP | 51 | 9 | 是 | 758 ms | 《斗破苍穹》（1200 章 / 2768·1824·3085 字） |
| 52 | `legado_xianqihaotianmi` | 言情小说阁 | 全本小说 | `www.xianqihaotianmi.org` | HTTP | 50 | 8 | 是 | 998 ms | 《万相之王》（1838 章 / 5251·3014·7503 字） |

### 2.1 跨分片同站迁移镜像去重记录（12 组 / 合并 17 条重复镜像）

多个原始社区书源在长期演化后重定向或迁移至同一主站/移动镜像站。打包阶段按规范化主机名合并，并依 **HTTPS 优先 > 具备真实封面 > 分类覆盖更广 > 实测延迟更低** 的规则保留最优声明式条目：

| 规范化主机 | 命中分片数 | 合并方式与保留结果 |
| --- | ---: | --- |
| `xyetianlian.com` | 5 | 合并 `yetianlian.cc/.com/.info/.la` 迁移镜像，保留 8 分类低延迟 `@textNodes` 规则（`legado_xyetianlian`） |
| `kk169.la` | 3 | 合并 `kk169.net/.la` 镜像，保留覆盖古籍与网文 14 分类的完整规则（`legado_kk169`） |
| `xbotaodz.info` | 3 | 合并 `xbotaodz.com` / `booksky.cc` 迁移镜像，保留 12 分类低延迟规则（`legado_xbotaodz`） |
| `ttks.tw` | 2 | 合并 `ttk.tw` -> `https://ttks.tw` 升级条目，保留 10 分类 186 ms HTTPS 规则（`legado_ttks`） |
| `diancang.xyz` | 2 | 合并 `zhonghuadiancang.com` -> `https://www.diancang.xyz` 条目，保留 9 分类且过滤外部 PDF 干扰链接的 HTTPS 规则（`legado_diancang`） |
| `115wx.biz` | 2 | 合并 `wap.115wx.cc/.org` -> `https://www.115wx.biz` 桌面 HTTPS 条目，保留 267 ms 纯桌面免 JS Packer 规则（`legado_115wx`） |
| `ijjxsxzw.com` | 2 | 合并 `jjjxsw.com` / `jjjjxsw.com` -> `https://www.ijjxsxzw.com` 条目，保留 12 分类 483 ms HTTPS 规则（`legado_ijjxsxzw`） |
| `52shuku123.org` | 2 | 合并双分片条目，保留支持短 ID 封面回退与 `_` 分页拼接的 790 ms HTTPS 规则（`legado_52shuku`） |
| `cxb-pro.cread.com` | 2 | 合并双分片 JSON 接口条目，保留 14 分类 HTTPS 封面重写规则（`legado_cread`） |
| `rulianshi.cc` | 2 | 合并 `rulianshi.org/.cc` 条目，保留 8 分类 232 ms 规则（`legado_rulianshi`） |
| `xianqihaotianmi.org` | 2 | 合并移动站 `m.xianqihaotianmi.org` 与桌面站 `www.xianqihaotianmi.org`，保留 8 分类单页完整正文桌面规则（`legado_xianqihaotianmi`） |
| `yueyouxs.com` | 2 | 合并 `m.yueyouxs.com` 与 `sma.yueyouxs.com` 同源 JSON 接口，保留 949 ms HTTPS 封面升级规则（`legado_yueyouxs`） |

## 3. 淘汰书源分类汇总与典型原因（共 387 条剔除记录）

除上述 52 个入选全本书源（及 17 条同站合并镜像）外，其余 **387** 条候选书源（分片阶段 386 条 + 打包零凭据门禁 1 条）因无法满足零登录、全本可读或纯声明式安全标准被严格剔除：

| 淘汰类别 | 数量 | 典型代表站点 | 核心淘汰原因 |
| --- | ---: | --- | --- |
| **1. 试读截断与 PUA 字体混淆墙** | 6 | `fanqienovel.com`、`fqapi.komr.cn`、`tongren.faloo.com` | **番茄小说**网页端前 10 章正文含上千个 PUA 私有区混淆字符（需动态码表还原），且自第 11 章起强制截断为 **38 字试读残段**并引导下载客户端/登录；飞卢等站点首中章免费、末章触发 VIP 登录截断墙。 |
| **2. 商业 VIP 付费锁章门户** | 28 | `qidian.com`、`book.qq.com`、`xxsy.net`、`android.jjwxc.net`、`t.shuqi.com`、`zongheng.com`、`ruochu.com`、`h5.17k.com`、`app2.motie.com` | 起点中文、QQ 阅读、潇湘书院、晋江文学城、书旗、纵横、17K、磨铁等商业书城在免费试读章节后均设付费订阅墙（如潇湘书院末章仅剩 130 字订阅提示、晋江接口返回 `code 1004` VIP 锁章），不符合全本免费可读标准。 |
| **3. 登录门禁与硬编码 Cookie / Token 依赖** | 30 | `shoujix.com`、`23qb.com`、`m.gushiwen.cn`、`m.shuhaige.net`、`m.qbxsba.com`、`m.zjsw.org` | 强依赖 `loginUrl`/`loginUi` 账号密码或邮件密钥登录，或搜索/正文接口强校验会话 Cookie（如 `m.zjsw.org` 搜索接口无 `Cookie` 头即返回 `waf_sc` 错误提示页、`m.qbxsba.com` 依赖 JS 注入 `jm_cc_fang` Cookie），违反零凭据匿名契约。 |
| **4. Cloudflare Turnstile / WAF 人机验证码拦截** | 55 | `69shuba.com`（`69shuba.cx`）、`hetushu.com`、`cn.ttkan.co`、`wcxsw.org`、`m.laikan9.com`、`101kks.com`、`jhssd.com` | 全站或正文/搜索路径强制触发 Cloudflare Turnstile（HTTP 403 `Just a moment...`）、Gatekeeper 浏览器挑战或图形验证码，纯 HTTP 声明式引擎在无头零交互约束下不可绕过。 |
| **5. 强耦合动态 JS 签名与私有加解密** | 19 | `api.ieasou.com`、`api-bc.wtzw.com`、`api-bc.zonghengxiaoshuo.com`、`novel.html5.qq.com`、`api.lemiyigou.com`、`app.kujiang.com`、`api.anwaben.com` | 请求头或章节正文强依赖 `<js>`/`@js:` 动态时间戳 MD5/HmacSHA1 签名、RSA 验签或 `javax.crypto` AES/CBC/PKCS5Padding 解密，无法在零 `eval` 纯声明式安全沙箱中运行。 |
| **6. 域名劫持、停放出售与业务转型** | 13 | `m.aitbooks.com`、`69shux.co`、`fapi.fanxxs.com`、`kuaishu5.com`、`ddxs.com`、`3g.sbkk8.com`、`deqixs.co` | 原域名已过期停放（Sedo / AboveDomains / `/lander` 广告页）、被恶意重定向劫持至无关短剧/外站（如 `m.aitbooks.com -> jgdj2.cc`），或站点已转型清空原图书库（如 `3g.sbkk8.com` 转型为短句语录站，图书目录 404）。 |
| **7. 目录严重截断、非中文或不当内容范围** | 25 | `8tsw.com`、`ncode.syosetu.com`、`kakuyomu.jp`、`yingyuxiaoshuo.com`、`wiki.biligame.com` | **目录截断**（如 `8tsw.com`《斗破苍穹》目录停留在第 510 章且无分页链接，缺失逾千章）、纯外文站点（日文/英文原站不含中文正文）、单页词条百科（无真实章节结构）或不适宜内置收录的成人/高风险站点。 |
| **8. 死链、DNS 失效、TLS 损坏与空响应主机** | 211 | `deqixs.com`、`siluke.com`、`92xs.info`、`m.00shu.la`、`7xdian.com`、`apiv2hans.aixdzs.com`、`api.9yread.com` | 域名 NXDOMAIN 解析失败、TCP 连接超时/重置、TLS 证书链失效且无可用迁移镜像，或后端搜索/目录数据库已下线长期返回 HTTP 500/502/404 及 0 字节空响应。 |
| **合计** | **387** | — | **100% 拦截于内置资源包之外** |

## 4. 安全、合规与回归验证记录

- **零脚本与零凭据静态校验**：`cozone/resources/builtin_ebook_sources.json` 全量 52 条书源均确认不含 `loginUrl`、`loginUi`、`loginCheckJs`，不含任何 `Cookie`/`Authorization` 请求头，全 JSON 树零 `@js:`、零 `<js>`、零 `javascript:`、零 `eval()`。
- **引擎与聚合服务加载校验**：52 条书源逐一实例化 `LegadoSourceEngine(src)` 并调用 `list_categories()` 全部返回 `>= 1` 个有效标准分类（总计 469 个分类）；`EbookHubService().list_sources()` 完整加载全部 52 个内置 Legado 书源与 7 个开放公版书源。
- **隐私门禁校验**：`cozone/resources/builtin_ebook_sources.json` 与 `docs/ebook-sources-audit-2026.md` 均通过仓库 `tools/privacy_gate.py` 扫描（**0 hits**），不含任何本地路径或机器账户信息。
