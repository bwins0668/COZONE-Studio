# v0.45 音乐模块：分享短链解析 + 歌单收藏 + 可选批量/增量下载

## 一、分享短链解析（手机 App / 电脑客户端）

**根因**：`core/music_playlists.parse_ref` 只识别 canonical 页面地址
（`y.qq.com/n/ryqq/playlist/…`、`albumDetail/…`、`music.163.com/playlist?id=…`）。
手机/电脑客户端分享出来的是短链（`https://c6.y.qq.com/base/fcgi-bin/u?__=…`、
`163cn.tv/…`），路径里没有歌单/专辑 ID，直接抛"只支持 QQ音乐的歌单或专辑链接"。

**修复**：`fetch_playlist` 先识别短链（`_is_share_link`），用受控匿名传输
`_resolve_share_link` 跟随跳转得到 canonical 地址（不跳转时从正文 canonical
链接提取），再走同一 `parse_ref` → 接口解析链路。实测用户链接
`c6.y.qq.com/base/fcgi-bin/u?__=JGiPkpPKqrGG` → `y.qq.com/n/ryqq_v2/playlist/9668913255`
→ 歌单《收藏2》108 首解析成功。手机与电脑客户端短链同走此链路。

## 二、歌单收藏（新增 `core/music_favorites.py`）

- 持久化于 `%APPDATA%/OmniGrab/music_playlist_favorites.json`，`core.durable`
  原子写 + `.bak`，损坏 fail-closed。
- 记录来源/类型/ID/标题/作者/封面/规范引用（`qq:ID` 等）/已下载曲目 ID 集合。
- 同 key 重复收藏保留已下载记录（增量基础）。

## 三、界面与批量/增量下载（`gui/music_workspace.py`）

- 歌单栏新增「我的收藏歌单」「收藏当前歌单」按钮。
- 「收藏当前歌单」弹窗可选 **增量下载（只下载未下载过的新歌）**，"仅收藏"/"收藏并下载"。
- 「我的收藏歌单」管理弹窗：打开（重新解析）/ 增量下载 / 全部下载 / 删除。
- 批量下载沿用既有"全选 + 下载选中"（ExtendedSelection 多选），并重构出
  `_start_batch(items)` 供收藏增量/全部复用。
- 下载成功自动 `mark_downloaded` 归属到当前收藏，下次增量只补新增。

## 四、测试与回归

- 新增 `tests/test_v045_music_favorites.py`（8 项）：canonical/短链识别、跳转与
  正文提取、短链端到端、收藏 roundtrip/去重/增量/损坏 fail-closed、GUI 收藏按钮/
  增量批量/下载归属。
- 音乐相关回归（v030/v032/v036/v037/v044）71 项绿；ruff 全绿。
- 全套回归见交付补记（遗留 38 项为 v0.13–v0.26 年代耦合 pin/e2e 维护债，与本轮无关）。

## 五、交付

v0.45.0 full/lite 双 ZIP → 桌面「OmniGrab 便携测试包\v0.45.0」+ SHA256SUMS.txt +
测试说明.txt；安装 full 至 `%LOCALAPPDATA%\Programs\OmniGrab-v0.45.0`；桌面
「OmniGrab v0.45.0.lnk」/「OmniGrab 最新版.lnk」更新并读回；安装版 --selfcheck exit 0。
