"""What the calling process and the worker share: the channel between them."""

import sys

# The end of a `multiprocessing.Pipe()`: a socket on macOS and Linux, a named pipe on Windows.
if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as Channel
else:
    from multiprocessing.connection import Connection as Channel

__all__ = ["Channel"]
