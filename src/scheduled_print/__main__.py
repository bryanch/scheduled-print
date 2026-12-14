"""Allow running via `python -m scheduled_print`."""

import sys

from scheduled_print.cli import main

if __name__ == "__main__":
    sys.exit(main())
