"""`python3 -m gadgetry ...` (from tools/) or `python3 tools/gadgetry ...` (run the folder)."""
import sys
from pathlib import Path

if not __package__:                                   # run as a folder/script: make `gadgetry` importable
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from gadgetry.cli import main
else:
    from .cli import main

if __name__ == "__main__":
    sys.exit(main())
