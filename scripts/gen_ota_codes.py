"""Regenerate src/deviceon_mcp/tools/ota/codes_data.py from OTALib's EErrorCode.java.

Run from the mcp-server directory after EErrorCode.java changes:

    python scripts/gen_ota_codes.py ../OTALib/Modules/Include/src/com/advantech/ota/inc/EErrorCode.java
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "deviceon_mcp" / "tools" / "ota" / "codes_data.py"


def main(java_path: str) -> None:
    src = Path(java_path).read_text(encoding="utf-8")
    body = src.split("{", 1)[1].split(";", 1)[0]
    body = re.sub(r"/\*.*?\*/", "", body, flags=re.S)
    body = re.sub(r"//.*", "", body)
    items = re.findall(r"([A-Z_0-9]+)\s*\(\s*(\d+)\s*\)", body)

    # EErrorCode.toString(code): "case X: return \"...\";" with fall-through cases sharing a return.
    texts: dict[str, str] = {}
    pending: list[str] = []
    code = re.sub(r"/\*.*?\*/", "", src, flags=re.S)
    code = re.sub(r"//.*", "", code)   # some cases are commented out and must not shadow the real ones
    for name, text in re.findall(r'case\s+([A-Z_0-9]+):\s*(?:return\s+"((?:[^"\\]|\\.)*)";)?', code):
        pending.append(name)
        if text:
            for p in pending:
                texts.setdefault(p, text)
            pending = []

    lines = [
        '"""Generated from OTALib EErrorCode.java by scripts/gen_ota_codes.py. Do not edit by hand."""\n\n',
        "from __future__ import annotations\n\n",
        "# name -> (numeric code stored in the database, Portal message from EErrorCode.toString)\n",
        "ERROR_CODES: dict[str, tuple[int, str]] = {\n",
    ]
    lines += [f"    {n!r}: ({c}, {texts.get(n, n)!r}),\n" for n, c in items]
    lines.append("}\n")
    OUT.write_text("".join(lines), encoding="utf-8", newline="\n")
    print(f"{len(items)} codes ({sum(1 for n, _ in items if n in texts)} with message) -> {OUT}")


if __name__ == "__main__":
    main(sys.argv[1])
