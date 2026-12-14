"""Guard shipped GUI copy, input accessibility and the legacy-name boundary."""
from __future__ import annotations

import ast
import re
from collections import defaultdict
from html import unescape
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
LEGACY_FILE = "cozone/core/legacy_names.py"
OLD_NAME = re.compile("omni" + "grab", re.IGNORECASE)
BRAND = re.compile(r"(?<![A-Za-z0-9_])(?:COZONE|Studio)(?![A-Za-z0-9_])")
HYPE = re.compile(
    r"极致|极速|高定|奢华|无缝|智能|一键|全新|沉浸|旗舰|专业级|影院级|主机级|赋能|打造|秒播|秒开|"
    r"丝滑|焕新|强大|轻松|畅享|畅听|闭环|顺手|无感|投喂|母带馆|剧院舞台"
)

# Include fields across page modes and shared dialogs. Keep this inventory even when a
# widget uses its default empty placeholder, so deleting both setters cannot turn the
# accessibility check off.
INPUTS = {
    "aggregation_sources_dialog.py": {"AggregationSourcesDialog.self.url_edit"},
    "bt_files_dialog.py": {"self.filter"},
    "collection_connection_dialog.py": {"self.address"},
    "library_dialog.py": {"_DeletedDialog.self.search", "LibraryDialog.self.search"},
    "login_dialog.py": {"self.url_edit"},
    "media_capabilities_dialog.py": {"self.search"},
    "media_capture_dialog.py": {"self.url_edit", "self.search_edit"},
    "music_workspace.py": {"self.playlist_edit"},
    "proxy_manager_dialog.py": {"self.url_edit", "self.yaml_edit"},
    "resource_search_dialog.py": {"self.keyword", "self.loaded_filter"},
    "simple_collection.py": {"self.query_edit"},
    "studio/cinema_player.py": {"q_edit"},
    "studio/cinema_sources_dialog.py": {"self.sub_url_edit", "self.json_edit"},
    "studio/db_p5_section.py": {"self.search_edit"},
    "studio/ebook_discover_section.py": {"self.search_edit"},
    "studio/ebook_export_dialog.py": {"self.output_dir_edit"},
    "studio/ebook_pdf_view.py": {"self.search_edit"},
    "studio/ebook_reflow_view.py": {"self.note_edit", "self.search_edit"},
    "studio/ebook_shelf_section.py": {"self.filter_edit"},
    "studio/javdb_cinema_stage.py": {"self.search_input"},
    "studio/javdb_web_bridge.py": {"url_input"},
    "studio/netdisk_search_widget.py": {"self.keyword", "self.local_filter"},
    "studio/omnibar.py": {"self.input"},
    "studio/page_capture.py": {"self.link_edit"},
    "studio/page_cinema.py": {"self.search_edit", "self.ep_filter_edit", "self.wl_filter_edit"},
    "studio/page_cnhifi.py": {"self.search_input"},
    "studio/page_control_center.py": {"self.search_box"},
    "studio/page_discover.py": {"self.fed_input"},
    "studio/page_ebook.py": {"self.source_filter_edit"},
    "studio/page_library.py": {"self.search_edit"},
    "studio/page_live.py": {"self.search_edit", "self.import_edit", "self._fs_search_edit"},
    "studio/page_music.py": {"self.search_input", "self.lib_search"},
    "studio/page_subscriptions.py": {"self.add_edit", "self.kw_add_edit"},
    "studio/page_transfers.py": {"self.search_box"},
    "studio/share_picker_dialog.py": {"self.filter_edit"},
    "studio/vhub_section.py": {"self.search_edit"},
    "studio/web_scrape_dialog.py": {"self.filter_edit"},
    "studio/widgets_palette.py": {"self._input"},
    "task_archive.py": {"self.search"},
    "youtube_subtitles_dialog.py": {"self.search"},
}

