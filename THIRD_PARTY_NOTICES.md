# Third-party notices

OmniGrab 本身按 GPL-2.0 分发（见 `LICENSE`）：发行包内捆绑了 GPL-2.0 的 gallery-dl 与 GPL 构建的
ffmpeg，整体作品因此按 GPL 条款分发。下表列出随发行包（`OmniGrab-win64*.zip`）一起分发或在源码中
移植的第三方组件及其许可证；许可证文本见本文件后面各节，或可在下列链接处获得。deno、yt-dlp-ejs、
libtorrent 的 Python 包元数据（`_internal/<package>-<ver>.dist-info/`，deno 与 yt-dlp-ejs 含许可证文件）
也随包提供。

| 组件 | 版本（锁定于 `requirements.lock.txt` / `requirements.native.lock.txt`） | 许可证 | 用途 | 来源 |
|---|---|---|---|---|
| gallery-dl | 1.32.18 | GPL-2.0 | Instagram（Cookie 模式）/ X / TikTok 提取器 | https://github.com/mikf/gallery-dl |
| yt-dlp | 2026.10.26 | Unlicense (public domain) | B站、YouTube 解析、`js_number_to_string`、Cookie 读取 | https://github.com/yt-dlp/yt-dlp |
| yt-dlp-ejs | 0.8.0 | Unlicense AND MIT AND ISC（自身代码 Unlicense；打包的 JS 库见下两行） | YouTube n / sig 解题脚本（`_internal/yt_dlp_ejs/yt/solver/*.min.js`） | https://github.com/yt-dlp/ejs |
| meriyah（打包在 yt-dlp-ejs 的 `lib.min.js` 中） | 6.1.4 | ISC | JavaScript 解析器 | https://github.com/meriyah/meriyah |
| astring（打包在 yt-dlp-ejs 的 `lib.min.js` 中） | 1.9.0 | MIT | JavaScript 代码生成 | https://github.com/davidbonnet/astring |
| deno（`deno` wheel 中的官方二进制） | 2.9.8 | MIT（`deno.exe` 内含 V8 15.0：BSD-3-Clause，TypeScript 6.0.3：Apache-2.0，ICU 77 数据：Unicode-3.0，以及 MIT / Apache-2.0 的 Rust crates） | 运行 YouTube 解题脚本的 JS 运行时（`_internal/deno/deno.exe`，无文件 / 网络权限） | https://deno.com 、https://github.com/denoland/deno |
| libtorrent（libtorrent-rasterbar 的 Python 绑定，一个 `.pyd`） | 2.0.15 | BSD-3-Clause | 磁力 / BT 下载引擎 | https://libtorrent.org 、https://github.com/arvidn/libtorrent |
| Boost（静态链接在 libtorrent 的 `.pyd` 中） | — | BSL-1.0 | libtorrent 的 C++ 基础库（含 Boost.Python） | https://www.boost.org |
| OpenSSL（静态链接在 libtorrent 的 `.pyd` 中） | 3.6.1 | Apache-2.0 | libtorrent 的 HTTPS Tracker、哈希与加密 | https://www.openssl.org |
| Mihomo（Clash.Meta，OmniGrab 自建干净源码重建 v1.19.34-omnigrab；`_internal/assets/native/mihomo/mihomo-windows-amd64-compatible.exe`） | v1.19.34-omnigrab | GPL-3.0（内置 119 个模块来源混合 GPL/LGPL/MPL/Apache/MIT/BSD/ISC；完整声明见 `NOTICE` 与 `_internal/licenses/NOTICE`） | 资源搜索的代理内核 | https://github.com/MetaCubeX/mihomo |
| PySide6 / shiboken6 (Qt 6) | 6.12.0 | LGPL-3.0（Qt 的 LGPL 模块；QtWebEngine 含 Chromium，BSD 等） | GUI、内置登录浏览器（完整版） | https://www.qt.io/qt-for-python |
| imageio-ffmpeg | 0.7.0 | BSD-2-Clause（Python 包） | 定位随包的 ffmpeg 可执行文件 | https://github.com/imageio/imageio-ffmpeg |
| ffmpeg（imageio-ffmpeg 内置二进制，7.1） | 7.1 | GPL-2.0 或更高（该静态构建启用了 GPL 组件；ffmpeg 本体 LGPL-2.1+） | 合并 DASH 音视频 | https://ffmpeg.org/legal.html |
| requests（含 urllib3、certifi、charset-normalizer、idna） | 2.34.2 | Apache-2.0（urllib3/idna: MIT/BSD；certifi: MPL-2.0） | HTTP 客户端 | https://github.com/psf/requests |
| f2 — `a_bogus` 签名算法移植（`omnigrab/engines/dy_abogus.py`） | — | Apache-2.0 | 抖音接口签名 | https://github.com/Johnserf-Seed/f2 |
| PyInstaller（仅构建时） | 6.22.3 | GPL-2.0 with bootloader exception | 打包 | https://pyinstaller.org |
| Python 3.12 运行时（含 `_ssl` / `_hashlib` 用的 OpenSSL 3.0 DLL） | 3.12 | PSF License（OpenSSL：Apache-2.0） | 解释器 | https://www.python.org |

