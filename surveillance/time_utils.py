import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


LOCALTIME_PATH = Path("/etc/localtime")
TIMEZONE_FILE_PATH = Path("/etc/timezone")


def server_timezone_name() -> str:
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    # /etc/localtime is what the C library (and so the rest of the system) uses, and what
    # timedatectl changes; /etc/timezone can be left behind with an old zone.
    if LOCALTIME_PATH.is_symlink():
        resolved = str(LOCALTIME_PATH.resolve())
        marker = "/zoneinfo/"
        if marker in resolved:
            candidates.append(resolved.split(marker, 1)[1])
    if TIMEZONE_FILE_PATH.is_file():
        candidates.append(TIMEZONE_FILE_PATH.read_text(encoding="utf-8").strip())

    for candidate in candidates:
        if not candidate:
            continue
        try:
            ZoneInfo(candidate)
        except ZoneInfoNotFoundError:
            continue
        return candidate

    local_timezone = datetime.now().astimezone().tzinfo
    key = getattr(local_timezone, "key", None)
    if isinstance(key, str):
        return key
    return "UTC"


def server_local_date(timestamp: str) -> str:
    instant = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    return instant.astimezone().date().isoformat()