# Exact file and text in each entry, with the reason that copy may remain.
BRAND_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("studio/page_control_center.py", "COZONE-Companion-Extension"): "Existing exported folder name.",
    ("media_capture_browser.py", "COZONE media observer"): "Qt script object identifier.",
    ("media_capture_browser.py", "COZONE MSE recorder"): "Qt script object identifier.",
    ("studio/page_cnhifi.py", "Random Access Memories (Studio Master)"): "Published album title.",
    ('app.py', 'COZONE'): 'IPC instance name.',
    ('app.py', ' COZONE '): 'Crash log header.',
    ('app.py', '已让另一个 COZONE 退出并接管（%s）'): 'Log line.',
    ('login_dialog.py', '# Saved by COZONE login helper'): 'Cookie file comment.',
    ('login_dialog.py', 'COZONE-'): 'Browser profile id; changing it would drop sessions.',
    ('studio/app_update_dialog.py', '### COZONE '): 'Update dialog version line.',
    ('studio/cinema_player.py', 'COZONE'): 'Existing screenshot folder name.',
    ('studio/engine_host.py', 'COZONE'): 'System notification title.',
    ('studio/window.py', 'COZONE'): 'System notification title.',
    ('studio/page_music.py', 'COZONE'): 'Colour seed of the cover art, never drawn.',
    ('workspace_shell.py', 'COZONE'): 'Retired shell brand header.',
}
HYPE_EXCEPTIONS: dict[tuple[str, str], str] = {
    ("studio/app_update_dialog.py", "一键更新"): "Explicit user-requested single-click self-update CTA.",
}
TIP_EXCEPTIONS: dict[tuple[str, str], str] = {
    ('cookie_dialog.py', '删除登录助手保存的登录状态和内置浏览器里这个平台的会话（其它平台不受影响；自己选择的 cookies.txt 不会被删除，只是不再使用）'):
        'Destructive logout: scope must stay explicit.',
    ('login_dialog.py', '带登录的  任务已暂停：点「处理验证」，在窗口里完成验证后自动继续'):
        'Account protection state.',
    ('maintenance_dialog.py', '只移没有对应任务、或任务已完成的数据；还要接着下的，请在任务列表里右键删除'):
        'Destructive action scope.',
    ('mw_safety.py', '打开  的登录窗口；保存登录后，自动重试  等待登录的任务'):
        'Login and verification consequence.',
    ('mw_safety.py', '打开「登录管理」：在  一行点「处理验证」，完成验证后暂停的任务自动继续'):
        'Login and verification consequence.',
    ('mw_safety.py', ' 的验证已经处理过了（带登录的任务不再暂停）：重新排队所选的需要验证的任务'):
        'Login and verification consequence.',
    ('platform_rows.py', '这里只列出「我使用的平台」（设置 → 常规）；其余平台照常保存，它们的链接照样能下载。有任务、登录有问题、暂停或冷却中的平台始终显示'):
        'Explains why platforms are not listed.',
    ('queue_control_controller.py', '只处理失败、需要登录或验证的任务；保留登录选择、网站保护和暂缓重试规则'):
        'Retry keeps site protection.',
    ('receipt_details.py', '复制保留原字符的片段；最多8KiB，截断时请先核对完整来源'):
        'Truncation warning for copied evidence.',
    ('resource_search_dialog.py', '仅筛选和排序已加载结果。显示数 / 已加载数。正则：。'):
        'Filter scope and regular expression syntax.',
    ('settings_dialog.py', '磁盘空间低于保留值时停止启动任务，正在下载的任务会在写满前暂停。空闲空间超过保留值 1 GB 后自动继续。读不到空间时跳过检查，0 = 不检查。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', 'Instagram、X、TikTok、B站、YouTube 连续失败时自动安装，每个内核 6 小时最多一次。Instagram 要求验证或跳回首页时跳过。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '每天匿名解析公开链接，不下载。失败时通知，详情见「状态」。为避免限流，Instagram 仅支持手动探测。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '暂停的订阅跳过。独立周期优先，设为 0 时全部关闭。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '登录 Windows 时后台启动。仅写入当前用户启动项，取消即移除，无需管理员权限。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '每个网页任务的并行文件 / 分块共享此上限；待启动、重试的任务在启动前更新，正在运行的任务保留原值。\n0 = 不限速。限速时不再因为“节点太慢”切换备用地址。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '本窗口队列受支持媒体下载合计的平均速率上限，不含 API、协议开销、上传或缓冲瞬时峰值。\n更改后等待原下载进程结束才生效，不会自动中断下载。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '用于受支持的网页任务；保留原平台等待到期时间，之后继续排队。\n人工验证、暂停、取消及中断保护仍优先。'):
        'Unattended, rate limit or protection behaviour.',
    ('settings_dialog.py', '登录下载的请求间隔至少随机等待 6–12 秒；这里设置得更高时按更长间隔等待，主页之间的休息另由 Instagram 节奏保护控制。'):
        'Unattended, rate limit or protection behaviour.',
    ('status_strip.py', ' 个任务需要处理（失败、需要登录 / 验证、不完整或部分失败）：点一下只看它们'):
        'Names the counted states.',
}


