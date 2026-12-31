#!/usr/bin/env python3
"""UK CMC 下载入口，尚未接通。不下载文件，也不套用 EU CMC 的解析。

Reserved UK CMC connector.

The OneDrive account is not connected yet. The console lists this source so
the EU/UK switch has a place to land, and this entry point fails closed.
"""
from __future__ import annotations

import sys


def main() -> int:
    print("UK CMC 尚未连接", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
