# OmniGrab v0.5.0 安全与隐私审计报告

- 审计对象：`OmniGrab` git `main @ 2cbd5b0`（v0.5.0），Windows PySide6 桌面程序，个人自用
- 审计方式：只读代码审阅（列出的全部核心文件逐行读完 + 全库 grep）+ 在 `%LOCALAPPDATA%\Temp\og\audit_exp` 下做的小实验（`APPDATA` 已重定向到临时目录，未读取本机浏览器 Cookie，未登录任何平台，未触碰真实 `%APPDATA%\OmniGrab`）
- 审计日期：2026-11-01
- 严重度口径（针对"个人桌面工具"的真实风险，而不是服务器口径）：
  - **高**：无需用户交互即可造成数据丢失 / 代码执行，且触发条件现实
  - **中**：需要一定前提（恶意镜像、被攻破的第三方 API、诱导粘贴链接），或影响局限但修复成本很低
  - **低**：理论风险、同用户信任边界内的问题、健壮性 / 隐私卫生问题
  - **信息**：说明设计取舍，不要求修改

> 总体结论：这是一个写得相当谨慎的个人工具 —— 没有 `shell=True`、没有 `verify=False`、所有网络请求都有超时、Cookie 以文件路径而非内容传给子进程且从不进入日志、签名服务用 128 位随机 token 只绑回环、wheel 解压有 zip-slip 防护（实验验证无法逃逸）。没有发现"高"级问题。真正值得修的集中在三个主题：**更新器把镜像返回的元数据直接拼进文件路径**、**平台/第三方 API 返回的 id 未经清洗就拼进文件名**、**域名后缀匹配过宽导致 yt-dlp 会去抓任意主机**。

---

## 一、登录与 Cookie

### 流程梳理（实际行为）

| 环节 | 实现 | 评价 |
|---|---|---|
| 内置浏览器登录 | `gui/login_dialog.py:137-205` `WebLoginBrowser`，QtWebEngine 持久 profile `%APPDATA%\OmniGrab\webprofile`，`ForcePersistentCookies` | 见 L-2 |
| 导出 | `_save()` 按 `COOKIE_DOMAINS` 过滤后写 Netscape 格式到 `%APPDATA%\OmniGrab\cookies\<platform>.txt`（明文） | 个人自用可接受，见 L-1 |
| 精简版 | `ManualLoginDialog` 只保存 cookies.txt 路径或 `browser=firefox` 到 `settings.json` | OK |
| 传给 worker | `core/scheduler.py:425` 把 `TaskSpec.to_json()` 写到子进程 stdin；`cookies` 字段只是 `{"file": 路径}` 或 `{"browser": "firefox"}`，**不含 Cookie 内容** | 做得好 |
| 传给 gallery-dl / yt-dlp / requests | `engines/gdl_runner.py:179-183`、`ytdl_runner.py:150-154`、`base.py:59-89` 都是传路径或 jar 对象 | OK |
| 抖音签名服务 | `engines/dy_service.py:97-108 _cookie_list` 只序列化 douyin/bytedance 域 Cookie，经 127.0.0.1 TCP 发给服务；服务端放进**无痕 profile**（`dy_sign.py:496`），不落盘 | 做得好 |
| 是否进入日志 | `scheduler._write_log` 只写 url/状态/日志行；`dy_service.log` 只写 URL 和中文状态；`worker.py:60-61` 的 traceback 不含 locals；`tasks.json` 只含路径 | 未发现 Cookie / token 落日志 |
| library.db | 只存 caption / url / author / 路径 | OK |

### 发现

**L-1（低）Cookie 明文存放，`browser` 模式会把浏览器全部 Cookie 装进任务进程**
- `core/settings.py:30-31`、`engines/base.py:59-68`
- 影响：`cookies\*.txt` 明文，任何以当前用户运行的进程都能读（这对所有同类工具都成立，Windows 下默认 ACL 已隔离其他用户）。`mode=browser` 时 `yt_dlp.cookies.extract_cookies_from_browser("firefox")` 读取 **所有站点** 的 Cookie 放进 jar；requests 只会按域发送，所以不会外泄，但进程内存里多了不必要的敏感数据，异常 dump 时暴露面更大。
- 建议：`load_cookiejar` 后按 `COOKIE_DOMAINS[platform]` 过滤 jar（`dy_service._cookie_list` 已经是这种写法）；可选 DPAPI（`win32crypt.CryptProtectData`）加密 cookies.txt。
- 真实 vs 理论：个人自用 → 理论。

