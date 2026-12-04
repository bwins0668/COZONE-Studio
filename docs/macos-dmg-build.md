# COZONE macOS 原生架构与 `.dmg` 构建指南

本文说明 COZONE v1.0.0 在 macOS（Apple Silicon `arm64` 与 Intel `x86_64`，最低支持 `macOS 12.0`）下的系统集成架构、GitHub Actions 云端 `.dmg` 构建流程、本地打包命令，以及未公证临时签名包首次启动时的 Gatekeeper 放行方法。

---

## 一、macOS 原生系统集成架构

1. **登录钥匙串凭据加密（Keychain + 认证加密）**
   - 在 `darwin` 平台下，应用通过系统内置 `/usr/bin/security` 将 256 位随机主密钥存入当前用户的登录钥匙串（服务名 `com.cozone.secrets.v1`），并结合 Python 标准库 `HMAC-SHA256` 认证加密保护代理口令与站点登录凭据（凭据密文默认位于 `~/Library/Application Support/COZONE/db-module/`）。
   - 若钥匙串访问失败或密文校验不通过，模块直接抛出异常拒绝读写，绝不降级为明文落盘；敏感文件与目录强制设置 `0600` / `0700` 权限并拒绝符号链接。

2. **安全废纸篓回收与 Finder 文件定位（`~/.Trash` 与 `open -R`）**
   - 删除本地已下载文件时，统一移入当前用户废纸篓 `~/.Trash`：遇到同名文件自动追加时间戳后缀避免覆盖已有废纸篓条目，跨卷移动前预先核验剩余磁盘空间，绝不调用直接物理删除兜底。
   - 在作品库或传输列表中查看文件位置时，调用系统 `/usr/bin/open -R` 在 Finder 中打开对应目录并选中目标文件。

3. **登录自启管理（`LaunchAgents`）**
   - 开启开机自启时，通过标准库 `plistlib` 生成并管理用户级启动项 `~/Library/LaunchAgents/com.cozone.app.plist`（携带 `--tray` 参数启动；当 `.app` 移动位置时自动刷新路径，关闭开关时移除该 plist 文件；`--test-profile` 外测隔离模式下不读写实际 `LaunchAgents`）。

4. **标准目录规范、原生窗口与双架构 `.dmg` 更新**
   - **配置与数据目录**：默认使用 `~/Library/Application Support/COZONE`，缓存目录使用 `~/Library/Caches/COZONE`（支持缓存扫描清理与 SQLite WAL 整理；Windows 专用的 LZX 压缩在 macOS 下自动标注不适用），默认下载目录为 `~/Downloads/COZONE`。若运行环境显式指定了 `APPDATA` 或 `LOCALAPPDATA`（如自动化测试隔离环境），则优先遵循环境变量覆盖。
   - **原生界面与媒体键适配**：启用 macOS 原生窗口框架与左上角红黄绿窗口按钮（自动隐藏 Windows 右上角自绘窗控区），字体栈优先匹配 `.AppleSystemUIFont` / `SF Pro Text` / `PingFang SC` 与 `SF Mono` / `Menlo`，界面快捷键徽标自动转为 `⌘` / `⌥` / `⇧`，支持点击 Dock 图标恢复隐藏主窗及响应系统硬件媒体键。
   - **双架构磁盘映像（`arm64` 与 `x86_64`）**：同时构建 Apple Silicon（`COZONE-macos-arm64-v1.0.0.dmg` / `COZONE-macos-arm64-lite-v1.0.0.dmg`）与 Intel（`COZONE-macos-x86_64-v1.0.0.dmg` / `COZONE-macos-x86_64-lite-v1.0.0.dmg`）压缩只读 UDZO `.dmg` 镜像，内置更新模块按当前机器架构自动选择对应 `.dmg` 资产并核验 `SHA256SUMS`。

---

## 二、GitHub Actions 云端三步构建 `.dmg`（无需本地 Mac）

仓库内置 `.github/workflows/build-macos-dmg.yml` 工作流，可利用 GitHub Actions 提供的免费 macOS Runner 并行构建 `arm64`（`macos-14`）与 `x86_64`（`macos-15-intel`）双架构完整版及精简版 `.dmg`：

