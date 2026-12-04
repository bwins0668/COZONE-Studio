# v0.18 媒体删除数据库损坏：原生 stderr 句柄诊断

## 原始证据与边界

- 第 3 轮 functional 的 `tests/test_viewer.py::test_inapp_player_lets_go_of_the_file_before_a_delete` 已解码至少两帧；Delete 后后台操作返回 `DatabaseError: database disk image is malformed`。后台只保存异常字符串，现有 JSONL 不能恢复具体 SQL 栈。
- 原临时数据库为 `C:/Users/lvgua/AppData/Local/Temp/og/pytest_gw9_zw6xkqrs/media.db`，86016 字节；只读检查前后 SHA256 均为 `bfaa6e3354b17c8b787d117e3dc9dec99c471f5bc0aca47ddcd9d8567068e283`。
- root 已完整保存在 `C:/Users/lvgua/AppData/Local/Temp/og/v018-media-corruption-evidence/media-functional3-gw9-bfaa6e3354b1.db`。
- `items`、`files` 可正常读取；第 18 页是 `items_fts_data` 根页，偏移 69632 开始的 751 字节被当前 `20240106_V1_1.mp4` 的 FFmpeg 元数据日志覆盖，含同一个临时文件路径、Duration、h264/AAC 流信息。`PRAGMA integrity_check` 本身即抛 malformed。这是实际文件页被外部日志覆盖，不是仅 FTS 内容未同步。
- 原数据库没有被修复、重建、写入或删除。此次没有调整产品 SQLite/FTS/播放器行为，也没有删除、重试或放宽原失败断言。

## A/B/C/D 保持原断言的对照

全部使用测试 venv、`-X utf8 -q -p no:cacheprovider -n 0`，无真实平台网络。证据目录统一为 `C:/Users/lvgua/AppData/Local/Temp/og/v018-media-diagnostic/`。

| 组 | 原始测试序列 | 无 evidence 插件 | 开启 evidence 插件 |
| --- | --- | --- | --- |
| A，默认 fd | 原失败单例 | 1 passed / 1.89s | 1 passed / 1.88s |
| B，默认 fd | 前三个 in-app 播放器测试 → 删除测试 | 4 passed / 4.91s | 4 passed / 4.94s |
| C，默认 fd | `test_viewer.py` 原序完整模块 | 23 passed / 22.62s | 23 passed / 21.46s |
| D，sys | 与 B 相同 | 4 passed / 4.95s | 4 passed / 4.96s |
| D，sys | 与 C 相同 | 23 passed / 20.97s | 23 passed / 20.85s |

原始结果保存在 `baseline.jsonl`、`capture_sys.jsonl` 及各组 stdout/stderr 日志。有插件组同时保留独立 JSONL/trace。以上 110 次原测试通过，说明短序列未重现原整轮的句柄分配条件；不能凭重跑通过称原失败为 flaky，也不能把 sys 通过单独当成因果证明。增加 evidence 的两个文件句柄可能改变分配顺序，但本矩阵没有证据证明该插件是必要条件。

## 同一个 FFmpeg DLL 的因果阳性与阴性

- 本机使用 `PySide6/avutil-61.dll`，SHA256 `2538cdbed7a6d2c8d1219bf1a79412e6bf657d16ce5759b62df3182813f4e4dc`。PE import 表只有 USER32/bcrypt/KERNEL32，无动态 CRT import；此 DLL 有独立的静态 CRT stdio 状态。
- 阳性原始脚本：`forced/native_handle_probe.py`。先把 OS stderr 设为隔离 capture HANDLE 184，加载该 DLL 并调用真正的 `av_log`；恢复当前 OS stderr 204，关闭旧 184；保持中间分配，8 次打开隔离的真实 SQLite 文件后 Windows 复用 184。第二次 `av_log` 仍写旧 184，将 SQLite 头覆盖为 `AFTER_CAPTURE_RELEASE_NATIVE_LOG`，数据库 SHA 改变并报 `DatabaseError: file is not a database`。
- 阴性原始脚本：`stable/native_handle_probe.py`。其余调用相同，仅保留旧 capture HANDLE。第二条日志仍进 capture 文件，SQLite SHA 不变，`integrity_check=ok`。
- 两组均已恢复 OS stderr；原始 stdout JSON 与坏/好数据库分别在 `forced/`、`stable/`。未复用成功的首次探索结果也保存在顶层，未以其冒充阳性。
- 这直接证明所安装 DLL 缓存旧原生 stderr HANDLE，关闭后复用会污染新文件；与原始库中出现 FFmpeg 日志、pytest 的 Windows `FDCapture` 使用 `dup2` 关闭底层 HANDLE 相吻合。原整轮没有 HANDLE trace，故不能声称逐指令复原了那一轮的具体句柄值。

