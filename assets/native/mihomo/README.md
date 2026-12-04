# Mihomo v1.19.34 native runtime and source materials

## Runtime identity and evidence scope

The runtime selected for OmniGrab is the clean-source rebuild below, produced from tag `v1.19.34`, commit `0455d0d28c4526937380505153e65a843d8612e8`, using official Go `go1.26.11` for Windows amd64:

| Item | Value |
| --- | --- |
| Runtime path | `assets/native/mihomo/mihomo-windows-amd64-compatible.exe` |
| Version | `v1.19.34-omnigrab` |
| Size | 61,025,792 bytes |
| SHA-256 | `8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905` |
| Root source archive SHA-256 | `e3284a44f1052f1c454c90d418faa244516c2470bf232b455ea18fc4f5fa6028` |

Paths here are relative to the source tree or extracted materials as indicated. In a PyInstaller portable build, collected data files can be under `_internal/` with the same relative asset paths. `distribution.json` records the selected runtime and current functional/distribution checks. Consult actual results before claiming readiness; assembling source and notice files alone does not establish readiness.

`manifest.json` describes the separate official upstream release: 61,192,704 bytes, SHA-256 `5a0231811a80b27477ebdee15684b41946d01afbd2114534e9a4b256125ca147`. That executable is a reference, not the bundled runtime. Its static build information reports revision `0455d0d28c4526937380505153e65a843d8612e8`, Go `go1.26.11`, `with_gvisor`, and `vcs.modified=true`. The dirty changes and exact original compiler inputs remain unknown. The clean rebuild is a distinct executable and does not establish what those changes were.

`selfbuild-lock.json` and locks/evidence inside the source companion preserve the original clean-build observation. It found zero changes in 1,050 root source files after building, and the self-built executable's 119 module/replacement identities and `h1` sums matched the recorded official build information and dependency lock. These are historical observations, not claims that this documentation update repeated the build, repeated runtime checks, or reproduced the executable byte for byte. Earlier `functional_ready=false` and `distribution_ready=false` values describe the stage when those immutable materials were created; later checks belong in separate current evidence.

## Required source companion

Every distribution of a portable ZIP containing this runtime must be accompanied by the following unchanged file. A single companion can accompany both full and lite ZIPs; avoid redundant embedded copies inside both portable ZIPs and another outer bundle.

| Item | Value |
| --- | --- |
| Stable filename | `OmniGrab-native-sources-v0.26.0.zip` |
| Size | 336,198,773 bytes |
| SHA-256 | `f2a433590bb6581308c137d31cda2cac599bde8dd5c530701da2ff9c07c64f8b` |
| Archive members | 648: `MANIFEST.json` plus 647 payload files |
| Module sources | 119 source ZIPs |
| Local proxy | 357 exact `.zip`, `.mod` and `.info` files |
| Notice copies | 159, with original module/path/hash mapping |

The companion contains:

- `root/mihomo-v1.19.34.tar.gz`, the clean root source archive;
- `toolchain/go1.26.11.src.tar.gz`, the official Go compiler source archive;
- `modules/000/source.zip` through `modules/118/source.zip`, the verified module sources;
- `go-proxy/`, the Go-escaped module paths and complete cached proxy metadata;
- `notices/`, `notices/notice-index.json`, and original notices still inside module ZIPs;
- `locks/`, `evidence/go-build-evidence.json`, `root/source-before-after.json`, and `build/` with the recorded inputs and observations.

The 647 payload sizes and SHA-256 values were checked against `MANIFEST.json`; all 159 extracted notice copies were checked against their original files inside the corresponding module ZIPs. The outer hash identifies these exact materials. Keep the archive unchanged so its manifest, original EOL bytes and provenance remain auditable. Local acquisition paths in historical evidence are observations only, not required installation locations.

## Offline rebuild with separately supplied Go compiler

The companion includes **Go source**, not the compiled Windows toolchain archive used for the observed build. Before going offline, obtain official `go1.26.11.windows-amd64.zip` from <https://go.dev/dl/go1.26.11.windows-amd64.zip> and verify SHA-256 `71ae086f0137e665f855a811cc119152b6a783e0bbc1b906e709f46d80141eb0`. The included Go source archive has SHA-256 `d44101b0ff27ed2a4c75ad46c17b9c74359209e2eb2ca7c9df6cb4fdb68e1969`. Supplying a prebuilt compiler is necessary for this procedure; building Go from source is outside the recorded procedure.

1. Verify the companion size and SHA-256 above before extraction. Verify extracted payloads against its `MANIFEST.json`. Read `locks/selfbuild-lock.json`, `locks/dependency-lock.json` and `build/BUILD-INSTRUCTIONS.txt` as the authoritative recorded inputs. The original dependency-lock bytes have SHA-256 `af3c4dc0b7bfcf8e41cee0704039e71f1219afef65983834112124557d233479`.
2. Extract the companion into `source-materials`, the verified official Windows toolchain into `toolchain` (containing `go/bin/go.exe`), and the verified root tar archive into `root-source` (containing `mihomo-1.19.34/go.mod`). Preserve all sources without edits. Use a fresh working directory for this rebuild.
3. Point `GOPROXY` only at included `go-proxy/`. Use new private `GOCACHE`, `GOMODCACHE` and `GOPATH` directories, with no inherited alternate proxy or module settings. Retain `-mod=readonly`, `-buildvcs=false`, `with_gvisor`, `-trimpath`, target settings and complete linker arguments below. Do not run `go generate` or repository build scripts.
4. Run only the verified compiler's build command from the extracted root source directory. Record the resulting binary hash, toolchain identity, source hashes, module evidence and validation as a new observation. A successful build does not by itself demonstrate identical bytes or functional equivalence.

