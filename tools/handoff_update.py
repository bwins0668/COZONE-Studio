"""Render the repository handoff from immutable history and step records; no user profile access."""
from __future__ import annotations

import argparse
import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRESS = ROOT / "docs" / "progress"
OBJECTIVE = ("先保存完整断点，修复 Instagram 匿名回退和未完成平台开关，按原 G1–G4 并行完成 v0.18，"
             "全面审计修复收尾；之后围绕界面易用性、下载体验和平台拓展，自动推进至 v0.30。"
             "每一大轮必须有实质内容、独立审计、修复和验证，每一步详尽更新交接。")


def git(*args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=ROOT, encoding="utf-8").strip()


def render() -> None:
    events = sorted((PROGRESS / "events").glob("*.json"))
    scope_path = PROGRESS / "current-user-scope.json"
    objective = OBJECTIVE
    if scope_path.exists():
        objective = json.loads(scope_path.read_text(encoding="utf-8"))["objective"]
        if not isinstance(objective, str) or not objective.strip():
            raise ValueError("当前用户目标必须为非空文本")
    now = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d %H:%M JST")
    lines = ["# 交接文件", "", f"最新生成：{now}", "", "## 当前用户目标与执行约束", "", objective, "",
             "以当前用户范围为准；旧路线和历史事件保留，不据此继续已取消的版本。", "",
             "- 不读取或修改真实 `%APPDATA%\\COZONE`，不启动用户日常程序。",
             "- 不登录账号、不读真实浏览器 Cookie、不访问真实下载平台；验证仅使用临时配置和本机假站点。",
             "- 不推送、不永久删除用户文件、不安装新依赖；旧程序和快捷方式保留。",
             "- 每版交付同步创建版本目录及最新版桌面快捷方式，读回目标与工作目录；桌面固定测试包目录保存便携 ZIP、SHA256 和测试说明。",
             "- 测试使用现有 `C:\\Users\\lvgua\\AppData\\Local\\Temp\\og\\venv-test\\Scripts\\python.exe`。",
             "- 协调代理维护本文件；各组每一步记录到 `docs/progress/v0??-*.md`，实质里程碑写入事件。", "",
             "## 当前代码状态", "", f"- 分支：`{git('branch', '--show-current')}`。",
             f"- 最近提交：`{git('log', '-1', '--format=%h %s')}`。",
             "- 版本号以 `cozone/__init__.py` 为准；完成度以实际代码与验证证据为准。", "",
             "## Codex 接续步骤（按事件编号，逐步保留）", ""]
    for path in events:
        e = json.loads(path.read_text(encoding="utf-8"))
        lines += [f"### {e['id']} · {e['title']}", "", f"时间：{e['at']}；状态：{e['status']}。", "", e['summary'], ""]
        for key, title in [("changes", "具体变更"), ("validation", "验证证据"), ("remaining", "仍待完成")]:
            lines += [title + "：", ""] + ["- " + item for item in e.get(key, [])] + [""]
    lines += ["## 各组最新工作明细", ""]
    for path in sorted(PROGRESS.glob("v0*-*.md")):
        lines += [f"### {path.name}", "", path.read_text(encoding="utf-8"), ""]
    lines += ["## 原 Claude 交接历史（历史快照，不代表当前状态）", "",
              (PROGRESS / "claude-handoff.md").read_text(encoding="utf-8")]
    (ROOT / "交接文件.md").write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8", newline="\n")
    print(f"交接文件已更新：{len(events)} 个步骤，{now}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--event-file", type=Path)
    args = parser.parse_args()
    if args.event_file:
        event = json.loads(args.event_file.read_text(encoding="utf-8"))
        required = {"id", "title", "at", "status", "summary", "changes", "validation", "remaining"}
        if not required <= event.keys() or not event["id"].replace("-", "").isalnum():
            parser.error("事件字段不完整或编号非法")
        target = PROGRESS / "events" / (event["id"] + ".json")
        content = json.dumps(event, ensure_ascii=False, indent=2) + "\n"
        if target.exists() and json.loads(target.read_text(encoding="utf-8")) != event:
            parser.error("已有事件不允许覆盖；请追加一个新的事件编号")
        target.write_text(content, encoding="utf-8", newline="\n")
    render()


if __name__ == "__main__":
    main()