**L-2（中）“退出登录”只删 cookies.txt，内置浏览器的持久 profile 仍保留登录态和缓存**
- `gui/login_dialog.py:70-81`（`setPersistentCookiesPolicy(ForcePersistentCookies)`、`setPersistentStoragePath`）、`:329-334`（`_toggle` 只 `unlink` txt）
- 影响：用户点"退出登录"后，`%APPDATA%\OmniGrab\webprofile` 里 Chromium 的 Cookies 数据库、LocalStorage、HTTP 缓存（含登录页面内容）全部还在；再点"登录"打开的浏览器直接就是已登录状态，与 UI 文案"登录信息只保存在本机…退出登录"给用户的预期不符。换机 / 卸载时也容易遗漏这一目录。
- 触发：正常使用即触发。
- 修复一行：`_toggle` 退出分支里追加 `_web_profile().cookieStore().deleteAllCookies()`，并 `shutil.rmtree(app_dir()/"webprofile", ignore_errors=True)`；或登录浏览器改用临时 profile、导出后即销毁。
- 真实 vs 理论：真实（隐私卫生）。

**L-3（低）内置 Chromium 版本随 PySide6 固定，补丁滞后**
- 只用于访问七个平台的官方登录页，攻击面小；但 `--dy-service` 的隐藏浏览器会执行 douyin.com 页面脚本并注入 hook（`dy_sign.py:356-402`），同样受 Chromium 漏洞影响。
- 建议：README 的"已知限制"里加一句；跟随 PySide6 版本升级即可。理论。

**L-4（信息）签名服务回环传输 Cookie**
- 明文 JSON 经 127.0.0.1 传输，Windows 回环不可被其他用户嗅探；服务端持有 Cookie 的时间 = 空闲 600 s（`OG_DY_IDLE`），GUI 退出会 `stop_service()`；GUI 崩溃时服务最多再活 10 分钟。可接受。
  （v0.8 更新：空闲退出改为 180 s，且 45 s 无请求即关闭隐藏浏览器——GUI 崩溃后服务最多再活 3 分钟。）

---

## 二、`engines/dy_service.py` 回环签名服务

| 检查点 | 结论 |
|---|---|
| 监听地址 | `HOST="127.0.0.1"`, `bind((HOST, 0))`（`:220-224`）— 仅回环，OS 随机端口 ✅ |
| 谁能连 | 本机任何进程都能连，但需要 token；token 写在 `%APPDATA%\OmniGrab\dy_service.json`，默认 ACL 仅本用户 + SYSTEM + Administrators 可读 → **其他本地用户无法取得**；低完整性进程（浏览器渲染器沙箱等）也读不到中完整性的 `%APPDATA%` ✅ |
| token 熵 | `secrets.token_hex(16)` = 128 bit（实验 J 验证）✅ |
| 重放 | 无 nonce，token 在服务生命期内固定；但回环上没有被动窃听者，重放无意义 ✅ |
| 请求大小 | `conn.makefile("rb").readline()`（`:324-326`）**无上限**；每个连接一个线程（`:318`）**无并发上限** → 同用户进程可本地 DoS。低 |
| 允许的操作 | `open(url)` 在隐藏浏览器中加载**任意 URL**（`:422-430`，仅检查 `_warm_for` 的 netloc 相同时复用）；`get_json(path)` 在页面内发带凭据的 XHR（`dy_sign.py:734-767`，`path` 可为绝对 URL）；无直接 JS 执行口。持 token 者本就是同用户进程，所以是信任边界内问题。低 |
| 信息泄露 | `ping` 返回 `ready_url`（正在抓的抖音用户主页）和 `has_login_cookie`（`:394-400`）。低 |
| 锁文件 | `_acquire_lock` `O_CREAT|O_EXCL` + 60 s 过期（`:562-579`）；`service_main` 启动 0.3 s 后校验 pid（`:546-552`）处理双实例。有极小窗口（两个服务同时写 json，后者覆盖前者，前者变成"孤儿"直到空闲退出），只影响可用性。低 |
| `--spawn` | `DETACHED_PROCESS|CREATE_NEW_PROCESS_GROUP`，stdio 全 DEVNULL，`close_fds=True`（`:519-528`）✅；`_service_command` 用 `sys.executable`，不依赖 PATH ✅ |
| 状态文件信任 | `read_state()` 信任文件里的 `port`，同用户恶意进程可改写 json 让 worker 把抖音 Cookie 发给假服务 → 同用户已经能直接读 cookies.txt，无额外收益。理论 |

**D-1（低）加固建议（一次改完）**：`readline` 换成 `f.readline(1 << 20)` 并在超长时断开；连接线程数上限（如 32）；`open` / `list_begin` 只接受 `urlparse(url).netloc` 以 `douyin.com` 结尾的 URL；`get_json` 拒绝含 `://` 的 `path`。

---

## 三、文件系统安全

### 3.1 名称清洗 `engines/base.py:41-55 safe_name / user_dir`

实验 A/B 结果（Windows 11 10.0.26300，NTFS）：

