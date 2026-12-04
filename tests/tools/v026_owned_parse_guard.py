"""Exact test permission for the repository's owned, pure parser helper."""
from pathlib import Path
import subprocess

PARSE_ARGUMENTS = ("-s", "-B", "-X", "utf8", "-m", "cozone.core.resource_parse_worker")
PARSE_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | 0x4
PROFILE_KEYS = ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP")


def owned_parse_command(command, *, executable, root, cwd):
    if (not isinstance(command, (list, tuple)) or len(command) != 7
            or any(not isinstance(part, str) for part in command)
            or tuple(command[1:]) != PARSE_ARGUMENTS or cwd is None):
        return False
    try:
        return (Path(command[0]).resolve() == Path(executable).resolve()
                and Path(cwd).resolve() == Path(root).resolve())
    except (OSError, TypeError, ValueError):
        return False


def owned_parse_spawn(command, *, executable, root, options, owned_temp_root):
    environment = options.get("env")
    if (not isinstance(environment, dict) or any(not isinstance(key, str) for key in environment)
            or any(key.upper().startswith("PYTHON") for key in environment)
            or len({key.upper() for key in environment}) != len(environment)):
        return False
    try:
        boundary = Path(owned_temp_root).resolve()
        if any(not isinstance(environment.get(key), str) or "\x00" in environment[key]
               or not Path(environment[key]).is_absolute()
               or not Path(environment[key]).resolve().is_relative_to(boundary) for key in PROFILE_KEYS):
            return False
    except (OSError, TypeError, ValueError):
        return False
    return (owned_parse_command(command, executable=executable, root=root, cwd=options.get("cwd"))
            and options.get("stdin") == subprocess.PIPE
            and options.get("stdout") == subprocess.PIPE
            and options.get("stderr") == subprocess.DEVNULL
            and type(options.get("creationflags")) is int
            and options["creationflags"] == PARSE_CREATION_FLAGS
            and options.get("shell", False) is False
            and options.get("executable") is None)