This PowerShell example makes the relative directory layout explicit. It is documentation, not a newly validated rebuild script. Start from the directory containing `source-materials`, `toolchain` and `root-source`:

```powershell
$materials = (Resolve-Path -LiteralPath '.\source-materials').Path
$goExe = (Resolve-Path -LiteralPath '.\toolchain\go\bin\go.exe').Path
$rootSource = (Resolve-Path -LiteralPath '.\root-source\mihomo-1.19.34').Path
$proxyDir = (Resolve-Path -LiteralPath (Join-Path $materials 'go-proxy')).Path
$private = Join-Path (Get-Location).Path 'private-build'
if (Test-Path -LiteralPath $private) { throw 'Use a fresh private-build directory.' }
New-Item -ItemType Directory -Path $private | Out-Null

$env:CGO_ENABLED = '0'
$env:GOOS = 'windows'
$env:GOARCH = 'amd64'
$env:GOAMD64 = 'v1'
$env:GOTOOLCHAIN = 'local'
$env:GOENV = 'off'
$env:GOWORK = 'off'
$env:GOSUMDB = 'off'
$env:GOFLAGS = ''
$env:GOPRIVATE = ''
$env:GONOPROXY = ''
$env:GONOSUMDB = ''
$env:GOPROXY = ([System.Uri]::new($proxyDir + [IO.Path]::DirectorySeparatorChar)).AbsoluteUri
$env:GOCACHE = Join-Path $private 'gocache'
$env:GOMODCACHE = Join-Path $private 'gomodcache'
$env:GOPATH = Join-Path $private 'gopath'
$output = Join-Path $private 'mihomo-selfbuilt.exe'
$linkArgs = '-extldflags --static -X github.com/metacubex/mihomo/constant.Version=v1.19.34-omnigrab -X github.com/metacubex/mihomo/constant.BuildTime=source-rebuild -w -s -buildid='

Push-Location -LiteralPath $rootSource
try {
    & $goExe build -mod=readonly -buildvcs=false -tags with_gvisor -trimpath -ldflags $linkArgs -o $output .
    if ($LASTEXITCODE -ne 0) { throw "Go build failed: $LASTEXITCODE" }
} finally {
    Pop-Location
}
Get-FileHash -LiteralPath $output -Algorithm SHA256
```

The file-only proxy has no network fallback. Do not run `build/observed-prepare-go-proxy.py` for offline reconstruction: it documents historical network acquisition of proxy metadata, already present in `go-proxy/`. `build/observed-unpack-build.py` records a historical acquisition layout rather than a portable entry point. Original `build/rebuild-template.cmd` is retained unchanged as an **untested convenience**; the actual original command and environment are in `locks/selfbuild-lock.json`. The example above has not been executed as part of this documentation work, and no byte-identical rebuild is asserted.

## Licenses and retained notices

Mihomo is distributed by its authors under GPL version 3. The complete text is in `GPL-3.0-LICENSE` and the root source archive. `THIRD-PARTY-NOTICES.txt` assembles all 159 identified module notice copies, and `notice-index.json` maps each copy to its original path, module version and SHA-256. Preserve these convenient copies and original module archives in the companion. The dependency set has mixed terms, including GPL, LGPL, MPL, Apache, MIT, BSD and ISC; the notice index is an inventory, not a finding that every applicable obligation has been discharged. Component notices remain authoritative for their respective files.

`github.com/rasky/go-lzo@v0.0.0-20200203143853-96a758eda86e` is preserved unchanged in `modules/088/source.zip`. Its `LICENSE.gpl` contains GPL version 2, and its [pinned README](https://raw.githubusercontent.com/rasky/go-lzo/96a758eda86e/README.md) describes a direct port under GPLv2. The [original LZO author's official page](https://www.oberhumer.com/opensource/lzo/) describes LZO as GPL v2+. Preserve that source history alongside the original README and license. The generic GPL license appendix does not itself settle a project-specific later-version permission; the filename alone does not establish GPLv2-only status. This records provenance without issuing a legal compatibility certification or changing upstream licenses.

## Vendor bytes and Git line endings

The Python vendor inventory at `omnigrab/_vendor/SOURCES.json` pins the original SHA-256 values for 21 files from PyYAML 6.0.2 and Project Nayuki's QR Code generator. Original bytes include CRLF in `_vendor/__init__.py` (one line) and `Nayuki-LICENSE` (23 lines); remaining inventory files retain their original LF bytes. Preserve source headers, both license files and the inventory. Narrow `-text` entries in `.gitattributes` protect these vendor bytes and pinned native dependency-lock/notice/index data from Git conversion; ordinary project text retains the repository's normal policy. Do not trim upstream whitespace or normalize EOL to make repository checks pass; checkout conversion is not a new upstream source identity.