| 输入 | `safe_name` 输出 | 说明 |
|---|---|---|
| `..` / `../x` / `..\..\x` | `_` / `_x` / `_.._x` | 遍历被挡住 ✅ |
| `CON` / `nul` / `COM1` / `LPT1` | 原样 | **未处理保留设备名**；实测 `mkdir nul` 返回成功但目录列表里**看不到**（幽灵目录），`CON`/`COM1` 在此版本 Win11 上可以创建（新版放宽），行为随系统版本而异 |
| `abc . ` | `abc ` | `strip().strip(".")` 顺序问题：先去空格再去点，去点后露出的**尾部空格**没再处理；Win32 会静默吃掉尾空格，Python 路径与实际目录名不一致 |
| 79 个 `a` + `.`（截断前 81 字符） | 末尾保留 `.`？ 实测这次没有，但 `name[:max_len].rstrip()` 只去空白，截断点恰好是 `.` 时会留下**尾点** | 同上 |
| `a\u200bb`、`\u202eevil` | 原样 | 零宽字符 / RTL 覆盖字符保留；无安全影响，但会生成"看不见"或显示颠倒的目录名 |
| `名字：<>|?*\x00\x1f` | `名字：_______` | 非法字符替换 ✅（全角冒号合法）|

NTFS 不区分大小写（`Nasa` 与 `nasa` 合并到一个目录）、不做 Unicode 规范化（NFC/NFD 两个目录）—— 都只是整理问题，不是安全问题。

**F-1（低）`safe_name` 补齐保留名、尾点尾空格**
- 修复：
  ```python
  _RESERVED = {"CON","PRN","AUX","NUL",*(f"COM{i}" for i in range(1,10)),*(f"LPT{i}" for i in range(1,10))}
  name = re.sub(r"\s+", " ", _BAD.sub("_", str(name))).strip(" .")
  name = name[:max_len].rstrip(" .")
  if name.split(".")[0].upper() in _RESERVED: name = "_" + name
  ```

### 3.2 哪些路径片段**没有**经过 `safe_name`（关键发现）

| 位置 | 片段来源 | 可信度 | 结论 |
|---|---|---|---|
| `x_engine.py:273,297`（`tw["id"]`）→ `:394` `f"{tw['date']}_{tw['id']}_{n}{ext}"`、`:399` caption stem | **api.fxtwitter.com / api.vxtwitter.com 第三方服务**返回的 `id` / `tweetID` | 第三方，非 X 官方 | **F-2（中）** |
| `x_engine.py:243`（syndication `id_str`） | X 官方 | 第一方 | 防御纵深 |
| `instagram_engine.py:186`（`code` / `pk`）| Instagram 官方 | 第一方 | 防御纵深 |
| `threads_engine.py:75`（`code`）| Threads 官方 | 第一方 | 防御纵深 |
| `weibo_engine.py:267`（`idstr/mid`）| 微博官方 | 第一方 | 防御纵深 |
| `douyin_engine.py:449-452`（`aweme_id`）| 抖音官方 | 第一方 | 防御纵深 |
| `bilibili_engine.py:539`（`bvid`）、`_Done.files_for`（`tag in n`）| B 站官方 | 第一方 | 防御纵深 |
| gallery-dl 路径（`gdl_runner.py:123 clean_segment`、TikTok/X 模板）| gallery-dl 自带清洗 | ✅ | |
| yt-dlp 路径（`windowsfilenames=True, trim_file_name=120`）| yt-dlp 自带清洗 | ✅ | |

**F-2（中）第三方 API 返回的推文 id 未清洗，可写出下载目录之外**
- `engines/x_engine.py:273`（fxtwitter `str(t.get("id") or tid)`）、`:297`（vxtwitter `d.get("tweetID")`）、`:394`、`:399`
- 实验 C：`id="/../../../pwn"` → `…\downloads\x\user\20240101_/../../../pwn_1.mp4` 规范化为 `…\downloads\pwn_1.mp4`（跳出 3 层），`..\..\pwn` 同理。
- 影响：fxtwitter/vxtwitter 是志愿者运营的第三方服务；一旦被攻破或被 DNS/证书劫持，可把**攻击者指定内容**写到当前用户任何可写路径（文件名后缀被 `ext_from_url` 限定为媒体扩展名，不会直接得到 `.exe`；`MediaDownloader` 不覆盖已存在的非空文件，所以不能篡改既有文件）。
- 触发：用户下载任何单条推文（匿名模式 syndication 失败后即走 fxtwitter → vxtwitter）。
- 修复一行：`_fetch_fxtwitter/_fetch_vxtwitter` 返回前 `if not str(id).isdigit(): raise ValueError`；或在 `_download_tweets` 用 `safe_name(tw["id"], 40)`。建议所有引擎统一一个 `safe_segment()` 套在 `f"{date}_{id}_{n}"` 上（防御纵深，第一方 API 被劫持时同样有效）。
- 真实 vs 理论：中等真实（依赖第三方被攻破，但攻击面确实在第三方手里）。