1. **推送源码至 GitHub 仓库**
   将包含 `.github/workflows/build-macos-dmg.yml`、`COZONE-macos.spec`、`scripts/build_macos.sh`、`tools/make_icns.py` 与 `requirements.macos.native.txt` 的代码推送至 GitHub 仓库分支（或推送 `v*` 标签自动触发）。
2. **启动云端构建工作流**
   在 GitHub 仓库页面打开 **Actions → Build macOS DMG (arm64 & x86_64)**，点击 **Run workflow** 选择目标分支并确认运行。工作流会自动配置 Python 3.12、安装锁定依赖、生成 `.icns` 图标、构建完整版与精简版 `.app`、执行 `--selfcheck` 与隐私扫描门禁，并封装 `.dmg` 镜像。
3. **下载 `.dmg` 产物与校验清单**
   待 `arm64` 与 `x86_64` 矩阵任务全部通过后，在该次运行页面底部的 **Artifacts** 区域下载 `COZONE-macos-arm64-v*.dmg`、`COZONE-macos-arm64-lite-v*.dmg`、`COZONE-macos-x86_64-v*.dmg`、`COZONE-macos-x86_64-lite-v*.dmg` 以及对应的 `SHA256SUMS-macos-*.txt`。

---

## 三、本地 macOS 环境构建命令

在已安装 Python 3.12 与 Xcode Command Line Tools（提供 `codesign` 和 `hdiutil`）的 Mac 终端中，进入仓库根目录执行：

```bash
# 默认依次构建当前架构的完整版（COZONE.app）与精简版（COZONE-Lite.app）DMG
bash scripts/build_macos.sh

# 按需单独构建完整版或精简版，或显式指定目标架构（arm64 | x86_64）
bash scripts/build_macos.sh --full --arch arm64
bash scripts/build_macos.sh --lite --arch x86_64
```

脚本执行流程说明：
- 创建独立构建虚拟环境并安装 `requirements.lock.txt` 与 `requirements.macos.native.txt`；
- 调用 `tools/make_icns.py` 从 `assets/cozone.png` 生成多尺寸标准 `.icns` 图标；
- 通过 `PyInstaller` 与 `COZONE-macos.spec` 构建 `COZONE.app`（`OG_LITE=1` 时构建不含 `QtWebEngine` 与 `libtorrent` 的 `COZONE-Lite.app`），附带发行说明与许可文件；
- 执行深度临时签名（`codesign --force --deep --sign -`），在隔离环境变量下运行 `COZONE.app/Contents/MacOS/COZONE --selfcheck` 与 `--native-probe js` 自检；
- 组装含 `/Applications` 软链接的暂存目录，通过 `hdiutil create -format UDZO` 生成只读压缩 `.dmg`，运行 `tools/privacy_gate.py` 校验零隐私命中并输出小写 `SHA256SUMS-macos-<arch>.txt`（请保持 `scripts/build_macos.sh` 为 LF `\n` 换行符）。

---

## 四、Apple Silicon 首次打开与 Gatekeeper 放行说明

当未配置付费 Apple Developer ID 开发者证书及 Apple Notarization 公证时，云端工作流与本地构建默认采用临时自签名（ad-hoc signature，`codesign --sign -`）。macOS（特别是 Apple Silicon 机型）会对浏览器或网络工具下载的未公证 `.dmg` 附加 `com.apple.quarantine` 隔离扩展属性，首次双击应用时可能提示「已损坏，无法打开」或「无法验证开发者」。

按以下步骤即可完成首次放行：

1. 双击挂载 `.dmg` 镜像，将 `COZONE.app`（精简版为 `COZONE-Lite.app`）拖入 `/Applications`（应用程序）文件夹。
2. 打开「终端（Terminal）」，执行以下命令移除隔离扩展属性：
   ```bash
   xattr -cr /Applications/COZONE.app
   ```
   若安装的是精简版，执行：
   ```bash
   xattr -cr /Applications/COZONE-Lite.app
   ```
3. 完成后即可从「应用程序」或聚焦搜索正常启动，后续运行无需再次执行该命令（也可在「系统设置 → 隐私与安全性」页面底部点击「仍要打开」放行）。若后续接入付费 Apple Developer ID Application 证书与 `xcrun notarytool` 公证，分发包可直接双击启动而无需手动清除隔离属性。
