"""GitHub Releases（github.com）发行版二进制安装包自动选架构与仓库归档直下引擎。"""
from __future__ import annotations

import json
import platform
import re
from urllib.parse import quote, urlsplit

from ..core.errors import PermanentError, RateLimitedError
from .web_content import ContentEngineBase, ContentMediaItem, ContentPageResult

_REPO_RE = re.compile(r"^/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/releases(?:/tag/([^/]+)|/(latest))?|/archive/.*)?")


def pick_release_assets(assets: list[dict], arch_pref: str = "") -> list[dict]:
    """Select release assets matching ``arch_pref`` (e.g. 'win64', 'linux', 'mac') when provided; else keep all non-sig assets."""
    clean = [
        a for a in (assets or ())
        if isinstance(a, dict)
        and str(a.get("browser_download_url") or "").startswith("http")
        and not str(a.get("name") or "").lower().endswith((".sha256", ".sha256sum", ".sig", ".asc", ".blockmap"))
    ]
    if not arch_pref or arch_pref.lower() == "all":
        return clean or list(assets)
    pref = arch_pref.lower()
    if pref == "auto":
        mach = platform.machine().lower()
        tokens = ("win", "windows", ".exe", ".msi") if platform.system().lower().startswith("win") else ("linux",)
        arch_tok = ("arm64", "aarch64") if ("arm" in mach or "aarch" in mach) else ("x64", "x86_64", "amd64", "win64")
        filtered = [a for a in clean if any(t in (a.get("name") or "").lower() for t in tokens) and any(k in (a.get("name") or "").lower() for k in arch_tok)]
        return filtered or [a for a in clean if any(t in (a.get("name") or "").lower() for t in tokens)] or clean
    filtered = [a for a in clean if pref in str(a.get("name") or "").lower()]
    return filtered or clean


class GitHubEngine(ContentEngineBase):
    name = "github"
    key = "github"
    label = "GitHub Releases"

    def extract(self, session, spec, em) -> ContentPageResult:
        sp = urlsplit(spec.url)
        if "/archive/" in sp.path:
            fname = sp.path.rsplit("/", 1)[-1] or "source.zip"
            return ContentPageResult(
                title=fname,
                author=sp.path.strip("/").split("/")[0],
                items=[ContentMediaItem(url=spec.url, filename=fname, media_type="file")],
            )
        m = _REPO_RE.match(sp.path)
        if not m:
            raise PermanentError("无法从链接中识别 GitHub 仓库或 Release 路径")
        owner, repo, tag, _latest = m.group(1), m.group(2), m.group(3), m.group(4)
        api_url = (
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases/tags/{quote(tag, safe='')}"
            if tag else
            f"https://api.github.com/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/releases/latest"
        )
        headers = {"User-Agent": self.default_ua, "Accept": "application/vnd.github+json"}
        res = session.get(api_url, headers=headers, timeout=spec.options.timeout)
        if res.status_code == 404:
            # Fallback to default branch zipball when repo has no published release
            zip_url = f"https://github.com/{owner}/{repo}/archive/HEAD.zip"
            return ContentPageResult(
                title=f"{owner}/{repo}",
                author=owner,
                items=[ContentMediaItem(url=zip_url, filename=f"{repo}-HEAD.zip", media_type="file", headers={"User-Agent": self.default_ua})],
            )
        if res.status_code == 403 or res.status_code == 429:
            raise RateLimitedError("GitHub API 速率受限，请稍后重试或设置代理")
        try:
            data = json.loads(res.text)
        except Exception as exc:
            raise PermanentError(f"GitHub Release 数据解析失败：{exc}") from exc

        media_opts = getattr(spec.options, "media", None)
        arch_pref = str((media_opts or {}).get("github_arch") or "all")
        chosen = pick_release_assets(list(data.get("assets") or ()), arch_pref=arch_pref)
        items = [
            ContentMediaItem(
                url=str(a["browser_download_url"]),
                filename=str(a.get("name") or "asset.bin"),
                media_type="file",
                headers={"User-Agent": self.default_ua},
            )
            for a in chosen
        ]
        if not items and data.get("zipball_url"):
            items.append(
                ContentMediaItem(
                    url=str(data["zipball_url"]),
                    filename=f"{repo}-{data.get('tag_name') or 'src'}.zip",
                    media_type="file",
                    headers={"User-Agent": self.default_ua},
                )
            )
        return ContentPageResult(
            title=str(data.get("name") or data.get("tag_name") or repo),
            author=f"{owner}_{repo}",
            date=str(data.get("published_at") or ""),
            text=str(data.get("body") or ""),
            items=items,
        )