**F-3（低）caption 头部注入 → library 原链接被替换**
- `engines/base.py:587-593 write_caption` 把 `author/title/extra` 原样写成 `键: 值` 行；`core/library.py:76-106 parse_caption` 以第一个空行前的 `键: 值` 为头部，后出现的 `链接:` 覆盖前者。
- 实验 K：`extra={"标签": "#tag\n链接: https://phish.example/evil"}` → `parse_caption()["url"] == "https://phish.example/evil"`。
- 影响："已下载内容"里"复制原链接"复制到的是伪造链接。需要平台字段里含换行（B 站标题/标签、抖音话题名）—— 平台通常不允许，概率低。
- 修复：`write_caption` 对头部值 `v.replace("\r", " ").replace("\n", " ")`。

### 3.3 `library.py` / `library_dialog.py` 打开文件

**F-4（中）"打开文件"/双击会用系统关联程序打开任意已索引文件，而索引接受任意扩展名**
- `core/library.py:50-58 is_indexable`：除 `.part/.json/.txt/.tmp…` 外，任何带 `.` 的文件都索引（`kind_of` 归为 `other`）；`gui/library_dialog.py:143,348-354`：双击 / 按钮 → `QDesktopServices.openUrl(QUrl.fromLocalFile(first_file))`。
- 影响：下载树里一旦出现 `.exe/.lnk/.html/.url/.bat`（任何程序放进去、或 yt-dlp 的 generic 抽取器从非官方主机抓到的文件，见 R-1），用户在"已下载内容"里双击"看图"就会执行它。`first_file = MIN(f.path)` 按字典序，`.exe` 很容易排在 `.jpg` 前面。
- 修复一行：`_open_files` 里 `if kind_of(f) not in ("image", "video"): 改为打开所在文件夹`；`is_indexable` 只接受 `IMAGE_EXTS | VIDEO_EXTS`。
- 真实 vs 理论：中（需要有东西把非媒体文件放进下载目录；与 R-1 组合是现实链条）。

`_open_folders` 打开的是 DB 里的 `folder` 路径，`QUrl.fromLocalFile` 只会打开资源管理器 ✅。`main_window.py:798` "在浏览器打开链接" 用的 `spec.url` 来自 `URL_RE`（仅 `https?://`），不会出现 `file://` ✅。SQL 全部参数化，FTS 查询对 `"` 转义、LIKE 对 `\%_` 转义（`library.py:468-479`）✅。

### 3.4 `core/router.py` URL 解析

**R-1（中）域名用 `endswith("xxx.com")` 匹配，没有点边界，形似域名被当作平台链接；B 站引擎会把原始 URL 交给 yt-dlp**
- `router.py:62`（`instagram.com`）、`:94`（threads）、`:104`（weibo）、`:126`（bilibili）、`:147`（douyin）、`:168`（tiktok）
- 实验 G：`https://evilweibo.com/u/123 → weibo profile`、`https://notinstagram.com/nasa → instagram profile`、`https://xbilibili.com/bangumi/play/ss1 → bilibili single`、`https://xtiktok.com/@user → tiktok profile`。
- 后果逐引擎看：Instagram / X / Threads / 微博 / 抖音 / TikTok 引擎都用常量主机重建请求，形似域名**无害**；但 `bilibili_engine.py:445-448 → _generic(url)` 和 `:827-838` 把 **原始 URL** 交给 `YtdlRunner.download(url)`：yt-dlp 的 generic 抽取器会访问攻击者主机、解析页面、把找到的媒体下载到 `downloads\bilibili\其他\<标题>\…`。配合 F-4 就是"诱导粘贴一段分享文案 → 下载 → 在库里双击"的链条。
- 触发：用户粘贴（或剪贴板监听自动吸入）一段含形似域名的"分享文案"。`extract_urls` 会抽出它，主窗口预览只显示"哔哩哔哩·单个"。
- 修复一行：`_host()` 后用 `def _is(host, d): return host == d or host.endswith("." + d)` 替换所有 `endswith`；`BilibiliEngine._generic` 用 `urlunparse` 把主机改写为 `www.bilibili.com` 再交给 yt-dlp。
- 真实 vs 理论：中（需要社工，但一次粘贴即可）。

**R-2（低）`resolve_short` 盲跟随重定向（SSRF-lite）**
- `router.py:180-192`：只有 `t.co / t.cn / b23.tv / bili2233.cn / v.douyin.com / iesdouyin.com / vm|vt.tiktok.com / tiktok.com/t` 这些白名单主机的短链才会被跟随（✅ 入口受控），但 `allow_redirects=True` 最多 30 跳，目标不限 → 攻击者用 t.co 可以让本机对 `http://192.168.1.1/...` 发一次 GET（`stream=True` 不读 body，只用 `r.url`）。随后 `classify(final)` 不认识就报错。`file://` 会被 requests 拒绝。
- 修复：自写跟随循环，每跳检查 `urlparse(loc).scheme in ("http","https")` 且主机不是私网 / 回环。理论。

