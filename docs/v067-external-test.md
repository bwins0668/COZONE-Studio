# COZONE v0.67.0 便携版使用与测试说明

使用 Windows 64 位电脑，将整个 `COZONE-win64-v0.67.0.zip` 解压到一个可写的目录。进入解压后的 `COZONE` 文件夹：

- **日常使用**：直接双击 `COZONE.exe` 启动（默认直达「COZONE 影院」主界面，无需安装 Python）。
- **隔离外测模式**：双击 `Start-COZONE-Test.cmd`，使用独立的测试配置、下载目录与记录，不会影响日常配置。

文件夹中的 `COZONE.exe`、`_internal` 与 `Start-COZONE-Test.cmd` 需保持在同一目录内。

在 PowerShell 中核对 ZIP 完整性（应与 `SHA256SUMS.txt` 完全一致）：

```powershell
Get-FileHash -LiteralPath .\COZONE-win64-v0.67.0.zip -Algorithm SHA256
```

## 核心体验清单

1. **COZONE 影院（默认主界面 · `Ctrl+Shift+1`）**：启动即进入免登录在线影院海报墙，支持多源聚合搜索、断点续播、倍速/画面比例/片头片尾跳过、画中画与无缝全屏播控。
2. **COZONE 采集（`Ctrl+Shift+2`）**：左上角品牌下拉可随时切换至全平台视频/图集/网盘/磁力采集、发现中心、网页嗅探、传输中心与作品库。
3. **无损退出**：直接关闭窗口或从系统托盘点击「退出 COZONE」，所有观看进度与任务状态自动落盘保存，退出零报错。
