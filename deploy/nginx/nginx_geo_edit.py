#!/usr/bin/env python3
"""Edit nginx config files for the GeoIP restriction (used by install-geo-restrict.sh).

  nginx_geo_edit.py add-include FILE...   add "include snippets/geo-block.conf;" to every
                                          server block with a real server_name
  nginx_geo_edit.py remove-old-map FILE   remove the unused, inverted $allowed_country map

Files are changed in place only when something changes; the script prints what it did.
Running it again changes nothing.
"""

import re
import sys
from pathlib import Path

INCLUDE = "include snippets/geo-block.conf;"
OLD_MAP = re.compile(
    r"\n[ \t]*# Map variables for use in server/location blocks[ \t]*\n"
    r"[ \t]*map \$geoip2_country_code \$allowed_country \{[^{}]*\}[ \t]*\n"
)


def _code_mask(text: str) -> list[bool]:
    """True for characters that are nginx code (not inside comments or quoted strings)."""
    mask = [True] * len(text)
    index, quote, comment = 0, None, False
    while index < len(text):
        char = text[index]
        if comment:
            mask[index] = False
            if char == "\n":
                comment = False
        elif quote:
            mask[index] = False
            if char == "\\":
                index += 1
                if index < len(text):
                    mask[index] = False
            elif char == quote:
                quote = None
        elif char == "#":
            comment = True
            mask[index] = False
        elif char in "\"'":
            quote = char
            mask[index] = False
        index += 1
    return mask


def server_blocks(text: str) -> list[tuple[int, int]]:
    """(index of the opening brace, index of the closing brace) for each server block."""
    mask = _code_mask(text)
    code = "".join(char if keep else " " for char, keep in zip(text, mask))
    blocks = []
    for match in re.finditer(r"(?<![\w$])server\s*\{", code):
        open_brace = match.end() - 1
        depth = 0
        for index in range(open_brace, len(code)):
            if code[index] == "{":
                depth += 1
            elif code[index] == "}":
                depth -= 1
                if depth == 0:
                    blocks.append((open_brace, index))
                    break
        else:
            raise ValueError("unbalanced braces in a server block")
    return blocks


def _server_names(body: str) -> list[str]:
    names = []
    for match in re.finditer(r"(?m)^[ \t]*server_name\s+([^;]+);", body):
        names.extend(match.group(1).split())
    return names


def add_include(text: str) -> tuple[str, list[str]]:
    """Insert the include in each server block that names a real host."""
    added = []
    # Work from the end so earlier offsets stay valid.
    for open_brace, close_brace in reversed(server_blocks(text)):
        body = text[open_brace + 1:close_brace]
        names = [name for name in _server_names(body) if name != "_"]
        if not names or INCLUDE in body:
            continue
        line_end = text.index("\n", open_brace) if "\n" in text[open_brace:close_brace] else open_brace
        text = text[:line_end + 1] + f"    {INCLUDE}   # GeoIP restriction\n" + text[line_end + 1:]
        added.append(" ".join(names))
    return text, list(reversed(added))


def remove_old_map(text: str) -> tuple[str, bool]:
    new_text, count = OLD_MAP.subn("\n", text)
    return new_text, bool(count)


def main(argv: list[str]) -> int:
    if len(argv) < 3 or argv[1] not in {"add-include", "remove-old-map"}:
        print(__doc__, file=sys.stderr)
        return 2
    for name in argv[2:]:
        path = Path(name)
        text = path.read_text(encoding="utf-8")
        if argv[1] == "add-include":
            new_text, added = add_include(text)
            for host in added:
                print(f"  {path}: added GeoIP include to server block for {host}")
        else:
            new_text, removed = remove_old_map(text)
            if removed:
                print(f"  {path}: removed the unused $allowed_country map")
        if new_text != text:
            path.write_text(new_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
