#!/usr/bin/env python3
"""Compatibility CLI entry point for the download orchestrator.

The implementation lives in ``console.download_pipeline`` so that console and
clients code never imports ``webapp``.  This wrapper keeps existing shell
commands and documentation working.
"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from console.download_pipeline import main, run_pipeline  # noqa: E402,F401


if __name__ == "__main__":
    main()
