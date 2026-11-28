"""Measure how much of a file changed, using sparse-file holes and FIEMAP.

- data_bytes(): bytes that are not holes (a Firecracker diff memory file is
  sparse, so this equals dirty pages * page size).
- changed_bytes(new, old): bytes of `new` whose physical extents differ from
  `old` at the same logical offset. After `cp --reflink`, both files share
  every extent; blocks rewritten later get new physical locations (XFS CoW).
"""
import fcntl
import os
import struct

FS_IOC_FIEMAP = 0xC020660B
FIEMAP_FLAG_SYNC = 0x1
FIEMAP_EXTENT_LAST = 0x1
_HDR = struct.Struct("=QQIIII")       # start, length, flags, mapped, count, reserved
_EXT = struct.Struct("=QQQQQIIII")    # logical, physical, length, r64*2, flags, r32*3
_BATCH = 512


def data_bytes(path):
    total = 0
    fd = os.open(path, os.O_RDONLY)
    try:
        size = os.fstat(fd).st_size
        off = 0
        while off < size:
            try:
                start = os.lseek(fd, off, os.SEEK_DATA)
            except OSError:  # ENXIO: no more data
                break
            end = os.lseek(fd, start, os.SEEK_HOLE)
            total += end - start
            off = end
    finally:
        os.close(fd)
    return total


def extents(path):
    """Return [(logical, physical, length)] for a file."""
    out = []
    with open(path, "rb") as f:
        start = 0
        while True:
            buf = bytearray(_HDR.size + _EXT.size * _BATCH)
            _HDR.pack_into(buf, 0, start, 0xFFFFFFFFFFFFFFFF - start, FIEMAP_FLAG_SYNC, 0, _BATCH, 0)
            fcntl.ioctl(f.fileno(), FS_IOC_FIEMAP, buf)
            mapped = _HDR.unpack_from(buf, 0)[3]
            if mapped == 0:
                break
            last = False
            for i in range(mapped):
                lo, ph, ln, _, _, fl, _, _, _ = _EXT.unpack_from(buf, _HDR.size + i * _EXT.size)
                out.append((lo, ph, ln))
                last = bool(fl & FIEMAP_EXTENT_LAST)
            if last:
                break
            lo, _, ln = out[-1]
            start = lo + ln
    return out


def changed_bytes(new_path, old_path):
    """Bytes of new_path not backed by the same physical blocks as old_path."""
    old = extents(old_path)
    new = extents(new_path)
    # shared = sum of overlaps where logical ranges overlap AND physical-logical delta matches
    old_by_delta = {}
    for lo, ph, ln in old:
        old_by_delta.setdefault(ph - lo, []).append((lo, lo + ln))
    for v in old_by_delta.values():
        v.sort()
    total = sum(ln for _, _, ln in new)
    shared = 0
    for lo, ph, ln in new:
        for a, b in old_by_delta.get(ph - lo, ()):
            if b <= lo:
                continue
            if a >= lo + ln:
                break
            shared += min(b, lo + ln) - max(a, lo)
    return total - shared
