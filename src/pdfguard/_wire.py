"""What the calling process and the worker share: the channel between them, the
fixed handles of the objects that every worker holds, and the bytes per pixel of each color."""

import sys

# The end of a `multiprocessing.Pipe()`: a socket on macOS and Linux, a named pipe on Windows.
if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as Channel
else:
    from multiprocessing.connection import Connection as Channel

# Fixed handles: they name the same object in every worker of a document, so that what
# the calling process holds for one goes on working when the worker is replaced.
READER = 0  # pdfguard's own reader, which draws bitmaps and collects text
PDFIUM = 1  # the pypdfium2 module
PDF = 2  # the open document, a pypdfium2.PdfDocument
FIRST = 3  # the lowest handle of an object the calling process came to hold by asking

# The most bytes of a buffer sent apart from a request in one message: the worker gathers the messages into the
# buffer's own memory, where receiving it whole would have the channel hold a second copy as it reads.
CHUNK = 2**20

# By color, the bytes of one pixel of a bitmap: the calling process sizes it, and the worker draws into it.
BYTES_PER_PIXEL = {"gray": 1, "rgb": 3}

__all__ = ["BYTES_PER_PIXEL", "CHUNK", "FIRST", "PDF", "PDFIUM", "READER", "Channel"]