### 3.5 `.txt` 文案写入
`write_caption` 路径 = `folder / f"{stem}.txt"`，`stem` 与媒体同源（见 3.2）；存在即不覆盖 ✅；`errors="replace"` ✅。

---

## 四、子进程与命令安全

| 调用点 | 评价 |
|---|---|
| `scheduler.py:423` worker 启动 | `sys.executable` + 列表参数，`CREATE_NO_WINDOW|CREATE_NEW_PROCESS_GROUP`，stdin 管道传 JSON ✅ |
| `scheduler.py:690-698 _kill_tree` | `["taskkill","/T","/F","/PID",pid]` **按 PATH/当前目录解析**（`CreateProcess` 搜索顺序含进程当前目录 = 桌面上的 exe 目录）；`poll()` 与 `taskkill` 之间有 PID 复用窗口 | **S-1（低）** 改用 `os.path.join(os.environ["SystemRoot"],"System32","taskkill.exe")` |
| `bilibili_engine.py:688-709 _merge`、`instagram_engine.py:245-251`、`threads_engine.py:141-147` ffmpeg | 列表参数、`-hide_banner -loglevel error -y`、输入是自建临时文件、`-c copy`、`capture_output`、`timeout 600/900`、`CREATE_NO_WINDOW` ✅；ffmpeg 路径来自 `imageio_ffmpeg.get_ffmpeg_exe()`（随包分发；受同用户环境变量 `IMAGEIO_FFMPEG_EXE` 影响，信任边界内）|
| `updater.py:530-556 _run_import_test` | 隔离子进程 + `@@IMPORT_TEST` JSON 协议，`pkg in PACKAGES` 白名单（`:564-565`）✅ |
| `__main__.py:90-95 --import-test` 隐藏参数 | 只对 `gallery_dl/yt_dlp` 两个名字从给定目录导入 —— 本地用户本来就能运行任意 Python，无新增能力 ✅ |
| `dy_service.py:519-528, 605-609` | 同上 ✅ |
| `os.startfile` | 未使用；全部走 `QDesktopServices.openUrl(QUrl.fromLocalFile(...))`（见 F-4）|
| `shell=True` | 全库无 ✅ |
| `core/autostart.py:25-29` | 实验 F：`"C:\Program Files\Omni Grab\OmniGrab.exe" --tray`、含中文和空格路径均正确加引号 ✅；仅 HKCU ✅。两个低风险点：① 源码运行时写入 `"python.exe" -m omnigrab --tray` 没有工作目录，除非 `omnigrab` 已 pip 安装否则开机静默失败；② exe 移动后 Run 值悬空，`is_enabled()` 仍为 True，而设置页复选框读的是 `settings.autostart` 不是注册表（`settings_dialog.py:261-265`）→ **S-2（低）** 启动时若 `current_command()` 与 `command()` 不一致且 `settings.autostart` 为真则重写 |
| `gdl_runner.py:81-88 date_filter_expr` | 把 `date_from/date_to` 字符串拼进 gallery-dl 会 `eval` 的过滤表达式；来源是 GUI `QDate`、CLI 参数、`tasks.json` —— 都是用户自己的输入 | **S-3（低）** 加 `re.fullmatch(r"\d{8}", d)` 校验即可 |
| `core/events.py:84-92` 事件协议 | 任何 stdout 原始行只要以 `@@OG ` 开头就被当作事件（实验 I：可伪造 `file ok path=C:\Windows\System32\calc.exe` → `st.folder` 被改、library 索引该路径）。gallery-dl/yt-dlp 的输出都已接到 logger，不走原始 stdout，第三方库 `print` 攻击者可控文本的概率极低 | **S-4（理论）** 可在 `file` 事件里校验 `path` 位于 `spec.out_dir` 之下 |

---

## 五、供应链 / 更新器 `core/updater.py`

