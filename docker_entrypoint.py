"""Container entrypoint: fix /data ownership, drop root, start the bot.

The image starts as root so that an install whose /data was written by an
older, root-running image can be handed to the unprivileged user before the
bot opens it. PUID and PGID (default 99 and 100, Unraid's nobody and users)
name that user. Only ownership is changed, never file modes, so 0600 secrets
stay 0600. A container already started as a non-root user (docker run --user)
skips both steps and just starts the bot. PUID=0 is an explicit request to
stay root: nothing is changed and a warning is printed.
"""
from __future__ import annotations

import os
import sys

DEFAULT_PUID = 99
DEFAULT_PGID = 100
BOT_COMMAND = ["python", "-m", "bot"]


class EntrypointError(Exception):
    """A setting the entrypoint cannot use; the message says which."""


def _read_id(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    if not raw.isascii() or not raw.isdigit():
        raise EntrypointError(f"{name} must be a whole number, got {raw!r}")
    return int(raw)


def fix_ownership(data_dir: str, uid: int, gid: int) -> int:
    """chown anything under data_dir (and data_dir itself) not already owned by
    uid:gid. Returns how many entries changed. Symlinks are changed, not
    followed. A missing data_dir changes nothing."""
    changed = 0

    def fix(path: str) -> None:
        nonlocal changed
        st = os.lstat(path)
        if st.st_uid != uid or st.st_gid != gid:
            os.lchown(path, uid, gid)
            changed += 1

    if not os.path.lexists(data_dir):
        return 0
    fix(data_dir)
    for root, dirs, files in os.walk(data_dir):
        for name in dirs + files:
            fix(os.path.join(root, name))
    return changed


def main() -> None:
    try:
        uid = _read_id("PUID", DEFAULT_PUID)
        gid = _read_id("PGID", DEFAULT_PGID)
    except EntrypointError as exc:
        print(f"usher: {exc}", file=sys.stderr)
        sys.exit(2)

    if os.geteuid() == 0:
        if uid == 0:
            print("usher: PUID=0, running as root", file=sys.stderr)
        else:
            data_dir = os.environ.get("DATA_DIR", "/data")
            changed = fix_ownership(data_dir, uid, gid)
            if changed:
                print(f"usher: gave {changed} item(s) in {data_dir} to "
                      f"{uid}:{gid}", file=sys.stderr)
            os.setgroups([])
            os.setgid(gid)
            os.setuid(uid)
    os.execvp(BOT_COMMAND[0], BOT_COMMAND)


if __name__ == "__main__":
    main()
