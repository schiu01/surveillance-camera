import os
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def server_timezone_name() -> str:
    candidates = [os.environ.get("TZ", "").lstrip(":")]
    timezone_file = Path("/etc/timezone")
    if timezone_file.is_file():
        candidates.append(timezone_file.read_text(encoding="utf-8").strip())
    localtime = Path("/etc/localtime")
    if localtime.is_symlink():
        resolved = str(localtime.resolve())
        marker = "/zoneinfo/"
        if marker in resolved:
            candidates.append(resolved.split(marker, 1)[1])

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