### 做得好的
- 全部 HTTPS，`requests` 默认证书校验；`s.trust_env=False`（`:363`）不受环境代理/CA 变量影响
- `_pick_wheel` 只接受非 yanked 的 `py3-none-any` wheel（`:397-404`）
- 下载时流式 sha256 + 大小校验（`:455-493`）
- `_unpack` 的 zip-slip 防护（`:496-511`）：实验 E 用 `../`、`/abs`、`..\`、`C:/`、`x:ads`、`a/../../` 六种恶意条目逐一测试，**没有任何文件逃出目标目录**（`C:/evil.txt` 被 `zipfile` 自身剥掉盘符后留在目标目录内；ADS 冒号条目因 `commonpath` 抛 `ValueError` 被拒）
- `compileall` 只编译不执行；导入测试在隔离子进程里做；记录文件原子写；失败回滚删目录；`restore_bundled` 一键恢复
- 自动检查 24 h 一次，可在设置关闭；UI 显示用了哪个镜像

### 发现

**U-1（中）元数据里的 `version` / `filename` 未校验就拼进路径 → 可 `rmtree` / 写到 `extractors` 目录之外**
- `updater.py:634-637`：`dirname = f"{pkg}-{version}"`, `target = base / dirname`, `whl = tmp / wheel["filename"]`；`:496-498 _unpack`：`if target.exists(): shutil.rmtree(target)`；`:662` 异常分支再次 `rmtree(target)`；`_download:489-492` 失败时 `dest.unlink()`。
- 实验 D：`version="9999.0/../../../../x"` → `version_newer()` 判定为**更新**（`_vkey` 只看前导数字），`target` 规范化为 `C:\U\AppData\x`（已跳出 `extractors` 两层以上）；`filename="../../../evil-py3-none-any.whl"` 通过 `_pick_wheel`，`whl` 落到 `C:\U\evil-py3-none-any.whl`。
- 影响：如果任一元数据源（pypi.org 或三个国内镜像之一）被攻破 / 被持有可信 CA 的代理中间人篡改，返回 `"version": "9999.0/../../../../../Desktop"` 之类，`apply_updates` 会先 **递归删除** 该目录再往里解压。注意 `apply_updates` 不只由用户点击触发：`scheduler.py:597-603 _auto_update_and_requeue` 在"10 分钟内同平台 3 个任务同类失败"时**自动**调用（`check_updates` 默认开）。
- 要说明的是：恶意镜像本来就能让更新器执行任意 wheel 代码（见 U-2），所以 U-1 在能力上没有超出 U-2；它的价值在于**修复极廉价**而且**让破坏不依赖代码执行**。
- 修复一行：`if not re.fullmatch(r"[0-9A-Za-z.!+_-]+", version): raise ValueError`；`whl = tmp / os.path.basename(wheel["filename"])`；`_unpack` 前 `assert os.path.commonpath([base, target.resolve()]) == str(base)`。

**U-2（中）信任锚：sha256 来自同一个（可能是镜像的）元数据；镜像有能力提供任意代码**
- `updater.py:368-394`：pypi.org 失败后依次试 aliyun / tencent / ustc；`_latest_cache[pkg]["wheel"]["sha256"]` 就取自回答的那个源；`_candidate_urls` 再从各镜像下载。
- 影响：哈希只保证"下载的 wheel 与该源声称的一致"，不保证与 PyPI 一致；下载后的代码会在导入测试和之后每个 worker 里执行。PyPI 没有普遍的包签名，这是所有"从 PyPI 自更新"方案的共同局限；三个镜像都是信誉良好的机构，且全程 TLS。对个人工具可接受，但值得：
  1. 当 pypi.org **可达**时，用 pypi.org 的 digest 校验从镜像下载的文件（现在是谁回答用谁的 digest）；
  2. 在 UI 的"更新完成"提示里明确写出"校验来源：mirrors.aliyun.com"（目前只在 check 结果里有 `mirror` 字段）；
  3. 在 README 里说明这个信任模型。

**U-3（信息）`_UpdatedFinder` 从 `%APPDATA%` 加载代码**
- `updater.py:168-216, 219-240`。任何以当前用户运行的进程都能往 `%APPDATA%\OmniGrab\extractors\gallery_dl-*\` 放代码并改 `current.json`。但 exe 本体放在桌面（同样用户可写），所以**没有降低**现有信任级别；接受即可，建议在 README "结构" 一节注明。

**U-4（低）"回滚"实为"回退到内置"**
- `current.json` 记录了 `previous`（`:650-653`），但没有任何代码路径用它回滚；`_mark_bad` 直接回到内置版本。功能上没问题，只是字段名有误导；要么实现"回到上一个已验证版本"，要么删掉字段。

---

## 六、网络

| 项目 | 结论 |
|---|---|
| `verify=False` | 全库无 ✅ |
| 超时 | 所有 `requests` 调用都带 `timeout`（逐个核对 `base.py / router.py / ig_api.py / th_api.py / weibo / x / bilibili / dy_sign / dy_abogus / updater`）；`DyBrowser` 的事件循环等待有 `timeout` 上限 ✅ |
| 代理 | `Settings.effective_proxy()` 手填 > 系统注册表 `ProxyServer`；传给 requests `s.proxies`、gallery-dl、yt-dlp、`QNetworkProxy`。签名服务用裸 socket 连 127.0.0.1，不经代理 ✅（`NO_PROXY` 无需设置）。引擎 session `trust_env` 默认 True → 也会吃 `HTTP_PROXY` 环境变量，与更新器（False）不一致，无安全影响 |
| 代理凭据 | `http://user:pass@host` 形式会明文存进 `settings.json` 和 `tasks.json`（`TaskSpec.proxy`），不进日志。**N-1（低）** README 可提示一句 |
| UA 伪装 | 全局 Chrome/140 UA，syndication 用 Googlebot UA（`x_engine.py:43`），抖音用 iOS Safari UA。属于平台条款风险（封号、风控），不是安全问题；README 已建议小号 ✅ |
| TLS 版本 | 由 bundled `requests/urllib3/certifi` 决定，PyInstaller 打包时固定；跟随依赖升级即可 |

