#!/usr/bin/env python3
"""CWD-independent entry point for the complete ascend-rsi skill bundle."""
import sys
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
from ascend_rsi.cli import main
if __name__ == '__main__':
    raise SystemExit(main())
