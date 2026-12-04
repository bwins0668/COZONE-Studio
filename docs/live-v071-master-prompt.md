# COZONE Live 3.0（v0.71.0）下一大轮系统级重构提示词

> 本提示词沉淀了 v0.70.0 实机排障定位的全部根因与架构升级规范，可直接用于后续迭代或同类直播工作台重构。

---

## 目标声明

将 **COZONE Live（全球电视直播）** 从“可用性探测全军覆没、界面堆砌杂乱、频道来源匮乏”的试验页，彻底重构为 **开箱秒播、高连通率、覆盖港台/华语/日韩/新马/欧美全球公开源、纯黑白极简剧院级 TV Studio**，并通过端到端真机解码、视觉走查、全量回归与标准 `ship.ps1` 发布门禁。

---

## 一、核心根因与必改架构（禁止表面修补）

1. **彻底根除探测 100% 误杀与子进程雪崩（`aggregation_http.py` + `live_probe.py`）**
   - `aggregation_http.fetch_document` 必须透传 `binary_prefix: bool = False` 至 `media_transport.fetch_metadata`，禁止因缺少参数回退而对所有 `.ts`/`.aac`/`.mp4` 分片返回空 `b""`（导致 100% 频道被误判为「直播流媒体前缀为空」）。
   - 真实运行时（未 monkeypatch `fetch_document`）采用进程内有界、DNS 钉死公网 IP 的 `_PublicSession` + `_PublicHTTPAdapter` 探测（复用 SSRF 防护与重定向逐跳校验），彻底消除每频道拉起 3 个子进程、争抢全局 4 槽信号量的性能瓶颈，实现 60–80 频道 3–5 秒并发测完。
   - 媒体结构识别补充 HTTP-FLV（`FLV\x01`）与无后缀重定向流识别。

2. **直播 HLS 主清单智能选路加速（`cinema_proxy.py`）**
   - 对 `public_only=True` 的多码率 `#EXT-X-STREAM-INF` 直播主清单（如港台电视 31 含 5 档码率 × 5 音轨 = 25 路流），在完成全部子 URI 公网安全校验后，自动精选 **单路最佳 1080p/720p H.264 视频轨 + 对应默认音轨（≤2 路）**，避免 FFmpeg 并发探测 25 路导致 6–10 秒卡顿或回退到 240p。
   - 滑动窗口直播清单（无 `#EXT-X-ENDLIST`）严禁长期缓存。

3. **全网多源聚合与港台/亚洲/全球频道补齐（`live_catalog.py`）**
   - `LiveSource` 扩展多源聚合（`playlist_urls`）与关键词过滤（`filter_keywords`），单源异常时容错降级、自动按流地址去重，并对 `[Geo-blocked]`、`[Not 24/7]`、`Ⓨ`、`Ⓖ`、`Ⓢ` 等杂乱标记做标题清洗。
   - 自动识别 `youtube.com` / `youtu.be` / `twitch.tv` 等网页直播条目为 `source_type="official_web"`，交由内嵌官方浏览器打开，禁止送入 FFmpeg 触发 `InvalidMedia`。
   - 新增实测可播的 **精选秒开种子频道（`FEATURED_LIVE_CHANNELS`）** 与完整地区预设：
     - **中国台湾**（民视新闻、台视、东森超视、东森美洲、TVBS-Asia、华藏卫视、CGNTV 中文台、Animax/AXN/Cinemax 台湾 + `cs3306`/`iptv-org/tw` 聚合）
     - **中国香港 · 澳门**（翡翠台多线路、明珠台、港台电视 RTHK 31/32、凤凰中文/资讯/香港、Right Now TV、澳视澳门、澳门莲花卫视 + `Free-TV HK`/`iptv-org hk/mo/yue`/`suxuang` 聚合）
     - **大陆卫视高清 · 全球华语**（`hujingguang/ChinaIPTV` + `iptv-org cn/zho` + 4K 卫视源）
     - **日韩 / 新加坡 / 马来西亚 / 泰越 / 美英 / 欧洲 / 加澳 / 全球新闻体育纪录音乐**。

4. **TV Studio 剧院级界面重构（`page_live.py`，严格对齐 COZONE Design #02 黑白极简 + `#22D3EE` 冷色微动效）**
   - **顶部地区快切芯片栏**：横向一键切换「⚡ 精选秒开 / 台湾 / 香港 / 澳门 / 大陆卫视 / 全球华语 / 日本 / 韩国 / 新马 / 东南亚 / 美国 / 英国 / 欧洲 / 新闻 / 体育 / 纪录片 / 音乐 / 全球总表 / 官方网页台 / 导入源」。
   - **左侧全高 EPG 频道边栏（360–420px）**：默认直接展示「📺 频道列表」而非 14 张文字卡片墙；支持搜索、国家/分类/状态筛选；默认「智能全部（可用优先排序）」——已验证/可达频道置顶，未检测频道可直接点击播放，失效频道沉底，彻底消灭“打开一片空白”。单击即播，行内紧凑收藏星标。
   - **右侧全景播放舞台（≥80% 视觉面积）**：播放器居于绝对主角地位，下方仅保留紧凑单行播控与状态栏（频道名、状态/分辨率/延迟胶囊、换备用源、下一可用台、收藏、复制诊断、失败自动换台开关）。
   - **同频道多线路智能容灾**：频道分组标准化剥离 `线路1/2`、`(1080p)`、`HD`、`备用` 后缀，单线失效优先无缝切同频道备用线（如翡翠台 线路1 → 线路2 → 线路3），再切同类可用台。

---

## 二、验收与交付硬门禁

1. **单元测试与回归**：Proxy / MediaTransport / Live / Cinema / Studio 全量串行回归 **100% 通过**。
2. **真机连通与解码实测**：
   - `probe_channels(FEATURED_LIVE_CHANNELS)` 在 `< 8s` 内识别出 `>= 15` 个真实可达频道（零 `直播流媒体前缀为空` 误报）。
   - `QMediaPlayer` + `LocalCinemaProxy(public_only=True)` 在 `< 3s` 内真实解码台湾（民视新闻、台视、TVBS-Asia）与香港（翡翠台、港台电视 31 1080p、凤凰中文）视频画面（`hasVideo() == True`）。
3. **视觉走查**：暗色与亮色主题下截取 `1280×820` 与 `940×760` 实机渲染图确认无裁切、无重叠、对比清晰。
4. **标准发布流水线**：执行 `ship.ps1 -Version 0.71.0 -Commit <SHA>` 完成 Full + Lite 构建、`selfcheck`、`native-probe js`、`gui-exit-gate`、桌面 `COZONE 便携测试包\v0.71.0` + `COZONE便携包` 同步、桌面全部快捷方式刷新与回读校验、LZX 压缩、GitHub Release 上传并启动实机验证。