v0.14 起发行包不再夹带 Git for Windows 的 OpenSSL（以前 PyInstaller 从 PATH 为 QtNetwork 收进
`libssl-3-x64.dll` / `libcrypto-3-x64.dll`；OmniGrab 的 Qt 不用 TLS）。

## Apache-2.0 组件的声明（f2 / requests / OpenSSL / TypeScript）

依 Apache License 2.0 第 4 条，分发时须附带许可证副本并保留 NOTICE：

```
Copyright (c) Johnserf-Seed (f2 project) — a_bogus algorithm, ported to omnigrab/engines/dy_abogus.py
Copyright 2019 Kenneth Reitz — requests
Copyright The OpenSSL Project Authors — OpenSSL 3.6.1 (linked into the libtorrent .pyd) and OpenSSL 3.0
(the Python runtime's libssl-3.dll / libcrypto-3.dll)
Copyright (c) Microsoft Corporation — TypeScript 6.0.3 (embedded in deno.exe)

Licensed under the Apache License, Version 2.0 (the "License"); you may not use this file except in
compliance with the License. You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software distributed under the License is
distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or
implied. See the License for the specific language governing permissions and limitations under the
License.
```

`dy_abogus.py` 对 f2 原始实现的修改：改写为无依赖的纯 Python 模块、补充类型注解与中文注释、移除与
OmniGrab 无关的部分；修改内容按本仓库的 GPL-2.0 分发，原始部分仍受 Apache-2.0 约束。

## v0.14 的原生组件：MIT / ISC / BSD / BSL / Unicode 许可证文本

**deno**（MIT，`deno` wheel 的 `LICENSE`）：

```
Copyright 2018-2025 the Deno authors

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

`deno.exe` 里还编译进了这些组件（`deno --version` 报告 `v8 15.0.245.2-rusty` / `typescript 6.0.3`，二进制里带有 ICU 的
`icudt77l` 数据）：TypeScript 的声明见上面 Apache-2.0 一节；deno 静态链接的其他 Rust crate 以 MIT / Apache-2.0 等许可分发，
各自的许可证全文见 deno 源码仓库（上表链接）里对应 crate 的许可证文件。

V8（BSD-3-Clause；V8 的 `LICENSE` 还列出它收入的几个外部维护的库，各自的 BSD / Apache 许可证见 V8 源码仓库）：

```
Copyright 2014, the V8 project authors. All rights reserved.

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the
following conditions are met:

    * Redistributions of source code must retain the above copyright notice, this list of conditions and the
      following disclaimer.
    * Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the
      following disclaimer in the documentation and/or other materials provided with the distribution.
    * Neither the name of Google Inc. nor the names of its contributors may be used to endorse or promote products
      derived from this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES,
INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY,
WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF
THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

ICU 数据（Unicode License V3；ICU 的 `LICENSE` 里还有其数据所含第三方内容——如分词词典——的许可证，见 ICU 源码仓库）：

