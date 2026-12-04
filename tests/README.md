# OmniGrab 测试说明

## v0.18 发布检查

使用已安装且与锁文件匹配的测试环境，发布检查不安装依赖、不访问真实平台和用户账号。
全套分两阶段：`functional` 可并行，`timing` 将吞吐、进程时限、容量与关键升级/E2E全局串行运行。
两阶段之外默认仍为 `all`。发布时保存前后源码哈希，禁止崩溃 worker 自动重派；失败必须保留并调查。

```powershell
$py = 'C:\Users\lvgua\AppData\Local\Temp\og\venv-test\Scripts\python.exe'
$env:PYTHONPATH = (Get-Location).Path
$runDir = Join-Path $env:TEMP ("og-release-" + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $runDir | Out-Null
& $py -X utf8 tools/validation_snapshot.py docs/progress/evidence/release-before.json
if ($LASTEXITCODE -ne 0) { throw 'source snapshot failed' }
& $py -X utf8 tools/run_validation_phase.py --phase functional --out (Join-Path $runDir 'functional') --workers 10 --deadline 1800
if ($LASTEXITCODE -ne 0) { throw "functional failed; see $runDir" }
& $py -X utf8 tools/run_validation_phase.py --phase timing --out (Join-Path $runDir 'timing') --deadline 1800
if ($LASTEXITCODE -ne 0) { throw "timing failed; see $runDir" }
& $py -X utf8 tools/validation_snapshot.py docs/progress/evidence/release-after.json --compare docs/progress/evidence/release-before.json
if ($LASTEXITCODE -ne 0) { throw 'source changed during validation' }
```

`--og-evidence-dir=路径` 必须使用等号形式，且显式传入 `tests`：xdist 子进程在加载自定义选项前需要正确发现项目配置。
上述包装器生成此命令，保存完整 `pytest.log`、每阶段源码/依赖前后快照和真实退出码；整个命令30分钟超时后只终止自己创建的进程树，结果记124。
它同时检查源码改变，拒绝覆盖已有输出目录；setup/call/teardown各180秒的保护不涵盖controller或collection，所以外层总期限仍必要。
每轮使用新证据目录，外层另存完整 stdout/stderr 日志。JSONL记录每个worker的收集列表、setup/call/teardown、失败详情与退出状态；
独立 `.trace.log` 保存180秒停滞栈，超时以失败退出。Windows仍打开的文件在目录列表中长度可能暂为0，应实际读取内容核对进度。
执行前重新核对两阶段收集集：互不重叠，合并等于 `all`；不能沿用旧版本的固定数量。

默认使用 `--capture=sys`，Python输出仍按用例捕获。串行进程原生Qt/FFmpeg输出由外层日志保存；
xdist会将worker的原生输出送入NUL，故发布检查的证据插件在收集测试前将stdout/stderr改向固定 `.native.log`，整个进程生命周期保持句柄。
本机FFmpeg静态CRT会缓存原生stderr句柄；pytest默认fd捕获逐阶段关闭句柄，Windows复用为数据库句柄后，迟到的原生日志可写入数据库。
该机制有同DLL的释放/保留句柄阳性与阴性子进程证据，原失败库确有FFmpeg日志，但原整轮没有逐句柄轨迹，不能声称复原当时具体分配。
产品SQLite没有因此改写。
需要验证fd切换的测试必须独立子进程运行。不能在混合Qt/SQLite全套中覆盖为 `--capture=fd`。
显式 `capfd` / `capfdbinary` 夹具仍会切换原生句柄，不受sys默认保护，须在独立子进程中使用。
详见 [媒体捕获调查](../docs/progress/v018-media.md)。

## v0.15.0 批量队列验收

- `test_bulk_queue.py`：真实 SQLite 入库、格式 / 编码、身份去重、上限、取消、文件变化、中断整理、终态 / 中断恢复及分页。
- `test_scheduler_bulk_index.py`：活动 URL 索引、外部字典编辑、线程安全快照、后台线程退出后才能卸载，以及同 URL 并发入队只有一个成功。
- `test_bulk_dialog.py` / `test_bulk_input_integration.py`：后台整理与查询、固定 100 行分页、输入上限不截断、恢复整理、控制操作、登录后重试、媒体选项修复、普通 JSON 不含批量任务。
- `test_bulk_dispatch.py` / `test_bulk_dispatch_workers.py`：有界执行窗口、暂停 / 继续 / 取消、稳定 ID 与重启、单独暂停意图、JSON 所有权竞态，以及真实离线子进程的自动补队与结束回收。
- `test_bt_metadata_selection.py`：v1 / v2 / 混合磁链在文件选择生效前不请求媒体数据；原生元数据通知丢失、延迟和空间拒绝的路径也验证。

上述批量回归 113 项，另有 7 项 BT 元数据选择回归。百万条容量测试单独运行，避免和全套 / 打包争用机器；真实结果与命令见 [容量报告](../docs/bulk-capacity-v0.15.0.md)。冻结包的启动 / 退出测试还验证两个变体都初始化了独立的批量数据库。

## 运行

```powershell
# 安装测试依赖（pytest / coverage / ruff / pyinstaller 的锁定版本）
python -m pip install -r requirements-dev.txt

# 离线测试：不访问互联网。装了 pytest-xdist 时默认 10 个并行 worker（pytest.ini 的 og_numprocesses），约 3 分钟
# （v0.15.0：4298 个用例，4231 passed / 61 skipped / 6 xfailed，最终独立复跑 196.36 s；
# 6 个 strict xfail 是 test_disk_model 的 4 个和 test_marker_model 的 2 个 KNOWN，均为已有、记录在案的限制。
# 61 个 skipped：联网下载 24、network-dry 15、frozen 16、截图 3、真实回收站 1、测速 1、OG_DIFF_REF 1，
# 没有因原生依赖缺失而跳过的用例。v0.13：3080 passed / 48 skipped / 6 xfailed，87–135 s）
# v0.14 的 BT / YouTube 用例要 libtorrent、deno 和 yt-dlp-ejs：用装了它们的环境（这一轮是 %LOCALAPPDATA%\Temp\og\venv-test；
# 只按 requirements.lock.txt 装的构建环境没有它们，那些用例会按 tests/native_deps.py 的标记跳过）
python -X utf8 -m pytest tests -q -p no:cacheprovider
python -X utf8 -m pytest tests -q -p no:cacheprovider -n auto   # 显式指定 worker 数（auto = CPU 核数）
python -X utf8 -m pytest tests -q -p no:cacheprovider -n 0      # 串行（v0.12 时约 10–13 分钟，其中 test_theme 约 2–5 分钟；v0.13 的用例更多），排查并行问题时用

# 行为对照关卡（见下面「行为对照关卡」）：v0.14 起对 v0.13.0（64574b0）比，不打开任何类别（v0.14 对老平台下载规则唯一声明过的改动——
# MediaDownloader 的稀疏预分配和满盘时保留分块 .part——在所有驱动之外），要 0 差异。一定要带 --ref：不带时工作树和自己比（确定性检查），什么都证明不了
# （记录结果时设了 $env:PYTHONHASHSEED = "0"；v0.13 那一轮是 --ref 69745f2 --allow conn-not-platform,rate-cut-wording）
python -X utf8 tests/tools/behaviour_diff.py --ref 64574b0

# 带宽测速（v0.14，见下面「带宽测速」）：机器要空闲，约 15–30 分钟，盘上同时最多约 13 GiB（测完删掉）；每项一行 PASS / FAIL
python -X utf8 tests/tools/bandwidth_bench.py --only gates

# 快速 soak 加 BT 批次（v0.14，见下面「快速 soak 的 BT 批次」；要 libtorrent：用 og\venv-test，不用构建环境）
& "$env:LOCALAPPDATA\Temp\og\venv-test\Scripts\python.exe" -X utf8 tests\soak\fast_soak.py --src . --bt 2 --bt-mb 16

# 联网探针（约 50 s，不下载任何文件）：每个平台的公开探针链接走 --cli --dry-run --max 1
# （v0.14 起也有 YouTube 的一条，约 4 个请求，没有 YouTube 主页探针；这个 IP 被 Instagram 限流时加 -k "not instagram"）
python -X utf8 -m pytest tests -q --network-dry

# 含联网测试（约 5 min，真实下载）：真实访问 PyPI / 各平台公开内容（Instagram / X / Threads / TikTok 走系统代理）
python -X utf8 -m pytest tests -q --network

# 对打包结果（%LOCALAPPDATA%\Temp\og\dist-full / dist-lite，先 build.ps1 -NoZip）跑 --selfcheck 冒烟
python -X utf8 -m pytest tests -q --frozen            # 再加 --network 则完整版 exe 也跑一条 --cli --dry-run
$env:OG_FROZEN_DIST = "<含 dist-full / dist-lite 的文件夹>"; python -X utf8 -m pytest tests/test_frozen_smoke.py -q --frozen   # v0.14：换一个 dist 位置

# 覆盖率（含 worker 子进程与进程内 GUI 模块的 os._exit）
python -m coverage run --rcfile tests\coveragerc -m pytest tests -q
python -m coverage combine; python -m coverage report --include="cozone/engines/*"
```

三个开关各对应一个 marker（`network` / `network_dry` / `frozen`），不加开关时对应用例显示为 skipped 并说明原因；
三者互不包含（`--network` 不会顺带跑 dry 用例，反之亦然）。联网用例失败通常是站点或代理的问题，先看打印出的子进程输出再判断。

### `--network-dry`：探针模式

`core/probe_urls.py` 里每个平台一条**公开**单作品链接（`PROBE_SINGLE`）和一条匿名可列出的主页链接（`PROBE_PROFILE`），
与每日平台健康探针共用，不要在测试里另抄一份。`test_e2e_network.py::test_cli_dry_run_plans_one_item` 对每条链接起一个
`python -m cozone --cli URL --dry-run --max 1 --raw` 子进程，解析 `@@OG` 事件并断言：无 `error`、`done.fail == 0` 且 `ok ≥ 1`、
`total ≥ 1`、每个 `file` 事件 status 为 ok、规划路径落在 `<out>\<平台>\<作者>\` 下（链接里能看出作者的还核对作者目录）。
抖音主页需要签名服务（常驻的隐藏浏览器），dry 集合不能产生任何子进程，所以只在 `--network` 里跑。

`conftest.DRY_RUN_STRICT = True`（通过 `dry_run_strict` fixture 提供）：所有 dry-run 用例严格检查磁盘上没有下载文件，
且每个规划的 `file` 事件都有 `dry_run: true`；源码和冻结包都使用这项检查。

### `--frozen`：打包件冒烟

`test_frozen_smoke.py` 对 `dist-full` / `dist-lite` 里的 `COZONE.exe` 跑 `--selfcheck`（缺哪个目录就 skip 哪个），断言
退出码 0、`variant` 与目录一致、`webengine == (variant == "full")`、`multimedia` 为打包时的播放后端（v0.11，默认 `ffmpeg`）、
`ffmpeg: true`、版本号与 `cozone.__version__` 一致、`_internal\cozone_variant.txt` 存在、热运行 < 3 s、没有碰 `%APPDATA%`；
另外核对精简版没有任何 WebEngine 文件、完整版有 Qt6WebEngineCore / Qml / Quick / PrintSupport 等 DLL、两个变体都有
QtMultimedia / QtMultimediaWidgets 且 `plugins\multimedia` 里只有一个后端插件。同时加 `--network` 时，完整版 exe 还跑一条 `--cli <B站探针> --dry-run`。
v0.14（整个文件 17 个，不加 `--frozen` 时都跳过；每项两个变体都跑）：`--selfcheck` 的 `libtorrent` / `yt_dlp_ejs` / `js_runtime` 三项、包里的 `_internal\deno\deno.exe` + `VERSION`、
`_internal\libtorrent\`（`.pyd` 和 MSVCP140 / VCRUNTIME140 / VCRUNTIME140_1）和三个包的 dist-info，`--native-probe bt` 和 `js`，冻结版的
`--import-test`（带解题），以及临时用户目录里启动界面再 `--quit`。`OG_FROZEN_DIST=<文件夹>` 换成那个文件夹里的 `dist-full` / `dist-lite`。

## `--selfcheck`

`COZONE.exe --selfcheck`（源码：`python -m cozone --selfcheck`）在 `bootstrap()` 之前运行，不创建 QApplication、不启动任何
子进程、不读写 `%APPDATA%`，向 stdout 打印一行 JSON：

```json
{"version": "0.14.0", "variant": "full", "webengine": true, "multimedia": "ffmpeg", "qt": "6.12.0", "ffmpeg": true,
 "gallery_dl": "1.32.18", "yt_dlp": "2026.10.26", "python": "3.12.10", "libtorrent": "2.0.15", "yt_dlp_ejs": "0.8.0",
 "js_runtime": {"runtime": "deno", "version": "2.9.8", "exe": true, "scripts": true, "ok": true}}