def shipped_sources() -> dict[str, ast.Module]:
    spec = ast.parse((ROOT / "COZONE.spec").read_text(encoding="utf-8-sig"))
    retired = next(
        ast.literal_eval(node.value)
        for node in spec.body
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "RETIRED_UI_MODULES"
                for target in node.targets)
    )
    gui = ROOT / "cozone" / "gui"
    return {
        path.relative_to(gui).as_posix(): ast.parse(path.read_text(encoding="utf-8-sig"))
        for path in sorted(gui.rglob("*.py"))
        if not any(
            (module := ".".join(path.relative_to(ROOT).with_suffix("").parts)) == old
            or module.startswith(old + ".") for old in retired
        )
    }


@pytest.fixture(scope="module")
def shipped():
    return shipped_sources()


def parent_nodes(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def target_method(node: ast.AST) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return ""


def class_scope(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    while node in parents:
        node = parents[node]
        if isinstance(node, ast.ClassDef):
            return node.name
    return ""


def input_violations(tree: ast.Module, fields: set[str]) -> list[str]:
    parents = parent_nodes(tree)
    placeholders = defaultdict(list)
    names = defaultdict(list)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"setAccessibleName", "setPlaceholderText"} or not node.args:
            continue
        receiver = ast.unparse(node.func.value)
        qualified = f"{class_scope(node, parents)}.{receiver}"
        field = qualified if qualified in fields else receiver
        if field not in fields:
            continue
        values = names if node.func.attr == "setAccessibleName" else placeholders
        values[field].append(node.args[0])

    violations = []
    for field in sorted(fields):
        if not names[field] or any(
            isinstance(value, ast.Constant) and not str(value.value or "").strip()
            for value in names[field]
        ):
            violations.append(f"{field}: missing accessible name")
        for value in placeholders[field]:
            if not isinstance(value, ast.Constant) or value.value != "":
                violations.append(f"{field}:{value.lineno}: nonempty placeholder")
    return violations


def real_string(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def text_literals(tree: ast.Module):
    docs = {
        statement.value
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
        and node.body
        and isinstance(statement := node.body[0], ast.Expr)
        and real_string(statement.value)
    }
    return (
        node for node in ast.walk(tree)
        if real_string(node) and node not in docs
    )


def nearest_call(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> tuple[str, int | None]:
    while node in parents:
        parent = parents[node]
        if isinstance(parent, ast.Call):
            # Identify the enclosing argument, skipping literal parts of its f-string.
            return target_method(parent.func), parent.args.index(node) if node in parent.args else None
        if isinstance(parent, ast.stmt):
            break
        node = parent
    return "", None


def brand_violations(path: str, tree: ast.Module) -> list[str]:
    parents = parent_nodes(tree)
    violations = []
    for node in text_literals(tree):
        value = node.value
        if not BRAND.search(value) or (path, value) in BRAND_EXCEPTIONS:
            continue
        method, argument = nearest_call(node, parents)
        if method in {"setApplicationName", "setWindowTitle"}:
            continue
        if method in {"about", "critical", "information", "question", "warning"} and argument == 1:
            continue
        if path == "studio/window.py" and (
            (method, value) in {("setToolTip", "COZONE"), ("addAction", "显示 COZONE"),
                                ("addAction", "退出 COZONE")}
            or (method == "showMessage" and argument == 0 and value == "COZONE")
        ):
            continue
        violations.append(f"{node.lineno}: {value!r}")
    return violations


def hype_violations(path: str, tree: ast.Module) -> list[str]:
    return [
        f"{node.lineno}: {node.value!r}"
        for node in text_literals(tree)
        if HYPE.search(node.value) and (path, node.value) not in HYPE_EXCEPTIONS
    ]


def authored_text(node: ast.AST, values: dict[str, ast.AST]) -> str:
    if real_string(node):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(authored_text(part, values) for part in node.values)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return authored_text(node.left, values) + authored_text(node.right, values)
    if isinstance(node, ast.Name) and node.id in values:
        # Restrict aliases to one step. Pure literals can be reused by several tips.
        return authored_text(values[node.id], {})
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        return re.sub(r"\{[^{}]*\}", "", authored_text(node.func.value, values))
    return ""


def tooltip_violations(path: str, tree: ast.Module) -> list[str]:
    values = {
        target.id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        for target in node.targets
        if isinstance(target, ast.Name) and real_string(node.value)
    }
    violations = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        method = target_method(node.func)
        if method == "setToolTip":
            expression = node.args[-1]
        elif method == "showText" and isinstance(node.func, ast.Attribute) and (
            ast.unparse(node.func.value) == "QToolTip" and len(node.args) >= 2
        ):
            expression = node.args[1]
        else:
            continue
        text = authored_text(expression, values)
        visible = unescape(re.sub(r"<[^<>]*>", "", text))
        if len(re.sub(r"\s+", "", visible)) > 20 and (path, text) not in TIP_EXCEPTIONS:
            violations.append(f"{node.lineno}: {text!r}")
    return violations


def name_violations(path: str, source: str) -> list[int]:
    if path == LEGACY_FILE:
        return []
    return [line for line, value in enumerate(source.splitlines(), 1) if OLD_NAME.search(value)]


def assert_no_copy_violations(shipped, detector):
    violations = [
        f"{path}:{issue}"
        for path, tree in shipped.items()
        for issue in detector(path, tree)
    ]
    assert not violations, "\n" + "\n".join(violations)


def test_search_and_paste_fields_have_empty_placeholders_and_accessible_names(shipped):
    violations = [
        f"{path}:{issue}"
        for path, fields in INPUTS.items()
        for issue in input_violations(shipped[path], fields)
    ]
    assert not violations, "\n" + "\n".join(violations)


def test_shipped_gui_omits_hype(shipped):
    assert_no_copy_violations(shipped, hype_violations)


def test_shipped_gui_limits_product_names_to_permitted_surfaces(shipped):
    assert_no_copy_violations(shipped, brand_violations)


def test_shipped_gui_tooltip_copy_is_at_most_twenty_characters(shipped):
    assert_no_copy_violations(shipped, tooltip_violations)


def test_old_name_is_only_in_product_compatibility_module():
    violations = []
    for path in sorted((ROOT / "cozone").rglob("*.py")):
        relative = path.relative_to(ROOT)
        if "_vendor" in relative.parts:
            continue
        for line in name_violations(relative.as_posix(), path.read_text(encoding="utf-8-sig")):
            violations.append(f"{relative}:{line}")
    assert not violations, "\n" + "\n".join(violations)


def test_input_guard_detects_a_populated_placeholder_and_a_missing_name():
    tree = ast.parse('search.setPlaceholderText("搜索")\npaste.setPlaceholderText("")')
    assert input_violations(tree, {"search", "paste"}) == [
        "paste: missing accessible name",
        "search: missing accessible name",
        "search:1: nonempty placeholder",
    ]


@pytest.mark.parametrize(
    ("detector", "source", "offending"),
    [
        (hype_violations, 'label.setText("极速换源")', "极速换源"),
        (brand_violations, 'QLabel("COZONE下载")', "COZONE下载"),
        (tooltip_violations, 'TIP = "壹贰叁肆伍陆柒捌玖拾壹贰叁肆伍陆柒捌玖拾壹"\nbutton.setToolTip(TIP)', "壹贰"),
    ],
)
def test_copy_guards_detect_injected_violations(detector, source, offending):
    violations = detector("copy_probe.py", ast.parse(source))
    assert len(violations) == 1 and offending in violations[0]


def test_legacy_name_guard_detects_a_literal_outside_compatibility_module():
    sample = f"LEGACY_VALUE = {('Omni' + 'Grab')!r}"
    assert name_violations("cozone/core/copy_probe.py", sample) == [1]
    assert name_violations(LEGACY_FILE, sample) == []