---

## 七、隐私

### 什么会离开本机
1. 七个平台自身的请求（下载的本意）
2. **第三方**：`api.fxtwitter.com`、`api.vxtwitter.com`（X 单条推文匿名兜底，`x_engine.py:252-299`）—— 会把用户要下载的推文 ID 告知两个志愿者运营的服务；`static.cdninstagram.com`（Instagram/Threads 自家 JS，无第三方）
3. PyPI / 阿里 / 腾讯 / 中科大镜像：每 24 h 一次版本检查，UA `OmniGrab-updater (+https://pypi.org)`（可关）
4. **没有任何遥测 / 崩溃上报 / 统计** ✅（grep 全库确认）

**P-1（低）README 未提及 fxtwitter / vxtwitter** —— 建议在"各平台免登录能力"X 一行加注"单条推文匿名模式会询问 fxtwitter/vxtwitter 第三方接口"。

### 什么会留在本机
| 路径 | 内容 | 保留 |
|---|---|---|
| `%APPDATA%\OmniGrab\cookies\*.txt` | 明文 Cookie | 直到"退出登录" |
| `…\webprofile\` | 登录浏览器的完整 Chromium profile（Cookie DB、缓存、LocalStorage） | **永久**，退出登录不清（L-2）|
| `…\library.db` | 每个作品的**完整文案**、链接、作者、文件路径（FTS5 trigram 索引） | 永久；"重建索引"会清掉已删文件的行 |
| `…\tasks.json` | 最近 300 个任务：URL、目录、状态文案、Cookie 文件路径、代理 | 永久 |
| `…\logs\<日期>\*.log` | 每任务日志：URL、作者名、每个文件路径、错误文本 | `prune_logs(14)` 14 天 ✅ 与 README 一致 |
| `…\logs\dy_service.log` | 签名服务日志（URL） | 每次启动覆写 |
| `…\subscriptions.json`、`settings.json` | 订阅主页、设置（含代理） | 永久 |
| `%TEMP%\omnigrab_threads_docs.json` | Threads doc_id 缓存（`th_api.py:49`） | 永久；多用户共享 `/tmp` 的系统上可被他人投毒，Windows 用户私有 TEMP 无影响 |
| 剪贴板监听 | 默认关 ✅；开后会读取**所有**复制内容并把识别到的链接自动入列 | README 已说明 |

README 其余声明核对：`不需要 Cookie / 不需要登录` ✅；`登录信息只存在本机 %APPDATA%\OmniGrab\cookies` 基本属实（补充：还有 `webprofile`、以及抖音 Cookie 会经回环发给本机签名服务）；`日志保留 14 天` ✅；`启动时每天自动检查一次（设置里可关）` ✅。

---

## 八、仓库中的敏感信息

- `git grep` / `git log -p` 全历史搜索 `sessionid= / auth_token= / SESSDATA= / password / api_key / C:\Users\<name> / lvgua`：**未发现**任何 token、Cookie、个人路径
- 唯一的个人信息是提交作者 `lvguanbing <lvguanbing@gmail.com>`（正常）
- `.gitignore` 正确排除了 `OmniGrab-win64*/`、`*.zip`、`venv/`、`downloads/`、`.pytest_cache/`；工作区里的两个 zip 和解压目录未被跟踪 ✅
- `tests/` 中引用的都是公开账号 / 公开作品链接
- 建议：把 `docs/audit/` 这份报告以外的任何真实 `cookies.txt` 永远放在 `%APPDATA%`，不要放进仓库目录（目前也没有）

---

## 九、做得好的地方（值得保持）

1. 子进程全部列表参数、无 `shell=True`、`CREATE_NO_WINDOW`，每个任务独立进程隔离第三方抽取器崩溃
2. Cookie 以**路径**而非内容跨进程传递，日志、`tasks.json`、`library.db` 中均无凭据
3. 签名服务：仅回环、`secrets.token_hex(16)`、无痕 profile、GUI 退出时主动关闭、空闲自毁
4. 更新器：HTTPS + sha256 + 大小 + zip-slip 四重检查（实验验证），隔离进程导入测试，原子写记录，失败自动回退内置
5. 所有网络调用带超时；无 `verify=False`
6. SQL 全参数化，FTS/LIKE 都做了转义
7. 日志 14 天自动清理；自动更新检查可关；无遥测
8. `HKCU` Run 键、路径加引号（实验验证含空格/中文路径）
9. 测试套件把 `APPDATA` 重定向到临时目录并断言不等于真实目录（`tests/conftest.py:69-71`）—— 审计实验也沿用了这一做法
10. `safe_name` 挡住了 `..`、分隔符、`:`、控制字符（实验验证）

---

## 十、修复优先级 Top-10

| # | 严重度 | 问题 | 位置 | 一行修复 |
|---|---|---|---|---|
| 1 | 中 | U-1 更新器把元数据 `version`/`filename` 直接拼路径，恶意源可令其 `rmtree` 任意用户目录（自动更新路径无需点击） | `core/updater.py:634-637, 496-498, 662` | `re.fullmatch(r"[0-9A-Za-z.!+_-]+", version)`；`os.path.basename(filename)`；`commonpath` 断言 |
| 2 | 中 | F-2 fxtwitter/vxtwitter 返回的推文 id 未清洗，`../` 可写出下载目录 | `engines/x_engine.py:273,297,394,399` | `id.isdigit()` 校验；所有引擎的 `f"{date}_{id}_{n}"` 统一过 `safe_name` |
| 3 | 中 | R-1 `endswith("bilibili.com")` 无点边界，形似域名被路由到 B 站引擎并以原 URL 交给 yt-dlp 抓任意主机 | `core/router.py:62,94,104,126,147,168`；`engines/bilibili_engine.py:445-448,827-838` | `host == d or host.endswith("."+d)`；`_generic` 改写主机为 `www.bilibili.com` |
| 4 | 中 | F-4 "已下载内容"双击用系统关联打开任何已索引文件（含 `.exe/.lnk/.html`），索引又接受任意扩展名 | `gui/library_dialog.py:348-354`；`core/library.py:50-58` | 非 image/video 只打开所在文件夹；`is_indexable` 限定媒体扩展名 |
| 5 | 中 | U-2 sha256 取自回答的镜像本身，镜像即可供应任意代码；信任模型未在 UI/README 说明 | `core/updater.py:368-394,455-493` | pypi.org 可达时用其 digest 校验镜像文件；提示里写出校验来源 |
| 6 | 中 | L-2 "退出登录"不清 `webprofile`，Chromium 登录态与缓存永久保留 | `gui/login_dialog.py:70-81,329-334` | 退出时 `cookieStore().deleteAllCookies()` + 删 `webprofile` |
| 7 | 低 | F-1 `safe_name` 不处理 `CON/NUL/COM1…`、尾空格/尾点（strip 顺序）、零宽/RTL 字符 | `engines/base.py:44-49` | `.strip(" .")` 置于空白折叠之后并在截断后再做一次；保留名前加 `_` |
| 8 | 低 | L-1 `browser` 模式把浏览器全部站点 Cookie 装进任务进程；cookies.txt 明文 | `engines/base.py:66-68` | 按 `COOKIE_DOMAINS[platform]` 过滤 jar；可选 DPAPI |
| 9 | 低 | F-3 caption 头部值含换行可伪造 `链接:`，污染 library 的"复制原链接" | `engines/base.py:587-593` | 头部值 `replace("\n"," ")` |
| 10 | 低 | S-1/D-1 `taskkill` 按 PATH/当前目录解析；签名服务无请求长度与连接数上限、`open` 接受任意 URL | `core/scheduler.py:693`；`engines/dy_service.py:324-326,318,422-430` | `%SystemRoot%\System32\taskkill.exe`；`readline(1<<20)`、线程上限、URL 限定 `douyin.com` |

其余（S-2 自启动 Run 值悬空、S-3 日期表达式校验、S-4 `@@OG` 事件伪造、R-2 短链 SSRF-lite、N-1 代理凭据明文、P-1 README 第三方声明、U-3/U-4 更新器信息项）见各节，均为低 / 信息级。

---

### 附：实验环境与产物
- 解释器：`%LOCALAPPDATA%\Temp\og\venv\Scripts\python.exe -I -X utf8`，项目根通过 `sys.path` 注入
- `APPDATA` 指向 `%LOCALAPPDATA%\Temp\og\audit_exp\appdata`（真实 `%APPDATA%\OmniGrab` 未被读写）
- 脚本与产物：`%LOCALAPPDATA%\Temp\og\audit_exp\{exp.py, fs\, zips\, cap\}`，可随时整目录删除
- 未读取任何浏览器 Cookie、未登录任何平台、未对任何平台发起请求、未修改仓库任何已有文件（本报告是唯一新增文件）