```

- `variant`：打包时 `COZONE.spec` 写进 `_internal\cozone_variant.txt` 的 `full` / `lite`；源码运行为 `source`；冻结但没有标记文件为 `unknown`
- `webengine`：`import PySide6.QtWebEngineWidgets` 是否成功（只加载 DLL，不会启动 Chromium 进程）
- `multimedia`（v0.11）：大图浏览程序内播放的后端，`ffmpeg` / `windows`（`QtMultimedia` / `QtMultimediaWidgets` 能导入，且
  `PySide6\plugins\multimedia` 里有对应插件；FFmpeg 插件还要五个 av* / sw* 库），否则 `null`。缺了不改变退出码（播放回退到系统
  播放器），但 `build.ps1` 要求两个变体都等于打包时的 `OG_MEDIA_BACKEND`（默认 `ffmpeg`）
- `ffmpeg`：`core/worker._find_ffmpeg` 能否找到可执行文件；`gallery_dl` / `yt_dlp` 是**内置**版本（自更新的副本不算）
- `libtorrent`（v0.14）：包里的 libtorrent `.pyd` 在时它的版本（读 dist-info，不导入），否则 `null`；`yt_dlp_ejs`：yt-dlp-ejs 的版本（dist-info）；
  `js_runtime`：`{runtime, version, exe, scripts, ok}`，deno 在不在、版本、两个解题脚本在不在（不启动 deno）
- 退出码：0 正常；3 完整版但 WebEngine 导入失败（`error` 里是异常文本）；4 没有 ffmpeg；5 gallery-dl / yt-dlp 导入失败；
  v0.14：6 没有 BT 引擎（libtorrent）；7 没有 YouTube 解题器（deno / yt-dlp-ejs）；几个同时缺时按 3 > 4 > 5 > 6 > 7 取第一个
- `--native-probe bt` / `js`（v0.14，也在 `bootstrap()` 之前）：真的加载它们，每部分一个子进程、一行 JSON。bt 自己设 `OG_BT_LOOPBACK=1`，
  加载了 PySide6 就拒绝，导入 libtorrent，报告 MSVCP140 / VCRUNTIME140 / VCRUNTIME140_1 从哪里加载（冻结版必须来自包里），再在
  127.0.0.1 上传一次 64 MiB；js 用 deno 离线解一次题，要求解题脚本来自 yt-dlp-ejs 包、冻结版用包里的 deno。退出码 0 / 6 / 7（未知部分 2）。
  单元测试在 `test_native_probe.py`（真的跑，约 10 s）

`build.ps1` 在每个变体打包完成后都会跑一次并打印这行 JSON，退出码非 0 或 `variant` / `webengine` / `multimedia` / `version` 与正在打的
变体不符就 `throw`（v0.14 起 `libtorrent` / `yt_dlp_ejs` / deno 的版本也要等于 `requirements.native.lock.txt`，再用临时的 %APPDATA% /
%USERPROFILE% 跑 `--native-probe bt` 和 `js`）——v0.5.1 里完整版所有 DLL 都“在”，但 `import PySide6.QtWebEngineWidgets` 在运行时失败，文件清单检查发现不了，
只有真的在打好的 exe 里导入一次才算证明。exe 是无控制台程序，stdout 只能通过重定向拿到（`Start-Process -RedirectStandardOutput`
或 Python 的 `subprocess.run(capture_output=True)`）。单元测试在 `test_selfcheck.py`（探针函数全部 monkeypatch，离线）。

## 隔离

`tests/conftest.py` 在导入任何 `cozone` 模块之前就把 `%APPDATA%` 指向
`%LOCALAPPDATA%\Temp\og\pytest_appdata_*`，并在 session 开始时核对
`cozone.core.settings.app_dir()` 确实落在该目录下（若 settings 缓存了路径则直接打补丁），
所以测试永远不会碰真实的 `%APPDATA%\COZONE`（settings.json / tasks.json /
subscriptions.json / logs / extractors / ui_state.ini）。需要“全新用户”的用例用 `fresh_appdata`
fixture 拿一个空目录；下载输出用 `og_tmp` fixture（`%LOCALAPPDATA%\Temp\og\pytest_*`，路径短，
这台机器没开长路径支持）。**两个 fixture 都会在用例结束后删除目录**——不要再自建
`tempfile.mkdtemp`（曾经累积了 800 MB 的 `dl_chunk_*` / `og_appdata_*` 泄漏）。泄漏的窗口 / 库对话框会一直开着 `library.db`，这时 `og_tmp` 的删除在 Windows 上静默失败；
所以 conftest 在每次运行开始时（后台线程，每次最多 400 个）清掉 6 小时以前留下的 `pytest_*` 目录。

**不联网守卫**（v0.11）：没有 `network` / `network_dry` / `frozen` 标记的用例运行时，conftest 把 `socket.getaddrinfo` /
`gethostbyname(_ex)` 和 `socket.socket.connect(_ex)` 换成守卫：只允许 localhost 和回环 / 未指定地址，其余像断网一样拒绝
（`socket.gaierror` / `ConnectionRefusedError`），并在用例结束时判失败——即使被测代码吞掉了异常、或是前一个用例留下的线程
此刻才联网（v0.11 集成时发现：某个 GUI 用例的主窗口没关 `check_updates`，2.5 秒后的内核更新检查在别的用例里访问了 PyPI 和
三个镜像）。只守卫 pytest 进程本身，worker / GUI 子进程不在内；本机没有系统代理（经 127.0.0.1 代理出去的流量会被当成回环）。
故意触发拒绝的用例（`test_network_guard.py`）在结束前清空 `network_guard.attempts`。同样的思路还有注册表**写入**守卫
（`registry_guard`，确需写入的用例标 `@pytest.mark.allow_registry_write`）。

**断网探测桩**（v0.12）：调度器在每次临时失败之后探测网络（`scheduler.net_reachable`：查平台域名或连你设的代理），离线测试里
这一步会被上面的守卫拒绝，任务就被当成断网去等待。conftest 的 autouse `_net_probe_stub` 让它在除 `test_net_wait.py` 之外的
模块里回答「网络正常」；要让网络门关住的用例自己 `monkeypatch.setattr(S, "net_reachable", …)`（e2e 用例用真实的
`task_state.net_reachable` 配本用例自己的假域名解析）。`quiesce_leaked_windows` 还把遗留的 MainWindow 标为 `_exit_saved`：
它们排队的事件和防抖计时器不会再往下一个用例的 `%APPDATA%` 写 tasks.json / 归档（v0.12 集成时查到的整套运行偶发失败）。

**用户目录**（v0.13）：conftest 在导入 PySide6 / cozone 之前把 `%USERPROFILE%` 指向本次会话的 `%LOCALAPPDATA%\Temp\og\pytest_home_*`
（`SESSION_HOME`，每个 worker 一个，预建 `AppData\Roaming`、`AppData\Local`、`Downloads`）。Qt 的已知文件夹（QtWebEngine 资料夹、缓存、
GPU 管线缓存）和 `Path.home()`（默认下载目录）都跟着它走，测试启动的所有子进程（`child_env` / `make_child_env`、`run_gui_script`、
worker）都继承它。每个跑用例的进程（串行运行或每个 worker）在第一个用例前、最后一个用例后各起一个子解释器（`home_problems()`，
它打印一行 `OG_HOME_PROBE {…}`），核对 Qt 的 AppData / AppLocalData / Cache / GenericCache / GenericData 位置和 `Path.home()`：
有一个不在 `SESSION_HOME` 里，或者有用例改了 `%USERPROFILE%` 没改回来，整次运行就失败（每次约 0.2 s）。会话结束时
（`pytest_unconfigure`）删除这个目录，开头清理旧目录的规则也包括 `pytest_home_*`。手工直接运行 `tests/gui_scripts/*.py` 时，
`_env.setup()` 把 USERPROFILE 指到它临时 APPDATA 下的 `profile`（`screenshots.py` 自己不改 USERPROFILE：手工跑它时先把
`USERPROFILE` 设成一个临时目录）。v0.18也将 `%LOCALAPPDATA%` 指向 SESSION_HOME/AppData/Local，子进程继承；原始路径仅用于
短测试根（OG_TEST_ORIGINAL_LOCALAPPDATA），Windows字体显式使用系统Fonts。没有重定向的：`%TEMP%` 环境变量和 Qt 的 Home / Desktop / Documents / Pictures
位置（程序不会写入）。

**BT 只连本机**（v0.14）：conftest 在导入任何东西之前设 `OG_BT_LOOPBACK=1`，整个会话和它起的每个子进程（`make_child_env`、
`run_gui_script` 都复制 `os.environ`，worker 也继承）里的 BitTorrent 会话都只在 127.0.0.1 上监听和连接，DHT / 本地发现 / UPnP /
NAT-PMP 和 DHT 引导节点一律拒绝。这是产品代码里的规则（`engines/bt_session.py` 是唯一建会话的地方，建之前检查）：pytest 下
（有 `PYTEST_CURRENT_TEST`）没有这个开关的会话直接拒绝，有开关时 alert 里出现 127.0.0.1 以外的地址也判失败。上面的不联网守卫只管
这个进程里 Python 的 socket，管不到 libtorrent，所以要这一条。`tests/native_deps.py` 给缺 libtorrent 或 deno + yt-dlp-ejs 的环境
提供跳过标记（`requires_libtorrent` / `requires_deno_ejs`）。

**试运行开关的恢复**（v0.14）：`worker.run_worker` 会给整个进程打开 `engines.base.DRY_RUN`（一个 worker 进程只跑一个任务）；在 pytest
进程里直接跑过试运行任务的用例不能把下一个用例也留在试运行里，autouse 的 `_restore_dry_run` 在每个用例后把它恢复原样（没导入
`engines.base` 时什么都不做）。

**退出前处理延迟删除**（v0.14）：`qt_helpers.HardExit` 在 `os._exit` 之前先执行还没碰到事件循环的 `deleteLater()`
（`flush_deferred_deletes`：测试关掉的对话框和菜单）。以前它们留到 Qt / PySide 在 `os._exit` 里收尾时，偶尔让全部通过的运行以
0xC0000409 / 0xC0000005 退出。

v0.13 之前的测试在真实的用户目录里留下过东西：`C:\Users\<用户名>\AppData\Roaming\python\QtWebEngine\` 下的 6 个文件夹
（`COZONE-x`、`COZONE-xiaohongshu`、`COZONE-bilibili`、`COZONE-douyin`、`OG-test-no_origin`、`OG-test-seed_fn`），以及 Qt 的
GPU 管线缓存 `AppData\Local\python\cache\qtpipelinecache-x86_64-little_endian-llp64`。它们不会再增加；测试从不删它们，想清理可以
手动删到回收站（COZONE 自己设了程序名 COZONE，不用这些 `python` 名下的文件夹）。

## 并行运行（pytest-xdist）

`requirements-dev.txt` 锁定了 `pytest-xdist` / `execnet`。`pytest tests`（整目录、离线）在装了 xdist 时自动用
`pytest.ini` 的 `og_numprocesses = 10` 个 worker；显式 `-n N` 优先，`-n 0`、`-p no:xdist` 或没装 xdist 都是串行。
只跑单个文件 / 用例 id、`coverage run`、`--pdb`、`--network` / `--network-dry` / `--frozen` 时默认仍串行（联网用例并发
会触发平台限流），需要时自己加 `-n`。

- **隔离**：每个 worker 是独立进程，各自 import conftest，拿到自己的 `%APPDATA%`
  （`%LOCALAPPDATA%\Temp\og\pytest_appdata_gw3_*`）和 `og_tmp`（`pytest_gw3_*`，worker id 在目录名里，残留可追溯）；
  `gui/app.py` 的 `instance_name()` 由 `app_dir()` 哈希得到，所以每个 worker 的 QLocalServer 名字也不同；本机 HTTP
  服务一律绑定端口 0。
- **调度**：conftest 的 `pytest_xdist_make_scheduler` 以**模块**为工作单元（同一模块的用例在同一个 worker 里按文件
  顺序跑，模块级 fixture 只建一次、依赖顺序的用例不被拆开），`XDIST_GROUPS` 里的几组模块合成一个单元、彼此绝不同时运行；
  上一次并行运行的各组耗时记在 `%LOCALAPPDATA%\Temp\og\xdist_group_durations.json`，最慢的组最先派发（LPT），墙钟时间
  由最慢的单个模块决定（v0.13：`test_xhs_browser_local` 约 55 s 最慢，其次 `test_v013_e2e_upgrade` 约 42 s、`test_downloader_integrity`
  约 35 s）。v0.13 没有改 `XDIST_GROUPS`：新模块各自一个单元；并行满载时测过的计时预算都还有 10 倍以上的余量，把 test_xhs_browser_local
  并进 `gui_subprocess` 只会多出一个约 69 s 的单元。v0.14 只改了一处：`test_youtube_speed` 并进 `timing_net`（它的 5 MB/s 整任务限速按墙钟
  断言在 ±10 % 以内，10 个 worker 满载时实测 6.64 s 对单独跑的约 5.8 s，贴近下限；和 test_speed_limit / test_chunked_download 是同一类），
  这一组从约 33 s 变成约 47 s，仍远低于最慢的单元（test_bt_engine 约 96 s），墙钟不变。BT 的几个模块（test_bt_engine / _swarm_local /
  _storage 和三个 BT 端到端模块）没有成组：合成一组会在一个 worker 里串行约 290 s、把整套从约 3 分钟拉到约 5 分钟，而它们唯一的一次失败
  是一个写错的断言（已从根上修好）；test_v014_e2e_youtube / _upgrade、test_downloader_v014、test_native_probe 在三次并行运行里都通过
  （计时断言只有下限或很宽），也不成组。
  > xdist 3.8 自带的 `--dist loadgroup` 在 pytest 9.2 上不生效：它通过改 `item._nodeid` 给用例挂组名，而 pytest 9
  > 的 `nodeid` 来自 `item._id`，结果每条用例各成一组、`xdist_group` 标记被静默忽略。所以 conftest 仍按模块名给每条
  > 用例加 `xdist_group` 标记（将来 xdist 修好后原生 loadgroup 也是同样的分组），但真正的分组由自定义调度器完成。

| 组 | 模块 | 为什么不能并发 |
| --- | --- | --- |
| `gui_subprocess` | test_gui_smoke / test_gui_features / test_screenshots / test_dialog_lifetime / test_login_window_real | 起 `gui_scripts/*.py` 子进程（QtWebEngine、离屏截图、对话框关闭路径、真实登录窗口），重且超时长 |
| `registry` | test_autostart / test_settings_unattended | 合成Run值、自启设置端到端；不读用户真实启动值。conftest autouse守卫拦截真实注册表写入 |
| `timing_net` | test_speed_limit / test_chunked_download / test_youtube_speed（v0.14） | 断言墙钟吞吐（"400 KB @ 80 KB/s ≈ 5 s"、慢分块低于 min_speed 换镜像；v0.14：YouTube 整任务 5 MB/s 限速 ±10 %、按时杀掉再续传），不能互相抢 CPU 和回环带宽 |
| `timing_proc` | test_scheduler_cancel / test_dy_service / test_dy_service_limits / test_worker_watchdog | 真实 worker / 签名服务子进程，按超时或 `taskkill /T` 结束、空闲退出计时、调度器的无事件看门狗（2 秒） |
| 其余每个模块 | 一个模块一个单元 | 模块内串行，模块之间并行 |

### 泄漏的主窗口（曾经的 test_health 偶发失败）

`test_health.py::test_probe_results_per_kind_and_dry_run_spec` 在整套运行里偶发 `spec["proxy"] is None`。原因不在
health.py：进程内 GUI 模块每个用例都新建一个 `MainWindow`，fixture 只关掉调度器，窗口对象本身（被信号连接引用着）连同它的
QTimer 一直活到 session 结束。两分钟后这些窗口的 `_health_timer` 认为每日探测到期，在后续模块 `processEvents` 时启动真正的
`HealthProbe` 线程——串行整套跑到 test_health 时有 17 个这样的探测线程在跑，而且启动 worker 用的是**当时**那个用例
patch 过的 `scheduler.worker_command`、环境变量和 `%APPDATA%`。于是泄漏探测的假 worker（代理 None、out_dir 在别的目录）
覆盖了 `seen/<平台>.json`。这些探测线程平时还会起真实的 `--worker` 访问网络，串行整套多花了 2 分钟以上（test_theme 单条
18 s → 1.6 s）。

修复：conftest 的 autouse `_no_leaked_gui_timers` 在**每个用例之后**调用 `quiesce_leaked_windows()`——停掉所有顶层
MainWindow 的全部 QTimer，取消并等待它们（以及 `mw_health._ORPHANS` 里）正在跑的探测线程（窗口本身不销毁：销毁会让 GC
在任意线程里回收它引用的无父 QThread，正在跑的 QThread 被析构会直接 abort 整个 worker 进程）；
再调用 `settle_orphan_threads()` 等 `gui.qthreads._ORPHANS` 里上一个用例放走的线程结束并处理掉它们排队的 `finished`
（否则 `test_qthreads::test_release_running_thread_becomes_orphan_until_finished` 的 `orphans() == before` 会被别的模块的
孤儿线程提前满足，并行 3 次里失败 2 次）。conftest 自己仍不 import PySide6（GUI 还没导入时直接返回）。回归保护：`test_health.py` 的假 worker 记录每次启动的 out_dir，fixture 结束时断言没有
来自本用例之外的 worker；`test_leaked_window_cannot_probe_after_its_test` 故意留下一个窗口验证守卫有效。

### 其它跨模块泄漏（只在并行时暴露：每个 worker 的模块顺序与串行的字母序不同）

- **QApplication 主题**：`gui.app.apply_theme` 把共享 QApplication 切到 Fusion + 调色板 + QSS。`qt_helpers.qapp()` 现在每次
  都把 style / palette / styleSheet / font 恢复成 QApplication 刚创建时的样子，否则 `test_gui_tray_filter` 的工具栏宽度
  断言在 test_theme 之后跑就失败（同一 worker 里先跑了 test_theme）。注意：真实程序启动时是应用了主题的，在 Fusion + QSS
  下工具栏 sizeHint 是 1058 px，超过该断言的 1030 px 上限——测试只在“未套主题”的默认样式下通过，已交接给 GUI 负责人。
- **logging 全局状态**：进程内跑 `gdl_runner.run_gallery_dl` 会让 gallery-dl 把标准级别名改成小写、换掉 logger class、
  给 root 加 stderr handler。conftest 的 autouse `_restore_logging_globals` 在每个用例后恢复，否则其后所有
  `record.levelname` 都是 `warning`（`test_audit2_g1` 的日志断言在 test_gdl_media 之后失败）。

### 最慢的 15 条（v0.8 时的 `--durations=15`，10 个 worker 的并行运行；v0.12 的实测见表下）

| 耗时 | 用例 | 慢在哪里 |
| --- | --- | --- |
| 35.6 s | test_downloader_integrity::test_chunk_map_never_runs_ahead_of_flushed_data | 10 MB 按 1500 字节块写、每 0.05 s 存一次分块表，每次存表都用第二个句柄把所有已声明字节重读比对（O(存表次数 × 已下载量)）；只比对新声明的区间即可 → 交接 |
| 19.2 s | test_chunked_download::test_mirror_with_different_size_is_not_spliced | `engines/base.py` 的重试退避 `time.sleep(min(1.5 × attempt, 6))`：被切断的分块和大小不同的镜像各退避几轮 → 交接（退避做成模块常量，测试里调小） |
| 15.0 s | test_downloader::test_all_urls_dead_reports_fail_and_leaves_no_part | 同一退避：两个 404 地址 1.5 + 3 + 4.5 + 6 s → 交接 |
| 11.0 s | test_scale::test_dialog_star_toggle_with_all_rows_loaded | 固定的 `_pump(3)` / `_pump(2)` 等待，应改为等条件（`dlg.wait_idle` / 行数）→ 交接 |
| 9.0 s ×3 | test_gdl_media::test_403_for_media_downloader_falls_back_to_gallery_dl_downloader / test_403_everywhere_is_one_failure / test_size_cap_in_gallery_dl_fallback_downloader | MediaDownloader 对 403 先退避 1.5 + 3 + 4.5 s 才回退到 gallery-dl 自带下载器 → 交接（同上，退避常量） |
| 7.1 s | test_dy_service::test_stale_state_file_is_ignored | 状态文件指向 127.0.0.1:1：Windows 上连一个关闭的回环端口要约 2 s（SYN 重传），live_state / stop_service 各连一次以上；pid 999999 早已不存在，先查 pid 就不用连 → 交接 |
| 6.6 s | test_dialog_lifetime::test_dialogs_survive_close_paths_while_threads_run | 子进程 GUI 脚本跑 5 个关闭场景（含 QtWebEngine 导入），属必要开销 |
| 6.6 s | test_downloader::test_resume_after_dropped_connection | 断线后的重试退避 → 交接（退避常量） |
| 6.5 s | test_updater_hardening::test_check_falls_back_to_mirror_digest_when_pypi_unreachable | 停掉的“pypi”服务：每次连接被拒都要约 2 s（同上），再加重试 → 交接 |
| 6.5 s | test_downloader::test_fallback_to_a_different_file_is_not_spliced | 重试退避 → 交接（退避常量） |
| 6.3 s | test_scheduler::test_transient_failure_is_retried_once | 真实 worker 子进程两次连不可达代理（连接被拒约 2 s）+ 进程启动，属必要开销 |
| 6.2 s | test_downloader::test_slow_node_switches_to_fast_mirror | 慢节点要在 `SLOW_WINDOW` 内持续低于 `MIN_SPEED` 才换镜像，测功能本身所需 |
| 5.1 s ×3 | test_speed_limit 三条 | 400 KB @ 80 KB/s ≈ 5 s 正是被测的限速，必要开销 |

“交接”的几条都不在测试基础设施里（下载器退避、dy_service、updater 与各自的测试文件），见各方向负责人；
仅退避常量一项就能让上表前 10 条里的 7 条各省 5–15 s。

v0.12 实测（10 个 worker，整套约 1 分钟）最慢的：test_xhs_browser_local::test_whole_profile_is_listed_by_scrolling 30 s（setup：子进程跑完全部浏览器场景）、test_downloader_integrity::test_chunk_map_never_runs_ahead_of_flushed_data 26 s、test_author_folders::test_lookup_cost_over_2000_author_folders 10 s、test_chunked_download::test_mirror_with_different_size_is_not_spliced 10 s、test_scale::test_dialog_star_toggle_with_all_rows_loaded 9 s、test_dialog_lifetime 8 s、test_marker_model::test_random_sequences 7 s、test_dy_service::test_stale_state_file_is_ignored 7 s、test_updater_hardening 的镜像回退 7 s、test_downloader 三条 5–6 s、test_speed_limit 三条 5 s。上表 test_downloader::test_all_urls_dead_reports_fail_and_leaves_no_part 和 test_gdl_media 的三条现在都不到 1 s（conftest 的 `_fast_download_backoff` 调小了退避）；test_scheduler::test_transient_failure_is_retried_once 约 2 s（v0.12 起真实 worker 子进程连的是一个接受连接后马上关闭的本机假代理：加了断网等待后，连不上的代理会让任务一直等网络）。

v0.13 实测（`--durations=40`，10 个 worker；整套 2970 个通过（发布前复查后 3028 个，回归复查后 3068 个，轻量复查后 3080 个），墙钟 87–135 s，所有单元合计约 657 s、每个 worker 约 66 s），按单元算最慢的：
test_xhs_browser_local 54 s（三个新的 QtWebEngine 子进程场景）、test_v013_e2e_upgrade 42 s（子进程里跑 v0.12.0 的原代码）、
test_downloader_integrity 35 s、`timing_net` 组 33 s、`timing_proc` 组 25 s、test_v013_library 22.6 s、test_v013_bili_e2e 22.5 s、
test_first_login_gate 20 s、test_v013_e2e_library 19.5 s、test_userdata 16 s（建一个 5 万条的索引）、test_v013_e2e_sched_gate 15 s、
`gui_subprocess` 组 14.6 s、test_v013_e2e_sched 11 s、test_bili_opus 6.4 s。并行满载时 test_xhs_browser_local 的计时断言也有很大余量
（崩溃 0.31–0.33 s 内发现，预算 5 s；内存差 0 %，上限 10 %）；test_userdata / test_v013_library 的预算比实测高 10–20 倍；新的端到端模块
用 60–120 s 的等待上限而不是墙钟预算。

v0.14 实测（集成时整套跑三次，`--durations=50` 那一次所有单元合计约 1572 s、墙钟 220 s；最后两次 172 s 和 181 s）：最慢的单元是
test_bt_engine 约 96 s，其次 test_bt_swarm_local 约 77 s、test_v014_e2e_upgrade 约 73 s、test_v014_e2e_youtube 约 56 s、test_v014_e2e_bt_stop
约 53 s、`timing_net` 组约 47 s；新模块各自的数量和耗时见下面「文件」表（10 个 worker 并行时的数字）。

串行（`-n 0`）时最慢的是 test_theme（单条约 5–40 s，机器忙时更久；并行时都不到 0.1 s）：之前所有 GUI 模块泄漏的 MainWindow 仍然活着，每次
深浅色 / 调色板切换都要把它们全部重新 polish。conftest 只让它们“静音”而不销毁（销毁会让 GC 回收它们引用的、仍在运行的无父
QThread，整个进程 abort）；根治要靠各 GUI 测试的 `win` fixture 在结束时 `w._shutdown()` + `close()` / `deleteLater()`（已交接）。

## 行为对照关卡（v0.13 起）

**v0.14：一定要带 `--ref 64574b0`**（v0.13.0，`behaviour_diff.RELEASE_REF`；`--ref` 不给时是工作树和自己比，只是确定性检查，证明不了
什么）。这一轮不打开任何类别：v0.14 对老平台唯一声明过的改动（MediaDownloader 的稀疏预分配和满盘时保留分块 `.part`）在所有驱动之外，
由 `test_downloader_v014.py` 和 `test_v014_pins.py` 固定。

`tests/tools/behaviour_diff.py` 把同一批随机用例分别在旧代码树和工作树上跑，只比对用户看得到的输出（通知、通知栏、任务状态 / 文字 /
等待、日志、文件事件、标记、作者文件夹里的文件），外加几样决定用户以后看到什么的内部值（`_finish` 探针的 `_failures`、throttle、
throttle_ok、发给 worker 的设置、调度器的错误日志）。起因：v0.12 的四轮修复互相回归，模型的不变式只抓到 10 个植入变异里的 5 个，逐例对照
两棵树 10 个全抓到。

- **旧代码树**：`--ref <提交>`（或环境变量 `OG_DIFF_REF`）：`git archive` 出那个提交中的应用包，解压一次后缓存在
  `%LOCALAPPDATA%\Temp\og\diff_trees\<完整 sha>\`（从不 checkout；不会自动清理，每个提交约 2–4 MB，不用了可以手动删）；也可以用
  `--old-tree` / `--new-tree` 直接给一个含应用包的文件夹。新树默认是工作树；不给旧树时工作树和自己比（确定性检查）。驱动和
  模型代码总是来自工作树的 `tests/`，两棵树被同样地驱动；子进程不继承 PYTHONPATH，各用一棵树、`PYTHONHASHSEED=0`、自己的临时
  APPDATA / USERPROFILE，非回环的 DNS 和连接一律拦下，有一次就判关卡失败。
- **三个驱动**：
  - `disk`：`test_disk_model.py`（调度器的磁盘 / 下载盘 / 网络门；mix / many / fill / mix2 四种配置）。每个动作之后和最后的 drain：
    本机问题通知的每次调用、通知栏，每个任务的 id / 状态 / 等待的门 / 文字 / 错误类别 / 重试数 / 下次是否完整扫描（interrupted）；
    最后是模型的违例。
  - `marker`：`test_marker_model.py`（列表完整性标记，ig / dy / tt 三种引擎写法）。每次运行的日志（级别 + 文字）和文件事件、看过的
    作品、ok / skip / fail、强制 / 被杀 / 引擎错误；每一步之后下次运行看到的标记（种类、原因、深度、轮数、下次完整扫描……）和作者
    文件夹里的文件。
  - `finish`：调度器 `_run` / `_finish` 的确定性结果探针（不起 worker、不联网、假时钟，只用 69745f2 就有的东西）：错误类别 × 文字
    （连接类 / 其他）× 浏览器崩溃 × 已重试次数 × auto_updated × 自己结束 / 被看门狗结束 × 运行中的 rate_limited 事件（无 / 普通 /
    `cut`）× 保存的文件 × 之前两次同样的失败，17 496 种，再加 324 种被取消 / 暂停 / 退出打断的，共 17 820 种组合。比对状态、文字、
    重试数、not_before、错误类别、incomplete / interrupted、计数、每个事件之后的任务文字、日志、发给 worker 的设置、平台的冷却 /
    throttle / throttle_ok / 失败记录、是否开始自动更新内核、通知、留下的标记和之前两个任务的结局。
- **有差异时**：先缩小（去掉动作；finish 把输入换成最简单的值），再按第一处分歧（动作种类 + 字段；finish 为错误类别 + 不同的字段）分组，
  打印缩小后的例子。改动方要允许的变化写成一个类别：在 behaviour_diff.py 的类别区里用 `@category("名字", "disk"|"marker"|"finish", "说明")`
  加一个判定函数（拿到两棵树同一个用例的 `{"case", "rec"}`），运行时用 `--allow a,b` 或 `OG_DIFF_ALLOW=a,b` 打开；没被打开的类别接受的
  差异一律失败。只要差异都已声明，每一个不同的用例都会被分类（每次重放 2000 个；v0.13 的 finish 部分有 6 060 个）；一旦某一批里有未声明
  的，关卡反正失败，剩下的记作 `unclassified`。生成时哈希不同、重放时又相同的算「不稳定」，也算未声明。`--list-categories` 列出所有类别。
  v0.13 声明的：`conn-not-platform`、`rate-cut-wording`（finish，G4：连接类的最终失败不算平台失败；截断的措辞，冷却和 throttle 不变）、
  `g2-ig-wall`（marker，G2：只在 `OG_MODEL_WALLS=1` 时生成的 Instagram 墙）；另有一个只作示例、不要打开的 `example-log-wording`。
- **运行**（在仓库根目录）：

  ```powershell
  # v0.14（对 64574b0，不带 --allow）
  python -X utf8 tests/tools/behaviour_diff.py --ref 64574b0                                     # 每个驱动 300 例 + finish 的全部 17 820 种
  python -X utf8 tests/tools/behaviour_diff.py --ref 64574b0 --driver disk --profiles mix,many,fill,mix2 --cases 20000 --jobs 11   # 完整的磁盘关卡，约 3.7 分钟
  python -X utf8 tests/tools/behaviour_diff.py --ref 64574b0 --driver marker --cases 2000 --jobs 10
  python -X utf8 tests/tools/behaviour_diff.py --ref 64574b0 --driver finish --jobs 10
  # v0.13 那一轮（对 69745f2）
  python -X utf8 tests/tools/behaviour_diff.py --ref 69745f2 --allow conn-not-platform,rate-cut-wording      # 每个驱动 300 例 + finish 的全部 17 820 种，约 15 s
  python -X utf8 tests/tools/behaviour_diff.py --ref 69745f2 --driver disk --cases 20000 --jobs 11 --allow conn-not-platform,rate-cut-wording   # 完整的磁盘关卡，约 3.5 分钟
  python -X utf8 tests/tools/behaviour_diff.py --ref 69745f2 --driver marker --cases 2000
  python -X utf8 tests/tools/behaviour_diff.py --ref 69745f2 --driver finish --allow conn-not-platform,rate-cut-wording
  $env:OG_MODEL_WALLS = "1"; python -X utf8 tests/tools/behaviour_diff.py --ref 69745f2 --driver marker --cases 2000 --allow g2-ig-wall
  ```

  其他选项：`--profiles`、`--cases N`（`OG_DIFF_CASES`，默认 300：每种磁盘配置和标记模型各 N 例）、`--finish-cases N`（只跑均匀挑出的
  N 种）、`--seed S`、`--jobs J`（每棵树的子进程数，`OG_DIFF_JOBS`，默认 CPU 数的 1/3、最多 8）、`--shrink-secs`、`--examples`、
  `--json FILE`、`--keep`（保留 `%LOCALAPPDATA%\Temp\og\diff_*` 临时目录）。退出码：0 = 没有未声明的差异，1 = 有，2 = 关卡本身出错
  （例如被测代码试图联网、子进程退出、类别名写错）。
- **v0.13 集成时的结果**（`PYTHONHASHSEED=0`，对 69745f2）：disk 4 × 20 000 例 0 差异（`--jobs 11`，188 s）；marker 2 000 例 0 差异；
  finish 17 820 种里 6 060 种不同，全部是声明过的（conn-not-platform 336、rate-cut-wording 5 724）；`OG_MODEL_WALLS=1` 的 marker 2 000 例里
  132 例不同，全部是 g2-ig-wall。
- **v0.14 集成时的结果**（`PYTHONHASHSEED=0`，对 64574b0，没有打开任何类别、没设 `OG_DIFF_*`）：disk 4 × 20 000 例 0 差异（221.7 s）；
  marker 2 000 例 0 差异（50 s）；finish 17 820 种 0 差异（5 s）。
- **测试**：`test_behaviour_diff.py`：工作树对自己 0 差异；植入的变异（scheduler.py 磁盘门里翻转一个比较、engines/common.py 轮次规则里翻转
  一个比较）必须被报出并带缩小后的例子；改写的一行调度器日志在 finish 里不同，打开允许它的类别后通过；类别和辅助函数（4 个，约 13 s）。
  设了 `OG_DIFF_REF`（v0.14 用 64574b0）时再对那个提交跑一遍（默认跳过，计入整套的 skipped；`OG_DIFF_CASES` / `OG_DIFF_ALLOW` / `OG_DIFF_JOBS`
  可调）。两个模型只加了观察钩子：`test_disk_model.ON_STEP`、`test_marker_model.ON_RUN` / `ON_STEP`（None = 关）。
- **盲区**（模块 docstring 有全文，要另写单元测试）：只有很长的少见序列才碰得到的计数上限、只在界面上的行为、引擎自己的联网 / 解析代码、
  worker 进程和真实的看门狗计时、模型没建模的东西；finish 探针只看一次尝试（加之前两次失败）且网络正常：多次尝试的效果、断网 / 网络门放行
  的路径（磁盘模型里有）、计时边界，以及 v0.13 的新信号本身（旁路文件、settled：69745f2 不认识，由 test_contracts_v013.py 固定）。
  v0.14 的新东西（YouTube、BT、旁路的传输事件、长任务的停止协议）64574b0 都不认识，由 test_contracts_v014.py、test_v014_pins.py 和
  各自的测试固定。

## 带宽测速（v0.14）

全部在 127.0.0.1 上（MB = 2^20 字节有效数据）；机器要空闲（别的任务会拉低每个数字），和别的工作共用机器时先让它们停下（这一轮用的测速锁是 `%LOCALAPPDATA%\Temp\og\v014_benchlock.py`，不在仓库里）。

```powershell
python -X utf8 tests/tools/bandwidth_bench.py --only gates     # 下面每一项，--runs 3、--bt-size-gib 6，约 15–30 分钟，盘上同时最多约 13 GiB（测完删掉）
python -X utf8 tests/tools/bandwidth_bench.py --only prealloc,chunks4,limit --runs 3     # 只测 MediaDownloader，约 2 分钟
python -X utf8 tests/tools/bt_bench.py --scenarios S2,S5 --runs 3 --size-gib 6 [--work <文件夹>]   # 只测 BT
$env:OG_YT_BENCH = "1"; $env:OG_YT_SPEED_GATE = "1"; python -X utf8 -m pytest tests/test_youtube_speed.py -k throughput -s -n 0   # 只测 YouTube
```

`--only gates` = prealloc,chunks4,limit,youtube,bt，最后几行每项一句 PASS / FAIL，有一项不过就退出码 1：

| 项 | 测的是什么 | 要求 |
| --- | --- | --- |
| `prealloc_1GiB_s` | 给 1 GiB 的 `.part` 预留大小（稀疏文件，`base.preallocate`）；v0.13 的 `f.truncate` 一起报告 | 中位数 < 0.1 s |
| `chunks4_2GiB_MBps` | 默认设置（4 个文件 × 4 段）下载一个 2 GiB 文件，模拟的 1 Gbps 线路：所有连接合计 117 MB/s、每个连接 40 MB/s、每次响应前 20 ms | 中位数 ≥ 90 MB/s |
| `bilibili_4MiB_subrequests` | 同一次下载里每个分段请求都不超过 4 MiB（B站 CDN 的规则，`REQUEST_MAX`）没变 | ≤ 4 MiB |
| `limit_5MBps` | 每个任务 5 MB/s 的限速，64 MiB、4 段 | 5 MB/s ±10 % |
| `youtube_2GiB_MBps` | YouTube 的整条路径（真实的引擎，2 GiB 视频 + 128 MiB 音频，同样的模拟线路），在 pytest 子进程里跑 | 中位数 ≥ 90 MB/s |
| `bt_S2_MBps` | 真实的 BT 引擎在真实的 `--worker` 子进程里，16 个做种进程各限 7.5 MB/s（合计 120 MB/s），写进 `<dir>\bt` | 中位数 ≥ 114 MB/s |
| `bt_S5_ratio` | 有 4 个只下载的对端时，上传限 1 MB/s 的下载速度 ÷ 不限上传的下载速度 | ≥ 0.95 |

`bt_bench.py` 另外只报告：S1 一个做种进程、S3 S2 经过 100 / 200 ms 往返的延迟中转、S4 只取种子信息、S6 只用 TCP / 只用 uTP / 混合、
S7 杀掉 worker 后新进程续传（重下了多少）、S8 只靠本机 HTTP Tracker（关 DHT）。每次之前测一次工作文件夹所在盘（默认在 C:）的随机写速度：没过的那一次如果盘比目标的
1.25 倍还慢，就标「磁盘受限」。`chunks8`（8 个连接）和测速时整机的 CPU 也只报告。

**v0.14 集成时的结果**（机器 4 % 忙）：prealloc 0.0014 s（v0.13 的 truncate 2.15 s）、chunks4 97.8 MB/s、限速 5.0 MB/s、B站 4 MiB 不变、YouTube
98.4 MB/s、S5 1.27，都过；S2 只有 82.7 MB/s（另一次合并运行里 105.7），没过，每次都是「磁盘受限」。另做的 22 次分析（看着 C: 的 Windows
磁盘计数器）：C: 是一块没有 DRAM 缓存的 QLC NVMe（C: 和 D: 两个分区），引擎写盘量约是有效数据的 2 倍（112–120 MB/s 时写盘 217–240 MB/s，
NTFS 给乱序写入的稀疏文件分配空间）；盘跟得上时（空闲 ≥ 14 %）6 GiB 也能到 110–120 MB/s，盘进入慢速阶段时引擎跟着降到 83–97 MB/s 并提示
「磁盘跟不上」；1.5 GiB 的有效数据时 112–116 MB/s（连着写了约 10 GB 之后的那一次 97 MB/s）。libtorrent 2.0.15 的设置试过（`low_prio_disk`、更多磁盘线程、`enable_os_cache`）：
没有稳定的提升，`enable_os_cache` 能到 120 MB/s 只是把几 GB 没写盘的数据压在内存里（停下 / 退出时要很久才写完，和 8 秒的宽限冲突），没采用，
产品设置没变；没有证据指向 libtorrent，2.1.1 没有下载。要再测 S2，用 `--work` 把它放到别的盘（例如 E:）上。

## 快速 soak 的 BT 批次（v0.14）

`fast_soak.py --bt N` 在每一批自动更新里再经输入框加 N 个新的磁力链接（127.0.0.1 上的 Tracker 和做种进程，`tests/soak/bt_soak_seed.py`，
每个种子 `--bt-mb` MiB），要装了 libtorrent 的环境（og\venv-test，不是构建环境）：

```powershell
# v0.14 提交之前（工作树的副本）
& "$env:LOCALAPPDATA\Temp\og\venv-test\Scripts\python.exe" -X utf8 tests\soak\fast_soak.py --src . --bt 2 --bt-mb 16
# 提交之后
& "$env:LOCALAPPDATA\Temp\og\venv-test\Scripts\python.exe" -X utf8 tests\soak\fast_soak.py --ref HEAD --bt 2
# 冒烟（约 40 s；没有增长窗口，退出码 2 属预期）
& "$env:LOCALAPPDATA\Temp\og\venv-test\Scripts\python.exe" -X utf8 tests\soak\fast_soak.py --src . --bt 2 --batches 2 --offscreen --no-report --work <文件夹>
```

100 批、每 12 秒一批（约 25 分钟），带真实的托盘（`--offscreen` 不显示托盘图标）；工作文件夹里一共约 3.2 GB 的 BT 下载（做种的那边最多留
约 96 MiB）；每个子进程都带 `OG_BT_LOOPBACK=1`（就算外面设成 0 也是 1）。被测的树里要有 `tests/bt_local.py`（v0.13 的提交不能用 `--bt`：
退出码 3）。报告里多一行「- BT 批次：每批 N 个磁力（各 S MiB，127.0.0.1 上的 Tracker 和做种进程），共请求 X 个、加入 Y 个；结束时 BT 任务：…」；
钩子出错、有 BT 任务失败或被取消、完成的比加入的少了 N 个以上时判「无法判断」（INCONCLUSIVE）。

## 测试设施和环境变量（v0.14）

- `tests/bt_local.py`：127.0.0.1 上的 BitTorrent：`Seeder`（用产品的会话工厂做种，可以限上传、可以给坏数据）、`MiniTracker`（HTTP Tracker）、
  `DelayRelay`（加往返延迟的 TCP 中转）、`payload` / `make_torrent` / `magnet_of`（随机内容和 v1 / v2 / 混合种子，由 libtorrent 自己做）、
  `bad_torrent`（手工的坏种子）、`run_engine`（在这个进程里跑真实的 `run_worker` + BT 引擎）、`assert_loopback`。
- `tests/yt_local.py`：`GoogleVideo` / `RemoteGoogleVideo`（假 googlevideo：Range、每连接限速、整条线路限速、按需 403 / 410、过期的链接）、
  `FakeYouTube`（替换 yt-dlp 的 `YoutubeIE` / `YoutubeTabIE`：视频、频道、标签页、播放列表，页面可以报错或循环）、`World`（一整套）、
  `FakeClock`（引擎的钟，等待时往前拨）、`media`（用自带 FFmpeg 做的小段真实音视频）。
- `tests/fake_long_engine.py`：`OG_TEST_LONG_ENGINE=<json>` 时，真实的 `--worker` 里用它代替 BT 引擎（只在 pytest 下：要有
  `PYTEST_CURRENT_TEST`，打包版里没有 tests 文件夹）；能配置阶段、速度、停下时的延迟、不响应停止、崩溃。
- `tests/native_deps.py`：`requires_libtorrent` / `requires_deno_ejs` 跳过标记（只查模块和文件，不导入、不启动）。
- `tests/fixtures/youtube/*.json`：脱敏后的真实格式列表（`formats_jNQXAC9IVRw.json`、`formats_mN0zPOpADL4.json`）和 @jawed 的列表
  （`listing_jawed.json`），2026-11-06 匿名录制。
- `tests/soak/bt_soak_seed.py`：soak 的 BT 批次背后的做种进程和 Tracker（只在 127.0.0.1，只写工作文件夹）。
- `tests/tools/bt_bench.py`：BT 测速 S1–S8（见上面「带宽测速」）；`tests/tools/bandwidth_bench.py`：HTTP 下载路径的测速和 `--only youtube,bt` /
  `gates` 合并命令。
- 环境变量：`OG_BT_LOOPBACK=1`（产品规则：所有 BT 会话只在 127.0.0.1，DHT / 本地发现 / UPnP / NAT-PMP 拒绝；conftest 给整个会话和每个子进程
  设，`--native-probe bt` 自己设，fast_soak 给每个 soak 子进程设；pytest 下没有它的会话直接拒绝）；`OG_TEST_LONG_ENGINE=<json>`（上面的假长任务
  引擎）；`OG_YT_BENCH=1`（跑 test_youtube_speed 的吞吐测速）、`OG_YT_SPEED_GATE=1`（把它的 ≥ 90 MB/s 当成门槛）；`OG_FROZEN_DIST=<文件夹>`
  （`--frozen` 用的 dist-full / dist-lite 所在的文件夹）；端到端测试的子进程：`OG_E2E_YT` / `OG_E2E_YT_LOG`（YouTube 端到端的假站点子进程）、
  `OG_E2E_FREE`（假的剩余空间）/ `OG_E2E_BT_CHILD`（BT 保留空间端到端的子进程）、`OG_UPG_DUMP=<文件>`（升级端到端测试把它看到的一切写成 JSON，
  排查用）；soak：`OG_SOAK_BT` / `OG_SOAK_BT_DIR`（`fast_soak --bt` 设）。YouTube 任务只给它的 worker 设 `DENO_DIR` 和 `DENO_NO_UPDATE_CHECK`。

## 文件

| 文件 | 内容 | 联网 |
| --- | --- | --- |
| `test_router.py` | 7 平台 × 主页 / 单条 / 合集 / 短链 / 不支持 的 URL 分类矩阵（100+ 条），`extract_urls` 对分享文案、尾随标点、裸域名的提取；两处已知错分与 look-alike 域名标 `xfail(strict=False)`；v0.13：B站 的动态页 / 图文页不再是不支持的标签页（worker 拒绝的例子换成 /audio），189 个；v0.14：YouTube 观看链接不再按「不支持」固定（YouTube 的链接表在 test_route_table_v014.py），仍 189 个 | 否 |
| `test_engine_parsers.py` | 用 `tests/fixtures/<平台>/*.json`（真实接口响应，已脱敏）离线回放 7 个引擎：文案文本、媒体地址选择、文件名日期前缀（Asia/Shanghai）、置顶帖处理、日期筛选、增量停止、NeedLogin / 永久 / 限流错误路径；HTTP 层用 `FakeSession`，下载器用 `FakeDownloader` | 否 |
| `fixtures/record_fixtures.py` | **手工**录制上面的 fixture（联网），`--rescrub` 离线重新脱敏；v0.13 加了 `bilibili_opus`（最多 6 个请求、不重试、不取首页；`OG_BILI_OPUS_MID` / `OG_BILI_OPUS_ID` 选 UP主 和图文，`OG_REC_RAW` 另存未脱敏的回答），录 `fixtures/bilibili/opus_feed_page1.json`、`opus_detail.json`、`opus_page_state.json`（2026-11-05 匿名录制） | 手工 |
| `test_downloader.py` | `MediaDownloader` 对本机 HTTP 服务：慢节点切换、断线续传、复用 .part、无 Range 重下、不拼接不同文件、全部失效 | 否 |
| `test_chunked_download.py` | 分块并行下载：分块表精确续传、镜像文件大小不同不拼接、慢分块切镜像 | 否 |
| `test_speed_limit.py` | `RateLimiter` 与任务级限速（单流 / 多流 / 分块） | 否 |
| `test_scheduler.py` | 调度器：TaskState 持久化、同链接去重、永久失败不重试、临时失败自动重试一次（v0.12：经一个接受连接后马上关闭的本机假代理，不算本机问题）、平台并发上限、每任务日志文件；联网部分：不存在的 IG 用户、Threads 小下载 | 部分 |
| `test_scheduler_cancel.py` | 取消**正在运行**的任务：假慢 worker（含子进程）被 `taskkill /T` 整树结束、状态落到 CANCELED、不自动重试、可再次重试；`shutdown()` 杀掉运行中的 worker | 否 |
| `test_scheduler_policy.py` | 退避 / 429 冷却 / 下载时段门控 / 同类失败自动更新内核（注入时钟，1–2 s 内确定性跑完） | 否 |
| `test_updater.py` | 内核自更新：版本比较、wheel 解压与路径检查、`_UpdatedFinder`/`_GuardedLoader` 回退、`bootstrap()` 处理坏记录、`apply_updates` 记录/previous/清理/回滚/sha256、`restore_bundled`、24h 缓存（全部用假包 + 本机 wheel 服务器）；联网部分：真实 `check()`、镜像回退、真实安装 gallery-dl 并在子进程验证、更新对话框；v0.14（35 个，5 个联网的默认跳过，约 53 s；`test_updater_hardening.py` 24 个，约 16 s）：127.0.0.1 上的假 PyPI 和用测试环境里真实的包做的 wheel：yt-dlp 和它锁定的 yt-dlp-ejs 一起装、一起被用到（子进程核对），缺 ejs / 校验值不对拒绝，要更新的 deno 时在请求 ejs 之前就拒绝，真实的导入测试里离线解一次题、版本号前两位对不上拒绝，pypi.org 的校验值优先于镜像，v0.13 装的没有 ejs 的 yt-dlp 被认出来；ejs 的 wheel 只能加它自己的包（覆盖、`../`、盘符、别的 dist-info 都拒绝）、恶意的 ejs 版本号在任何路径和请求之前就拒绝；导入测试的名字表里有解题器用到的名字 | 部分 |
| `test_library.py` | 本地索引 `core/library.py`：扫描、FTS5 与 LIKE 两条查询路径、文案解析、FTS 建库后无 FTS 打开；v0.13（35 个）：`duplicate_groups(names=True)`、`user_data()`、`quick_check()`、`sources_by_folder()`（fts / like）；只差大小写的文件夹是同一个作品、同一个文件夹两种写法下的副本算一份、打不开的索引不留下打开的连接 | 否 |
| `test_library_dialog.py` | 已下载内容窗口：查询在 QThread 中执行（`dlg.wait_idle()`）、过滤 / 日期 / 作者组合框随结果刷新、重建索引线程、只在 `lib.revision` 变化时轮询刷新；主窗口接线 + 假 worker → `on_file` → 索引；v0.13（17 个）：「已删除的作品」改用模型（停顿后过滤）、「整理」菜单 4 项 | 否 |
| `test_gui_tray_filter.py` | 任务筛选代理、工具栏紧凑标签不溢出、状态栏紧凑摘要 + 通知栏（历史 20 条 / ✕ / 超时）、内核更新角标、窗口几何记忆、右键菜单不泄漏、托盘、最小化到托盘、订阅自动更新；v0.14（15 个）：同一个版本又提供一次（补装 yt-dlp-ejs）时通知和内核更新窗口写明原因 | 否 |
| `test_settings_unattended.py` | 无人值守设置往返、自启只在切换时写注册表、下载时段 / 限速在状态栏摘要中、平台失败通知到通知栏与托盘、`--tray` 启动隐藏 | 否 |
| `test_dy_scroll.py` | 抖音页面滚动分页与 API 分页的合并、签名服务 `list_*` 操作（假浏览器） | 否 |
| `test_dy_login_listing.py` / `test_dy_login_cookies.py` | v0.10 抖音登录后抓整个主页：登录助手格式的 Cookie 文件经真实 `DyClient` 和进程内签名服务（脚本化浏览器）逐页拿到 120 个作品、最多 N 个 / 日期 / 只补新内容、翻页被拒 / 登录墙 / 滑块的提示与不完整标记、未登录提示与「登录后第一次完整扫描」、滚动时间上限；会话 Cookie 真的发出、签名服务不用别的任务的 Cookie 签名、登录时不更换 ttwid；v0.13（test_dy_login_listing，49 个）：风控截断 / 登录后被拒 / 合集截断时发 rate_cut，页面滚动和 API 签名页崩溃时记深度，内存行 | 否 |
| `test_cookiejar_session.py` | v0.10 cookies.txt 里到期时间为 0 的会话 Cookie 由 `base.load_cookiejar` 当作会话 Cookie 发出（之前所有用 `make_session` 的引擎都发不出去），真正过期的仍不发 | 否 |
| `test_dy_service.py` | 抖音共享签名服务进程：往返、空闲退出、过期状态文件、精简版回退；v0.13（23 个）：内存读数写进服务日志并交给客户端，超过上限的页面在两次请求之间换掉 | 否 |
| `test_autostart.py` | FakeWinreg开机自启值与真实写入拦截器；不读写用户Run值 | 否 |
| `test_logsetup.py` | GUI 进程日志 `logs/app.log`（1 MB × 3 轮转，幂等，不可写目录不致命） | 否 |
| `test_gui_smoke.py` | 主窗口去重 / 持久化 / 恢复 / 暂停；四个界面离屏截图（子进程脚本） | 否 |
| `test_gui_features.py` | 订阅、日期范围、文案选项、更新提示（通知栏 + 角标）、设置对话框；lite 版（无 QtWebEngine）登录对话框（子进程脚本；v0.13：`gui_lite.py` 核对「重新设置 Cookie」在用 cookies.txt / 浏览器登录时可以点、没有登录时是灰的） | 否 |
| `test_e2e_network.py` | `--network`：每个平台一条 `cozone --cli URL --max 1` 真实下载；`--network-dry`：`core/probe_urls.py` 的全部探针链接走 `--dry-run`，只断言事件与规划路径 | 是 |
| `test_selfcheck.py` | `--selfcheck` 的 JSON 与退出码（变体标记、WebEngine 导入失败、播放后端、缺 ffmpeg、缺内核），探针函数 monkeypatch，播放后端探针用假 PySide6 目录；一条源码布局子进程；v0.14（40 个）：`libtorrent` / `yt_dlp_ejs` / `js_runtime`，退出码 6 / 7 和它们的先后，冻结布局下的解题脚本、libtorrent 的 `.pyd`，源码子进程也核对这三项 | 否 |
| `test_frozen_smoke.py` | `--frozen`：对 `dist-full` / `dist-lite` 的 exe 跑 `--selfcheck`、核对 WebEngine 文件；加 `--network` 时完整版 exe 跑一条 `--cli --dry-run`；v0.14（17 个）：两个变体的三项原生依赖、包里的文件、`--native-probe bt` / `js`、冻结版带解题的 `--import-test`、临时用户目录里启动界面再 `--quit`；`OG_FROZEN_DIST` 换 dist 的位置 | 需 `--frozen` |
| `test_gdl_media.py` | gallery-dl 只解析、`MediaDownloader` 下载的路径（`tests/fixtures/x|tiktok/gdl_messages.json` 录制的消息流）：文件名不变、按作品增量、401/403 回退 gallery-dl 自带下载器；v0.13（23 个）：限流截断发 rate_cut（截断前没有文件时仍是调度器的 RateLimitedError） | 否 |
| `test_dry_run.py` | `TaskOptions.dry_run`：下载器 / 文案 / yt-dlp / DASH 全部不落盘，事件带 `dry_run: true`，已存在文件仍为 skip | 否 |
| `test_health.py` | 每日平台探测 `core/health.py`：假 worker 的各类结果解析、health.json 历史、正常↔失败翻转与每天一次通知、24 h 调度（注入时钟）、dry-run 事件不进索引、平台状态窗口离屏 | 否 |
| `test_subscriptions.py` | 订阅失败记录（连续失败、错误类型）、旧文件兼容、订阅窗口的列 / 颜色 / 排序 / 只看失败；v0.13（45 个）：不支持的标签页例子换成 /audio，`login_paused` 只在设了时保存，key_version 跟着 `KEY_VERSION` | 否 |
| `test_thumbs.py` | 缩略图缓存与后台生成：图片按需缩放、视频取帧（无 ffmpeg 跳过）、源文件变化失效、取消与 LRU | 否 |
| `test_theme.py` | 深浅色主题：语义色表在两种模式下的对比度、通知 / 状态颜色来自调色板、跟随系统切换 | 否 |
| `test_task_control.py` / `test_task_archive.py` | 单任务暂停 / 继续（续传点保留、不被调度、重启后保持）、优先级与置顶 / 移到队尾、批量操作；任务归档（按天数 / 条数移入 `tasks_archive.jsonl`，归档窗口）；v0.14（test_task_control 17 个）：「更多」菜单第一项是「打开种子文件…」 | 否 |
| `test_proxy_policy.py` / `test_cookie_status.py` | 按平台代理策略（跟随全局 / 直连 / 自定义，坏地址回退）、健康探测跟随策略；Netscape cookies.txt 解析与状态（正常 / 将过期 / 已过期 / 缺关键 Cookie），Cookie 状态窗口；v0.14（test_cookie_status 14 个）：Cookie 状态的行 = `LOGIN_PLATFORMS`（没有 YouTube） | 否 |
| `test_maintenance.py` | 诊断包脱敏与内容 / 大小上限、清理分类的扫描与执行（媒体与 .txt 永不删除）、维护窗口离屏 | 否 |
| `test_scale.py` | 5 万条规模（`OG_SCALE_N`，默认 2000）：索引查询耗时、对话框分页加载与内存、网格只请求可见缩略图；标记 `scale` | 否 |
| `test_screenshots.py` | `OG_SHOTS=1` 时运行 `gui_scripts/screenshots.py` 的子集并检查产出（v0.13 资料库的新界面由 `test_v013_library.py` 的同类截图门检查）；v0.14（2 个）：子集里多了设置的 `settings_bt` / `settings_youtube` 两页；`test_v014_screenshots_have_zero_violations` 在浅色 / 深色下跑 `gui_scripts/shots_v014.py`（BT / YouTube 任务行、设置的五页、须知、选择文件和保存选择、维护里的 BT 数据，每种主题 19 张），要求 0 条发现，两个主题的任务行数一样（各用一个干净的临时 %APPDATA%） | 默认跳过 |
| `test_soak_checks.py` | `soak/checks2.py` 各阶段判定（backoff / archive / dash / crash-watch / crash-final / quit-verify / health）对录制的 soak-2 数据（`fixtures/soak2/`，裁剪后约 9 KB，任务日志存为 `*.log.txt`）给出与当次长跑相同的 PASS，再按各问题复现的样子改数据，必须变成 FAIL / 无法判断 | 否 |
| `soak/` | `run_soak.ps1`：源码快照 + 独立 APPDATA 的 90 分钟无人值守长跑（订阅定时更新、健康探测、模拟崩溃重启），`sample.py` 采样进程指标；`fast_soak.py`（v0.9）：约 21 分钟、不联网的快速 soak（假引擎 + 每 12 秒一批订阅更新 × 100 批，`fast_soak_site.py` 注入 GUI / worker 进程，按第 20–100 批的增长判定泄漏，退出码 0 / 1 / 2）；报告见 docs/soak/ | 手工 |
| `test_fast_soak.py` | 快速 soak 的判定（斜率、一次性台阶扣除、无法判断）与注入代码（不泄漏 ctypes 类 / tracemalloc 快照）；v0.14（26 个）：每个 soak 子进程都带 `OG_BT_LOOPBACK=1`（外面设 0 也一样），BT 批次的汇总和那一行报告、4 种「无法判断」（失败、取消、完成太少、钩子出错），worker 钩子只对 bt 用真实引擎，调度器钩子不查 DNS，经输入框加 BT 任务 | 否 |
| `test_visitor_store.py` | v0.9 匿名访客身份 `core/visitor.py`：只存白名单 Cookie、过期与 30 天上限、同一身份合并 / 新身份替换、被拒身份不再保存、只保存会话自己改过的值、登录任务从不使用 | 否 |
| `test_bili_visitor.py` / `test_weibo_visitor.py` / `test_dy_visitor.py` / `test_gdl_visitor.py` | 各引擎沿用 / 丢弃访客身份；B站访客准备步骤、arc/search → 「播放全部」 → recArchivesByKeywords 回退、只补新内容只读第一页；微博 `.og_posts.txt` 增量；v0.13（test_bili_visitor，27 个）：假会话加了图文路由，原来的 TEXT_POST_UNSUPPORTED 测试换成新行为（纯文字 = 警告，老专栏和 `OG_BILI_OPUS=0` 保留 v0.12 的回答，分享视频的动态下载那个视频） | 否 |
| `test_throttle.py` / `test_incremental_tiktok.py` | 被限流后自动放慢（升级 / 合并 / 逐级恢复）；TikTok 只补新内容用列表数据核对、提前停止翻页（真实 gallery-dl 提取器对假 tiktok.com 计数请求） | 否 |
| `test_xhs_parse.py` / `test_xhs_engine.py` / `test_xhs_settings.py` / `test_xhs_gui.py` | 小红书：链接与 `__INITIAL_STATE__` 解析、原图 / 实况图 / 原画视频与画质上限、错误分类、主页需要登录、设置往返与旧设置文件、界面行数；v0.14（test_xhs_settings 7 个、test_xhs_gui 4 个）：Cookie / 登录的行数 = `LOGIN_PLATFORMS`（YouTube 不在里面） | 否 |
| `test_xhs_profile_browser.py` | v0.10 小红书登录后抓整个主页：假浏览器给出的每一批都按顺序下载、最多 N 个 / 只补新内容 / 日期范围提前停止翻页、游客身份 → 需要登录、半路被拦 / 滚动不出新内容 → 已下载的保留并标记不完整；rednote.com 登录（页面请求发往 rednote.com、网页版没有笔记时改用 H5 页面并记住）、一边是游客另一边是登录；`user_posted` / `user/me` / `user/otherinfo` 解析、页面状态里的 `new Set([])` | 否 |
| `test_xhs_browser_local.py` | 真实的隐藏浏览器（`engines/xhs_browser.py`）对本机假小红书主页：登录 Cookie 送达、首屏 30 篇 + 滚动 3 次共 95 篇（顺序、不重复）、游客 / 验证码 / 跳转登录页 / 没有更多 / 页面状态缺主页资料时用 `user/otherinfo`（子进程运行 `tests/tools/xhs_browser_selftest.py`，含 v0.12 加的渲染进程崩溃场景）；v0.13（12 个，约 55 s，整套里最慢的单元）：再加 3 个 QtWebEngine 子进程场景（同一深度崩溃后休息、记下的内存和外部采样相差 10 % 以内、超过内存上限停止滚动），`xhs_browser_selftest.py` 加了 crash_marker / mem / memcap | 否 |
| `test_library_new.py` / `test_viewer.py` | 「新内容」：索引第 4 版迁移、只有订阅自动更新标「新」、标为已看、托盘气泡跳转、5 万条计数；大图浏览：键盘导航、缩放解码与 EXIF 方向、删除走回收站（模拟）、预读、无线程泄漏；v0.13（test_viewer，23 个，+8）：全屏和 Esc 的顺序，Z / 拖动 / 滚轮缩放 / EXIF / 双击，只多占一张原尺寸图并及时释放，不缩放时滚轮切换作品，幻灯片（假计时器、真实视频播完再换、已经播完的视频直接换、换到视频时播一次） | 否 |
| `test_health.py`（v0.9 补充） / `test_diagnostics_scrub.py` / `test_main_help.py` | 探测链接过期（小红书 xsec_token）不算平台失败；诊断包隐去分享令牌；`--help` 只打印用法、不启动界面；v0.13（test_diagnostics_scrub，6 个）：JSON / repr 里成对反斜杠写的下载目录也隐去，外加一个真的诊断包 | 否 |
| `test_listing_gaps.py` / `test_gdl_compat.py` | v0.11 下载不漏：`.og_incomplete` 的种类（interrupted / failed / short / cap / gaveup）与轮数、同一批文件连续两次失败后放弃强制完整扫描、引擎在已下载文件后出错时 worker 兜底标记、gallery-dl 只写日志的单条失败计入失败、Instagram / 微博 / Threads / X 中途中断保留已下载；gallery-dl / yt-dlp 内部名字契约表（更新前导入测试拒绝缺名字的版本、运行时缺名字回退 gallery-dl 自带下载） | 否 |
| `test_need_verify.py` / `test_login_guard.py` | v0.11「需要验证」：错误类型与事件、调度器状态（不自动重试、不冷却、不算平台变化、有文件时 DONE + error_kind）、任务表颜色 / 筛选 / 右键 / 状态栏；`core/login_guard.py` 的暂停记录（跨进程、损坏文件、并发、原子写）、调度器按平台暂停带登录的任务、「处理验证」与「复制日志（已脱敏）」 | 否 |
| `test_worker_watchdog.py` / `test_capture_schema.py` | 调度器看门狗：30 分钟（测试里 2 秒）没有事件就结束进程树、标为不完整并按临时故障重试，限流等待期间顺延；登录后接口的结构样本只有键名 / 类型 / 长度（不含 id、token、昵称、链接、Cookie），诊断包隐去昵称 | 否 |
| `test_login_window_real.py` | v0.11 登录窗口：真实 QtWebEngine 子进程（`gui_scripts/login_window_real.py`）对本机假站点读出账号 / 游客、游客状态不覆盖已保存的登录、原子写与 meta.json、按平台独立的会话目录、「退出登录」只清该平台并解除验证暂停；进程内的检查登录与重新登录；v0.13：子进程继承会话共用的临时用户目录（QtWebEngine 资料不再写进真实的 AppData） | 否 |
| `test_sub_run_options.py` | v0.11 订阅任务不读输入栏的最多 N 条 / 日期范围 / 保存文案，单个订阅的覆盖设置与「下载内容」一栏，窗口里「全部更新」标「新」 | 否 |
| `test_router.py`（v0.11 补充） / `test_trash.py` | 「喜欢 / 收藏 …」等列表页链接的 `tab` 与 worker 拒绝（v0.13 起 B站「动态」不再是这类标签页）；删除记录 `.og_deleted.txt`（写入、允许重新下载、微博与 TikTok 更新跳过已删除的作品） | 否 |
| `test_integ_engines.py` / `test_integ_app.py` | v0.11 集成修复：已删除作品的文案 / 微博与小红书台账 / gallery-dl 与 yt-dlp 自带下载 / B站直连与 `.og_done.txt` 都不再下回来，贴单个作品链接会重新下载并移出「已删除的作品」；B站合集 / 收藏夹清除标记；抖音未登录上限时失败文件记入标记；右键「加入订阅」按短链接解析后的目标判断、需要登录 / 验证筛选与状态栏一致、空闲自动任务归档不提示、「需要人工验证」通知的「处理验证」按钮与气泡、托盘恢复保持最大化、短链接解析与「检查登录」不拖住退出；v0.13（test_integ_app，24 个）：不支持的标签页例子换成 B站 /audio | 否 |
| `test_network_guard.py` | 上面的不联网守卫：回环判定、真实域名 / 地址被拒并记录（含遗留线程）、本机服务照常可用 | 否 |
| `test_marker_ranges.py` | v0.11 设了「最多 N 条 / 日期范围」的运行与 `.og_incomplete`：同一范围只强制完整检查一次（`limited:`，Instagram / 微博回放、假 TikTok 上计页数和 statuses/show 次数），被中断任务的范围（`scope:`）检查完即清除，gallery-dl 只在列表真的被截断时算「只看了一部分」；抖音未登录上限文件夹上的失败文件、被中断 / 「允许重新下载」标记（含 v0.10 的单行标记）；失败标记上的「允许」/ 中断保留文件和轮数；任务运行期间别处写下的标记不被它覆盖 | 否 |
| `test_marker_model.py` | v0.11 完整性标记的随机模型测试（固定种子、确定性）：假的新到旧主页（文件失败 k 次或永远失败、新作品、删除与允许重新下载、未登录上限、被中断的运行）用真实的 make_streak / plan_scan / finish_listing / settle_listings / mark_cut_short / mark_allowed 跑 Instagram、抖音和 TikTok 三种引擎写法，每一步核对不变量（缺口不丢、限制运行不清缺口、删掉的不回来、允许的会回来、放弃只在连续失败后、重复同一种运行最终不再强制扫描）；32 个缩小后的回归例子（v0.11 的 24 个 + v0.12 的 8 个）+ 默认 100 个随机序列（约 6 秒），`OG_MODEL_RUNS` / `OG_MODEL_SEED` 或 `python -X utf8 tests/test_marker_model.py --runs N` 跑更多。v0.12：模型里有时间（`Run.after` 小时、`common.clock`）和抖音风控的「墙」，不变式 G 允许缺口落在已登记的定期复查之下（整个模块约 10 秒；`OG_MODEL_RUNS=400` 约 25 秒，2000 约 2 分钟）。v0.13（66 个）：Instagram 墙（`IG_WALLS`，69745f2 上是 TAIL 违例，由子进程验证），`random_case(walls=True)` / `OG_MODEL_WALLS=1`；KNOWN（strict xfail）：TikTok 墙、截断前没有文件的 Instagram 墙；给行为对照用的观察钩子 `ON_RUN` / `ON_STEP` | 否 |
| `test_collection_updates.py` | v0.11 合集每次检查到底的代价（另含：限流 / 超时 / 磁盘满不算失败，有登录后重试需要登录的视频，记录文件损坏不致命）：抖音合集接口和上次一样短、上次页面滚动也没有更多时不再打开隐藏浏览器（登录墙 / 页面到底 / 不再加载）；B站合集里连续失败或需要登录的视频不再每次用 yt-dlp 解析，已有下载过的视频时不会因「连续多个视频需要登录」中止而漏掉后面的新视频 | 否 |
| `test_author_folders.py` | v0.12 按账号 id 认作者 / 合集文件夹：`.og_account` 的格式与读写、认领顺序（提示名、v0.11 用 id 命名的文件夹、订阅名称、昵称）、作者改名 / 合集改标题 / 手动改名后继续用原文件夹、试运行只读不写；2000 个文件夹的查找耗时（`OG_ACCOUNTS_N` 可缩小，约 10 s） | 否 |
| `test_library_relocate.py` | v0.12「文件夹改名…」（各种拒绝情况、备份保留 3 份、★ / 标签 / 新 / 下载时间 / 缩略图跟着走）、「资料库改到新位置」、重建索引把 ★ / 标签 / 新接回唯一的副本 | 否 |
| `test_contracts_v012.py` / `test_contracts_local.py` / `test_contracts_local_gui.py` | v0.12 四组之间的合同，对真实实现跑：账号查找、B站列表 key、folder_hint；本机问题的错误类型与调度、`Library.rename_src`、`relocate.running_tasks`；界面侧 on_local → Bridge → `_on_local_problem`、`notify(key=)`、批次里的本机问题；v0.14（test_contracts_v012 146 个）：YouTube 观看链接不再按「不支持」固定 | 否 |
| `test_disk_guard.py` / `test_net_wait.py` / `test_net_down_engines.py` | v0.12 本机问题：下载器写满 / 保留空间、调度器的磁盘门和下载盘门、「仍然继续」、通知与气泡、问题结束的通知（约 9 s）；网络门、真实 `net_reachable` 配打桩的 socket、断网时的「HTTP 0」、没人再等的门撤销、断网结束的通知（conftest 的 `_net_probe_stub` 不作用于它）；各引擎遇到断网 / 磁盘满时报本机问题、不记列表缺口；v0.13（test_net_wait，26 个）：放行后又断网的任务重新探测一次再回到网络门；v0.14（test_disk_guard 67 个）：在固定的「单线程下载写满时删掉 `.part`」那一处加了说明（这一条不变，分块的稀疏 `.part` 在 test_downloader_v014.py 里固定） | 否 |
| `test_notify_policy.py` | v0.12 通知策略：安静批次只进历史、老问题每天一次（重启后也记得）、同 key 合并 ×N、重要通知不被挤掉、托盘批次一个结果气泡 | 否 |
| `test_v012_app_integ.py` | v0.12 集成修复 A1–A8：内核更新后的通知、批次里的本机问题单独计数、登录变化重置提醒（yt-dlp 把 cookies.txt 写回不算变化）、`_refresh_spec` 不碰 Qt、修改链接改名时缩略图跟着走；22 个，约 2 s，一个用例 `importorskip` yt_dlp | 否 |
| `test_disk_model.py` | v0.12 本机问题的随机模型：真实调度器（不起线程、不起 worker，时钟和探测由模型给）对磁盘写满、保留空间、拔盘、断网、用户操作和重启的随机序列，每一步核对不变式（门、失败、等待文字、通知、气泡次数、「仍然继续」、重启）；缩小后的回归例子（README「已知限制」里的例子标为 xfail）+ 默认 400 个随机序列（约 3 s），`OG_MODEL_RUNS` / `OG_MODEL_SEED` / `OG_MODEL_PROFILE`（mix / many / fill / mix2），或 `python -X utf8 tests/test_disk_model.py --runs N --seed S`（`--case` / `--trace` 打印过程）。v0.13（21 个）：给行为对照用的观察钩子 `ON_STEP`；KNOWN 有 4 个 strict xfail：空闲时掉线后的 STALE_RK 和 STALE_FLAG、v0.13 找到的 mix2 种子 1019337 的 STALE_FLAG（在 69745f2 上一样，同一个根因）、LOWER | 否 |
| `test_v012_regr3.py` / `test_v012_regr4.py` | v0.12 第三、四轮回归修复：按文件等空间、通知原地改文字、「仍然继续」后的重新开始、修改链接后的文件夹认领（含 B站收藏夹的主人文件夹）、完整列表请求被拒时的处理 | 否 |
| `test_listing_failed_before.py` | v0.12 微博 / 小红书的列表深度：以前失败过的作品是旧作品，不算列表顶上的新作品（以前一条这样的作品就让深度少算、每次更新都强制完整扫描）；真实的微博 / 小红书列表离线跑，CDN 一直让部分文件失败 | 否 |
| `test_v012_e2e_sites.py` / `test_v012_e2e_folders.py` / `test_v012_e2e_upgrade.py` / `test_v012_e2e_local.py` | v0.12 跨组端到端（真实调度器、worker 进程、离屏 MainWindow，只有平台是假的）：公用件（B站 / 微博 / X 的本机假站点、拦截并记录外网连接的 worker 子进程、`run_v011` 驱动 v0.11 的主窗口）；F1 / F2 / F3 / F6 / F7 作者改名、手动改名、修改链接改名、一个 UP 主的多个列表、资料库改名之后的更新、还没记下账号的文件夹改名（约 20 s）；F4 / F5 用 `git archive` 取出 v0.11.0（c857b0b）生成真实数据，再升级 / 回退（没有 git 或该提交时跳过，约 13–23 s）；L1–L5 磁盘写满 / 拔盘 / 断网 / 保留空间 / 重启（进程内和真实 worker，约 12 s）；v0.13：`test_v012_e2e_sites` 的假 B站 加了图文列表（游标翻页）、详情、图文页、实况图片站和 view，请求记录（`reqlog`）和拒绝注入（`opus_refuse_after` / `opus_refuse_at` / `opus_list_refused`），默认没有图文；`test_v012_e2e_upgrade` 的 key_version 跟着 `KEY_VERSION`；v0.14：`test_v012_e2e_sites.hand_on_spec` 把任务说明同时放到 fd 0（v0.14 的 worker 用 `os.read` 从那里读）和 `sys.stdin`（升级测试里的旧代码读这个），`test_v013_e2e_sched_sites` 也用它 | 否 |
| `test_behaviour_diff.py` / `tools/behaviour_diff.py` | v0.13 行为对照关卡（见上面「行为对照关卡」）：工作树对自己 0 差异、植入的变异被报出、声明的类别只放行它的差异、类别与辅助函数（4 个，约 13 s）；`OG_DIFF_REF=69745f2` 时对该提交跑一遍（第 5 个，默认跳过）；v0.14：`RELEASE_REF = "64574b0"`，说明和例子都换成 `--ref 64574b0`（`--ref` 的默认仍是工作树和自己比：每次都要写上） | 否 |
| `test_contracts_v013.py` | v0.13 契约步骤（51 个）：C1 订阅保存作品页（B站 图文页 / 动态页，先后两种顺序都是已订阅）、KEY_VERSION 2 的启动迁移（69745f2 形状与 v0.11 形状的 subscriptions.json，有 / 无资料库）、主窗口启动时迁移、输入框预览标「（…，不支持）」；C2 事件信号：旁路文件（`Emitter.side` / `file(listing=False)`，真实 MediaDownloader）不进失败名单和文件夹，图文 404 时视频列表的 `.og_incomplete` 逐字节不变，本机问题照样停任务并在磁盘门等待；列表已结清（`Emitter.settled`）之后取消 / 暂停 / 看门狗 / 退出不再标记该文件夹，之前照旧；side_ok / settled_ok / cut_short 及其保存；rate_cut 与普通 rate_limited 事件同样冷却、同样 throttle 和看门狗宽限（截断时措辞可以不同），listing_interrupted 只在限流截断且已有作品时发出；退出时新文件都已结清或都是旁路文件的任务，重新排队后不做完整扫描（同暂停 / 取消；看门狗的重试和崩溃后恢复照旧完整扫描一次）；v0.12 的 B站 列表 key 迁移不会在 v0.12 文件上再跑；C4 `secondary_deleted`：IGNORE_DELETED 开或关都认删除记录，`.og_deleted.txt` 逐字节不变，每个任务一行日志，单条任务只带回粘贴的作品 | 否 |
| `test_route_table_v013.py` | v0.13 C1 链接表（147 个）：侦察的 112 种链接逐个核对路由（平台 / 类型 / id / 标签页 / list_id / section / Route.url）、worker 的「暂不支持下载…」、subscribe_problem、身份（sub_key = Route.key = _url_key）和订阅保存的链接；有 git 和 69745f2 时在子进程里用 69745f2 跑同一张表，只允许 `V012` 列出的 22 种不同 | 否 |
| `test_bili_opus.py` | v0.13 G1 B站 图文（70 个）：录制的列表 / 详情 / 图文页和合成变体的解析；`.og_opus.txt` 台账和共用的每日额度（假时钟，6 个进程正好分完 100 篇）；引擎对假 B站：先视频后图文，视频部分被拒时不请求图文，没有新图文 = 1 次列表请求、0 次详情，单次上限后从记下的位置接着补，当天额度和拦一次就停补，只下视频 / `OG_BILI_OPUS=0` / 只勾图片 / 试运行 / 最多 N 条 / 日期范围，按 id 重试与放弃（含再试一次之前获取过的图文），充电专属（members），第一次运行不占额度地记下最新的一篇；单条链接（实况 + 文案、转发、C4）；经真实 worker 和调度器的互不牵连矩阵；反例测试（视频还在下载时进入图文阶段必须被抓到） | 否 |
| `test_v013_bili_e2e.py` | v0.13 B站 图文端到端（4 个；离屏 MainWindow + 真实调度器 + worker 子进程）：自动更新下载图文、算进「新」/ 上次新增、`_live` 配对并能播放，之后只 1 次列表请求；图文页按作品页订阅（两种顺序）、直接粘贴的图文页只下图文；10 个订阅（3 个 B站 worker）不超过当天额度、第一批之后每个 UP主 都记下最新的一篇、第二批什么都不请求；拦一次当天停补而新图文照来 | 否 |
| `test_v013_opus_integ.py` / `test_v013_opus_review.py` | v0.13 B站 图文的集成修复（33 个）：O1 列表的 items 为 null / 缺省；O2 放弃、停下的任务不计次数、大小上限、台账的新旧写法；O3 单篇拿不到、专栏页失败、列出后被删、再探测一次、整段不给详情时新图文永不被放弃；O4 第一次更新后记下最新的一篇（含最多 N 条）；O5 6 个进程共用台账锁、单条链接的 `_riskdata_`、不生成没有媒体的资料库作品。评审（17 个）：图片站出问题（reset / timeout / 403 / 412 / 429 / 503，404 作对照）从不放弃图文；只有图片自己的失败才计数；下全后计数从头算；放弃时列出链接；列表中间的空页不是结尾（3 种写法）；只有视频的 UP主 额度用完时什么都不说；重写台账时的追加不丢（确定性的锁测试）；试运行什么都不判 | 否 |
| `test_quotes.py` | v0.13 G2 引用帖（34 个）：X 三个免登录来源 + Threads 单条引用，被引用作品进被引用作者的文件夹（与其主页下载同名、已存在即跳过、重复作品不报），资料库里删过的不回来（`.og_deleted.txt` 逐字节不变），被引用作品已删除时只下自己的并记日志；带 Cookie 的 gallery-dl quoted（不开 quoted-expand）用消息回放；两条推文日期不同时各用各的日期（被引用推文没有日期字段时取它自己的 id）；免登录时 gallery-dl 不开 quoted；Threads 被引用帖是视频时删过的同样不回来；quoted_attachment_post 也算引用；缺 taken_at 的引用对象不下载 | 否 |
| `test_meta_depth.py` | v0.13 G2 截断深度（15 个）：真实 `InstagramEngine._profile` / `ThreadsEngine._profile` 对假客户端，429 处截断、每 8 小时一次：第 5 次起休息（774 条，v0.12 为 10/10 次强制、1704 条），每次截断发 rate_cut；侦察的四种截断作回归；Threads 日期范围外的帖子也计入深度；文字里带 429 的 OSError 记深度并降温，网络错误不记；Instagram Reels 页跳过的照片也计入深度；之前失败过的顶部帖子算旧帖（两个平台） | 否 |
| `test_v013_library.py` / `test_userdata.py` | v0.13 G3 资料库（29 个）：网格在 8 种操作和改宽度之后的位置、列表视图不变；3 万条已删除的作品；重复作品（超集、缺文件的副本、owners 回调、认不出、当前下载目录之外、最新的认领、用主窗口的 owners 只读一次资料库）；整理 → 导出 / 导入（导入时后台索引暂停）；主窗口的一键恢复（垃圾文件 / 一页 0xFF / WAL / 异常 / 被占用 / 恢复中退出）和每天的快照；`OG_SHOTS=1` 截图门（默认跳过）；最终集成：改名后排到作者下拉框前 N 位边界上的作者仍选中。`test_userdata.py`（12 个，测 `core/userdata.py`）：导出 / 导入往返、文件夹和文件名规则、下载目录在盘符根上、快照轮转（假时钟）、每天一次、拒绝坏文件、5 万条作品 4397 个全部接回（`OG_USERDATA_N`，默认 50000）、恢复的核心（垃圾 / 0xFF 页 / WAL / 被占用 / 被停下 / 失败） | 否 |
| `gui_scripts/shots_v013_library.py` | v0.13 资料库新界面的截图（大图浏览原尺寸 / 全屏、重复作品、已删除的作品、导出 / 导入、一键恢复前后），浅色 / 深色共 22 张，跑 `screenshots.py` 的机械检查 (a)–(e)，要求 0 条发现；`test_v013_library.py` 在 `OG_SHOTS=1` 时把它跑进临时目录。`docs/screenshots` 里的那 22 张是用 `--out <临时目录>` 生成后手动复制的（直接 `--out docs/screenshots` 会用它自己的 `checks.json` 盖掉那里的） | `OG_SHOTS=1` / 手工 |
| `test_v013_unattended.py` | v0.13 G4 挂机（59 个）：连接类的文字和异常；net_flap 的 W（几个任务连续 Connection aborted 不触发自动更新）/ F（放行后又断网就回到网络门）；看门狗 / 崩溃规则；被吸收的截断作为事件；小红书崩溃深度 / 内存上限 / 内存行；`mem_text`。导入 test_xhs_engine / test_xhs_profile_browser 的辅助函数 | 否 |
| `test_first_login_gate.py` | v0.13 第一次保存小号登录时的把关（41 个；进程内离屏 MainWindow，含重启，`fresh_appdata`，测试用的假 Cookie）：订阅的任务在写入之前暂停，照常更新 / 先暂停这些订阅 / 恢复登录前暂停的订阅；Cookie 状态、设置和精简版窗口三条途径，保存失败时撤销；托盘的说法；用 ✕ 关掉的通知会回来；手动「恢复」；`first_login_gate.json` 跨重启（坏文件忽略、原样不动）；照常更新马上更新等着的订阅；选择之前又排队的运行中任务；退出登录结束把关；最终集成：无人值守启动时先拦住等待中的把关的排队任务，重启后登录前暂停的订阅被打断的任务仍等着 | 否 |
| `test_v013_app_wording.py` | v0.13 B站 图文的说明（3 个）：「此订阅的下载内容…」和订阅窗口里只对 B站 主页（不对合集 / 收藏夹）说「图片」包括图文；主窗口「图片」的提示 | 否 |
| `test_v013_e2e_sched.py` / `test_v013_e2e_sched_sites.py` | v0.13 端到端 S1（4 个）：自动更新批次里 B站 图文被拒（412）：任务完成不算不完整、降温 2 分钟（截断的措辞）、第二个 B站 任务等降温结束才开始、当天停补、不记失败；图文阶段里取消 / 暂停后继续 / 退出再启动：标记不变、不做完整扫描、下次只补没下完的图文（真实调度器 + worker 子进程）。`_sites`（1 个）：S1 的 worker 子进程（假站点 + 图文详情等待挂钩）和它的自检 | 否 |
| `test_v013_e2e_sched_ig.py` | v0.13 端到端 S2（1 个）：Instagram 主页被 429 截断：不完整、降温、同批下一个 Instagram 任务排队等降温；相隔 8 小时两轮后休息，7 天后定期完整扫描（真实 InstagramEngine + G2 的假客户端 + 本机图片站） | 否 |
| `test_v013_e2e_sched_gate.py` | v0.13 端到端 S3（4 个）：调度器运行中第一次保存抖音登录：排队任务写入前暂停、通知里的 N / M / K、等待期间不启动、小红书不动；照常更新 / 先暂停这些订阅 + 恢复登录前暂停的订阅都带登录运行；运行中的任务失败自动重试时也不提前带小号（通知还在等 / 订阅已暂停两种） | 否 |
| `test_v013_e2e_library.py` / `test_v013_e2e_lib_sites.py` | v0.13 端到端（资料库侧，9 个）：粘贴的 B站 图文（4000x3000 带 EXIF 方向的原图 + 真 MP4 实况）在资料库按文案搜到、大图浏览实况会动、Z 原尺寸摆正、F11 / Esc；X / Threads 引用帖（照片和视频）存进被引用作者订阅在用的文件夹、什么都不新写、重复作品无组，资料库删除后再粘贴不回来（日志一次、`.og_deleted.txt` 逐字节不变、已删除的作品不变），链接大小写与平台不同也一样；X / Threads 订阅的文件夹在重复作品里算「在用」；★ / 标签在 B站 图文、实况帖、被引用帖上：每日快照 → library.db 损坏 → 一键恢复只接回这些作品，导出 / 导入到另一个下载目录也一样。`_lib_sites`（1 个）：worker 子进程的补充假站点（指定 URL 的真实媒体字节、引用推文 syndication、Threads 主页 / 帖子页 / GraphQL）和自检 | 否 |
| `test_v013_e2e_upgrade.py` / `test_v013_e2e_upg_v012.py` | v0.13 端到端 U1–U3（5 个，约 40 s）：v0.12.0 的真实代码（`git archive` 69745f2，在子进程里跑它的离屏主窗口、调度器和 worker）和 v0.13 轮流用同一个 APPDATA 和下载目录。U1 从 v0.12 的真实数据升级：迁移日志在任何排队之前、标签页任务只拒绝一次、不重新下载、被截断的列表扫描一次、休息的继续休息、仅视频不下图文、图文按额度的顺序、★ / 标签 / 新 / `.og_deleted.txt` 保留、拍了快照、再启动什么都不迁移；U2 回退：全部保留，并固定会丢的东西（README「已知限制」的「回退到 v0.12 时」）；U3 回到 v0.13：什么都不下两遍，接上 v0.12 做的事；回来的把关拦住 v0.12 期间排进队的任务（先「继续队列」或先到分钟定时器两种）。没有 git 或 69745f2 时跳过。`_upg_v012`（1 个）：v0.12 子进程的驱动（模块级不导入 omnigrab；`OG_E2E_STEPS` / `OG_E2E_RESULT` / `OG_E2E_BIN`）和自检（假回收站只移动文件） | 否 |
| `test_v013_fix_opus.py` | v0.13 发布前复查的 B站 图文修复（47 个，其中回归复查 15 个、轻量复查 6 个；test_bili_opus 的假 B站）：UP主 第一次补图文时最新的 3 篇详情一直失败 / 专栏页打不开也照样计数、3 次更新后放弃、更早的同一次就下；探测改问列表里的图文（记录里最新的那篇被删了也不卡）；被中断后的完整扫描（`rescan`）图文只翻 1 页、不问详情、最多补 30 篇，调度器只给那一次加标记、`tasks.json` 不存；停了很久之后新发的图文每次最多 30 篇（当天拦过时 10 篇），两次更新下完、不占额度；日期范围比当天额度还靠后时第二天接着找（`~` 的日期记录）；新发的图文失败一次下次仍不占额度重试、不怪它的再失败才改占额度；详情 5xx / 403 / -500 / -503 不计次数、一次更新 3 次就停；两个账号共用文件夹各记各的补齐位置；额度用完的那句不再说「明天」。回归复查：全是新发的第一页里最新的 4 篇详情失败（或记录里最新的那篇被删）也不挡住其余新发的（探测先问以前拿到过的、最多问三篇；完全拿不到时 3–6 个请求、不计数），图文页任务照样完成；自己的图文一篇都拿不到的 UP主 用别的任务最近拿到的那篇探测；新发的最新的先下、较早的「以后」接着下；所有任务当天新发的请求了 `NEW_DAY` 篇以后每次 10 篇；「最多 N 条」/ 日期范围里新发的也有上限（当天拦过时 10 篇后停）、「只看了最新的 N 篇」按知道日期的算；额度文件的新字段。轻量复查：额度文件里存着的那篇和他记录里最新的那篇都被删了时，探测第三篇问列表里还没问过的，其余新发的照样下（中间有没有别的 UP主 的更新都一样）；三篇都问不到时一共 6 个请求、一条警告、什么都不计数；探测的某一篇遇到服务器出错（过载保护）就不再往下问；额度文件里的 `Infinity` / `1e999` 按 0 算，图文照常下 | 否 |
| `test_v013_fix_library.py` | v0.13 发布前复查的资料库修复（33 个，其中回归复查 13 个、轻量复查 2 个）：重复作品移走副本前把 ★ / 标签 / 新 / 更早的下载时间交给保留的那一份（换过下载目录、作者改名）；按磁盘上的文件比较，索引里有但磁盘上没了的副本不默认保留，点移走时保留的那一份少了文件的组不动；在用的那份缺文件的组要先选保留哪份；一键恢复也扫描以前的下载目录、下载目录不在时什么都不改、一个文件都没有时要「仍然恢复」、-wal 改不了名时什么都不改、失败原因写文件名；加载 5000 条以上时后台更新不跳回；导入已有的数据说「都已在资料库里」、不改下载时间；超过解码上限的图片按 Z 回到适应窗口并提示；每天的快照失败后一小时再试。回归复查：一键恢复也扫包着现在下载目录的上一级、当天改目录时快照所在的目录，只扫以平台命名的文件夹（盘根目录的照片、$RECYCLE.BIN 不算作品；套在一起的两个以前的目录各扫各的），名字像平台的作者文件夹不算下载目录；点移走时只看打开窗口时在磁盘上的那些文件；打开重复作品时只列放着很多副本的文件夹；下载目录不在之后按钮变回「一键恢复」、空文件夹再问一次。轻量复查：「仍然恢复」只对问过的那个文件夹有效：在设置里换成另一个空文件夹后再点，先再问一次（同一个文件夹换了大小写 / 末尾的 `\` 不算换）；恢复开始时文件夹不见了，按钮变回「一键恢复」，文件夹回来后再问一次 | 否 |
| `test_v013_fix_gate.py` | v0.13 发布前复查的登录把关修复（30 个，其中回归复查 12 个、轻量复查 4 个；test_first_login_gate 的离屏主窗口）：保存前失败、被自动更新内核重新排队的主页任务在通知等着时 / 「先暂停这些订阅」之后不带小号开始（含重启后）；「订阅」窗口的「全部更新」也等着并写明；「先暂停这些订阅」也暂停这期间给它们排上的任务；重启时登录没了就结束把关；估算只扫一次平台文件夹；开机自启恢复的提示写明哪些任务在等；订阅都手动暂停了时的说法；通知里暂停的任务排在估算前面；没有订阅的通知里任务只提「照常更新」。回归复查：「重试失败」不让保存前没带登录失败的任务带小号开始（等通知 / 跟着暂停的订阅，带过登录的照常重试，含小红书）；被暂停的内核更新排队任务变回普通任务（含重启后）；没什么可选的把关在批量更新时结束；开机自启的提示写明跟着暂停的订阅等着的任务；登录没了时可见启动的队列仍暂停、提示不再说「不带登录」；数到的订阅都删了时通知换成只有「照常更新」的那条。轻量复查：登录没了、旁边还有别的未完成任务时，可见启动的「恢复了 N 个未完成的任务…」也算上把关暂停的任务；升级接管来的未完成任务全被把关留着时，通知（带旧版本号）和状态栏 15 秒的那条都不说「下载继续」（跟着暂停的订阅等着 / 等通知栏里的选择 / 两种都有） | 否 |
| `test_contracts_v014.py` | v0.14 契约步骤 C0–C6（192 个，约 24 s）：平台 / 链接 / `torrent_meta`；传输事件；调度器和 worker 的协议（真实 Emitter → 真实 Scheduler，`PipeWorker`，真实的 `--worker` 配假长任务引擎）；设置；存储 / id / 资料库的规则（包括完整扫描忘掉 v0.13 在 BT 文件夹里收录的行）；原生依赖的桩 | 否 |
| `test_route_table_v014.py` | v0.14 `core/router.py` 的链接表（154 个，< 5 s）：每一种 YouTube / 磁力链接的写法和拒绝 | 否 |
| `test_v014_pins.py` / `tools/v014_pin_probe.py` | 行为对照关卡看不到的东西（7 个，约 13 s），和 64574b0 的 `git archive` 逐项比：路由、B站 的 yt-dlp 参数、id 规则、worker 的说法、下载目录在一个叫 youtube 的文件夹下面时 | 否 |
| `test_youtube_engine.py` / `test_youtube_listing.py` / `test_youtube_errors.py` / `test_youtube_change.py` | v0.14 YouTube 引擎离线（47 / 22 / 64 / 20 个，约 38 / 18 / 38 / 12 s；假 googlevideo、`FakeYouTube`、真实的 yt-dlp 处理、MediaDownloader、ffmpeg 合并）：下载和格式；列表、截断、循环、跳过、日期、播放列表；错误表和真实调度器的 1 小时降温；坏了就停和自动更新内核 | 否 |
| `test_youtube_speed.py` | v0.14（3 个，其中 1 个要开关，约 14 s；`timing_net` 组）：整任务 5 MB/s 限速、杀掉后续传逐字节相同、吞吐测速（`OG_YT_BENCH=1` 才跑，`OG_YT_SPEED_GATE=1` 时 ≥ 90 MB/s 才算过） | 否 |
| `test_youtube_pace.py` | v0.14（19 个，约 17 s）：跨任务的视频间等待 10–20 s / 3 s（共用的记录，假时钟；有一个 5 s 的真实计时），坏的 / 未来的记录被忽略 | 否 |
| `test_js_runtime.py` | v0.14（18 个）：不启动进程地读 deno + yt-dlp-ejs 的状态、冻结布局、经 yt-dlp 的 deno 提供器真实地离线解一次 n + sig，探针不往 %APPDATA% 写任何东西 | 否 |
| `test_bt_engine.py` | v0.14 BT 引擎在本进程里对本机的做种进程（34 个，约 96 s，整套最慢的单元）：v1 / v2 / 混合、种子信息、选文件 + 重新开始、坏分块、停下 / 续传、补缺、文件名、试运行、超时、上传限速、Tracker、同步文件夹提醒、校验进度、超过 10 MB 的种子信息、丢掉的种子信息 alert | 否 |
| `test_bt_swarm_local.py` | v0.14（4 个，约 77 s）：真实的 `--worker` 子进程和真实调度器对本机做种进程：事件流、停下 / 续传、`taskkill` 后续传、完成的说法 | 否 |
| `test_bt_storage.py` / `test_bt_safety.py` | v0.14（32 个约 31 s / 11 个）：稀疏的 `.incomplete`、移动和「 (2)」的规则、保留空间的检查点和磁盘门、文件错误的对应、资料库 / 清理跳过 BT、维护的列表、剩下的数据；不安全的种子、上限、Zone.Identifier | 否 |
| `test_bt_loopback_guard.py` | v0.14（40 个，约 6 s）：`OG_BT_LOOPBACK` 的规则在本进程、子进程和真实 worker 里，IP 过滤 / alert 审计，只有工厂能建会话（AST 检查），设置包，DHT 节点，瓶颈提示（包括上传提示不把 libtorrent 估的 TCP/IP 开销算进去） | 否 |
| `test_diagnostics_v014.py` | v0.14（9 个）：诊断包和「复制日志（已脱敏）」隐去 BT / YouTube 的东西，一个真的诊断包，缓存的 .torrent 名字 | 否 |
| `test_downloader_v014.py` | v0.14（27 个，约 9 s）：稀疏预分配、写满时保留稀疏的 `.part`、保留空间算上正在下的字节、`fetch(refresh=)`，以及不带 refresh 时和 v0.13 相同（子进程跑 64574b0 的 archive） | 否 |
| `test_native_probe.py` | v0.14（15 个，约 7 s）：真的跑 `--native-probe bt` / `js`（libtorrent 的本机自检、deno 解题）、退出码 | 否 |
| `test_gui_v014_input.py` / `test_gui_v014_tasks.py` / `test_gui_v014_settings.py` / `test_gui_v014_exit.py` | v0.14 离屏界面（34 / 41 / 7 / 5 个，最后一个约 13 s）：YouTube / 磁力 / .torrent 的输入和须知；BT / YouTube 任务行、菜单、文件列表、维护、筛选；BT / YouTube 设置页；退出时等 BT | 否 |
| `test_settings_dialog_validation.py` | 设置对话框保存前的检查（20 个）；v0.14：不能用的 BT 保存位置拒绝保存、同步文件夹提醒且只问一次、包着下载目录的 BT 文件夹提醒 | 否 |
| `test_v014_e2e_youtube.py` / `test_v014_e2e_youtube_sites.py` | v0.14 端到端 E1–E6（6 个，约 56 s）：离屏主窗口、真实调度器、真实的 `--worker` 子进程（`_sites` 是 worker 子进程那一边：假 YouTube、本机 googlevideo、拦截外网，本身没有用例）：频道 + 播放列表，订阅和一批里的视频间等待，B站 旁边 YouTube 被限流 1 小时，3 个改版的视频 → 自动更新内核，设置传到引擎，平台探测的试运行 | 否 |
| `test_v014_e2e_bt.py` / `test_v014_e2e_bt_stop.py` / `test_v014_e2e_bt_gate.py` | v0.14 端到端 T1–T7（3 / 5 / 2 个，约 34 / 53 / 14 s），真实的 libtorrent worker：磁力从须知一路到它的文件夹、拖入的混合种子、暂停 / 退出 / 杀进程、删除任务和数据、维护里的孤立数据、保留空间的门、BT 和网页任务一起、换过的 BT 文件夹 | 否 |
| `test_v014_e2e_upgrade.py` / `test_v014_e2e_upgrade_v013.py` | v0.14 端到端 U1–U3（4 个，约 52–73 s；`_upgrade_v013` 2 个）：一个 %APPDATA% 上 v0.13 的数据 → v0.14 → v0.13 → v0.14，v0.13.0 自己的代码在子进程里跑（每次运行 `git archive` 一份 64574b0）；包括 v0.14 的「重建索引」去掉 v0.13 在 `下载目录\bt` 下收录的东西（README「已知限制」的「回退到 v0.13 时」）。没有 git / 这个提交、libtorrent 或 deno + ejs 时跳过；`OG_UPG_DUMP=<文件>` 把看到的写成 JSON | 否 |
| `gui_scripts/shots_v014.py` | v0.14 新界面的截图：BT / YouTube 任务行（1280×800 和 1000×640）、设置的「BT 下载」「YouTube」页和九个平台的「并发与速度」「网络」「画质与大小」、「BT / 磁力下载须知」、「选择要下载的文件」（放得下 / 放不下 / 保存选择）、维护 → 清理 → 「BT 未完成的数据」，浅色 / 深色各 19 张；跑 `screenshots.py` 的机械检查 (a)–(e)，(b) 里另查任务行的「平台 / 类型 / 状态 / 文件」放得下、BT / YouTube 行的「信息」去掉后面几段后放得下、设置页默认大小不出滚动条，另外不出图地检查很深的 BT 文件夹（BT 页不出滚动条、须知不变宽）和 4 份「BT 未完成的数据」（清理列表不出滚动条）；`--out` 必填（另有 `--themes`、`--platform`），写自己的 `checks.json`、不写 README：`docs/screenshots` 里的是用 `--out <临时目录>` 生成后复制过去的（两个主题一次跑完：每个主题用自己干净的临时 %APPDATA%，`checks.json` 的 `_rows` 记下每个主题的任务行数，`OG_SHOTS` 的门要求两个主题都是 10 行） | `OG_SHOTS=1` / 手工 |
| `test_v014_review_youtube.py` / `test_v014_review_bt.py` / `test_v014_review_core.py` / `test_v014_review_gui.py` | v0.14 发布前复查的修复（42 / 21 / 13 / 22 个，离线）：YouTube 的文件名（下载目录很深时也保留日期、id 和标题，放不下时任务直接失败、不保存残缺的名字）、被拒绝的视频流（连续两个视频按限流停下）、超过大小上限 / 地区限制的视频记下来、会员专享 / 私享 7 天后再看一次（之后每 30 天）、频道三个页面各自的列表深度、另一个页面的截断不被清掉、同名频道各用各的文件夹、下完的单路流留着不重下、视频间的等待写进任务行、被限流的平台探测让 YouTube 降温；BT 名字里的隐藏字符显示成「�」、手改的 state 文件、再加同一个种子时按它的数据在哪里决定保存位置、路径太长的磁力「重试」用现在的 BT 文件夹；更新过的内核和 yt-dlp-ejs 不配套时的说法、单个视频的进度条（视频和音频合起来）、分块表先于预分配、THIRD_PARTY_NOTICES 里 deno.exe 内含的组件；BT 文件夹在另一个盘上时的说法和按钮、YouTube 频道的单页订阅和队列、文件列表的复选框和按钮、BT 的说法、维护里 4 份 BT 数据不出滚动条、很深的 BT 文件夹不出滚动条、`screenshots.py --readme-only` 的标题 | 否 |
| `test_ig_profile_recovery.py` | v0.14.1 Instagram 匿名主页诊断与分页完整性（24 个，离线）：HTTP 200 的 field_exception 保留服务端错误、部分 data 不冒充成功、限流与旧格式 require_login 保持兼容、合法空主页、缺失连接与游标循环中断、首屏失败与第二页保文件 / 不完整标记 | 否 |
| `test_v014_release_core.py` / `test_build_environment.py` / `test_bt_local.py` | 发布收口回归（10 / 11 / 6 个，离线）：动态列表进度、失败视频的流统计、真实 `.f数字` 标题和旧删除记录、原生 `.ogstream` 与备用 `.ogtmp` 清理、无 ffmpeg 的单路成品；构建 PATH 隔离及成功 / 失败后的恢复、冻结探针超时 / 异常处理和真实子进程退出码；回环做种端在监听和数据就绪后才提供节点，启动错误和超时清理 | 否 |
| 其他 `test_*.py` | 其它方向新增的用例（下载完整性、updater 加固、错误分类、日期门、gdl 增量、路由域名、抖音服务上限、单实例、托盘恢复、调度器可靠性）见各文件 docstring | 否 |

## GUI 测试的两种模式

1. **子进程脚本**（`tests/gui_scripts/*.py`，由 `test_gui_smoke.py` / `test_gui_features.py` 启动）：
   导入过 QtWebEngine 之后 Qt 在没有事件循环的情况下析构会挂死，所以脚本以 `os._exit(0)` 结束，
   pytest 进程自己不受影响；`conftest.run_gui_script` 传入 `QT_QPA_PLATFORM=offscreen`、独立的
   `APPDATA`/`OG_TEST_HOME`、`PYTHONPATH=项目根`，测试只断言退出码为 0 且 stdout 出现成功标记行。
   脚本也能单独运行调试：

   ```powershell
   $env:PYTHONPATH = (Get-Location)
   python -X utf8 tests\gui_scripts\gui_features.py
   ```

2. **进程内**（`test_gui_tray_filter.py` / `test_settings_unattended.py` / `test_library_dialog.py`）：
   这些模块对同一个 `MainWindow` 做大量细粒度交互并断言实时控件状态，子进程脚本做不到。它们通过
   `tests/qt_helpers.py` 共享 `QApplication` 与 `HardExit` 插件：整个 session 结束、pytest 打印完
   总结之后才 `os._exit`，退出码保留；`pytest_sessionfinish` 里先 `coverage.save()`，所以覆盖率
   数据不会丢。`conftest.py` 本身绝不导入 PySide6，非 GUI 用例仍是纯 Python 进程。

两种模式里都**绝不能弹出模态对话框**（会永远阻塞）：用 `qt_helpers.silence_message_boxes(mw)`
或像 `update_dialog_apply.py` 那样用 QTimer 自动点掉。离屏平台的屏幕只有 800×600，
断言窗口尺寸时要在这个范围内。

新增 GUI 用例：子进程模式在 `tests/gui_scripts/` 加脚本（先 `import _env; _env.setup()`，
结尾 `_env.finish("XXX OK")`），再在 `test_gui_*.py` 里加一行 `run_gui_script("脚本.py", "XXX OK")`；
进程内模式仿照 `test_gui_tray_filter.py` 的 `app` / `win` fixture（`fresh_appdata` + `og_tmp`）。

## 引擎 fixture 的录制与脱敏

`tests/fixtures/<平台>/*.json` 是各平台接口的真实响应（已脱敏），`test_engine_parsers.py` 用 `FakeSession` / `FakeDownloader`
离线回放。目前的布局：

```
tests/fixtures/
  record_fixtures.py          录制 / --rescrub 脚本（下面）
  bilibili/   view.json  card.json  space_archives_page1.json
              opus_feed_page1.json  opus_detail.json  opus_page_state.json（v0.13 图文：列表第 1 页、详情、图文页的 __INITIAL_STATE__）
  weibo/      status_show.json  profile_info.json  imagewall_page1.json  waterfall_page1.json
  douyin/     aweme_detail.json
  threads/    post.json  profile_page.json  profile_page2.json
  instagram/  post.json  user_info.json  timeline_page1.json  profile_page_markers.json
  x/          syndication_tweet.json  fxtwitter_status.json  vxtwitter_status.json
              gdl_messages.json（gallery-dl 消息流）  record_gdl.py（录它的脚本）
  tiktok/     oembed_item.json  gdl_messages.json
  youtube/    formats_jNQXAC9IVRw.json  formats_mN0zPOpADL4.json  listing_jawed.json（v0.14：2026-11-06 匿名录制的格式列表和频道列表第一页，
              链接、n 值和令牌已去掉；不是 record_fixtures.py 录的）
```

`record_fixtures.py` 只抓公开账号的一条内容（NASA、人民日报等），通过引擎自己的客户端
（微博访客 cookie、B站指纹）请求，然后 `scrub()` 删除计数 / 游标 / token / CDN 签名 / 账号简介等易变或
个人字段，每个文件顶部的 `_meta` 记录来源与日期。平台接口改版后重新录制一次即可：

```powershell
$env:PYTHONPATH = (Get-Location)
python -X utf8 tests\fixtures\record_fixtures.py            # 全部平台
python -X utf8 tests\fixtures\record_fixtures.py weibo x    # 只录部分
python -X utf8 tests\fixtures\record_fixtures.py --rescrub  # 离线：扩充 DROP_KEYS 后重新脱敏
```
