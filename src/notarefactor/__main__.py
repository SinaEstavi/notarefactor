import os
import sys

if sys.path and sys.path[0] in ("", os.getcwd()):  # a queue.py in the folder we stand in is not Python's own queue
    del sys.path[0]

from .cli import main  # noqa: E402

raise SystemExit(main())