```
UNICODE LICENSE V3

COPYRIGHT AND PERMISSION NOTICE

Copyright © 2016-2025 Unicode, Inc.

NOTICE TO USER: Carefully read the following legal agreement. BY DOWNLOADING, INSTALLING, COPYING OR OTHERWISE USING
DATA FILES, AND/OR SOFTWARE, YOU UNEQUIVOCALLY ACCEPT, AND AGREE TO BE BOUND BY, ALL OF THE TERMS AND CONDITIONS OF
THIS AGREEMENT. IF YOU DO NOT AGREE, DO NOT DOWNLOAD, INSTALL, COPY, DISTRIBUTE OR USE THE DATA FILES OR SOFTWARE.

Permission is hereby granted, free of charge, to any person obtaining a copy of data files and any associated
documentation (the "Data Files") or software and any associated documentation (the "Software") to deal in the Data
Files or Software without restriction, including without limitation the rights to use, copy, modify, merge, publish,
distribute, and/or sell copies of the Data Files or Software, and to permit persons to whom the Data Files or Software
are furnished to do so, provided that either (a) this copyright and permission notice appear with all copies of the
Data Files or Software, or (b) this copyright and permission notice appear in associated Documentation.

THE DATA FILES AND SOFTWARE ARE PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT
LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT OF THIRD PARTY
RIGHTS.

IN NO EVENT SHALL THE COPYRIGHT HOLDER OR HOLDERS INCLUDED IN THIS NOTICE BE LIABLE FOR ANY CLAIM, OR ANY SPECIAL
INDIRECT OR CONSEQUENTIAL DAMAGES, OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF
THE DATA FILES OR SOFTWARE.

Except as contained in this notice, the name of a copyright holder shall not be used in advertising or otherwise to
promote the sale, use or other dealings in these Data Files or Software without prior written authorization of the
copyright holder.
```

**yt-dlp-ejs** 自身按 Unlicense 进入公有领域（wheel 的 `LICENSE`）；它的 `lib.min.js` 打包了下面两个库，
二者的许可证文本也写在该文件开头：

meriyah 6.1.4（ISC）：

```
Copyright (c) 2019 and later, KFlash and others.

Permission to use, copy, modify, and/or distribute this software for any purpose with or without fee is hereby
granted, provided that the above copyright notice and this permission notice appear in all copies.

THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES WITH REGARD TO THIS SOFTWARE INCLUDING ALL
IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR ANY SPECIAL, DIRECT,
INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF OR IN CONNECTION WITH THE USE OR PERFORMANCE OF
THIS SOFTWARE.
```

astring 1.9.0（MIT）：

```
Copyright (c) 2015, David Bonnet <david@bonnet.cc>

Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated
documentation files (the "Software"), to deal in the Software without restriction, including without limitation the
rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit
persons to whom the Software is furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all copies or substantial portions of the
Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR
COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

**libtorrent**（BSD-3-Clause；PyPI 上的 wheel 不带许可证文件，版权行以上游仓库的 `LICENSE` 为准）：

```
Copyright (c) Arvid Norberg and the libtorrent contributors
All rights reserved.

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the
following conditions are met:

    * Redistributions of source code must retain the above copyright notice, this list of conditions and the
      following disclaimer.
    * Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the
      following disclaimer in the documentation and/or other materials provided with the distribution.
    * Neither the name of the author nor the names of its contributors may be used to endorse or promote products
      derived from this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES,
INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT OWNER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL,
SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY,
WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF
THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
```

**Boost**（Boost Software License 1.0，静态链接在 libtorrent 的 `.pyd` 中）：

```
Boost Software License - Version 1.0 - August 17th, 2003

Permission is hereby granted, free of charge, to any person or organization obtaining a copy of the software and
accompanying documentation covered by this license (the "Software") to use, reproduce, display, distribute, execute,
and transmit the Software, and to prepare derivative works of the Software, and to permit third-parties to whom the
Software is furnished to do so, all subject to the following:

The copyright notices in the Software and this entire statement, including the above license grant, this restriction
and the following disclaimer, must be included in all copies of the Software, in whole or in part, and all derivative
works of the Software, unless such copies or derivative works are solely in the form of machine-executable object code
generated by a source language processor.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE
WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE, TITLE AND NON-INFRINGEMENT. IN NO EVENT SHALL THE
COPYRIGHT HOLDERS OR ANYONE DISTRIBUTING THE SOFTWARE BE LIABLE FOR ANY DAMAGES OR OTHER LIABILITY, WHETHER IN CONTRACT,
TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

## LGPL（PySide6 / Qt）

Qt 以 LGPL-3.0 分发并以动态库形式（`_internal/PySide6/Qt6*.dll`）随发行包提供，用户可自行替换这些库；
Qt 源码见 https://code.qt.io 。QtWebEngine 内含 Chromium 及其第三方组件，各自许可证见随包
`_internal/PySide6/resources/` 与 Qt 的 `LICENSES/` 目录。

## 源码获取

OmniGrab 的完整源码（含本文件、`LICENSE`、构建脚本 `build.ps1` 与 `OmniGrab.spec`）与发行包一同
提供；gallery-dl、yt-dlp、yt-dlp-ejs、deno、libtorrent、ffmpeg 等组件的源码可在上表链接处获得，对应版本见
`requirements.lock.txt` 与 `requirements.native.lock.txt`。
