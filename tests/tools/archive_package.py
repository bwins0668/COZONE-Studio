"""Select the package in a candidate tree or an untouched release archive."""
from __future__ import annotations

import builtins
from pathlib import Path


CURRENT_PACKAGE = "cozone"
ARCHIVE_PACKAGE = "omnigrab"


def package_at(root: Path | str) -> str:
    """Return the package actually present in the selected tree."""
    root = Path(root)
    for name in (CURRENT_PACKAGE, ARCHIVE_PACKAGE):
        if (root / name / "__init__.py").is_file():
            return name
    raise ValueError(f"{root} holds no product package")


def scoped_import_for(root: Path | str):
    """Supply a probe's imports without changing builtins in product modules."""
    package = package_at(root)
    if package == CURRENT_PACKAGE:
        return builtins.__import__

    def import_from_tree(name, globals=None, locals=None, fromlist=(), level=0):
        head, dot, tail = name.partition(".")
        if level == 0 and head == CURRENT_PACKAGE:
            name = package + dot + tail
        return builtins.__import__(name, globals, locals, fromlist, level)

    return import_from_tree