## 真实 GUI 的 OS 句柄及数据库快照

- scratch `media_handle_plugin.py` 记录 `GetStdHandle`，并使用 `NtQueryInformationProcess(ProcessHandleInformation)` 枚举本进程真正的 `media.db` HANDLE。诊断插件自己会改变句柄分配，所以单独记录，不混同未插桩组。
- `instrumented.py` 跑 B × fd/sys × evidence 有/无：16 passed。四组均保留四个独立媒体数据库及必要 WAL/SHM，逐个只读完整性检查通过；重复检查共有 40 条 `preserved_database` 记录。
- sys 无 evidence 时 stdout 全程 192、stderr 全程 196；有 evidence 时分别全程 184、188。fd 两组 stdout/stderr 随测试阶段多次变化，详见 `handles-*/handles.jsonl`。这验证 sys 确实保持原生输出句柄稳定，并非仅通过率对照。
- 全部脚本、日志、DB 和原始结果的 SHA256 清单在 `manifest.json`；首次完成时共 114 个文件。原生输出仍保存在外层子进程 stderr 日志。

## 最小正式回归与捕获影响

- 新增 `tests/test_native_media_stdio.py` 与 `tests/tools/native_media_stdio.py`。主 pytest 不加载 FFmpeg；两种模式各启独立子进程，只操作自己的 `og_tmp` 新文件。释放旧句柄的阳性必须证明实际复用、日志覆盖、SHA 改变及 SQLite 报错；保留句柄的阴性必须证明日志仍入 capture、SHA 不变及 integrity=ok。Windows 句柄查找有 4096 次边界和 30 秒子进程时限。
- 正式回归 `--capture=sys`：1 passed / 1.05s；显式 `--capture=fd`：1 passed / 0.90s。此测试的 fd 生命周期实验只在子进程发生，不把缓存 DLL 留在主 pytest。新两文件 Ruff 通过。
- 既有 Python 捕获/探测/自检用例 `test_native_probe.py`、`test_selfcheck.py`、`test_soak_checks.py` 在 sys 下：89 passed / 11.25s，验证已有 `capsys` 的实际使用仍通过。
- `rg` 全库核对：现有 `capfd`、`capfdbinary`、`FDCapture`、`capturemanager`、显式 `--capture=fd` 用例清单为空。已有 `capsys` 分布在 `test_behaviour_diff.py`、`test_native_probe.py`、`test_selfcheck.py`、`test_soak_checks.py`；均检查 Python 流，sys 全局捕获不改变其局部断言。
- pytest 的显式 `capfd` 仍可覆盖全局 sys 并自行切换 fd；如未来加入，必须在独立进程执行，或保证未加载有缓存原生 stdio 的媒体 DLL，不能认为 sys 全局默认会自动保护局部 capfd。
- root 拥有 pytest.ini/conftest 捕获策略，拟默认 `--capture=sys`，外层保留原生日志，显式 fd 只供独立因果子进程。G1 没有修改 conftest。
- 范围限制：真实桌面程序没有 pytest 每阶段 fd 捕获切换；此证据不证明真实用户库会因正常播放损坏，也不证明所有可能的外部 stderr 重定向都安全。无需因此改变用户数据库或引入静默恢复。
