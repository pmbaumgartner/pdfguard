"""A ZIP on a server that answers byte ranges, read without downloading it whole: its central directory, and
one member at a time."""

import struct
import urllib.request
import zlib
from pathlib import Path
from typing import Any

MIB = 2**20


def open_range(url: str, start: int, end: int, etag: str | None = None, timeout: int = 120) -> Any:
    """The response for bytes `start` to `end` of `url`; with `etag`, only of the object that ETag names (412 for any
    other). A server that answers with anything but those bytes, as one does a range it finds invalid, fails."""
    headers = {"Range": f"bytes={start}-{end}"} | ({"If-Match": f'"{etag}"'} if etag else {})
    response = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
    if response.status != 206:
        response.close()
        raise ValueError(f"{url}: asked for bytes {start}-{end}, answered {response.status}")
    return response


def http_range(url: str, start: int, end: int, etag: str | None = None) -> bytes:
    """Bytes `start` to `end` of `url`, as open_range fetches them."""
    with open_range(url, start, end, etag) as response:
        return response.read()


def zip_entries(url: str, size: int) -> list[dict[str, Any]]:
    """A remote ZIP's members, read from its central directory alone: each one's name, its size compressed and not,
    its compression method, and where its local header starts."""
    tail = http_range(url, max(0, size - 65558), size - 1)
    end = tail.rfind(b"PK\x05\x06")
    _, _, _, _, count, directory_size, directory_offset, _ = struct.unpack("<IHHHHIIH", tail[end : end + 22])
    if 0xFFFFFFFF in (directory_size, directory_offset) or count == 0xFFFF:
        end64 = tail.rfind(b"PK\x06\x06")
        directory_size, directory_offset = struct.unpack("<QQ", tail[end64 + 40 : end64 + 56])
    directory = http_range(url, directory_offset, directory_offset + directory_size - 1)
    members, position = [], 0
    while directory[position : position + 4] == b"PK\x01\x02":
        (method,) = struct.unpack("<H", directory[position + 10 : position + 12])
        crc, compressed, uncompressed = struct.unpack("<III", directory[position + 16 : position + 28])
        name_length, extra_length, comment_length = struct.unpack("<HHH", directory[position + 28 : position + 34])
        (offset,) = struct.unpack("<I", directory[position + 42 : position + 46])
        name = directory[position + 46 : position + 46 + name_length].decode("utf-8", "replace")
        extra = directory[position + 46 + name_length : position + 46 + name_length + extra_length]
        field = 0
        while field + 4 <= len(extra):
            header, length = struct.unpack("<HH", extra[field : field + 4])
            if header == 1:  # ZIP64: the 64-bit values, in this order, of the fields that are 0xFFFFFFFF
                values = iter(struct.unpack(f"<{length // 8}Q", extra[field + 4 : field + 4 + length // 8 * 8]))
                uncompressed = next(values) if uncompressed == 0xFFFFFFFF else uncompressed
                compressed = next(values) if compressed == 0xFFFFFFFF else compressed
                offset = next(values) if offset == 0xFFFFFFFF else offset
                break
            field += 4 + length
        members.append(
            {
                "name": name,
                "offset": offset,
                "compressed": compressed,
                "bytes": uncompressed,
                "method": method,
                "crc": crc,
            }
        )
        position += 46 + name_length + extra_length + comment_length
    return members


def fetch_member(url: str, etag: str, member: dict[str, Any], path: Path) -> None:
    """Write one member of a remote ZIP to `path`, fetched by its byte range from the object `etag` names, and
    inflated; one that inflates to more than its central directory says, or to bytes of another CRC-32, fails."""
    if member["method"] not in (0, 8):
        raise ValueError(f"{url}: {member['name']} is compressed with method {member['method']}")
    offset = member["offset"]
    name_length, extra_length = struct.unpack("<HH", http_range(url, offset + 26, offset + 29, etag))
    start = offset + 30 + name_length + extra_length
    if member["compressed"] == 0:  # no range holds no bytes
        path.write_bytes(b"")
        if member["bytes"] or member["crc"]:
            raise ValueError(f"{url}: {member['name']} is {member['bytes']} bytes in none")
        return
    inflate = zlib.decompressobj(-15) if member["method"] == 8 else None
    written = crc = 0
    with (
        open_range(url, start, start + member["compressed"] - 1, etag, timeout=300) as response,
        path.open("wb") as target,
    ):
        while chunk := response.read(MIB):
            data = chunk if inflate is None else inflate.decompress(chunk)
            written += len(data)
            if written > member["bytes"]:
                raise ValueError(f"{url}: {member['name']} inflates past its {member['bytes']} bytes")
            crc = zlib.crc32(data, crc)
            target.write(data)
        if inflate is not None:
            rest = inflate.flush()
            crc = zlib.crc32(rest, crc)
            target.write(rest)
    if crc != member["crc"]:
        raise ValueError(f"{url}: {member['name']} has CRC-32 {crc:08x}, not {member['crc']:08x}")
