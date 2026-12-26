#!/usr/bin/env python3
"""
Meetchi (மீட்சி, "recovery" in Tamil)  -  free data recovery for hard drives, SSDs,
USB sticks and memory cards. Single file, no dependencies.

Easiest way: download the app for Windows, macOS or Linux from the Releases page,
or run this file with no command. Both open a window that walks you through it:
  python meetchi.py
(Text-only guided mode without a window: python meetchi.py wizard)

Stages, for those who prefer commands
  image    Clone a failing drive to an image file. Reads good areas first,
           skips around bad areas, then goes back and scrapes them sector by
           sector. Resumable. Writes a GNU ddrescue compatible map file.
  scan     Find partitions and file systems (MBR, GPT, lost NTFS volumes).
  recover  Rebuild files with their original names, folders and dates:
             NTFS (Windows drives): including deleted files, with a report of
               whether each deleted file has been overwritten; fragmented,
               sparse and compressed files; damaged boot sector or MFT record
               handled via backups; lost partitions found automatically.
             FAT12/16/32 and exFAT (USB sticks, SD cards, cameras, external
               drives): including deleted files and folders, long file names.
             ext2/3/4 (Linux, most NAS boxes): all existing files.
             WD My Cloud Home and SanDisk ibi: files are stored under random
               IDs; the real names and folders are rebuilt from index.db.
  ios-backup  Photos, WhatsApp media and files from an iPhone/iPad backup
              made by iTunes or Finder, with their real names and dates.
  carve    Signature scan of raw sectors for when the file system is gone
           (JPEG, PNG, GIF, BMP, HEIC, MP4/MOV, AVI, WAV, MP3, PDF,
           DOCX/XLSX/PPTX/ZIP, DOC/XLS/PPT, SQLite, 7z, WEBP). Files are named
           and sorted from their own details: photos by date taken and camera,
           videos by date, music by artist and title, documents by title.

Safety: nothing is ever written to the drive being recovered. If a drive is
failing, image it first and recover from the image. Needs Administrator
(Windows) or root (Linux/macOS) to read whole drives.

Examples (Windows, Administrator prompt)
  python meetchi.py disks
  python meetchi.py image   \\\\.\\PhysicalDrive2  E:\\rescue\\disk.img
  python meetchi.py recover E:\\rescue\\disk.img  E:\\rescue\\files --ext photos
  python meetchi.py carve   E:\\rescue\\disk.img  E:\\rescue\\carved

Examples (Linux / macOS)
  sudo python3 meetchi.py recover /dev/sdb /mnt/big/recovered --deleted-only
"""

import argparse
import bisect
import csv
import operator
import os
import hashlib
import re
import struct
import subprocess
import sys
import time
import zlib
from collections import OrderedDict

VERSION = "3.1.1"
IS_WIN = os.name == "nt"
MiB = 1 << 20

# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def u16(b, o): return int.from_bytes(b[o:o + 2], "little")
def u32(b, o): return int.from_bytes(b[o:o + 4], "little")
def u64(b, o): return int.from_bytes(b[o:o + 8], "little")
def be16(b, o): return int.from_bytes(b[o:o + 2], "big")
def be32(b, o): return int.from_bytes(b[o:o + 4], "big")
def be64(b, o): return int.from_bytes(b[o:o + 8], "big")


def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return ("%d B" % n) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0


def filetime_to_unix(ft):
    if not ft:
        return None
    t = (ft - 116444736000000000) / 1e7
    if t < 0 or t > 4102444800:      # 1970 .. 2100
        return None
    return t


def long_path(p):
    """Allow paths longer than 260 characters on Windows."""
    if not IS_WIN:
        return p
    p = os.path.abspath(p)
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


def safe_name(name):
    name = _BAD_CHARS.sub("_", name).rstrip(" .")
    if not name:
        name = "_"
    if name.split(".")[0].upper() in _WIN_RESERVED:
        name = "_" + name
    if len(name) > 200:
        root, ext = os.path.splitext(name)
        name = root[:200 - len(ext)] + ext
    return name


# Set when this process runs as the worker behind the graphical interface
RUN = {"status": None, "stop": None, "owner": None, "outputs": [], "stopped": False, "select": None,
       "found": {}, "result": {}}


def count_found(name):
    """Tally files by kind (photos, videos...) so the window can show 'found so far'."""
    cat = category_of(name)
    RUN["found"][cat] = RUN["found"].get(cat, 0) + 1


def write_status(**kw):
    if not RUN["status"]:
        return
    import json
    tmp = RUN["status"] + ".tmp"
    try:
        with open(tmp, "w") as f:
            json.dump(kw, f)
        os.replace(tmp, RUN["status"])
    except OSError:
        pass


def check_stop():
    if RUN["stop"] and os.path.exists(RUN["stop"]):
        RUN["stopped"] = True
        raise KeyboardInterrupt


class Progress:
    def __init__(self, label, total):
        self.label, self.total = label, max(1, total)
        self.t0 = time.time()
        self.last = 0
        self.hist = []          # (time, done) over the last couple of minutes, for a steadier estimate

    def show(self, done, extra="", force=False):
        now = time.time()
        if not force and now - self.last < 0.5:
            return
        self.last = now
        check_stop()
        pct = 100.0 * done / self.total
        el = now - self.t0
        rate = done / el if el > 0 else 0
        self.hist.append((now, done))
        while len(self.hist) > 2 and now - self.hist[0][0] > 120:
            self.hist.pop(0)
        t0, d0 = self.hist[0]
        recent = (done - d0) / (now - t0) if now - t0 > 5 else rate
        speed = recent if recent > 0 else rate          # recent speed follows slow patches and bad areas
        eta = (self.total - done) / speed if speed > 0 else 0
        if RUN["status"]:
            write_status(label=self.label.strip(), pct=pct, done=done, total=self.total, rate=speed,
                         eta=eta, extra=extra, found=RUN["found"])
            return
        eta_s = max(0, int(eta))
        eh, erem = divmod(eta_s, 3600)
        em, es = divmod(erem, 60)
        line = "\r%s %5.1f%%  %s/%s  %s/s  ETA %02d:%02d:%02d  %s" % (
            self.label, pct, human(done), human(self.total), human(rate), eh, em, es, extra)
        sys.stdout.write(line[:150].ljust(150))
        sys.stdout.flush()

    def done(self):
        if RUN["status"]:
            return
        sys.stdout.write("\n")
        sys.stdout.flush()


def give_back(path):
    """When the worker runs as root for a normal user, hand recovered files back to that user."""
    if not RUN["owner"] or IS_WIN or not os.path.exists(path):
        return
    uid, gid = RUN["owner"]
    paths = [path]
    if os.path.isdir(path):
        for root, dirs, files in os.walk(path):
            paths.extend(os.path.join(root, n) for n in dirs + files)
    for p in paths:
        try:
            os.chown(p, uid, gid)
        except OSError:
            pass


# --------------------------------------------------------------------------
# reading drives and images
# --------------------------------------------------------------------------

def is_device(path):
    return path.startswith("\\\\.\\") or path.startswith("//./") or path.startswith("/dev/")


def _win_disk_size(fd):
    import ctypes
    import msvcrt
    from ctypes import wintypes
    handle = msvcrt.get_osfhandle(fd)
    out = ctypes.c_longlong(0)
    ret = wintypes.DWORD(0)
    ok = ctypes.windll.kernel32.DeviceIoControl(
        wintypes.HANDLE(handle), 0x0007405C, None, 0,          # IOCTL_DISK_GET_LENGTH_INFO
        ctypes.byref(out), 8, ctypes.byref(ret), None)
    if not ok:
        raise OSError("Could not read disk size (run as Administrator?)")
    return out.value


def _mac_disk_size(fd):
    import fcntl
    import struct
    bs = struct.unpack("I", fcntl.ioctl(fd, 0x40046418, b"\0" * 4))[0]   # DKIOCGETBLOCKSIZE
    bc = struct.unpack("Q", fcntl.ioctl(fd, 0x40086419, b"\0" * 8))[0]   # DKIOCGETBLOCKCOUNT
    return bs * bc


def _sector_size(fd):
    """Logical sector size of a drive (512 or 4096), or None if unknown."""
    try:
        if IS_WIN:
            import ctypes
            import msvcrt
            from ctypes import wintypes
            buf = ctypes.create_string_buffer(256)
            ret = wintypes.DWORD(0)
            ok = ctypes.windll.kernel32.DeviceIoControl(
                wintypes.HANDLE(msvcrt.get_osfhandle(fd)), 0x000700A0, None, 0,   # GET_DRIVE_GEOMETRY_EX
                buf, 256, ctypes.byref(ret), None)
            return u32(buf.raw, 20) if ok else None
        import fcntl
        import struct
        req = 0x40046418 if sys.platform == "darwin" else 0x1268                 # DKIOCGETBLOCKSIZE / BLKSSZGET
        return struct.unpack("I", fcntl.ioctl(fd, req, b"\0" * 4))[0]
    except Exception:
        return None


class Source:
    """Read only access to a drive or image. read() never raises on bad
    sectors: unreadable sectors come back as zeros and are counted."""

    def __init__(self, path, sector=None):
        self.path = path
        self.device = is_device(path)
        self.sector = sector or 512
        self.fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
        if not self.device:
            self.size = os.fstat(self.fd).st_size
        elif IS_WIN:
            self.size = _win_disk_size(self.fd)
        elif sys.platform == "darwin":
            self.size = _mac_disk_size(self.fd)
        else:
            self.size = os.lseek(self.fd, 0, os.SEEK_END)
        if self.device and not sector:
            self.sector = _sector_size(self.fd) or 512
        if self.device and hasattr(os, "posix_fadvise"):
            try:   # stop the kernel reading ahead into bad areas
                os.posix_fadvise(self.fd, 0, 0, os.POSIX_FADV_RANDOM)
            except OSError:
                pass
        self.bad = []          # sorted [start, end) unreadable ranges, from the map file
        self.read_errors = 0
        self.readonly = True
        import threading
        self._io_lock = threading.Lock()
        self.verify_readonly()

    def verify_readonly(self):
        """Verify the underlying file descriptor is open in read-only mode."""
        if self.fd is None:
            raise ValueError("Source is closed")
        if not self.readonly:
            raise RuntimeError("Source must be read-only")
        if not IS_WIN:
            try:
                import fcntl
                flags = fcntl.fcntl(self.fd, fcntl.F_GETFL)
                if (flags & os.O_ACCMODE) != os.O_RDONLY:
                    raise RuntimeError("Source descriptor is not read-only")
            except (ImportError, OSError):
                pass
        return True

    def raw_read(self, off, n):
        if hasattr(os, "pread"):
            return os.pread(self.fd, n, off)
        with self._io_lock:
            os.lseek(self.fd, off, os.SEEK_SET)
            return os.read(self.fd, n)

    def _read_exact(self, off, n):
        out = bytearray()
        while len(out) < n:
            chunk = self.raw_read(off + len(out), n - len(out))
            if not chunk:
                break
            out += chunk
        if len(out) < n:
            out += bytes(n - len(out))
        return bytes(out)

    def read(self, off, n):
        if off < 0:
            n += off
            off = 0
        if n <= 0 or off >= self.size:
            return b""
        n = min(n, self.size - off)
        s = self.sector
        a = off - off % s
        e = min(-(-(off + n) // s) * s, self.size)
        try:
            data = self._read_exact(a, e - a)
        except OSError:
            parts = []
            for p in range(a, e, s):
                try:
                    parts.append(self._read_exact(p, min(s, e - p)))
                except OSError:
                    self.read_errors += 1
                    parts.append(bytes(min(s, e - p)))
            data = b"".join(parts)
        return data[off - a:off - a + n]

    def damaged(self, off, n):
        """True if [off, off+n) touches a sector the imager could not read."""
        bad = self.bad
        if not bad:
            return False
        lo, hi = 0, len(bad)
        while lo < hi:
            mid = (lo + hi) // 2
            if bad[mid][1] <= off:
                lo = mid + 1
            else:
                hi = mid
        return lo < len(bad) and bad[lo][0] < off + n

    def close(self):
        if getattr(self, "fd", None) is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()

    def load_map(self, map_path):
        if map_path and os.path.exists(map_path):
            m = RescueMap.load(map_path, self.size)
            self.bad = [(s, e) for s, e, st in m.blocks if st != "+"]
            return True
        return False


def open_source(path, map_path=None, sector=None):
    src = Source(path, sector)
    if src.device:
        print("WARNING: reading the drive directly. If it is failing, image it first with the 'image' command.")
    mp = map_path or (path + ".map")
    if not src.device and src.load_map(mp):
        bad = sum(e - s for s, e in src.bad)
        print("Loaded map %s: %s of the image could not be read from the drive" % (mp, human(bad)))
    return src


# --------------------------------------------------------------------------
# rescue map (GNU ddrescue mapfile format)
# --------------------------------------------------------------------------

class RescueMap:
    """'?' not tried  '*' failed big read, not yet scraped  '-' bad sector  '+' rescued"""

    def __init__(self, size):
        self.size = size
        self.blocks = [[0, size, "?"]] if size else []
        self.cur_pos, self.cur_pass = 0, 1

    def _find(self, pos):
        B = self.blocks
        lo, hi = 0, len(B) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if B[mid][0] <= pos:
                lo = mid
            else:
                hi = mid - 1
        return lo

    def set(self, s, e, st):
        if s >= e:
            return
        B = self.blocks
        i, j = self._find(s), self._find(e - 1)
        new = []
        if B[i][0] < s:
            new.append([B[i][0], s, B[i][2]])
        new.append([s, e, st])
        if e < B[j][1]:
            new.append([e, B[j][1], B[j][2]])
        lo, hi = i, j + 1
        if lo > 0 and B[lo - 1][2] == new[0][2]:
            new[0][0] = B[lo - 1][0]
            lo -= 1
        if hi < len(B) and B[hi][2] == new[-1][2]:
            new[-1][1] = B[hi][1]
            hi += 1
        merged = []
        for b in new:
            if merged and merged[-1][2] == b[2]:
                merged[-1][1] = b[1]
            else:
                merged.append(b)
        B[lo:hi] = merged

    def ranges(self, st):
        return [(s, e) for s, e, x in self.blocks if x == st]

    def total(self, st):
        return sum(e - s for s, e, x in self.blocks if x == st)

    def save(self, path):
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write("# Mapfile. Created by Meetchi %s\n" % VERSION)
            f.write("# current_pos  current_status  current_pass\n")
            f.write("0x%08X     ?               %d\n" % (self.cur_pos, self.cur_pass))
            f.write("#      pos        size  status\n")
            for s, e, st in self.blocks:
                f.write("0x%08X  0x%08X  %s\n" % (s, e - s, st))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)

    @classmethod
    def load(cls, path, size):
        m = cls(size)
        rows, first = [], True
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                if first:
                    first = False
                    m.cur_pos = int(parts[0], 0)
                    if len(parts) > 2:
                        m.cur_pass = int(parts[2])
                    continue
                pos, sz, st = int(parts[0], 0), int(parts[1], 0), parts[2]
                if st == "/":
                    st = "*"
                rows.append((pos, sz, st))
        for pos, sz, st in rows:
            if pos < size:
                m.set(pos, min(pos + sz, size), st)
        return m


# --------------------------------------------------------------------------
# stage 1: imaging
# --------------------------------------------------------------------------

def _set_sparse_windows(fd):
    """Mark an open file handle as sparse on Windows NTFS (best-effort)."""
    if not IS_WIN:
        return
    try:
        import ctypes
        import msvcrt
        handle = msvcrt.get_osfhandle(fd)
        returned = ctypes.c_uint32(0)
        ctypes.windll.kernel32.DeviceIoControl(
            ctypes.c_void_p(handle), 0x000900C4, None, 0, None, 0, ctypes.byref(returned), None
        )
    except Exception:
        pass


def cmd_image(a):
    if not getattr(a, "allow_same_disk", False):
        _check_same_disk([a.source], os.path.dirname(os.path.abspath(a.dest)))
    src = Source(a.source, a.sector or None)
    size = src.size
    if size <= 0:
        src.close()
        sys.exit("Could not determine the size of %s" % a.source)
    if os.path.abspath(a.source) == os.path.abspath(a.dest):
        src.close()
        sys.exit("Source and destination are the same.")
    map_path = a.map or (a.dest + ".map")
    RUN["outputs"] += [a.dest, map_path]
    rmap = RescueMap.load(map_path, size) if os.path.exists(map_path) else RescueMap(size)
    if os.path.exists(map_path):
        print("Resuming from %s (%s already rescued)" % (map_path, human(rmap.total("+"))))
    out = os.open(a.dest, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    if getattr(a, "sparse", False):
        _set_sparse_windows(out)
    sec = src.sector
    block = max(sec, (a.block_kib * 1024) // sec * sec)
    print("Source: %s  (%s)" % (a.source, human(size)))
    print("Image : %s\nMap   : %s\nPress Ctrl+C at any time; run the same command again to resume.\n" % (a.dest, map_path))

    def write(off, data):
        if hasattr(os, "pwrite"):
            written = 0
            while written < len(data):
                n = os.pwrite(out, data[written:], off + written)
                if n <= 0:
                    raise OSError("short write to image")
                written += n
        else:
            os.lseek(out, off, os.SEEK_SET)
            written = 0
            while written < len(data):
                n = os.write(out, data[written:])
                if n <= 0:
                    raise OSError("short write to image")
                written += n

    state = {"saved": time.time()}

    def checkpoint(force=False):
        if force or time.time() - state["saved"] > 30:
            rmap.save(map_path)
            state["saved"] = time.time()

    def stats():
        return "ok %s  bad %s  pending %s%s" % (
            human(rmap.total("+")), human(rmap.total("-")),
            human(rmap.total("?") + rmap.total("*")),
            ("  slow areas skipped %d" % state["slow"]) if state.get("slow") else "")

    def try_read(pos, n):
        try:
            data = src._read_exact(pos, n)
            return data
        except OSError:
            return None

    zero_block = bytes(block)

    def put(off, data):
        """Write, leaving runs of zeros as holes so the image only takes the space the data needs."""
        if getattr(a, "sparse", False) and data == zero_block[:len(data)]:
            return
        write(off, data)

    def copy_pass(label, st, skipping, reverse=False):
        todo = rmap.ranges(st)
        if not todo:
            return
        prog = Progress(label, sum(e - s for s, e in todo))
        done = 0
        min_skip, max_skip = 64 * 1024, max(64 * 1024, min(size // 100, 1 << 30))
        if reverse:
            todo = todo[::-1]
        for s, e in todo:
            skip = min_skip
            pos = e if reverse else s
            while (pos > s) if reverse else (pos < e):
                if reverse:
                    n = min(block, pos - s)
                    p0 = pos - n
                else:
                    n = min(block, e - pos)
                    p0 = pos
                t0 = time.time()
                data = try_read(p0, n)
                slow = time.time() - t0 > getattr(a, "slow", 0) > 0
                if data is not None:
                    put(p0, data)
                    rmap.set(p0, p0 + n, "+")
                    if skipping and slow:   # a struggling area: leave the rest of it for later
                        jump = min(skip, (p0 - s) if reverse else (e - p0 - n))
                        jump -= jump % sec
                        n += jump
                        skip = min(skip * 2, max_skip)
                        state["slow"] = state.get("slow", 0) + 1
                    else:
                        skip = min_skip
                else:
                    rmap.set(p0, p0 + n, "*")
                    if skipping:      # jump past the bad area, come back later
                        jump = min(skip, (p0 - s) if reverse else (e - p0 - n))
                        jump -= jump % sec
                        n += jump
                        skip = min(skip * 2, max_skip)
                pos = (pos - n) if reverse else (pos + n)
                done += n
                rmap.cur_pos = pos
                prog.show(done, stats())
                checkpoint()
        prog.show(done, stats(), force=True)
        prog.done()

    def scrape_pass(label, st, tries):
        todo = rmap.ranges(st)
        if not todo:
            return
        prog = Progress(label, sum(e - s for s, e in todo))
        done = 0
        for s, e in todo:
            for p in range(s, e, sec):
                n = min(sec, e - p)
                data = None
                for _ in range(tries):
                    data = try_read(p, n)
                    if data is not None:
                        break
                if data is not None:
                    put(p, data)
                    rmap.set(p, p + n, "+")
                else:
                    rmap.set(p, p + n, "-")
                done += n
                prog.show(done, stats())
                checkpoint()
        prog.show(done, stats(), force=True)
        prog.done()

    try:
        rmap.cur_pass = 1
        copy_pass("Pass 1 copy  ", "?", skipping=True)
        rmap.cur_pass = 2
        copy_pass("Pass 2 back  ", "?", skipping=False, reverse=True)
        rmap.cur_pass = 3
        scrape_pass("Pass 3 scrape", "*", tries=1)
        for r in range(a.retries):
            rmap.cur_pass = 4 + r
            scrape_pass("Retry %d/%d   " % (r + 1, a.retries), "-", tries=1)
    except KeyboardInterrupt:
        RUN["stopped"] = True
        print("\nStopped. Progress saved; run the same command to resume.")
    finally:
        checkpoint(force=True)
        try:
            if os.fstat(out).st_size < size:
                os.ftruncate(out, size)
        except OSError:
            pass
        os.close(out)
        src.close()
    print("\nRescued %s of %s. Unreadable: %s." % (human(rmap.total("+")), human(size), human(rmap.total("-"))))
    if rmap.total("-"):
        print("Unreadable areas are zero filled in the image and recorded in the map; "
              "'recover' will flag any file that touches them.")


# --------------------------------------------------------------------------
# stage 2: partitions
# --------------------------------------------------------------------------

MBR_TYPES = {0x07: "NTFS/exFAT", 0x0B: "FAT32", 0x0C: "FAT32", 0x0E: "FAT16", 0x83: "Linux",
             0x27: "Windows recovery", 0xAF: "Mac HFS+", 0x82: "Linux swap", 0x17: "Hidden NTFS"}
GPT_TYPES = {"EBD0A0A2-B9E5-4433-87C0-68B6B72699C7": "Basic data",
             "E3C9E316-0B5C-4DB8-817D-F92DF00215AE": "Microsoft reserved",
             "DE94BBA4-06D1-4D40-A16A-BFD50179D6AC": "Windows recovery",
             "C12A7328-F81F-11D2-BA4B-00A0C93EC93B": "EFI system",
             "0FC63DAF-8483-4772-8E79-3D69D8477DE4": "Linux",
             "A19D880F-05FC-4D3B-A006-743F0F84911E": "Linux RAID",
             "E6D6D379-F507-44C2-A23C-238F2A3DF928": "Linux LVM",
             "0657FD6D-A4AB-43C4-84E5-0933C84B4F4F": "Linux swap",
             "48465300-0000-11AA-AA11-00306543ECAC": "Mac HFS+",
             "7C3457EF-0000-11AA-AA11-00306543ECAC": "Mac APFS"}


def guid_str(b):
    d1, d2, d3 = u32(b, 0), u16(b, 4), u16(b, 6)
    return "%08X-%04X-%04X-%s-%s" % (d1, d2, d3, b[8:10].hex().upper(), b[10:16].hex().upper())


def ntfs_boot_ok(bs):
    if len(bs) < 512 or bs[3:11] != b"NTFS    ":
        return False
    bps = u16(bs, 11)
    spc = bs[13]
    return bps in (512, 1024, 2048, 4096) and spc != 0 and u64(bs, 0x28) > 0 and u64(bs, 0x30) > 0


ENCRYPTED_HELP = {
    "BitLocker": "BitLocker encrypted and still locked. Give its recovery key or password (--recovery-key, or "
                 "the window asks), or unlock it in Windows and recover from its drive letter.",
    "LUKS": "Linux LUKS encrypted. Unlock it on Linux (cryptsetup open), then recover from /dev/mapper/NAME.",
}


def detect_fs(src, off, size):
    bs = src.read(off, 512)
    if bs[3:11] == b"-FVE-FS-":
        return "BitLocker", off
    if bs[:6] == b"LUKS\xba\xbe":
        return "LUKS", off
    if ntfs_boot_ok(bs):
        return "NTFS", off
    if bs[3:11] == b"EXFAT   ":
        return "exFAT", off
    if bs[82:90] == b"FAT32   " or bs[54:59] in (b"FAT16", b"FAT12") or (
            bs[510:512] == b"\x55\xaa" and bs[0] in (0xEB, 0xE9) and u16(bs, 11) in (512, 1024, 2048, 4096)
            and bs[13] and bs[16] in (1, 2) and (u16(bs, 22) or u32(bs, 36))):
        try:
            return FAT(src, off).kind, off
        except ValueError:
            pass
    sb = src.read(off + 1024, 128)
    if len(sb) >= 58 and u16(sb, 56) == 0xEF53:
        return "ext2/3/4", off
    for bs_try in (4096, 1024, 2048):          # main ext4 record wiped or unreadable: look for a backup copy
        for g in (1, 3, 5):
            bo = (g * 8 * bs_try + (1 if bs_try == 1024 else 0)) * bs_try
            if size and bo + 1024 > size:
                continue
            b = src.read(off + bo, 1024)
            if len(b) == 1024 and u16(b, 56) == 0xEF53 and (1024 << u32(b, 24)) == bs_try and u16(b, 90) == g:
                return "ext2/3/4 (backup record)", off
    if src.read(off + 32, 4) == b"NXSB":
        return "APFS", off
    if src.read(off + 0x10040, 8) == b"_BHRfS_M":
        return "Btrfs", off
    if src.read(off, 4) == b"XFSB":
        return "XFS", off
    zl = src.read(off + 16384, 12)
    if zl[:4] == b"\x01\x01\x00\x00" and zl[4:12] == b"\0\0\0\0\0\0\0\x01" and zfs_label(src, off):
        return "ZFS", off
    if hfs_find(src, off, size) is not None:
        return ("HFSX" if b"HX" in (src.read(off + 1024, 2), src.read(off + (size or 0) - 1024, 2)) else "HFS+"), off
    if size and size > 1024:                   # damaged NTFS boot sector: try the backup copy
        for back in (off + size - 512, off + size - 4096):
            if ntfs_boot_ok(src.read(back, 512)):
                return "NTFS (backup boot sector)", back
    return "unknown", off


def find_partitions(src):
    parts = []
    mbr = src.read(0, 512)
    gpt = False
    lba = src.sector if src.device else 512
    if ntfs_boot_ok(mbr):          # whole disk formatted with no partition table
        parts.append({"start": 0, "size": src.size, "type": "No partition table"})
    elif mbr[510:512] == b"\x55\xaa":
        for i in range(4):
            e = mbr[446 + 16 * i:462 + 16 * i]
            pt, lba_, cnt = e[4], u32(e, 8), u32(e, 12)
            if pt == 0xEE:
                gpt = True
            elif pt in (0x05, 0x0F, 0x85):
                ebr_base, ebr = lba_, lba_
                for _ in range(128):
                    b = src.read(ebr * lba, 512)
                    if b[510:512] != b"\x55\xaa":
                        break
                    e1, e2 = b[446:462], b[462:478]
                    if e1[4] and u32(e1, 12):
                        parts.append({"start": (ebr + u32(e1, 8)) * lba, "size": u32(e1, 12) * lba,
                                      "type": MBR_TYPES.get(e1[4], "type 0x%02X" % e1[4])})
                    if not e2[4] or not u32(e2, 8):
                        break
                    ebr = ebr_base + u32(e2, 8)
            elif pt and cnt:
                parts.append({"start": lba_ * lba, "size": cnt * lba,
                              "type": MBR_TYPES.get(pt, "type 0x%02X" % pt)})
    if gpt or not parts:
        for ss in ((src.sector, 512, 4096) if src.device else (512, 4096)):
            hdr = src.read(ss, 512)
            if hdr[:8] != b"EFI PART":
                continue
            elba, num, esz = u64(hdr, 72), u32(hdr, 80), u32(hdr, 84)
            if esz < 128 or num > 4096:
                continue
            table = src.read(elba * ss, num * esz)
            for i in range(num):
                e = table[i * esz:(i + 1) * esz]
                if len(e) < 128 or e[:16] == bytes(16):
                    continue
                first, last = u64(e, 32), u64(e, 40)
                name = e[56:128].decode("utf-16le", "replace").split("\x00")[0]
                tg = guid_str(e[:16])
                parts.append({"start": first * ss, "size": (last - first + 1) * ss,
                              "type": GPT_TYPES.get(tg, tg) + (" '%s'" % name if name else "")})
            break
    if not parts:                  # no partition table: whole disk may be one file system
        fs, boot = detect_fs(src, 0, src.size)
        if fs != "unknown":
            parts.append({"start": 0, "size": src.size, "type": "No partition table"})
    for p in parts:
        p["fs"], p["boot"] = detect_fs(src, p["start"], p["size"])
        if p["fs"] == "unknown" and "Mac APFS" in p["type"]:
            p["fs"] = "APFS"                 # damaged start; the reader will look for surviving copies
    return parts


def deep_find_ntfs(src):
    """Search the whole image for NTFS boot sectors (primary or backup)."""
    found = {}
    blk = 64 * MiB
    prog = Progress("Deep scan", src.size)
    pos = 0
    while pos < src.size:
        buf = src.read(pos, blk + 16)
        i = buf.find(b"NTFS    ")
        while i != -1:
            off = pos + i - 3
            if i >= 3 and off % 512 == 0 and off < pos + blk:
                bs = buf[i - 3:i - 3 + 512]
                if len(bs) < 512:
                    bs = src.read(off, 512)
                if ntfs_boot_ok(bs) and bs[510:512] == b"\x55\xaa":
                    bps, tot = u16(bs, 11), u64(bs, 0x28)
                    spc = bs[13] if bs[13] <= 128 else 1 << (256 - bs[13])
                    cl = bps * spc
                    for start, kind in ((off, "primary"), (off - tot * bps, "backup")):
                        if start < 0 or start in found:
                            continue
                        mft = src.read(start + u64(bs, 0x30) * cl, 4)
                        mirr = src.read(start + u64(bs, 0x38) * cl, 4)
                        if mft == b"FILE" or mirr == b"FILE":
                            found[start] = {"start": start, "size": (tot + 1) * bps, "boot": off,
                                            "kind": kind}
            i = buf.find(b"NTFS    ", i + 1)
        pos += blk
        prog.show(min(pos, src.size), "%d volume(s) found" % len(found))
    prog.show(src.size, "%d volume(s) found" % len(found), force=True)
    prog.done()
    return sorted(found.values(), key=lambda x: x["start"])


def cmd_scan(a):
    src = open_source(a.image, a.map)
    alsos = [open_source(p) for p in (getattr(a, "also", None) or [])]
    print("Size: %s (%d bytes)\n" % (human(src.size), src.size))
    parts = discover_volumes([src] + alsos)
    if not parts:
        print("No partition table found.")
    for n, p in enumerate(parts, 1):
        where = "" if p.get("src") in (src, None) else "  on %s" % p["src"].path
        print("Partition %d: start %d  size %s  %s  file system: %s%s" % (
            n, p["start"], human(p["size"]), p["type"], p["fs"], where))
        src_p = p.get("src", src)
        if p["fs"] == "Btrfs":
            try:
                b = Btrfs(src_p, p["start"], p.get("extra", ()))
                subs = [r.get("name") for t, r in b.roots().items() if t != 5]
                print("    label '%s', %d subvolume(s)%s" % (b.label, len(subs),
                                                         (": " + ", ".join(sorted(x for x in subs if x)[:8])) if subs else ""))
            except ValueError as e:
                print("    unreadable: %s" % e)
        if p["fs"] == "ZFS":
            try:
                zp = ZPool([(src_p, p["start"])] + list(p.get("extra", ())))
                names = [d[0] for d in zp.datasets() if d[3] == "fs"]
                print("    pool '%s', %d file system(s): %s%s" % (zp.name, len(names), ", ".join(names[:8]),
                                                              (", %d disk(s) missing" % zp.missing) if zp.missing else ""))
            except (ValueError, IndexError, struct.error) as e:
                print("    unreadable: %s" % e)
        if p["boot"] != p["start"]:
            print("    primary boot sector damaged, backup found at offset %d" % p["boot"])
        if p["fs"] in ENCRYPTED_HELP:
            print("    " + ENCRYPTED_HELP[p["fs"]])
        if p["fs"] == "APFS":
            try:
                for v in APFS(src_p, p["start"]).volumes():
                    print("    volume '%s'%s, %s used%s" % (v.name, (" (%s)" % v.role_name) if v.role_name else "",
                                                       human(v.used), ", FileVault encrypted" if v.encrypted else ""))
            except ValueError as e:
                print("    container damaged (%s); 'recover --thorough' rebuilds it from what's left" % e)
        if p["fs"].startswith("ext"):
            try:
                if is_mch(Ext4(src_p, p["start"])):
                    print("    WD My Cloud Home / SanDisk ibi data partition (names will be rebuilt)")
            except ValueError:
                pass
    if a.deep:
        print()
        vols = find_lost_volumes(src, [(p["start"], p["fs"]) for p in parts if p.get("src") in (src, None)])
        for v in vols:
            print("Lost %s partition at offset %d  size %s" % (v["fs"], v["start"], human(v["size"] or 0)))
        if vols:
            print("\nTo recover from them: python meetchi.py recover \"%s\" OUTDIR --search-lost" % a.image)
        else:
            print("No lost partitions found. Use 'carve' to pull files out by their content.")
    elif not any(p["fs"].startswith(("NTFS", "ext", "FAT", "exFAT", "APFS", "HFS", "Btrfs", "XFS", "ZFS")) for p in parts):
        print("\nNo readable volume. Try 'scan --deep', or 'carve'.")


# --------------------------------------------------------------------------
# stage 3: NTFS recovery
# --------------------------------------------------------------------------

def parse_runs(buf):
    runs, lcn, off = [], 0, 0
    while off < len(buf):
        h = buf[off]
        if h == 0:
            break
        ls, os_ = h & 0x0F, h >> 4
        off += 1
        if ls == 0 or off + ls + os_ > len(buf):
            break
        length = int.from_bytes(buf[off:off + ls], "little")
        off += ls
        if os_ == 0:
            runs.append((None, length))
        else:
            lcn += int.from_bytes(buf[off:off + os_], "little", signed=True)
            off += os_
            runs.append((lcn, length))
    return runs


def lznt1_decompress(data, out_len):
    out = bytearray()
    i = 0
    while i + 2 <= len(data) and len(out) < out_len:
        hdr = u16(data, i)
        i += 2
        if hdr == 0:
            break
        size = (hdr & 0x0FFF) + 1
        chunk = data[i:i + size]
        i += size
        if not hdr & 0x8000:
            out += chunk
            continue
        cstart = len(out)
        j = 0
        while j < len(chunk):
            flags = chunk[j]
            j += 1
            for bit in range(8):
                if j >= len(chunk):
                    break
                if not (flags >> bit) & 1:
                    out.append(chunk[j])
                    j += 1
                else:
                    if j + 1 >= len(chunk):
                        j = len(chunk)
                        break
                    tok = u16(chunk, j)
                    j += 2
                    lg, p = 0, len(out) - cstart - 1
                    while p >= 0x10:
                        lg += 1
                        p >>= 1
                    disp = (tok >> (12 - lg)) + 1
                    length = (tok & (0xFFF >> lg)) + 3
                    src_pos = len(out) - disp
                    if src_pos < cstart:
                        return bytes(out)        # corrupt stream
                    for k in range(length):
                        out.append(out[src_pos + k])
    return bytes(out[:out_len])


class Rec:
    __slots__ = ("recno", "seq", "in_use", "is_dir", "base", "names", "pieces", "resident",
                 "size", "init", "cu", "dflags", "mtime", "atime", "ctime", "attrlist", "torn")

    def __init__(self, recno):
        self.recno = recno
        self.names = []
        self.pieces = []
        self.resident = None
        self.size = 0
        self.init = None
        self.cu = 0
        self.dflags = 0
        self.mtime = self.atime = self.ctime = None
        self.attrlist = None
        self.torn = False

    def best_name(self):
        best = None
        for n in self.names:          # (parent, pseq, name, namespace, mtime)
            if n[3] != 2:
                return n
            best = n
        return best


class NTFS:
    def __init__(self, src, start, boot_at=None):
        self.src, self.start = src, start
        bs = src.read(boot_at if boot_at is not None else start, 512)
        if not ntfs_boot_ok(bs):
            raise ValueError("No valid NTFS boot sector at offset %d" % (boot_at or start))
        self.bps = u16(bs, 11)
        spc = bs[13] if bs[13] <= 128 else 1 << (256 - bs[13])
        self.cs = self.bps * spc
        self.total_clusters = (u64(bs, 0x28) * self.bps) // self.cs
        self.vol_size = u64(bs, 0x28) * self.bps
        self.mft_lcn, self.mirr_lcn = u64(bs, 0x30), u64(bs, 0x38)
        c = bs[0x40] if bs[0x40] < 128 else bs[0x40] - 256
        self.rs = c * self.cs if c > 0 else 1 << (-c)
        self.serial = u64(bs, 0x48)
        self.recs = {}
        self.ext = {}
        self.bitmap = None
        self.dcache = {}
        self._load_mft()

    # -- low level --
    def read_cl(self, lcn, n):
        return self.src.read(self.start + lcn * self.cs, n)

    @staticmethod
    def fixup(raw):
        usa_off, usa_cnt = u16(raw, 4), u16(raw, 6)
        rec = bytearray(raw)
        ok = True
        if usa_off + 2 * usa_cnt > len(raw):
            return bytes(rec), False
        usn = raw[usa_off:usa_off + 2]
        for i in range(1, usa_cnt):
            end = i * 512
            if end > len(rec):
                break
            if rec[end - 2:end] != usn:
                ok = False
            rec[end - 2:end] = raw[usa_off + 2 * i:usa_off + 2 * i + 2]
        return bytes(rec), ok

    def parse_record(self, raw, recno):
        if raw[:4] != b"FILE":
            return None
        rec, ok = self.fixup(raw)
        r = Rec(recno)
        r.torn = not ok
        r.seq = u16(rec, 0x10)
        fl = u16(rec, 0x16)
        r.in_use, r.is_dir = bool(fl & 1), bool(fl & 2)
        r.base = u64(rec, 0x20) & 0xFFFFFFFFFFFF
        off = u16(rec, 0x14)
        used = min(u32(rec, 0x18) or len(rec), len(rec))
        while off + 16 <= used:
            at = u32(rec, off)
            if at in (0xFFFFFFFF, 0):
                break
            alen = u32(rec, off + 4)
            if alen < 16 or off + alen > used:
                break
            nonres, nlen, aflags = rec[off + 8], rec[off + 9], u16(rec, off + 12)
            val = None
            if not nonres:
                vlen, voff = u32(rec, off + 16), u16(rec, off + 20)
                val = rec[off + voff:off + voff + vlen]
            if at == 0x10 and val is not None and len(val) >= 32:
                r.ctime, r.mtime, r.atime = (filetime_to_unix(u64(val, 0)), filetime_to_unix(u64(val, 8)),
                                             filetime_to_unix(u64(val, 24)))
            elif at == 0x30 and val is not None and len(val) >= 66:
                pref, nl, ns = u64(val, 0), val[64], val[65]
                nm = val[66:66 + 2 * nl].decode("utf-16le", "replace")
                r.names.append((pref & 0xFFFFFFFFFFFF, pref >> 48, nm, ns, filetime_to_unix(u64(val, 16))))
            elif at == 0x80 and nlen == 0:
                if nonres:
                    svcn, roff = u64(rec, off + 16), u16(rec, off + 32)
                    if svcn == 0:
                        r.size, r.init, r.cu, r.dflags = (u64(rec, off + 48), u64(rec, off + 56),
                                                          u16(rec, off + 34), aflags)
                    r.pieces.append((svcn, parse_runs(rec[off + roff:off + alen])))
                else:
                    r.resident, r.size, r.dflags = bytes(val), len(val), aflags
            elif at == 0x20:
                if val is not None:
                    r.attrlist = ("res", bytes(val))
                else:
                    r.attrlist = ("nonres", parse_runs(rec[off + u16(rec, off + 32):off + alen]),
                                  u64(rec, off + 48))
            off += alen
        return r

    def runs_of(self, pieces):
        out = []
        for svcn, runs in sorted(pieces, key=lambda p: p[0]):
            v = svcn
            for lcn, n in runs:
                out.append((v, lcn, n))
                v += n
        return out

    def read_runs(self, runs, size):
        buf = bytearray()
        for v, lcn, n in runs:
            if len(buf) >= size:
                break
            if len(buf) < v * self.cs:
                buf += bytes(v * self.cs - len(buf))
            want = min(n * self.cs, size - len(buf))
            buf += bytes(want) if lcn is None else self.read_cl(lcn, want)
        return bytes(buf[:size])

    # -- MFT --
    def _mft_ext_from_runs(self, runs):
        ext, pos = [], 0
        for v, lcn, n in runs:
            pos = v * self.cs
            ext.append((pos, None if lcn is None else self.start + lcn * self.cs, n * self.cs))
        return ext

    def _rec_offset(self, recno):
        p = recno * self.rs
        for moff, aoff, ln in self.mft_ext:
            if moff <= p < moff + ln and aoff is not None:
                return aoff + (p - moff)
        return None

    def _load_mft(self):
        last_err = "MFT not readable"
        for lcn in (self.mft_lcn, self.mirr_lcn):
            r = self.parse_record(self.read_cl(lcn, self.rs), 0)
            if not r or not r.pieces:
                continue
            self.mft_size = r.size
            pieces = list(r.pieces)
            self.mft_ext = self._mft_ext_from_runs(self.runs_of(pieces))
            if r.attrlist:          # heavily fragmented MFT: $DATA continues in other records
                if r.attrlist[0] == "res":
                    al = r.attrlist[1]
                else:
                    al = self.read_runs(self._seq_runs(r.attrlist[1]), r.attrlist[2])
                o = 0
                while o + 26 <= len(al):
                    t, ln = u32(al, o), u16(al, o + 4)
                    if ln == 0:
                        break
                    ref = u64(al, o + 16) & 0xFFFFFFFFFFFF
                    if t == 0x80 and ref != 0 and al[o + 6] == 0:
                        ro = self._rec_offset(ref)
                        if ro is not None:
                            er = self.parse_record(self.src.read(ro, self.rs), ref)
                            if er:
                                for pc in er.pieces:
                                    if pc not in pieces:
                                        pieces.append(pc)
                                self.mft_ext = self._mft_ext_from_runs(self.runs_of(pieces))
                    o += ln
            if lcn == self.mirr_lcn:
                print("  note: $MFT record 0 was unreadable, used the $MFTMirr copy")
            return
        raise ValueError(last_err)

    @staticmethod
    def _seq_runs(runs):
        out, v = [], 0
        for lcn, n in runs:
            out.append((v, lcn, n))
            v += n
        return out

    def scan(self, show=True):
        nrec = self.mft_size // self.rs
        prog = Progress("Reading MFT  ", nrec * self.rs) if show else None
        seen = 0
        for moff, aoff, ln in self.mft_ext:
            if aoff is None:
                continue
            first, count = moff // self.rs, ln // self.rs
            for b in range(0, count, 1024):
                k = min(1024, count - b)
                data = self.src.read(aoff + b * self.rs, k * self.rs)
                for i in range(k):
                    recno = first + b + i
                    if recno >= nrec:
                        break
                    r = self.parse_record(data[i * self.rs:(i + 1) * self.rs], recno)
                    if r is None:
                        continue
                    if r.base:
                        if r.pieces or r.names or r.resident is not None:
                            self.ext.setdefault(r.base, []).append(r)
                        continue
                    if r.names or r.attrlist or r.pieces or recno < 16:
                        self.recs[recno] = r
                seen += k * self.rs
                if prog:
                    prog.show(min(seen, nrec * self.rs), "%d entries" % len(self.recs))
        if prog:
            prog.show(nrec * self.rs, "%d entries" % len(self.recs), force=True)
            prog.done()
        for base, exts in self.ext.items():
            r = self.recs.get(base)
            if r is None:
                continue
            for e in exts:
                if e.in_use != r.in_use:      # extension record left over from an older file
                    continue
                r.names.extend(e.names)
                if r.resident is None:
                    have = {p[0] for p in r.pieces}
                    r.pieces.extend(p for p in e.pieces if p[0] not in have)
                    if e.resident is not None and not r.pieces:
                        r.resident, r.size, r.dflags = e.resident, e.size, e.dflags
                    elif any(p[0] == 0 for p in e.pieces):
                        r.size, r.init, r.cu, r.dflags = e.size, e.init, e.cu, e.dflags
        self._load_bitmap()

    def _load_bitmap(self):
        r = self.recs.get(6)
        try:
            if r is not None and r.pieces:
                self.bitmap = self.read_runs(self.runs_of(r.pieces), r.size)
            elif r is not None and r.resident is not None:
                self.bitmap = r.resident
        except Exception:
            self.bitmap = None

    def cluster_allocated(self, lcn):
        if not self.bitmap or lcn // 8 >= len(self.bitmap):
            return False
        return bool(self.bitmap[lcn // 8] >> (lcn % 8) & 1)

    def allocated_fraction(self, runs):
        if not self.bitmap:
            return None
        tot = used = 0
        for v, lcn, n in runs:
            if lcn is None or n <= 0:
                continue
            seg = self.bitmap[lcn // 8:(lcn + n + 7) // 8 + 1]
            x = (int.from_bytes(seg, "little") >> (lcn % 8)) & ((1 << n) - 1)
            used += bin(x).count("1")
            tot += n
        return used / tot if tot else 0.0

    # -- paths --
    @staticmethod
    def _seq_ok(p, pseq):
        return pseq == 0 or p.seq == pseq or (not p.in_use and (p.seq - 1) & 0xFFFF == pseq)

    def dir_info(self, recno, pseq):
        """Returns (path components, orphan, any folder deleted) for folder recno."""
        chain, cur, expect, seen = [], recno, pseq, set()
        while True:
            if cur == 5:
                base = ([], False, False)
                break
            p = self.recs.get(cur)
            if (p is None or not p.is_dir or not p.names or cur in seen
                    or not self._seq_ok(p, expect)):
                base = (["_orphaned", "folder_%d" % cur], True, False)
                break
            if cur in self.dcache:
                base = self.dcache[cur]
                break
            seen.add(cur)
            chain.append(p)
            n = p.best_name()
            cur, expect = n[0], n[1]
        comps, orph, dele = base
        for p in reversed(chain):
            comps = comps + [safe_name(p.best_name()[2])]
            dele = dele or not p.in_use
            self.dcache[p.recno] = (comps, orph, dele)
        return comps, orph, dele

    def files(self, include_system=False):
        for recno, r in self.recs.items():
            if r.is_dir or not r.names or recno < 24:
                continue
            n = r.best_name()
            comps, orph, ddel = self.dir_info(n[0], n[1])
            if not include_system and comps and (comps[0].lower() in ("$extend", "system volume information")):
                continue
            yield r, comps, safe_name(n[2]), (not r.in_use) or ddel, orph

    # -- extraction --
    def condition(self, r, deleted):
        notes = []
        if r.dflags & 0x4000:
            notes.append("encrypted (EFS, raw copy only)")
        if r.resident is None:
            runs = self.runs_of(r.pieces)
            if deleted and r.size:
                frac = self.allocated_fraction(runs)
                if frac:
                    notes.append("possibly overwritten %d%%" % round(frac * 100))
            if self.src.bad:
                for v, lcn, n in runs:
                    if lcn is not None and self.src.damaged(self.start + lcn * self.cs, n * self.cs):
                        notes.append("has unreadable sectors")
                        break
            if r.size and not runs:
                notes.append("no data runs")
        if r.torn:
            notes.append("MFT entry damaged")
        return "; ".join(notes) or "good"

    def extract(self, r, path):
        with open(long_path(path), "wb") as f:
            if r.resident is not None:
                f.write(r.resident[:r.size])
                return
            runs = self.runs_of(r.pieces)
            if r.dflags & 0x0001 and r.cu:
                self._extract_compressed(r, runs, f)
                return
            size, cs, written = r.size, self.cs, 0
            limit = self.total_clusters
            for v, lcn, n in runs:
                if written >= size:
                    break
                if v * cs > written:
                    self._zeros(f, min(v * cs, size) - written)
                    written = min(v * cs, size)
                nb = min(n * cs, size - written)
                if lcn is None or lcn + n > limit + 1:
                    self._zeros(f, nb)
                else:
                    off = self.start + lcn * cs
                    done = 0
                    while done < nb:
                        k = min(8 * MiB, nb - done)
                        f.write(self.src.read(off + done, k))
                        done += k
                written += nb
            if written < size:
                self._zeros(f, size - written)

    @staticmethod
    def _zeros(f, n):
        while n > 0:
            k = min(n, 8 * MiB)
            f.write(bytes(k))
            n -= k

    def _extract_compressed(self, r, runs, f):
        unit = 1 << r.cu
        lcns = []
        for v, lcn, n in runs:
            if len(lcns) < v:
                lcns.extend([None] * (v - len(lcns)))
            lcns.extend([None] * n if lcn is None else range(lcn, lcn + n))
        ub = unit * self.cs
        written = 0
        for u in range(0, len(lcns), unit):
            if written >= r.size:
                break
            cl = lcns[u:u + unit]
            alloc = [c for c in cl if c is not None]
            if len(alloc) == unit:
                data = b"".join(self.read_cl(c, self.cs) for c in cl)
            elif not alloc:
                data = bytes(ub)
            else:
                comp = b"".join(self.read_cl(c, self.cs) for c in alloc)
                data = lznt1_decompress(comp, ub)
                data += bytes(ub - len(data))
            k = min(ub, r.size - written)
            f.write(data[:k])
            written += k
        if written < r.size:
            self._zeros(f, r.size - written)


# --------------------------------------------------------------------------
# ext4 (Linux, WD My Cloud Home, most NAS boxes)
# --------------------------------------------------------------------------

class Inode:
    __slots__ = ("no", "mode", "size", "mtime", "atime", "flags", "block", "links", "raw")

    def __init__(self, no, raw):
        self.no = no
        self.mode = u16(raw, 0)
        self.size = u32(raw, 4) | (u32(raw, 108) << 32)
        self.atime, self.mtime = u32(raw, 8), u32(raw, 16)
        self.links = u16(raw, 26)
        self.flags = u32(raw, 32)
        self.block = raw[40:100]
        self.raw = raw

    def inline_data(self):
        """Inline files keep their first 60 bytes in i_block and the rest in the system.data xattr."""
        data = self.block
        raw = self.raw
        if len(raw) > 132:
            x = 128 + u16(raw, 128)
            if u32(raw, x) == 0xEA020000:
                base = x + 4
                e = base
                while e + 16 <= len(raw) and raw[e] != 0:
                    nlen, idx, voff, vsize = raw[e], raw[e + 1], u16(raw, e + 2), u32(raw, e + 8)
                    if idx == 7 and raw[e + 16:e + 16 + nlen] == b"data":
                        data = data + raw[base + voff:base + voff + vsize]
                        break
                    e += (16 + nlen + 3) & ~3
        return data[:self.size]

    @property
    def is_dir(self):
        return self.mode & 0xF000 == 0x4000

    @property
    def is_file(self):
        return self.mode & 0xF000 == 0x8000


class Ext4:
    def __init__(self, src, start, sb_off=None):
        """sb_off: use the superblock copy at this byte offset from the start (a backup copy)."""
        self.src, self.start = src, start
        self.used_backup = False
        sb = src.read(start + (sb_off or 1024), 1024)
        if sb_off is None and (len(sb) < 1024 or u16(sb, 56) != 0xEF53):
            for bs_try in (4096, 1024, 2048):          # main superblock damaged: try the backup copies
                for g in (1, 3, 5, 7, 9, 25, 27):
                    off = (g * 8 * bs_try + (1 if bs_try == 1024 else 0)) * bs_try
                    b = src.read(start + off, 1024)
                    if len(b) == 1024 and u16(b, 56) == 0xEF53 and (1024 << u32(b, 24)) == bs_try \
                            and u16(b, 90) == g:
                        sb, sb_off = b, off
                        break
                if sb_off:
                    break
        if len(sb) < 1024 or u16(sb, 56) != 0xEF53:
            raise ValueError("No ext2/3/4 superblock at offset %d" % start)
        self.used_backup = bool(sb_off and sb_off != 1024)
        self.bs = 1024 << u32(sb, 24)
        self.ipg = u32(sb, 40)
        self.isz = u16(sb, 88) if u32(sb, 76) >= 1 else 128
        inc = u32(sb, 96)
        self.is64 = bool(inc & 0x80)
        if inc & 0x10:
            print("  note: this ext4 volume uses meta_bg; some folders may not be found")
        self.dsz = (u16(sb, 254) or 32) if self.is64 else 32
        blocks = u32(sb, 4) | ((u32(sb, 0x150) << 32) if self.is64 else 0)
        self.vol_size = blocks * self.bs
        self.label = sb[120:136].split(b"\0")[0].decode("utf-8", "replace")
        ngroups = -(-u32(sb, 0) // self.ipg)
        gdt_block = (sb_off // self.bs + 1) if self.used_backup else (u32(sb, 20) + 1)
        gdt = src.read(start + gdt_block * self.bs, ngroups * self.dsz)
        self.itab = []
        for g in range(ngroups):
            d = gdt[g * self.dsz:(g + 1) * self.dsz]
            hi = u32(d, 0x28) if self.dsz >= 64 else 0
            self.itab.append(u32(d, 8) | (hi << 32))

    def read_block(self, b, n=1):
        return self.src.read(self.start + b * self.bs, n * self.bs)

    def inode(self, no):
        g, i = divmod(no - 1, self.ipg)
        if no < 1 or g >= len(self.itab):
            return None
        raw = self.src.read(self.start + self.itab[g] * self.bs + i * self.isz, max(128, self.isz))
        return Inode(no, raw)

    def extents(self, ino):
        """[(logical block, physical block, count, uninitialised)]"""
        out = []
        if ino.flags & 0x80000:
            self._ext_node(ino.block, out, 0)
        else:
            self._blockmap(ino, out)
        out.sort(key=lambda e: e[0])
        return out

    def _ext_node(self, buf, out, level):
        if u16(buf, 0) != 0xF30A or level > 8:
            return
        n, depth = u16(buf, 2), u16(buf, 6)
        for k in range(n):
            e = buf[12 + 12 * k:24 + 12 * k]
            if len(e) < 12:
                break
            if depth == 0:
                ln = u16(e, 4)
                un = ln > 32768
                out.append((u32(e, 0), (u16(e, 6) << 32) | u32(e, 8), ln - 32768 if un else ln, un))
            else:
                self._ext_node(self.read_block((u16(e, 8) << 32) | u32(e, 4)), out, level + 1)

    def _blockmap(self, ino, out):
        per = self.bs // 4
        need = -(-ino.size // self.bs)
        lb = [0]

        def add(p):
            if p:
                if out and out[-1][1] + out[-1][2] == p and out[-1][0] + out[-1][2] == lb[0]:
                    out[-1] = (out[-1][0], out[-1][1], out[-1][2] + 1, False)
                else:
                    out.append((lb[0], p, 1, False))
            lb[0] += 1

        def walk(p, level):
            if lb[0] >= need:
                return
            if p == 0:
                lb[0] += per ** level
                return
            blk = self.read_block(p)
            for k in range(per):
                if lb[0] >= need:
                    return
                q = u32(blk, 4 * k)
                if level == 1:
                    add(q)
                else:
                    walk(q, level - 1)

        for k in range(12):
            if lb[0] >= need:
                return
            add(u32(ino.block, 4 * k))
        for lvl, k in ((1, 12), (2, 13), (3, 14)):
            walk(u32(ino.block, 4 * k), lvl)

    def copy(self, ino, f, limit=None):
        """Write the file's content to f (or return bytes if f is None)."""
        size = ino.size if limit is None else min(ino.size, limit)
        if f is None:
            f = _Collector()
        if ino.flags & 0x10000000:              # inline data
            f.write(ino.inline_data()[:size])
            return f.data() if isinstance(f, _Collector) else None
        written = 0
        for lb, pb, n, un in self.extents(ino):
            if written >= size:
                break
            if lb * self.bs > written:
                NTFS._zeros(f, min(lb * self.bs, size) - written)
                written = min(lb * self.bs, size)
            nb = min(n * self.bs - (written - lb * self.bs), size - written)
            if nb <= 0:
                continue
            if un:
                NTFS._zeros(f, nb)
            else:
                off = self.start + pb * self.bs + (written - lb * self.bs)
                done = 0
                while done < nb:
                    k = min(8 * MiB, nb - done)
                    f.write(self.src.read(off + done, k))
                    done += k
            written += nb
        if written < size:
            NTFS._zeros(f, size - written)
        return f.data() if isinstance(f, _Collector) else None

    def damaged(self, ino):
        if not self.src.bad:
            return False
        return any(not un and self.src.damaged(self.start + pb * self.bs, n * self.bs)
                   for lb, pb, n, un in self.extents(ino))

    def listdir(self, ino):
        if ino.flags & 0x10000000:
            data, off = ino.inline_data(), 4
        else:
            data, off = self.copy(ino, None), 0
        out = []
        while off + 8 <= len(data):
            no, rl, nl, ft = u32(data, off), u16(data, off + 4), data[off + 6], data[off + 7]
            if rl < 8 or off + rl > len(data):
                off = (off // self.bs + 1) * self.bs      # corrupt block: skip to the next one
                continue
            if no and nl:
                name = data[off + 8:off + 8 + nl].decode("utf-8", "replace")
                if name not in (".", ".."):
                    out.append((name, no, ft))
            off += rl
        return out

    def lookup(self, path, start=2):
        no = start
        for part in [p for p in path.split("/") if p]:
            ino = self.inode(no)
            if ino is None or not ino.is_dir:
                return None
            match = [e for e in self.listdir(ino) if e[0] == part]
            if not match:
                return None
            no = match[0][1]
        return no

    def walk(self, start=2, prefix=()):
        """Yield (path components, inode number) for every regular file under start."""
        stack, seen = [(start, list(prefix))], set()
        while stack:
            no, comps = stack.pop()
            if no in seen:
                continue
            seen.add(no)
            ino = self.inode(no)
            if ino is None or not ino.is_dir:
                continue
            for name, cno, ft in self.listdir(ino):
                if ft == 2:
                    stack.append((cno, comps + [name]))
                elif ft in (1, 0):
                    if ft == 0:
                        ci = self.inode(cno)
                        if ci is not None and ci.is_dir:
                            stack.append((cno, comps + [name]))
                            continue
                    yield comps + [name], cno


class _Collector:
    def __init__(self):
        self.parts = []

    def write(self, b):
        self.parts.append(b)

    def data(self):
        return b"".join(self.parts)


def guess_ext(head):
    """File type from the first bytes, for files that have lost their names."""
    if head[:3] == b"\xff\xd8\xff":
        return "jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if head[:4] in (b"GIF8",):
        return "gif"
    if head[4:8] == b"ftyp":
        b = head[8:12].strip().lower()
        if b in (b"heic", b"heix", b"mif1", b"msf1", b"hevc"):
            return "heic"
        if b == b"qt":
            return "mov"
        if b.startswith(b"m4a"):
            return "m4a"
        if b.startswith(b"3g"):
            return "3gp"
        return "mp4"
    if head[:4] == b"RIFF":
        return {b"WAVE": "wav", b"AVI ": "avi", b"WEBP": "webp"}.get(head[8:12], "riff")
    if head[:5] == b"%PDF-":
        return "pdf"
    if head[:4] == b"PK\x03\x04":
        if b"word/" in head:
            return "docx"
        if b"xl/" in head:
            return "xlsx"
        if b"ppt/" in head:
            return "pptx"
        return "zip"
    if head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return "doc"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "mp3"
    if head[:16] == b"SQLite format 3\x00":
        return "sqlite"
    if head[:6] == b"7z\xbc\xaf\x27\x1c":
        return "7z"
    if head[:2] == b"II" or head[:2] == b"MM":
        return "tif"
    if head[:4] == b"\x1aE\xdf\xa3":
        return "mkv"
    return "bin"


class Saver:
    """Writes recovered files, avoids name clashes, keeps the CSV report."""

    def __init__(self, outdir, report_path, list_only, src=None, resume=False):
        self.outdir, self.list_only, self.src, self.resume = outdir, list_only, src, resume
        self.skipped = 0
        self.used = set()
        self.rf = open(long_path(report_path), "w", newline="", encoding="utf-8-sig")
        self.w = csv.writer(self.rf)
        self.w.writerow(["Path", "Size", "Modified", "Condition", "Saved as", "Source ID"])
        self.files = self.bytes = self.failed = 0

    def target(self, comps):
        clean_comps = []
        for c in comps:
            sc = safe_name(c) if c not in (".", "..", "") else "_"
            clean_comps.append(sc)
        if not clean_comps:
            clean_comps = ["_"]
        d = os.path.join(self.outdir, *clean_comps[:-1])
        name = clean_comps[-1]
        out = os.path.join(d, name)
        k = 1
        while out.lower() in self.used:
            stem, ext = os.path.splitext(name)
            out = os.path.join(d, "%s (recovered %d)%s" % (stem, k, ext))
            k += 1
        self.used.add(out.lower())
        return d, out

    def save(self, comps, size, mtime, cond, src_id, writer):
        count_found(comps[-1])
        d, out = self.target(comps)
        saved = ""
        mtime_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else ""
        if not self.list_only and self.resume and os.path.isfile(long_path(out)) \
                and os.path.getsize(long_path(out)) == size:
            self.skipped += 1
            self.w.writerow(["/".join(comps), size, mtime_str, cond, os.path.relpath(out, self.outdir) + " (from earlier run)",
                             src_id])
            return
        if not self.list_only:
            try:
                os.makedirs(long_path(d), exist_ok=True)
                errs = self.src.read_errors if self.src else 0
                with open(long_path(out), "wb") as f:
                    writer(f)
                if callable(cond):
                    cond = cond()
                if self.src and self.src.read_errors > errs:
                    cond = ("" if cond == "good" else cond + "; ") + \
                        "%d unreadable sectors while copying (zero filled)" % (self.src.read_errors - errs)
                if mtime:
                    try:
                        os.utime(long_path(out), (mtime, mtime))
                    except (OSError, OverflowError, ValueError):
                        pass
                saved = os.path.relpath(out, self.outdir)
                self.files += 1
                self.bytes += size
            except Exception as e:
                try:
                    if os.path.exists(long_path(out)):
                        os.remove(long_path(out))
                except OSError:
                    pass
                saved = "FAILED: %s" % e
                self.failed += 1
        if callable(cond):
            cond = cond()
        self.w.writerow(["/".join(comps), size, mtime_str, cond, saved, src_id])

    def close(self):
        self.rf.close()


MCH_DB_PATHS = ("restsdk/data/db", "restsdk/db")
MCH_FILE_PATHS = ("restsdk/data/files", "restsdk/files")


def mch_layout(fs):
    """Locate the WD My Cloud Home database folder and content folder, if present."""
    db = files = None
    for p in MCH_DB_PATHS:
        no = fs.lookup(p)
        if no:
            db = no
            break
    for p in MCH_FILE_PATHS:
        no = fs.lookup(p)
        if no:
            files = no
            break
    return db, files


def mch_userstorage(fs):
    """Newer SanDisk ibi / My Cloud Home firmware keeps some files under /userStorage."""
    return fs.lookup("userStorage") or fs.lookup("restsdk/userStorage")


def is_mch(fs):
    db, files = mch_layout(fs)
    return bool(db and (files or mch_userstorage(fs)))


def recover_mch(src, fs, dbdir, filesdir, outdir, a, exts):
    import sqlite3
    print("  WD My Cloud Home / SanDisk ibi layout found: rebuilding folders and names from its index.db")
    # 1. index every content file (named by content ID)
    content = {}
    t0 = time.time()
    for comps, no in (fs.walk(filesdir) if filesdir else ()):
        content[comps[-1]] = no
        if time.time() - t0 > 0.5:
            sys.stdout.write("\r  indexing stored files: %d" % len(content))
            sys.stdout.flush()
            t0 = time.time()
    print("\r  stored files on disk: %d          " % len(content))
    us_files, us_by_name = [], {}
    us = mch_userstorage(fs)
    if us:
        for comps, no in fs.walk(us):
            us_files.append((comps, no))
            us_by_name.setdefault(comps[-1].lower(), []).append((comps, no))
        print("  files in userStorage: %d" % len(us_files))
    us_used = set()
    # 2. copy the database (and its write-ahead log, which holds the latest changes)
    dbout = os.path.join(outdir, "_wd_database")
    os.makedirs(long_path(dbout), exist_ok=True)
    have_db = False
    entries = {e[0]: e[1] for e in fs.listdir(fs.inode(dbdir))}
    for n in ("index.db", "index.db-wal", "index.db-shm"):
        if n in entries:
            ino = fs.inode(entries[n])
            with open(long_path(os.path.join(dbout, n)), "wb") as f:
                fs.copy(ino, f)
            if n == "index.db":
                have_db = True
            if fs.damaged(ino):
                print("  WARNING: %s has unreadable sectors" % n)
    rows = []
    if have_db:
        try:
            con = sqlite3.connect(os.path.join(dbout, "index.db"))
            cols = {r[1].lower(): r[1] for r in con.execute("PRAGMA table_info(Files)")}
            if not cols:
                raise sqlite3.DatabaseError("no Files table (drive may have been reset)")
            want = ["id", "parentID", "name", "mimeType", "contentID"]
            extra = [c for c in ("mTime", "size") if c.lower() in cols]
            q = "SELECT %s FROM Files" % ",".join(cols[c.lower()] for c in want + extra)
            for r in con.execute(q):
                d = dict(zip([c.lower() for c in want + extra], r))
                rows.append(d)
            con.close()
            print("  database entries: %d" % len(rows))
        except sqlite3.DatabaseError as e:
            print("  WARNING: could not read index.db (%s). Files will be saved with their IDs only." % e)
            rows = []
    else:
        print("  WARNING: index.db not found. Files will be saved with their IDs only.")
    # 3. rebuild paths
    byid = {r["id"]: r for r in rows}
    cache = {}

    def path_of(rid):
        chain, cur, seen = [], rid, set()
        while cur is not None and cur not in cache:
            r = byid.get(cur)
            if r is None or cur in seen:
                break
            seen.add(cur)
            chain.append(r)
            cur = r["parentid"]
        base = cache.get(cur, []) if cur is not None and cur in cache else (
            ["_lost_folder"] if cur is not None else [])
        for r in reversed(chain):
            base = base + [safe_name(r["name"] or r["id"])]
            cache[r["id"]] = base
        return cache.get(rid, base)

    saver = Saver(os.path.join(outdir, "MyCloudHome"), os.path.join(outdir, "MyCloudHome_report.csv"), a.list_only,
                  src, a.resume)
    used_content = set()
    todo = []
    missing = 0
    for r in rows:
        cid = r.get("contentid")
        if not cid or (r.get("mimetype") or "") == "application/x.wd.dir":
            continue
        no = content.get(cid)
        comps = path_of(r["id"])
        if no is None and us_by_name and r.get("name"):
            # newer firmware: file kept under userStorage by its real name; match by name and size
            for ucomps, uno in us_by_name.get(r["name"].lower(), []):
                if uno in us_used:
                    continue
                ui = fs.inode(uno)
                if ui is not None and (r.get("size") in (None, ui.size)):
                    no = uno
                    us_used.add(uno)
                    break
        if no is None:
            missing += 1
            saver.w.writerow(["/".join(comps), r.get("size") or "", "", "stored file missing", "", cid])
            continue
        used_content.add(cid)
        todo.append((comps, no, r, cid))
    for cid, no in content.items():
        if cid not in used_content:
            todo.append((None, no, None, cid))
    for ucomps, uno in us_files:
        if uno not in us_used:
            todo.append((["_userStorage"] + [safe_name(c) for c in ucomps], uno, None, "userStorage"))
    if getattr(a, "priority", False):            # photos, then videos, then documents; newest first
        def _key(t):
            comps, no, r, cid = t
            mt = (r or {}).get("mtime") or 0
            return (comps is None, priority_rank(comps[-1]) if comps else 9, -mt)
        todo.sort(key=_key)
    if RUN["select"] is not None:
        sel = RUN["select"]
        unnamed = {k.split("/", 1)[1].rsplit(".", 1)[0] for k in sel if k.startswith("_files_not_in_database/")}
        todo = [t for t in todo if ("/".join(t[0]) in sel) if t[0] is not None] + \
               [t for t in todo if t[0] is None and safe_name(t[3]) in unnamed]
    if exts is not None or a.contains:
        keep = []
        for comps, no, r, cid in todo:
            name = comps[-1] if comps else cid
            if exts is not None and comps and os.path.splitext(name)[1].lower().lstrip(".") not in exts:
                continue
            if a.contains and (not comps or a.contains.lower() not in "/".join(comps).lower()):
                continue
            keep.append((comps, no, r, cid))
        todo = keep
    def mtime_of(r, ino):
        v = (r or {}).get("mtime")
        return (v / 1000.0 if v > 1e11 else float(v)) if v else ino.mtime or None

    flt = RecoverFilter(a)
    inodes = {}
    total = 0
    keep = []
    for comps, no, r, cid in todo:
        ino = inodes[no] = fs.inode(no)
        if ino is not None and not flt.info_ok(ino.size, mtime_of(r, ino)):
            continue
        if comps and not flt.path_ok("/".join(comps)):
            continue
        keep.append((comps, no, r, cid))
        total += ino.size if ino else 0
    todo = keep
    print("  to recover: %d files (%s)%s" % (len(todo), human(total),
          ", %d database entries have no stored file" % missing if missing else ""))
    prog = Progress("Recovering   ", total or 1)
    done = 0
    for comps, no, r, cid in todo:
        ino = inodes[no]
        if ino is None or not ino.is_file:
            continue
        if comps is None:
            head = fs.copy(ino, None, limit=4096)
            comps = ["_files_not_in_database", "%s.%s" % (safe_name(cid), guess_ext(head))]
            if not flt.path_ok("/".join(comps)):    # its type is only known now
                continue
        mt = mtime_of(r, ino)
        sz_note = "; size differs from database" if r and r.get("size") not in (None, ino.size) else ""
        cond = (lambda ino=ino, sz_note=sz_note: ("has unreadable sectors" if fs.damaged(ino) else "good") + sz_note)
        saver.save(comps, ino.size, mt, cond, cid, lambda f, ino=ino: fs.copy(ino, f))
        done += ino.size
        prog.show(done, comps[-1][:40])
    prog.show(done, "", force=True)
    prog.done()
    saver.close()
    if saver.skipped:
        print("  %d files were already recovered by an earlier run and were skipped" % saver.skipped)
    print("  report: %s" % os.path.join(outdir, "MyCloudHome_report.csv"))
    return saver


def recover_ext(src, fs, outdir, vi, a, exts):
    db, files = mch_layout(fs)
    if db and (files or mch_userstorage(fs)):
        return recover_mch(src, fs, db, files, outdir, a, exts)
    saver = Saver(os.path.join(outdir, "Volume%d" % vi), os.path.join(outdir, "Volume%d_report.csv" % vi),
                  a.list_only, src, a.resume)
    todo = []
    flt = RecoverFilter(a)
    for comps, no in fs.walk():
        comps = [safe_name(c) for c in comps]
        if exts is not None and os.path.splitext(comps[-1])[1].lower().lstrip(".") not in exts:
            continue
        if a.contains and a.contains.lower() not in "/".join(comps).lower():
            continue
        if not selected("/".join(comps)):
            continue
        ino = fs.inode(no)
        if ino is not None and ino.is_file and flt.ok("/".join(comps), ino.size, ino.mtime):
            todo.append((comps, ino))
    total = sum(i.size for c, i in todo)
    print("  %d files (%s)" % (len(todo), human(total)))
    prog = Progress("Recovering   ", total or 1)
    done = 0
    for comps, ino in todo:
        cond = "has unreadable sectors" if fs.damaged(ino) else "good"
        saver.save(comps, ino.size, ino.mtime or None, cond, "inode %d" % ino.no, lambda f, ino=ino: fs.copy(ino, f))
        done += ino.size
        prog.show(done, comps[-1][:40])
    prog.show(done, "", force=True)
    prog.done()
    saver.close()
    print("  report: %s" % os.path.join(outdir, "Volume%d_report.csv" % vi))
    return saver


# --------------------------------------------------------------------------
# FAT12/16/32 and exFAT (USB sticks, SD cards, cameras, many external drives)
# --------------------------------------------------------------------------

def _u32_array(raw):
    import array
    raw = raw[:len(raw) - len(raw) % 4]
    arr = array.array("I", raw)
    if sys.byteorder == "big":
        arr.byteswap()
    return arr


def _u16_array(raw):
    import array
    raw = raw[:len(raw) - len(raw) % 2]
    arr = array.array("H", raw)
    if sys.byteorder == "big":
        arr.byteswap()
    return arr


def _mktime(y, mo, d, h, mi, s):
    if not (1 <= mo <= 12 and 1 <= d <= 31 and h < 24 and mi < 60 and s < 62):
        return None
    try:
        return time.mktime((y, mo, d, h, mi, s, 0, 0, -1))
    except (OverflowError, ValueError):
        return None


def dos_time(t, d):
    return _mktime(1980 + (d >> 9), (d >> 5) & 15, d & 31, t >> 11, (t >> 5) & 63, (t & 31) * 2)


def lfn_checksum(short):
    s = 0
    for b in short:
        s = (((s & 1) << 7) + (s >> 1) + b) & 0xFF
    return s


class FatFile:
    __slots__ = ("comps", "size", "first", "deleted", "mtime", "contiguous", "is_dir")

    def __init__(self, comps, size, first, deleted, mtime, contiguous=False, is_dir=False):
        self.comps, self.size, self.first, self.deleted = comps, size, first, deleted
        self.mtime, self.contiguous, self.is_dir = mtime, contiguous, is_dir


class _ClusterFS:
    """Shared cluster helpers for FAT and exFAT."""

    def coff(self, c):
        return self.data_off + (c - 2) * self.cs

    def valid(self, c):
        return 2 <= c < self.nclusters + 2

    def read_clusters(self, clusters, limit=None):
        out = bytearray()
        for s, n in self.runs(clusters):
            out += self.src.read(self.coff(s), n * self.cs)
            if limit and len(out) >= limit:
                break
        return bytes(out if limit is None else out[:limit])

    @staticmethod
    def runs(clusters):
        res = []
        for c in clusters:
            if res and res[-1][0] + res[-1][1] == c:
                res[-1][1] += 1
            else:
                res.append([c, 1])
        return res

    def file_clusters(self, ff):
        need = -(-ff.size // self.cs) if ff.size else 0
        if need == 0 or not self.valid(ff.first):
            return [], need == 0
        if ff.deleted or ff.contiguous:
            last = min(ff.first + need, self.nclusters + 2)
            return list(range(ff.first, last)), last - ff.first == need
        ch = self.chain(ff.first, need)
        return ch, len(ch) >= need

    def write_file(self, ff, f):
        clusters, complete = self.file_clusters(ff)
        left = ff.size
        for s, n in self.runs(clusters):
            nb = min(n * self.cs, left)
            off, done = self.coff(s), 0
            while done < nb:
                k = min(8 * MiB, nb - done)
                f.write(self.src.read(off + done, k))
                done += k
            left -= nb
            if left <= 0:
                break
        if left > 0:
            NTFS._zeros(f, left)

    def condition(self, ff):
        notes = []
        clusters, complete = self.file_clusters(ff)
        if not complete:
            notes.append("incomplete (cluster chain broken)")
        if ff.deleted and clusters:
            used = sum(1 for c in clusters if self.allocated(c))
            if used:
                notes.append("possibly overwritten %d%%" % round(100.0 * used / len(clusters)))
        if self.src.bad and any(self.src.damaged(self.coff(s), n * self.cs) for s, n in self.runs(clusters)):
            notes.append("has unreadable sectors")
        return "; ".join(notes) or "good"


class FAT(_ClusterFS):
    def __init__(self, src, start):
        self.src, self.start = src, start
        bs = src.read(start, 512)
        self.bps, spc, res, nf = u16(bs, 11), bs[13], u16(bs, 14), bs[16]
        rootents = u16(bs, 17)
        tot = u16(bs, 19) or u32(bs, 32)
        fsz = u16(bs, 22) or u32(bs, 36)
        if (self.bps not in (512, 1024, 2048, 4096) or spc == 0 or spc & (spc - 1) or nf not in (1, 2)
                or fsz == 0 or tot == 0 or res == 0):
            raise ValueError("No valid FAT boot sector at offset %d" % start)
        self.cs = self.bps * spc
        root_secs = (rootents * 32 + self.bps - 1) // self.bps
        self.fat_off = start + res * self.bps
        self.root_off = start + (res + nf * fsz) * self.bps
        self.root_size = root_secs * self.bps
        self.data_off = self.root_off + self.root_size
        self.nclusters = (tot - (res + nf * fsz + root_secs)) // spc
        self.kind = "FAT12" if self.nclusters < 4085 else ("FAT16" if self.nclusters < 65525 else "FAT32")
        self.rootclus = u32(bs, 44) if self.kind == "FAT32" else None
        self.vol_size = tot * self.bps
        fatbytes = fsz * self.bps
        raw = src.read(self.fat_off, fatbytes)
        if nf > 1 and src.damaged(self.fat_off, fatbytes) and not src.damaged(self.fat_off + fatbytes, fatbytes):
            print("  note: first FAT copy has unreadable sectors, using the second copy")
            raw = src.read(self.fat_off + fatbytes, fatbytes)
        self.fatraw = raw
        if self.kind == "FAT32":
            self.fat, self.eoc, self.mask = _u32_array(raw), 0x0FFFFFF8, 0x0FFFFFFF
        elif self.kind == "FAT16":
            self.fat, self.eoc, self.mask = _u16_array(raw), 0xFFF8, 0xFFFF
        else:
            self.fat, self.eoc, self.mask = None, 0xFF8, 0xFFF

    def entry(self, c):
        if self.kind == "FAT12":
            o = c + c // 2
            if o + 1 >= len(self.fatraw):
                return 0
            v = self.fatraw[o] | (self.fatraw[o + 1] << 8)
            return v >> 4 if c & 1 else v & 0xFFF
        if c >= len(self.fat):
            return 0
        return self.fat[c] & self.mask

    def allocated(self, c):
        return self.entry(c) != 0

    def chain(self, c, limit=None):
        out, seen = [], set()
        while self.valid(c) and c not in seen:
            out.append(c)
            seen.add(c)
            if limit and len(out) >= limit:
                break
            n = self.entry(c)
            if n == 0 or n >= self.eoc or n == self.eoc - 1:
                break
            c = n
        return out

    def _dir_data(self, first, deleted, root=False):
        if root and self.kind != "FAT32":
            return self.src.read(self.root_off, self.root_size)
        if not self.valid(first):
            return b""
        if deleted:            # chain is gone: read clusters one by one until the end marker
            out = bytearray()
            for c in range(first, min(first + 256, self.nclusters + 2)):
                blk = self.src.read(self.coff(c), self.cs)
                out += blk
                if any(blk[i] == 0 for i in range(0, len(blk), 32)):
                    break
            return bytes(out)
        return self.read_clusters(self.chain(first))

    def _parse(self, data):
        lfn = []
        for off in range(0, len(data) - 31, 32):
            e = data[off:off + 32]
            if e[0] == 0:
                break
            attr = e[11]
            if attr == 0x0F:
                lfn.append(e)
                continue
            if attr & 0x08 or (e[0] == 0xE5 and e[1:11] == b"\0" * 10):
                lfn = []
                continue
            deleted = e[0] == 0xE5
            short = bytearray(e[:11])
            if short[0] == 0x05:
                short[0] = 0xE5
            name = None
            if lfn:
                chk = lfn[0][13]
                if all(x[13] == chk for x in lfn):
                    s = b"".join(x[1:11] + x[14:26] + x[28:32] for x in reversed(lfn))
                    s = s.decode("utf-16le", "replace").split("\x00")[0].replace("\uffff", "")
                    if deleted:
                        for c in range(0x20, 0x100):     # checksum pins down the lost first byte
                            if lfn_checksum(bytes([c]) + bytes(short[1:])) == chk:
                                short[0] = c
                                name = s
                                break
                    elif lfn_checksum(bytes(short)) == chk:
                        name = s
            lfn = []
            if name is None:
                base = bytes(short[:8]).decode("cp437", "replace").rstrip()
                ext = bytes(short[8:]).decode("cp437", "replace").rstrip()
                if e[12] & 0x08:          # Windows stores all-lowercase 8.3 names this way
                    base = base.lower()
                if e[12] & 0x10:
                    ext = ext.lower()
                if deleted and short[0] == 0xE5:
                    base = "_" + base[1:]
                name = base + ("." + ext if ext else "")
            if name in (".", "..") or not name.strip():
                continue
            first = ((u16(e, 20) << 16) if self.kind == "FAT32" else 0) | u16(e, 26)
            yield (name, bool(attr & 0x10), first, u32(e, 28), deleted, dos_time(u16(e, 22), u16(e, 24)))

    def walk(self):
        root = self.rootclus if self.kind == "FAT32" else 0
        stack = [(root, [], False, True)]
        seen = set()
        while stack:
            first, comps, ddel, is_root = stack.pop()
            key = ("root",) if is_root else first
            if key in seen:
                continue
            seen.add(key)
            for name, is_dir, fc, size, deleted, mt in self._parse(self._dir_data(first, ddel, is_root)):
                d = ddel or deleted
                if is_dir:
                    if self.valid(fc):
                        stack.append((fc, comps + [safe_name(name)], d, False))
                elif size <= self.vol_size and (size == 0 or self.valid(fc)):
                    yield FatFile(comps + [safe_name(name)], size, fc, d, mt)


def exfat_time(v):
    return _mktime((v >> 25) + 1980, (v >> 21) & 15, (v >> 16) & 31, (v >> 11) & 31, (v >> 5) & 63, (v & 31) * 2)


class ExFAT(_ClusterFS):
    kind = "exFAT"

    def __init__(self, src, start):
        self.src, self.start = src, start
        bs = src.read(start, 512)
        if bs[3:11] != b"EXFAT   ":
            raise ValueError("No exFAT boot sector at offset %d" % start)
        self.bps = 1 << bs[108]
        self.cs = self.bps << bs[109]
        self.fat_off = start + u32(bs, 80) * self.bps
        self.data_off = start + u32(bs, 88) * self.bps
        self.nclusters = u32(bs, 92)
        self.root = u32(bs, 96)
        self.vol_size = u64(bs, 72) * self.bps
        self.fat = _u32_array(src.read(self.fat_off, min(u32(bs, 84) * self.bps, (self.nclusters + 2) * 4)))
        self.bitmap = None
        bm = [e for e in self._parse(self.read_clusters(self.chain(self.root)), want_bitmap=True)]
        for e in bm:
            if e[0] == "__bitmap__":
                self.bitmap = self.read_clusters(self.chain(e[2]) or list(range(e[2], e[2] + 1 + e[3] // self.cs)),
                                                 limit=e[3])
                break

    def chain(self, c, limit=None):
        out, seen = [], set()
        while self.valid(c) and c not in seen:
            out.append(c)
            seen.add(c)
            if limit and len(out) >= limit:
                break
            n = self.fat[c] if c < len(self.fat) else 0
            if n < 2 or n >= 0xFFFFFFF7:
                break
            c = n
        return out

    def allocated(self, c):
        if not self.bitmap:
            return False
        i = c - 2
        return i // 8 < len(self.bitmap) and bool(self.bitmap[i // 8] >> (i % 8) & 1)

    def _parse(self, data, want_bitmap=False):
        n = len(data) // 32
        i = 0
        while i < n:
            e = data[i * 32:(i + 1) * 32]
            t = e[0]
            if t == 0:
                break
            if t == 0x81 and want_bitmap:
                yield ("__bitmap__", False, u32(e, 20), u64(e, 24), False, None, False)
            if t in (0x85, 0x05):
                sc = e[1]
                deleted = t == 0x05
                if sc < 2 or i + sc >= n:
                    i += 1
                    continue
                group = [data[(i + k) * 32:(i + k + 1) * 32] for k in range(1, sc + 1)]
                st = group[0]
                want_st, want_nm = (0x40, 0x41) if deleted else (0xC0, 0xC1)
                if st[0] != want_st or any(g[0] != want_nm for g in group[1:]):
                    i += 1
                    continue
                nlen = st[3]
                name = b"".join(g[2:32] for g in group[1:]).decode("utf-16le", "replace")[:nlen]
                yield (name, bool(u16(e, 4) & 0x10), u32(st, 20), u64(st, 24), deleted,
                       exfat_time(u32(e, 12)), bool(st[1] & 0x02))
                i += sc + 1
                continue
            i += 1

    def _dir_data(self, first, size, nofat):
        if not self.valid(first):
            return b""
        if nofat or size:
            need = max(1, -(-size // self.cs)) if size else 1
            cl = list(range(first, min(first + need, self.nclusters + 2))) if nofat else self.chain(first, need)
            return self.read_clusters(cl, limit=size or None)
        return self.read_clusters(self.chain(first))

    def walk(self):
        stack = [(self.root, 0, False, [], False)]
        seen = set()
        root_data = None
        while stack:
            first, size, nofat, comps, ddel = stack.pop()
            if first in seen:
                continue
            seen.add(first)
            if root_data is None:
                root_data = self.read_clusters(self.chain(self.root))
                data = root_data
            else:
                data = self._dir_data(first, size, nofat or ddel)
            for name, is_dir, fc, sz, deleted, mt, nf in self._parse(data):
                d = ddel or deleted
                if is_dir:
                    if self.valid(fc):
                        stack.append((fc, sz, nf, comps + [safe_name(name)], d))
                elif sz <= self.vol_size and (sz == 0 or self.valid(fc)):
                    yield FatFile(comps + [safe_name(name)], sz, fc, d, mt, contiguous=nf)


def open_fat_like(src, start):
    bs = src.read(start, 512)
    return ExFAT(src, start) if bs[3:11] == b"EXFAT   " else FAT(src, start)


def recover_fat(src, fs, outdir, vi, a, exts):
    saver = Saver(os.path.join(outdir, "Volume%d" % vi), os.path.join(outdir, "Volume%d_report.csv" % vi),
                  a.list_only, src, a.resume)
    todo = []
    flt = RecoverFilter(a)
    n_live = n_del = 0
    for ff in fs.walk():
        if ff.deleted:
            n_del += 1
        else:
            n_live += 1
        if (a.deleted_only and not ff.deleted) or (a.existing_only and ff.deleted):
            continue
        name = ff.comps[-1]
        if exts is not None and os.path.splitext(name)[1].lower().lstrip(".") not in exts:
            continue
        if a.contains and a.contains.lower() not in "/".join(ff.comps).lower():
            continue
        if not flt.ok("/".join(ff.comps), ff.size, ff.mtime):
            continue
        if not selected("/".join(["Deleted" if ff.deleted else "Existing"] + ff.comps)):
            continue
        todo.append(ff)
    total = sum(f.size for f in todo)
    print("  %d existing files, %d deleted files found; %d selected (%s)" % (n_live, n_del, len(todo), human(total)))
    prog = Progress("Recovering   ", total or 1)
    done = 0
    for ff in todo:
        comps = ["Deleted" if ff.deleted else "Existing"] + ff.comps
        saver.save(comps, ff.size, ff.mtime, fs.condition(ff), "cluster %d" % ff.first,
                   lambda f, ff=ff: fs.write_file(ff, f))
        done += ff.size
        prog.show(done, ff.comps[-1][:40])
    prog.show(done, "", force=True)
    prog.done()
    saver.close()
    if saver.skipped:
        print("  %d files were already recovered by an earlier run and were skipped" % saver.skipped)
    print("  report: %s" % os.path.join(outdir, "Volume%d_report.csv" % vi))
    return saver


# --------------------------------------------------------------------------
# Mac drives: APFS (macOS 10.13 and later, Time Machine on macOS 11+) and HFS+
# --------------------------------------------------------------------------

MAC_EPOCH = 2082844800          # seconds between 1904-01-01 and 1970-01-01


class MacFile:
    """One file found on a Mac volume, ready for recover_listing()."""
    __slots__ = ("comps", "size", "mtime", "deleted", "cond", "src_id", "write", "top")

    def __init__(self, top, comps, size, mtime, cond, src_id, write, deleted=False):
        self.top, self.comps, self.size, self.mtime = top, comps, size, mtime
        self.cond, self.src_id, self.write, self.deleted = cond, src_id, write, deleted


def recover_listing(src, files, outdir, vi, a, exts, counts=None):
    """Shared filter, progress and saving for file systems that list MacFile objects."""
    saver = Saver(os.path.join(outdir, "Volume%d" % vi), os.path.join(outdir, "Volume%d_report.csv" % vi),
                  a.list_only, src, a.resume)
    todo = []
    flt = RecoverFilter(a)
    for mf in files:
        if (a.deleted_only and not mf.deleted) or (a.existing_only and mf.deleted):
            continue
        name = mf.comps[-1]
        if exts is not None and os.path.splitext(name)[1].lower().lstrip(".") not in exts:
            continue
        full = "/".join(mf.comps)
        if a.contains and a.contains.lower() not in full.lower():
            continue
        if not flt.ok(full, mf.size, mf.mtime):
            continue
        if not selected(mf.top + "/" + full):
            continue
        todo.append(mf)
    total = sum(f.size for f in todo)
    if counts:
        print("  " + counts + "; %d selected (%s)" % (len(todo), human(total)))
    else:
        print("  %d files (%s)" % (len(todo), human(total)))
    prog = Progress("Recovering   ", total or 1)
    done = 0
    for mf in todo:
        saver.save(mf.top.split("/") + mf.comps, mf.size, mf.mtime, mf.cond, mf.src_id, mf.write)
        done += mf.size
        prog.show(done, mf.comps[-1][:40])
    prog.show(done, "", force=True)
    prog.done()
    saver.close()
    if saver.skipped:
        print("  %d files were already recovered by an earlier run and were skipped" % saver.skipped)
    print("  report: %s" % os.path.join(outdir, "Volume%d_report.csv" % vi))
    return saver


def _copy_span(src, f, off, n, chunk=4 << 20):
    while n > 0:
        check_stop()
        k = min(chunk, n)
        f.write(src.read(off, k))
        off += k
        n -= k


def _zero_fill(f, n):
    z = bytes(min(n, 4 << 20))
    while n > 0:
        k = min(len(z), n)
        f.write(z[:k])
        n -= k


class _Intervals:
    """Sorted block ranges, for 'is this block used by a live file?' checks."""

    def __init__(self, ranges):
        import bisect
        self._b = bisect
        merged = []
        for s, e in sorted(r for r in ranges if r[1] > r[0]):
            if merged and s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        self.starts = [m[0] for m in merged]
        self.ends = [m[1] for m in merged]

    def overlap(self, s, e):
        """How many blocks of [s, e) are inside the ranges."""
        i = self._b.bisect_right(self.starts, s) - 1
        i = max(i, 0)
        n = 0
        while i < len(self.starts) and self.starts[i] < e:
            lo, hi = max(s, self.starts[i]), min(e, self.ends[i])
            if hi > lo:
                n += hi - lo
            i += 1
        return n


# ---- Apple file compression (decmpfs), used by both APFS and HFS+

def _decmpfs_chunks(rsrc):
    """Zlib-compressed resource fork (decmpfs type 4): list of 64 KiB blocks."""
    off = be32(rsrc, 0)
    count = u32(rsrc, off + 4)
    table = off + 8
    out = []
    for i in range(count):
        o, n = u32(rsrc, table + 8 * i), u32(rsrc, table + 8 * i + 4)
        out.append(rsrc[off + 4 + o:off + 4 + o + n])
    return out


def _zlib_block(b):
    if not b:
        return b""
    if (b[0] & 0x0F) == 0x0F:
        return b[1:]
    return zlib.decompress(b)


def lzvn_decode(src, size):
    """Apple LZVN (used by macOS file compression)."""
    out = bytearray()
    i, n, d = 0, len(src), 0
    while i < n and len(out) < size:
        op = src[i]
        lit = match = 0
        if op == 0x06:                                   # end of stream
            break
        if op in (0x0E, 0x16):                           # nop
            i += 1
            continue
        if op >= 0xE0:
            if op == 0xE0:                               # large literal
                lit, i = src[i + 1] + 16, i + 2
            elif op < 0xF0:                              # small literal
                lit, i = op & 0x0F, i + 1
            elif op == 0xF0:                             # large match, previous distance
                match, i = src[i + 1] + 16, i + 2
            else:                                        # small match, previous distance
                match, i = op & 0x0F, i + 1
        elif 0xA0 <= op < 0xC0:                          # medium distance
            b12 = src[i + 1] | src[i + 2] << 8
            lit = (op >> 3) & 3
            match = ((op & 7) << 2 | (b12 & 3)) + 3
            d = b12 >> 2
            i += 3
        elif 0x70 <= op < 0x80 or (op < 0x40 and op & 7 == 6):
            raise ValueError("bad LZVN data")
        else:
            lit, match = op >> 6, ((op >> 3) & 7) + 3
            low = op & 7
            if low == 6:                                 # previous distance
                i += 1
            elif low == 7:                               # large distance
                d = src[i + 1] | src[i + 2] << 8
                i += 3
            else:                                        # small distance
                d = low << 8 | src[i + 1]
                i += 2
        if lit:
            out += src[i:i + lit]
            i += lit
        if match:
            if not 0 < d <= len(out):
                raise ValueError("bad LZVN distance")
            start = len(out) - d
            if d >= match:
                out += out[start:start + match]
            else:
                for k in range(match):
                    out.append(out[start + k])
    return bytes(out[:size])


# ---- LZFSE (Apple's compression, used for many macOS files)

_L_EXTRA = [0] * 16 + [2, 3, 5, 8]
_L_BASE = list(range(16)) + [16, 20, 28, 60]
_M_EXTRA = [0] * 16 + [3, 5, 8, 11]
_M_BASE = list(range(16)) + [16, 24, 56, 312]
_D_EXTRA = [b // 4 for b in range(4)] * 0 + [0, 0, 0, 0] + [i // 4 for i in range(4, 64)]
_D_BASE = [0, 1, 2, 3, 4, 6, 8, 10, 12, 16, 20, 24, 28, 36, 44, 52, 60, 76, 92, 108, 124, 156, 188, 220, 252, 316,
           380, 444, 508, 636, 764, 892, 1020, 1276, 1532, 1788, 2044, 2556, 3068, 3580, 4092, 5116, 6140, 7164,
           8188, 10236, 12284, 14332, 16380, 20476, 24572, 28668, 32764, 40956, 49148, 57340, 65532, 81916, 98300,
           114684, 131068, 163836, 196604, 229372]
_FREQ_NBITS = [2, 3, 2, 5, 2, 3, 2, 8, 2, 3, 2, 5, 2, 3, 2, 14] * 2
_FREQ_VALUE = [0, 2, 1, 4, 0, 3, 1, -1, 0, 2, 1, 5, 0, 3, 1, -1, 0, 2, 1, 6, 0, 3, 1, -1, 0, 2, 1, 7, 0, 3, 1, -1]
_M64 = (1 << 64) - 1


def _clz32(x):
    return 32 - x.bit_length()


def _fse_table(nstates, freqs, vbits=None, vbase=None):
    """Decoder table: per state (symbol or value base, k or total bits, delta, value bits)."""
    table = []
    n_clz = _clz32(nstates)
    total = 0
    for sym, f in enumerate(freqs):
        if not f:
            continue
        total += f
        if total > nstates:
            raise ValueError("bad LZFSE frequency table")
        k = _clz32(f) - n_clz
        j0 = ((2 * nstates) >> k) - f
        vb = vbits[sym] if vbits else 0
        for j in range(f):
            if j < j0:
                table.append((vbase[sym] if vbase else sym, k + vb, ((f + j) << k) - nstates, vb))
            else:
                table.append((vbase[sym] if vbase else sym, k - 1 + vb, (j - j0) << (k - 1), vb))
    if len(table) < nstates:
        table += [(0, 0, 0, 0)] * (nstates - len(table))
    return table


class _FseIn:
    """LZFSE's backwards bit reader (64-bit variant)."""

    def __init__(self, buf, start, end, nbits):
        self.buf, self.start, self.pos = buf, start, end
        if nbits:
            self.pos -= 8
            self.acc = int.from_bytes(buf[self.pos:self.pos + 8], "little")
            self.n = nbits + 64
        else:
            self.pos -= 7
            self.acc = int.from_bytes(buf[self.pos:self.pos + 7], "little")
            self.n = 56
        if self.pos < start or not 56 <= self.n < 64 or self.acc >> self.n:
            raise ValueError("bad LZFSE stream")

    def flush(self):
        nbits = (63 - self.n) & ~7
        nbytes = nbits >> 3
        self.pos -= nbytes
        if self.pos < self.start:
            raise ValueError("LZFSE stream ends early")
        incoming = int.from_bytes(self.buf[self.pos:self.pos + 8], "little")
        self.acc = ((self.acc << nbits) | (incoming & ((1 << nbits) - 1))) & _M64
        self.n += nbits

    def pull(self, n):
        self.n -= n
        r = self.acc >> self.n
        self.acc &= (1 << self.n) - 1
        return r


def lzfse_decode(src, limit=1 << 31):
    out = bytearray()
    p = 0
    while p + 4 <= len(src) and len(out) < limit:
        magic = src[p:p + 4]
        if magic == b"bvx$":
            break
        if magic == b"bvx-":
            n = u32(src, p + 4)
            out += src[p + 8:p + 8 + n]
            p += 8 + n
            continue
        if magic == b"bvxn":
            n, payload = u32(src, p + 4), u32(src, p + 8)
            out += lzvn_decode(src[p + 12:p + 12 + payload], n)
            p += 12 + payload
            continue
        if magic != b"bvx2":
            raise ValueError("unsupported LZFSE block %r" % magic)
        v0, v1, v2 = u64(src, p + 8), u64(src, p + 16), u64(src, p + 24)
        f = lambda v, o, n: (v >> o) & ((1 << n) - 1)
        n_literals, n_lit_payload, n_matches = f(v0, 0, 20), f(v0, 20, 20), f(v0, 40, 20)
        literal_bits = f(v0, 60, 3) - 7
        lit_states = [f(v1, 0, 10), f(v1, 10, 10), f(v1, 20, 10), f(v1, 30, 10)]
        n_lmd_payload, lmd_bits = f(v1, 40, 20), f(v1, 60, 3) - 7
        header_size = f(v2, 0, 32)
        l_state, m_state, d_state = f(v2, 32, 10), f(v2, 42, 10), f(v2, 52, 10)
        freqs = []
        q, qend = p + 32, p + header_size
        acc = accn = 0
        for _ in range(20 + 20 + 64 + 256):
            while q < qend and accn + 8 <= 32:
                acc |= src[q] << accn
                accn += 8
                q += 1
            b = acc & 31
            nb = _FREQ_NBITS[b]
            v = 8 + ((acc >> 4) & 0xF) if nb == 8 else 24 + ((acc >> 4) & 0x3FF) if nb == 14 else _FREQ_VALUE[b]
            freqs.append(v if nb <= accn else 0)
            acc >>= nb
            accn -= nb
            if accn < 0:
                accn, acc = 0, 0
        l_tab = _fse_table(64, freqs[0:20], _L_EXTRA, _L_BASE)
        m_tab = _fse_table(64, freqs[20:40], _M_EXTRA, _M_BASE)
        d_tab = _fse_table(256, freqs[40:104], _D_EXTRA, _D_BASE)
        lit_tab = _fse_table(1024, freqs[104:360])
        body = p + header_size
        # literals, four interleaved states
        lits = bytearray()
        inp = _FseIn(src, 0, body + n_lit_payload, literal_bits)
        st = lit_states[:]
        for _ in range(0, n_literals, 4):
            inp.flush()
            for k in range(4):
                sym, nb, delta, _vb = lit_tab[st[k]]
                st[k] = delta + inp.pull(nb)
                lits.append(sym)
        # literal / match / distance triples
        lmd = body + n_lit_payload
        inp = _FseIn(src, 0, lmd + n_lmd_payload, lmd_bits)
        li = 0
        d = 0
        for _ in range(n_matches):
            inp.flush()
            vals = []
            for tab, which in ((l_tab, 0), (m_tab, 1), (d_tab, 2)):
                state = (l_state, m_state, d_state)[which]
                base, total, delta, vb = tab[state]
                x = inp.pull(total)
                state = delta + (x >> vb)
                vals.append(base + (x & ((1 << vb) - 1)))
                if which == 0:
                    l_state = state
                elif which == 1:
                    m_state = state
                else:
                    d_state = state
            L, M, D = vals
            if D:
                d = D
            out += lits[li:li + L]
            li += L
            if M:
                start = len(out) - d
                if start < 0:
                    raise ValueError("bad LZFSE match")
                if d >= M:
                    out += out[start:start + M]
                else:
                    for k in range(M):
                        out.append(out[start + k])
        p = lmd + n_lmd_payload
    return bytes(out[:limit])


def _lzvn_chunks(rsrc, size, lzfse=False):
    count = (size + 65535) // 65536
    offs = [u32(rsrc, 4 * k) for k in range(count + 1)]
    parts = []
    for k in range(count):
        c = rsrc[offs[k]:offs[k + 1]]
        want = min(65536, size - 65536 * k)
        if lzfse:
            parts.append(lzfse_decode(c, want) if c[:3] == b"bvx" else c[1:1 + want] if c[:1] == b"\xff" else c[:want])
        else:
            parts.append(c[1:1 + want] if c[:1] == b"\x06" else lzvn_decode(c, want))
    return b"".join(parts)


def decmpfs_decode(hdr, rsrc_reader):
    """Returns (data, None) or (None, reason). hdr is the com.apple.decmpfs attribute."""
    if len(hdr) < 16 or hdr[:4] != b"fpmc":
        return None, "Apple compressed file with an unreadable header"
    kind, size = u32(hdr, 4), u64(hdr, 8)
    try:
        if kind == 1:
            data = hdr[16:16 + size]
        elif kind == 3:
            data = _zlib_block(hdr[16:])
        elif kind == 4:
            data = b"".join(_zlib_block(c) for c in _decmpfs_chunks(rsrc_reader()))
        elif kind == 7:
            body = hdr[16:]
            data = body[1:] if body[:1] == b"\x06" else lzvn_decode(body, size)
        elif kind == 8:
            data = _lzvn_chunks(rsrc_reader(), size)
        elif kind == 11:
            body = hdr[16:]
            data = lzfse_decode(body, size) if body[:3] == b"bvx" else body[1:1 + size]
        elif kind == 12:
            data = _lzvn_chunks(rsrc_reader(), size, lzfse=True)
        else:
            names = {5: "sparse", 9: "raw", 10: "raw"}
            if kind in (9, 10):          # stored uncompressed, inline or in the resource fork
                raw = hdr[16:] if kind == 9 else rsrc_reader()
                if kind == 10:
                    raw = b"".join(c[1:] if c[:1] == b"\xff" else c for c in _decmpfs_chunks(raw))
                return raw[:size], None
            return None, "Apple %s compressed file (this compression isn't supported yet)" % names.get(kind, "type %d" % kind)
    except (zlib.error, IndexError, ValueError) as e:
        return None, "Apple compressed file could not be decompressed (%s)" % e
    return data[:size], None


# ---- APFS

APFS_ROLES = {0: "", 1: "System", 2: "User", 4: "Recovery", 8: "VM", 0x10: "Preboot", 0x20: "Installer",
              0x40: "Data", 0x80: "Baseband", 0xC0: "Update", 0x100: "xART", 0x140: "Hardware",
              0x180: "Backup", 0x200: "Enterprise", 0x280: "Prelogin"}
APFS_SKIP_ROLES = {1, 4, 8, 0x10, 0x20, 0x80, 0xC0, 0x100, 0x140, 0x280}


def fletcher64_ok(block):
    import array
    w = array.array("I")
    w.frombytes(block[8:len(block) - (len(block) % 4)])
    if sys.byteorder == "big":
        w.byteswap()
    n = len(w)
    m = 0xFFFFFFFF
    s1 = sum(w) % m
    s2 = sum(map(operator.mul, range(n, 0, -1), w)) % m
    c1 = m - ((s1 + s2) % m)
    c2 = m - ((s1 + c1) % m)
    return ((c2 << 32) | c1) == u64(block, 0)


def apfs_xfields(b, o):
    out = {}
    if o + 4 > len(b):
        return out
    n = u16(b, o)
    hdr, data = o + 4, o + 4 + 4 * n
    for i in range(n):
        if hdr + 4 * i + 4 > len(b):
            break
        typ, sz = b[hdr + 4 * i], u16(b, hdr + 4 * i + 2)
        out[typ] = b[data:data + sz]
        data += (sz + 7) & ~7
    return out


class ApfsTable:
    """The records of one file system tree (or of many old tree nodes merged)."""

    def __init__(self):
        self.inodes = {}      # id -> [parent, private_id, mtime, mode, size, name, bsd_flags, xid]
        self.drecs = {}       # (parent, name) -> (file_id, type, xid)
        self.ext = {}         # stream id -> {logical: (length, phys)}
        self.xattr = {}       # (inode, name) -> ("inline", bytes) or ("stream", stream id, size)

    def add(self, k, v, hashed, xid=0):
        if len(k) < 8:
            return
        hdr = u64(k, 0)
        oid, typ = hdr & 0x0FFFFFFFFFFFFFFF, hdr >> 60
        if typ == 3 and len(v) >= 92:
            old = self.inodes.get(oid)
            if old and old[7] > xid:
                return
            xf = apfs_xfields(v, 92)
            name = xf.get(4, b"").split(b"\0")[0].decode("utf-8", "replace")
            size = u64(xf[8], 0) if 8 in xf and len(xf[8]) >= 8 else 0
            self.inodes[oid] = [u64(v, 0), u64(v, 8), u64(v, 24) // 1000000000, u16(v, 80), size, name,
                                u32(v, 68), xid]
        elif typ == 9:
            if hashed:
                nl = u32(k, 8) & 0x3FF
                name = k[12:12 + nl]
            else:
                nl = u16(k, 8)
                name = k[10:10 + nl]
            name = name.split(b"\0")[0].decode("utf-8", "replace")
            if len(v) < 18:
                return
            key = (oid, name)
            old = self.drecs.get(key)
            if old and old[2] > xid:
                return
            self.drecs[key] = (u64(v, 0), u16(v, 16) & 0xF, xid)
        elif typ == 8 and len(k) >= 16 and len(v) >= 16:
            d = self.ext.setdefault(oid, {})
            logical = u64(k, 8)
            if logical not in d or xid >= d[logical][2]:
                d[logical] = (u64(v, 0) & 0x00FFFFFFFFFFFFFF, u64(v, 8), xid)
        elif typ == 4 and len(k) >= 10 and len(v) >= 4:
            nl = u16(k, 8)
            name = k[10:10 + nl].split(b"\0")[0]
            if name not in (b"com.apple.decmpfs", b"com.apple.ResourceFork"):
                return
            flags, dl = u16(v, 0), u16(v, 2)
            if flags & 2:
                self.xattr[(oid, name)] = ("inline", v[4:4 + dl])
            elif flags & 1 and len(v) >= 20:
                self.xattr[(oid, name)] = ("stream", u64(v, 4), u64(v, 12))


class APFS:
    def __init__(self, src, start, size=None):
        """size: the partition size, used when the container's first block is destroyed."""
        self.src, self.start = src, start
        self.bad = 0
        self.kind = "APFS"
        b0 = src.read(start, 4096)
        if b0[32:36] == b"NXSB" and u32(b0, 36) in (4096, 8192, 16384, 32768, 65536):
            self.bs, self.blocks = u32(b0, 36), u64(b0, 40)
        elif size:
            self.bs, self.blocks = 4096, size // 4096
        else:
            raise ValueError("not an APFS container")
        self.vol_size = self.bs * self.blocks
        self.checkpoints = self._superblocks()
        if not self.checkpoints and not size:
            raise ValueError("no undamaged APFS container superblock")
        self.nx = self.checkpoints[0] if self.checkpoints else None
        if self.nx is not None:
            self.bs, self.blocks = u32(self.nx, 36), u64(self.nx, 40)
            self.vol_size = self.bs * self.blocks
        self.xid = u64(self.nx, 16) if self.nx is not None else 0

    def read_block(self, n, count=1):
        return self.src.read(self.start + n * self.bs, self.bs * count)

    def obj(self, paddr):
        if not paddr or paddr >= self.blocks:
            return None
        b = self.read_block(paddr)
        if len(b) < self.bs or not fletcher64_ok(b):
            self.bad += 1
            return None
        return b

    def _superblocks(self):
        found = {}
        b = self.obj(0)
        if b is not None and b[32:36] == b"NXSB":
            found[u64(b, 16)] = b
        nx = b
        if nx is None:                       # first block damaged: look for checkpoint copies near the start
            data = self.read_block(0, min(self.blocks, 16384))
            for i in range(1, len(data) // self.bs):
                blk = data[i * self.bs:(i + 1) * self.bs]
                if blk[32:36] == b"NXSB" and fletcher64_ok(blk):
                    found[u64(blk, 16)] = blk
            return [found[x] for x in sorted(found, reverse=True)]
        base, count = u64(nx, 112), u32(nx, 104)
        if not base >> 63 and 0 < count < 1 << 16:
            data = self.read_block(base, count)
            for i in range(count):
                blk = data[i * self.bs:(i + 1) * self.bs]
                if blk[32:36] == b"NXSB" and len(blk) == self.bs and fletcher64_ok(blk):
                    found[u64(blk, 16)] = blk
        return [found[x] for x in sorted(found, reverse=True)]

    # B-trees
    def node_records(self, node, fixed=None):
        flags, n = u16(node, 32), u32(node, 36)
        toff, tlen = u16(node, 40), u16(node, 42)
        root, leaf, isfixed = flags & 1, flags & 2, flags & 4
        ns = len(node)
        toc = 56 + toff
        kstart = toc + tlen
        vend = ns - (40 if root else 0)
        if isfixed:
            ksz, vsz = fixed or (16, 16)
            if root:
                ksz, vsz = u32(node, ns - 32) or ksz, u32(node, ns - 28) or vsz
        for i in range(n):
            if isfixed:
                e = toc + 4 * i
                ko, vo = u16(node, e), u16(node, e + 2)
                kl, vl = ksz, (vsz if leaf else 8)
            else:
                e = toc + 8 * i
                ko, kl, vo, vl = u16(node, e), u16(node, e + 2), u16(node, e + 4), u16(node, e + 6)
            if vo == 0xFFFF or e + 4 > ns:
                continue
            k = node[kstart + ko:kstart + ko + kl]
            v = node[vend - vo:vend - vo + vl]
            yield k, v, bool(leaf)

    def btree(self, root_paddr, resolve=None, fixed=None, seen=None):
        """Leaf records. Nodes already in 'seen' are skipped, so an older tree that shares most of its
        nodes with the current one (APFS copies on write) only costs the nodes that differ."""
        stack = [root_paddr]
        seen = set() if seen is None else seen
        while stack:
            p = stack.pop()
            if not p or p in seen:
                continue
            seen.add(p)
            node = self.obj(p)
            if node is None:
                continue
            for k, v, leaf in self.node_records(node, fixed):
                if leaf:
                    yield k, v
                elif len(v) >= 8:
                    c = u64(v, 0)
                    stack.append(resolve(c) if resolve else c)
            check_stop()

    def omap(self, omap_paddr):
        """Object map: virtual id -> [(xid, block)], newest first."""
        om = self.obj(omap_paddr)
        m = {}
        if om is None:
            return m
        for k, v in self.btree(u64(om, 48), fixed=(16, 16)):
            if len(k) < 16 or len(v) < 16 or u32(v, 0) & 1:
                continue
            m.setdefault(u64(k, 0), []).append((u64(k, 8), u64(v, 8)))
        for lst in m.values():
            lst.sort(reverse=True)
        return m

    @staticmethod
    def resolver(m, maxxid=None):
        def r(oid):
            for x, p in m.get(oid, ()):
                if maxxid is None or x <= maxxid:
                    return p
            return None
        return r

    def volumes(self, nx=None):
        nx = nx or self.nx
        if nx is None:
            return []
        r = self.resolver(self.omap(u64(nx, 160)), u64(nx, 16))
        out = []
        for i in range(min(u32(nx, 180), 100)):
            oid = u64(nx, 184 + 8 * i)
            if not oid:
                continue
            sb = self.obj(r(oid))
            if sb is not None and sb[32:36] == b"APSB":
                out.append(ApfsVolume(self, sb, i))
        return out


class ApfsVolume:
    def __init__(self, c, sb, index):
        self.c, self.sb, self.index = c, sb, index
        self.name = sb[704:960].split(b"\0")[0].decode("utf-8", "replace")
        self.role = u16(sb, 964)
        self.encrypted = not (u64(sb, 264) & 1)
        incompat = u64(sb, 56)
        self.hashed = bool(incompat & 9)
        self.sealed = bool(incompat & 0x20)
        self.xid = u64(sb, 16)
        self.used = u64(sb, 88) * c.bs
        self.files_count = u64(sb, 184)
        self._omap = None

    @property
    def role_name(self):
        return APFS_ROLES.get(self.role, "role %d" % self.role)

    def omap(self):
        if self._omap is None:
            self._omap = self.c.omap(u64(self.sb, 128))
        return self._omap

    def table(self, sb=None, maxxid=None, seen=None):
        sb = sb or self.sb
        r = self.c.resolver(self.omap(), maxxid)
        t = ApfsTable()
        root = r(u64(sb, 136))
        for k, v in self.c.btree(root, r, seen=seen):
            t.add(k, v, self.hashed)
        if self.sealed:                         # sealed volumes keep file extents in a separate tree
            for k, v in self.c.btree(u64(sb, 1032)):
                if len(k) >= 16 and len(v) >= 16:
                    t.ext.setdefault(u64(k, 0), {})[u64(k, 8)] = (u64(v, 0) & 0x00FFFFFFFFFFFFFF, u64(v, 8), 0)
        return t

    def snapshots(self):
        out = []
        for k, v in self.c.btree(u64(self.sb, 152)):
            if len(k) >= 8 and u64(k, 0) >> 60 == 1 and len(v) >= 50:
                xid = u64(k, 0) & 0x0FFFFFFFFFFFFFFF
                nl = u16(v, 48)
                name = v[50:50 + nl].split(b"\0")[0].decode("utf-8", "replace")
                out.append({"xid": xid, "sblock": u64(v, 8), "time": u64(v, 16) // 1000000000, "name": name})
        out.sort(key=lambda s: s["xid"], reverse=True)
        return out

    def older_tables(self, seen):
        """File trees from older checkpoints still on the drive (recently deleted files live there)."""
        for nx in self.c.checkpoints[1:]:
            try:
                for v in self.c.volumes(nx):
                    if v.index == self.index and v.xid < self.xid:
                        yield "checkpoint %d" % v.xid, v.table(seen=seen), None
            except Exception:
                continue


def apfs_paths(tables):
    """Directory id -> (parent id, name), from every table given (newest first wins)."""
    dirs = {}
    for t in tables:
        for (parent, name), (fid, typ, _x) in t.drecs.items():
            if typ == 4 and fid not in dirs:
                dirs[fid] = (parent, name)
        for oid, ino in t.inodes.items():
            if (ino[3] & 0o170000) == 0o040000 and oid not in dirs and ino[5]:
                dirs[oid] = (ino[0], ino[5])
    return dirs


def apfs_path(dirs, parent):
    comps, seen = [], set()
    while parent not in (1, 2):
        if parent in seen or parent not in dirs or len(comps) > 255:
            return ["Lost folders", "folder %d" % parent] + comps[::-1]
        seen.add(parent)
        parent, name = dirs[parent]
        comps.append(safe_name(name))
    return comps[::-1]


class ApfsReader:
    """Turns ApfsTable records into MacFile objects with writers."""

    def __init__(self, c):
        self.c = c

    def stream(self, t, sid, size, f):
        ext = t.ext.get(sid, {})
        pos = 0
        for logical in sorted(ext):
            if logical >= size:
                break
            ln, phys = ext[logical][0], ext[logical][1]
            if logical > pos:
                _zero_fill(f, logical - pos)
                pos = logical
            n = min(ln, size - pos) if logical == pos else 0
            if n <= 0:
                continue
            if phys:
                _copy_span(self.c.src, f, self.c.start + phys * self.c.bs + (pos - logical), n)
            else:
                _zero_fill(f, n)
            pos += n
        if pos < size:
            _zero_fill(f, size - pos)

    def blocks_of(self, t, sid):
        return [(e[1], e[1] + (e[0] + self.c.bs - 1) // self.c.bs) for e in t.ext.get(sid, {}).values() if e[1]]

    def xattr_bytes(self, t, oid, name, limit=1 << 30):
        x = t.xattr.get((oid, name))
        if not x:
            return b""
        if x[0] == "inline":
            return x[1]
        col = _Collector()
        self.stream(t, x[1], min(x[2], limit), col)
        return col.data()

    def files(self, t, dirs, top, keep=None, cond_fn=None, deleted=False):
        out = []
        for oid, ino in t.inodes.items():
            if keep is not None and not keep(oid):
                continue
            mode = ino[3]
            if (mode & 0o170000) != 0o100000:
                continue
            parent, priv, mtime, _m, size, name, bsd, _x = ino
            if not name:
                name = "file %d" % oid
            comps = apfs_path(dirs, parent) + [safe_name(name)]
            compressed = bsd & 0x20
            hdr = None
            if compressed:
                hdr = self.xattr_bytes(t, oid, b"com.apple.decmpfs")
                if len(hdr) >= 16 and hdr[:4] == b"fpmc":
                    size = u64(hdr, 8)
            cond = cond_fn(t, priv) if cond_fn else "good"

            def write(f, t=t, oid=oid, priv=priv, size=size, hdr=hdr):
                if hdr:
                    data, why = decmpfs_decode(hdr, lambda: self.xattr_bytes(t, oid, b"com.apple.ResourceFork"))
                    if data is None:
                        raise ValueError(why)
                    f.write(data)
                else:
                    self.stream(t, priv, size, f)
            out.append(MacFile(top, comps, size, mtime, cond, "inode %d" % oid, write, deleted))
        # hard links: extra names pointing at the same file
        names = {}
        for (parent, name), (fid, typ, _x) in t.drecs.items():
            if typ == 8:
                names.setdefault(fid, []).append((parent, name))
        by_id = {}
        for mf in out:
            by_id[int(mf.src_id.split()[1])] = mf
        extra = []
        for fid, lst in names.items():
            mf = by_id.get(fid)
            if mf is None or len(lst) < 2:
                continue
            for parent, name in lst:
                comps = apfs_path(dirs, parent) + [safe_name(name)]
                if comps != mf.comps:
                    extra.append(MacFile(top, comps, mf.size, mf.mtime, mf.cond, mf.src_id, mf.write, deleted))
        return out + extra


def apfs_deep_tables(c, hashed=True, progress=True):
    """Every file system tree leaf node still on the drive, for deleted files and damaged containers."""
    import re
    pat = re.compile(rb"[\x02\x03]\x00\x00\x00\x0e\x00\x00\x00")
    t = ApfsTable()
    chunk = max(c.bs, 8 << 20) // c.bs * c.bs
    total = c.blocks * c.bs
    prog = Progress("Searching    ", total) if progress else None
    pos = 0
    nodes = 0
    while pos < total:
        check_stop()
        data = c.src.read(c.start + pos, min(chunk, total - pos))
        for m in pat.finditer(data):
            o = m.start() - 24
            if o < 0 or o % c.bs:
                continue
            node = data[o:o + c.bs]
            if len(node) < c.bs or u16(node, 34) != 0 or not (u16(node, 32) & 2) or not fletcher64_ok(node):
                continue
            nodes += 1
            xid = u64(node, 16)
            for k, v, leaf in c.node_records(node):
                t.add(k, v, hashed, xid)
        pos += len(data) or chunk
        if prog:
            prog.show(pos, "%d old folder records" % nodes)
    if prog:
        prog.show(total, "", force=True)
        prog.done()
    return t


def recover_apfs(src, start, outdir, vi, a, exts, size=None):
    try:
        c = APFS(src, start, size)
    except ValueError as e:
        print("  cannot open APFS: %s" % e)
        return vi, []
    savers = []
    vols = c.volumes()
    print("  APFS container, block %d bytes, %s, %d volume(s)%s" % (
        c.bs, human(c.vol_size), len(vols), "" if vols else " readable"))
    reader = ApfsReader(c)
    deep = None
    if getattr(a, "thorough", False) or not vols:
        print("  Searching the whole container for old folder records (this reads every block)...")
        deep = apfs_deep_tables(c, hashed=all(v.hashed for v in vols) if vols else True)
    if not vols and deep is not None:
        print("  The container's index is damaged. Rebuilding from the folder records found.")
        dirs = apfs_paths([deep])
        files = reader.files(deep, dirs, "Found")
        vi += 1
        savers.append(recover_listing(src, files, outdir, vi, a, exts))
        return vi, savers
    users = [v for v in vols if a.include_system or v.role not in APFS_SKIP_ROLES]
    for v in vols:
        if v not in users:
            print("  skipping volume '%s' (%s, macOS system files)" % (v.name, v.role_name))
    for v in users:
        vi += 1
        print("\nVolume %d: APFS '%s'%s, %s used" % (vi, v.name, (" (%s)" % v.role_name) if v.role_name else "",
                                                     human(v.used)))
        if v.encrypted:
            print("  This volume is encrypted with FileVault. Unlock it on a Mac, then recover from the unlocked "
                  "disk, or use Disk Utility to copy the files off.")
            continue
        seen = set()
        live = v.table(seen=seen)
        live_blocks = _Intervals([b for sid in live.ext for b in reader.blocks_of(live, sid)])

        def cond_for(t, sid, live_blocks=live_blocks):
            blocks = reader.blocks_of(t, sid)
            n = sum(e - s for s, e in blocks)
            if not n:
                return "good"
            used = sum(live_blocks.overlap(s, e) for s, e in blocks)
            if not used:
                return "good"
            return "possibly overwritten %d%%" % (100 * used // n)
        others = []                     # (top, table, cond function)
        snaps = v.snapshots()
        for s in snaps:
            ssb = c.obj(s["sblock"])
            if ssb is None or ssb[32:36] != b"APSB":
                continue
            try:
                others.append(("Snapshots/" + safe_name(s["name"] or "snapshot %d" % s["xid"]),
                               v.table(ssb, s["xid"], seen=seen), lambda t, sid: "good"))
            except Exception:
                continue
        for label, t, _ in v.older_tables(seen):
            others.append(("Deleted", t, cond_for))
        if deep is not None:
            others.append(("Deleted", deep, cond_for))
        dirs = apfs_paths([live] + [t for _, t, _f in others])
        files = reader.files(live, dirs, "Existing")
        seen = set(live.inodes)
        n_live = len(files)
        n_old = 0
        snap_n = 0
        for top, t, cf in others:
            fresh = [oid for oid in t.inodes if oid not in seen]
            if not fresh:
                continue
            fs_ = set(fresh)
            extra = reader.files(t, dirs, top, keep=fs_.__contains__, cond_fn=cf, deleted=True)
            seen.update(fresh)
            files += extra
            if top.startswith("Snapshots"):
                snap_n += len(extra)
            else:
                n_old += len(extra)
        msg = "%d existing files, %d deleted files found" % (n_live, n_old)
        if snaps:
            msg += ", %d more in %d snapshot(s)" % (snap_n, len(snaps))
        savers.append(recover_listing(src, files, outdir, vi, a, exts, counts=msg))
    return vi, savers


# ---- HFS+ (Macs before 2017, Time Machine disks before macOS 11, many old external drives)

def hfs_find(src, off, size=None):
    """Offset of the HFS+ volume, also inside an old HFS wrapper. None if none."""
    h = src.read(off + 1024, 512)
    if h[:2] in (b"H+", b"HX"):
        return off
    if size and src.read(off + size - 1024, 2) in (b"H+", b"HX"):
        return off                                   # main header damaged, backup copy at the end
    if h[:2] == b"BD" and h[124:126] in (b"H+", b"HX"):
        blk = be32(h, 20)
        first = be16(h, 28)
        return off + first * 512 + be16(h, 126) * blk
    return None


class HFSPlus:
    def __init__(self, src, start, size=None):
        base = hfs_find(src, start, size)
        if base is None:
            raise ValueError("not an HFS+ volume")
        self.src, self.start = src, base
        h = src.read(base + 1024, 512)
        self.used_backup = h[:2] not in (b"H+", b"HX")
        if self.used_backup:
            h = src.read(base + size - 1024, 512)
        self.h = h
        self.bs = be32(h, 40)
        if self.bs < 512 or self.bs & (self.bs - 1):
            raise ValueError("bad HFS+ block size")
        self.blocks = be32(h, 44)
        self.vol_size = self.bs * self.blocks
        self.kind = "HFSX" if h[:2] == b"HX" else "HFS+"
        self.journal = be32(h, 4) & 0x2000
        self.overflow = {}           # (fileID, fork) -> extra extents
        self.ext_fork = self.fork(h, 192)
        self.cat_fork = self.fork(h, 272)
        self.attr_fork = self.fork(h, 352)
        self.alloc_fork = self.fork(h, 112)
        self._load_overflow()
        self.cat_fork = (self.cat_fork[0], self.cat_fork[1] + self.overflow.get((4, 0), []))
        self.attr_fork = (self.attr_fork[0], self.attr_fork[1] + self.overflow.get((8, 0), []))
        self._bitmap = None

    @staticmethod
    def fork(b, o):
        size = be64(b, o)
        ext = [(be32(b, o + 16 + 8 * i), be32(b, o + 20 + 8 * i)) for i in range(8)]
        return size, [e for e in ext if e[1]]

    def read_fork(self, fork, limit=None):
        col = _Collector()
        self.write_fork(fork, col, limit)
        return col.data()

    def write_fork(self, fork, f, limit=None):
        size, ext = fork
        if limit is not None:
            size = min(size, limit)
        left = size
        for s, n in ext:
            if left <= 0:
                break
            k = min(left, n * self.bs)
            _copy_span(self.src, f, self.start + s * self.bs, k)
            left -= k
        if left > 0:
            _zero_fill(f, left)

    def btree_nodes(self, fork):
        """(node size, list of nodes) for a B-tree file, read whole."""
        data = self.read_fork(fork)
        if len(data) < 512:
            return 0, b""
        ns = be16(data, 14 + 18)
        if ns < 512 or ns & (ns - 1):
            return 0, b""
        return ns, data

    @staticmethod
    def node_records(node):
        n = be16(node, 10)
        ns = len(node)
        offs = [be16(node, ns - 2 * (i + 1)) for i in range(n + 1)]
        for i in range(n):
            a_, b_ = offs[i], offs[i + 1]
            if 14 <= a_ < b_ <= ns:
                yield node[a_:b_]

    def leaf_records(self, data, ns, all_nodes=False):
        """Leaf records of the tree. all_nodes also reads unused nodes (old records of deleted files)."""
        first = be32(data, 14 + 10)
        count = len(data) // ns
        seen = set()
        node = first
        while node and node < count and node not in seen:
            seen.add(node)
            nd = data[node * ns:(node + 1) * ns]
            if nd[8:9] == b"\xff":
                for r in self.node_records(nd):
                    yield r, True
            node = be32(nd, 0)
        if all_nodes:
            for i in range(1, count):
                if i in seen:
                    continue
                nd = data[i * ns:(i + 1) * ns]
                if nd[8:9] == b"\xff" and 0 < be16(nd, 10) < ns // 8:
                    for r in self.node_records(nd):
                        yield r, False

    def _load_overflow(self):
        ns, data = self.btree_nodes(self.ext_fork)
        if not ns:
            return
        for r, _live in self.leaf_records(data, ns):
            if len(r) < 12 + 64:
                continue
            kl = be16(r, 0)
            fork, fid, startb = r[2], be32(r, 4), be32(r, 8)
            body = r[2 + kl:]
            ext = [(be32(body, 8 * i), be32(body, 8 * i + 4)) for i in range(8) if len(body) >= 8 * i + 8]
            self.overflow.setdefault((fid, fork), []).append((startb, [e for e in ext if e[1]]))
        for k, lst in self.overflow.items():
            lst.sort()
            self.overflow[k] = [e for _s, ex in lst for e in ex]

    def allocated(self, block):
        if self._bitmap is None:
            self._bitmap = self.read_fork(self.alloc_fork)
        i = block >> 3
        return i < len(self._bitmap) and bool(self._bitmap[i] & (0x80 >> (block & 7)))

    def journal_nodes(self, ns):
        """Catalog-sized blocks in the journal: older copies of catalog nodes."""
        if not self.journal:
            return
        jib = be32(self.h, 12)
        info = self.src.read(self.start + jib * self.bs, 512)
        joff, jsize = be64(info, 36), be64(info, 44)
        if not jsize or jsize > 1 << 31:
            return
        if be32(info, 0) & 2:            # journal on another device
            return
        piece = 8 << 20
        pos = 0
        while pos < jsize:
            check_stop()
            data = self.src.read(self.start + joff + pos, min(piece + ns, jsize - pos))
            for o in range(0, min(piece, len(data) - ns + 1), 512):
                if data[o + 8] != 0xFF or data[o + 9] != 1:
                    continue
                nd = data[o:o + ns]
                n = be16(nd, 10)
                if not 0 < n < ns // 8 or be16(nd, ns - 2) != 14:
                    continue
                yield nd
            pos += piece

    def catalog(self, deep=True):
        """Live and old catalog records: (records dict by CNID, live set)."""
        ns, data = self.btree_nodes(self.cat_fork)
        if not ns:
            raise ValueError("catalog unreadable")
        recs = {}                    # cnid -> (parent, name, type, record, live)
        next_id = be32(self.h, 64) or 1 << 32
        threads = {}
        live_ids = set()

        def take(r, live):
            if len(r) < 8:
                return
            kl = be16(r, 0)
            if kl < 6 or 2 + kl + 2 > len(r):
                return
            parent = be32(r, 2)
            nl = be16(r, 6)
            if 8 + 2 * nl > 2 + kl:
                return
            try:
                name = r[8:8 + 2 * nl].decode("utf-16-be")
            except UnicodeDecodeError:
                return
            body = r[2 + kl:]
            typ = be16(body, 0) if len(body) >= 2 else 0
            if typ in (1, 2) and len(body) >= (248 if typ == 2 else 88):
                cnid = be32(body, 8)
                if not 16 <= cnid < next_id:
                    return
                if live:
                    live_ids.add(cnid)
                old = recs.get(cnid)
                if old is None or (live and not old[4]):
                    recs[cnid] = (parent, name, typ, body, live)
            elif typ in (3, 4) and live:
                threads[parent] = True
        for r, live in self.leaf_records(data, ns, all_nodes=deep):
            take(r, live)
        if deep:
            for nd in self.journal_nodes(ns):
                for r in self.node_records(nd):
                    take(r, False)
        return recs, live_ids

    def attributes(self):
        """fileID -> {name: ("inline", bytes) or ("fork", forkdata)} for decmpfs."""
        out = {}
        if not self.attr_fork[0]:
            return out
        ns, data = self.btree_nodes(self.attr_fork)
        if not ns:
            return out
        for r, _live in self.leaf_records(data, ns):
            if len(r) < 16:
                continue
            kl = be16(r, 0)
            fid = be32(r, 4)
            nl = be16(r, 12)
            try:
                name = r[14:14 + 2 * nl].decode("utf-16-be")
            except UnicodeDecodeError:
                continue
            if name != "com.apple.decmpfs":
                continue
            body = r[2 + kl:]
            if len(body) >= 16 and be32(body, 0) == 0x10:
                out[fid] = body[16:16 + be32(body, 12)]
        return out


def recover_hfs(src, start, outdir, vi, a, exts, size=None):
    try:
        fs = HFSPlus(src, start, size)
    except ValueError as e:
        print("  cannot open HFS+: %s" % e)
        return vi, []
    vi += 1
    print("\nVolume %d: %s, block %d bytes, %s%s" % (vi, fs.kind, fs.bs, human(fs.vol_size),
                                                     ", journaled" if fs.journal else ""))
    if fs.used_backup:
        print("  main volume header is damaged; using the backup copy")
    try:
        recs, live_ids = fs.catalog(deep=True)
    except ValueError as e:
        print("  cannot read the catalog: %s" % e)
        return vi, []
    attrs = fs.attributes()
    dirs = {cnid: (p, n) for cnid, (p, n, typ, body, live) in recs.items() if typ == 1}
    private = {n: cnid for cnid, (p, n, typ, body, live) in recs.items() if p == 2 and typ == 1}
    priv_dir = private.get("\0\0\0\0HFS+ Private Data")
    inodes = {}
    if priv_dir:
        for cnid, (p, n, typ, body, live) in recs.items():
            if p == priv_dir and typ == 2 and n.startswith("iNode"):
                inodes[n[5:]] = cnid

    linked = {}                      # Time Machine folder hard links: real folder -> where it appears
    for cnid, (p, n, typ, body, live) in recs.items():
        if typ == 2 and live and body[48:52] == b"fdrp" and body[52:56] == b"MACS":
            target = be32(body, 44)
            if target not in linked or p > linked[target][0]:
                linked[target] = (p, n)
    dirs.update(linked)

    def path(parent):
        comps, seen = [], set()
        while parent not in (1, 2):
            if parent in seen or parent not in dirs or len(comps) > 255:
                return ["Lost folders", "folder %d" % parent] + comps[::-1]
            seen.add(parent)
            parent, name = dirs[parent]
            comps.append(safe_name(name.replace("/", ":")))
        return comps[::-1]

    files = []
    n_live = n_del = 0
    for cnid, (parent, name, typ, body, live) in recs.items():
        if typ != 2:
            continue
        if parent == priv_dir or (name.startswith(".") and parent == 2 and name in (
                ".journal", ".journal_info_block", ".HFS+ Private Directory Data\r")):
            continue
        if cnid in live_ids and not live:
            continue
        ftype, creator = body[48:52], body[52:56]
        if ftype == b"fdrp" and creator == b"MACS":
            continue
        data_body = body
        real = cnid
        if ftype == b"hlnk" and creator == b"hfs+":
            target = inodes.get(str(be32(body, 44)))
            if target is None:
                continue
            data_body = recs[target][3]
            real = target
        fork = fs.fork(data_body, 88)
        extra = fs.overflow.get((real, 0), [])
        if extra and live:
            fork = (fork[0], fork[1] + extra)
        rfork = fs.fork(data_body, 168)
        mtime = be32(data_body, 16)
        mtime = mtime - MAC_EPOCH if mtime > MAC_EPOCH else None
        size = fork[0]
        hdr = attrs.get(real) if (data_body[41] & 0x20) else None    # UF_COMPRESSED in ownerFlags
        if hdr and len(hdr) >= 16:
            size = u64(hdr, 8)
        if live:
            cond = "good"
            n_live += 1
        else:
            n_del += 1
            blocks = [b for s, n in fork[1] for b in range(s, s + n)] if fork[0] < 1 << 30 else []
            used = sum(1 for b in blocks if fs.allocated(b))
            cond = "good" if not used else "possibly overwritten %d%%" % (100 * used // max(1, len(blocks)))
            if fork[0] > sum(n for _s, n in fork[1]) * fs.bs:
                cond += "; only part of the file's location is known"

        def write(f, fork=fork, rfork=rfork, hdr=hdr):
            if hdr:
                data, why = decmpfs_decode(hdr, lambda: fs.read_fork(rfork))
                if data is None:
                    raise ValueError(why)
                f.write(data)
            else:
                fs.write_fork(fork, f)
        files.append(MacFile("Existing" if live else "Deleted", path(parent) + [safe_name(name.replace("/", ":"))],
                             size, mtime, cond, "CNID %d" % cnid, write, not live))
    return vi, [recover_listing(src, files, outdir, vi, a, exts,
                                counts="%d existing files, %d deleted files found" % (n_live, n_del))]


# --------------------------------------------------------------------------
# NAS drives: Linux software RAID (md), LVM, Btrfs and XFS
# (Synology, UGREEN, QNAP, Netgear ReadyNAS, TrueNAS SCALE apps, Linux servers)
# --------------------------------------------------------------------------

class SubSource:
    """A slice of another source (a partition, or a RAID member's data area)."""

    def __init__(self, base, off, size, label=""):
        self.base, self.off, self.size = base, off, max(0, size)
        self.label = label or getattr(base, "path", "")
        self.path = self.label
        self.device = False
        self.sector = 512
        self.bad = []

    @property
    def read_errors(self):
        return self.base.read_errors

    def read(self, off, n):
        if off < 0:
            n += off
            off = 0
        n = min(n, self.size - off)
        if n <= 0:
            return b""
        return self.base.read(self.off + off, n)

    def damaged(self, off, n):
        return self.base.damaged(self.off + off, n)


class MappedSource:
    """A virtual drive made of pieces of other sources: RAID arrays and LVM volumes.
    Subclasses implement pieces(off, n) -> [(source or None, offset, length)]; None means zeros."""
    device = False
    sector = 512
    bad = []

    def __init__(self, size, label):
        self.size, self.label, self.path = size, label, label
        self.members = []

    @property
    def read_errors(self):
        return sum(m.read_errors for m in self.members if m is not None)

    def read(self, off, n):
        if off < 0:
            n += off
            off = 0
        n = min(n, self.size - off)
        if n <= 0:
            return b""
        out = []
        for src, o, k in self.pieces(off, n):
            if src is None:
                out.append(bytes(k))
            elif callable(src):
                out.append(src(o, k))
            else:
                out.append(src.read(o, k))
        return b"".join(out)

    def damaged(self, off, n):
        for src, o, k in self.pieces(off, n):
            if src is not None and not callable(src) and src.damaged(o, k):
                return True
        return False


# ---- md RAID superblocks

MD_MAGIC = 0xa92b4efc
MD_LEVELS = {0xFFFFFFFF: "linear", 0: "RAID 0", 1: "RAID 1", 4: "RAID 4", 5: "RAID 5", 6: "RAID 6", 10: "RAID 10"}


def md_superblock(src, off, size):
    """md member info for a partition or disk, or None."""
    cands = [(off + 4096, "1.2"), (off, "1.1")]
    if size and size > 1 << 20:
        cands.append((off + ((size - 8192) & ~4095), "1.0"))
        cands.append((off + (size & ~65535) - 65536, "0.90"))
    for at, ver in cands:
        b = src.read(at, 4096 if ver != "0.90" else 4096)
        if len(b) < 256 or u32(b, 0) != MD_MAGIC:
            continue
        if ver == "0.90":
            if u32(b, 4) != 0:
                continue
            words = [u32(b, 4 * i) for i in range(1024)]
            level = words[7]
            return {"version": "0.90", "uuid": b[20:24] + b[52:64], "name": "", "level": level,
                    "layout": words[64], "chunk": words[65], "raid_disks": words[10],
                    "role": words[995], "data_offset": off, "data_size": words[8] * 1024,
                    "events": (words[39] << 32) | words[40], "at": at}
        if u32(b, 4) != 1:
            continue
        max_dev = u32(b, 220)
        devn = u32(b, 160)
        role = u16(b, 256 + 2 * devn) if devn < max_dev and 256 + 2 * devn + 2 <= len(b) else 0xFFFF
        return {"version": ver, "uuid": b[16:32], "name": b[32:64].split(b"\0")[0].decode("utf-8", "replace"),
                "level": u32(b, 72), "layout": u32(b, 76), "chunk": u32(b, 88) * 512,
                "raid_disks": u32(b, 92), "role": role, "data_offset": off + u64(b, 128) * 512,
                "data_size": u64(b, 136) * 512, "comp_size": u64(b, 80) * 512, "events": u64(b, 200), "at": at}
    return None


class MdArray(MappedSource):
    def __init__(self, info, members):
        """members: {role: SubSource of the member's data area}."""
        self.info = info
        self.level = info["level"]
        self.n = info["raid_disks"]
        self.chunk = info["chunk"] or 65536
        self.layout = info["layout"]
        self.m = members
        comp = min((s.size for s in members.values()), default=0)
        if info.get("comp_size"):
            comp = min(comp, info["comp_size"]) if comp else info["comp_size"]
        self.comp = comp - comp % self.chunk if self.level not in (1, 0xFFFFFFFF) else comp
        lvl = self.level
        if lvl == 1:
            size = comp
        elif lvl == 0:
            size = self.comp * self.n
        elif lvl in (4, 5):
            size = self.comp * (self.n - 1)
        elif lvl == 6:
            size = self.comp * (self.n - 2)
        elif lvl == 10:
            near = self.layout & 0xFF or 2
            size = self.comp * self.n // near
        elif lvl == 0xFFFFFFFF:
            size = sum(members[r].size for r in sorted(members))
        else:
            raise ValueError("RAID level %d isn't supported" % lvl)
        name = info.get("name") or ""
        label = "%s%s" % (MD_LEVELS.get(lvl, "RAID"), (" '%s'" % name) if name else "")
        MappedSource.__init__(self, size, label)
        self.members = list(members.values())
        self.missing = [r for r in range(self.n) if r not in members] if lvl != 0xFFFFFFFF else []

    def usable(self):
        lvl, miss = self.level, len(self.missing)
        if lvl == 1:
            return bool(self.m)
        if lvl in (4, 5):
            return miss <= 1
        if lvl == 6:
            return miss <= 1
        if lvl == 10:
            near = self.layout & 0xFF or 2
            return all(any(((c * near + k) % self.n) in self.m for k in range(near)) for c in range(self.n))
        return miss == 0

    def _parity_layout(self, stripe):
        n, lay = self.n, self.layout
        if self.level == 4:
            return n - 1, None, lambda d: d
        if self.level == 6:
            pd = n - 1 - (stripe % n)
            qd = (pd + 1) % n
            return pd, qd, lambda d: (pd + 2 + d) % n
        pd = (n - 1 - (stripe % n)) if lay in (0, 2) else (stripe % n)
        if lay in (2, 3):
            return pd, None, lambda d: (pd + 1 + d) % n
        return pd, None, lambda d: d if d < pd else d + 1

    def _rebuild(self, stripe, missing_disk, o, k):
        """XOR of the other disks in the stripe row (one disk missing, RAID 4/5/6 P)."""
        pd, qd, _ = self._parity_layout(stripe)
        acc = None
        for disk in range(self.n):
            if disk in (missing_disk, qd):
                continue
            src = self.m.get(disk)
            if src is None:
                return bytes(k)
            d = int.from_bytes(src.read(o, k), "little")
            acc = d if acc is None else acc ^ d
        return (acc or 0).to_bytes(k, "little")

    def pieces(self, off, n):
        out = []
        lvl, chunk = self.level, self.chunk
        while n > 0:
            if lvl == 1:
                src = next(iter(self.m.values()))
                out.append((src, off, n))
                break
            if lvl == 0xFFFFFFFF:
                base = 0
                for r in sorted(self.m):
                    s = self.m[r]
                    if off < base + s.size:
                        k = min(n, base + s.size - off)
                        out.append((s, off - base, k))
                        break
                    base += s.size
                else:
                    out.append((None, off, n))
                    break
                off += k
                n -= k
                continue
            c, within = divmod(off, chunk)
            k = min(n, chunk - within)
            if lvl == 0:
                disk, row = c % self.n, c // self.n
                out.append((self.m.get(disk), row * chunk + within, k))
            elif lvl == 10:
                near = self.layout & 0xFF or 2
                for copy in range(near):
                    slot = c * near + copy
                    disk, row = slot % self.n, slot // self.n
                    if disk in self.m:
                        out.append((self.m[disk], row * chunk + within, k))
                        break
                else:
                    out.append((None, 0, k))
            else:
                data_disks = self.n - (2 if lvl == 6 else 1)
                stripe, d = divmod(c, data_disks)
                _pd, _qd, dmap = self._parity_layout(stripe)
                disk = dmap(d)
                o = stripe * chunk + within
                if disk in self.m:
                    out.append((self.m[disk], o, k))
                else:
                    out.append((lambda oo, kk, s=stripe, dd=disk: self._rebuild(s, dd, oo, kk), o, k))
            off += k
            n -= k
        return out


# ---- LVM2

def lvm_label(src, off):
    """(pv uuid, metadata text) if an LVM physical volume starts here."""
    for sec in range(4):
        b = src.read(off + 512 * sec, 512)
        if b[:8] == b"LABELONE" and b[24:32] == b"LVM2 001":
            ph = b[u32(b, 20):]
            uuid = ph[:32].decode("ascii", "replace")
            p = 40
            while p + 16 <= len(ph) and u64(ph, p):        # data areas
                p += 16
            p += 16
            texts = []
            while p + 16 <= len(ph) and u64(ph, p):        # metadata areas
                mda_off, mda_size = u64(ph, p), u64(ph, p + 8)
                hdr = src.read(off + mda_off, 512)
                if hdr[4:20] == b" LVM2 x[5A%r0N*>":
                    rl = 40
                    while rl + 24 <= 512 and u64(hdr, rl + 8):
                        o, size = u64(hdr, rl), u64(hdr, rl + 8)
                        if o + size <= mda_size:
                            t = src.read(off + mda_off + o, size)
                        else:                              # wraps round the circular buffer
                            first = mda_size - o
                            t = src.read(off + mda_off + o, first) + src.read(off + mda_off + 512, size - first)
                        texts.append(t.split(b"\0")[0].decode("utf-8", "replace"))
                        rl += 24
                p += 16
            return uuid, (texts[-1] if texts else "")
    return None


def lvm_parse(text):
    """LVM's metadata text format into nested dicts."""
    toks = re.findall(r'"(?:[^"\\]|\\.)*"|[{}\[\]=,]|[^\s{}\[\]=,#"]+|#[^\n]*', text)
    toks = [t for t in toks if not t.startswith("#")]
    pos = 0

    def value():
        nonlocal pos
        t = toks[pos]
        pos += 1
        if t == "[":
            arr = []
            while toks[pos] != "]":
                if toks[pos] == ",":
                    pos += 1
                    continue
                arr.append(value())
            pos += 1
            return arr
        if t.startswith('"'):
            return t[1:-1]
        try:
            return int(t)
        except ValueError:
            return t

    def block():
        nonlocal pos
        d = {}
        while pos < len(toks) and toks[pos] != "}":
            name = toks[pos]
            pos += 1
            if pos < len(toks) and toks[pos] == "{":
                pos += 1
                d[name] = block()
                pos += 1
            elif pos < len(toks) and toks[pos] == "=":
                pos += 1
                d[name] = value()
        return d
    try:
        return block()
    except IndexError:
        return {}


class LvmVolume(MappedSource):
    def __init__(self, vg, name, lv, pvs):
        """pvs: {pv name in metadata: (source, pe_start bytes)}."""
        self.ext = vg.get("extent_size", 8192) * 512
        segs = []
        for k, seg in lv.items():
            if k.startswith("segment") and isinstance(seg, dict):
                segs.append(seg)
        self.segs = sorted(segs, key=lambda s: s.get("start_extent", 0))
        for s in self.segs:
            if s.get("type") not in ("striped", "linear"):
                raise ValueError("LVM %s volumes aren't supported yet" % s.get("type"))
        self.pvs = pvs
        size = sum(s.get("extent_count", 0) for s in self.segs) * self.ext
        MappedSource.__init__(self, size, "LVM '%s/%s'" % (vg.get("_name", ""), name))
        self.members = [p[0] for p in pvs.values()]
        self.missing = [s for seg in self.segs for s in seg.get("stripes", [])[0::2] if s not in pvs]

    def pieces(self, off, n):
        out = []
        while n > 0:
            ext_no, within = divmod(off, self.ext)
            seg = None
            for s in self.segs:
                if s["start_extent"] <= ext_no < s["start_extent"] + s["extent_count"]:
                    seg = s
                    break
            if seg is None:
                out.append((None, off, n))
                break
            stripes = seg.get("stripes", [])
            count = seg.get("stripe_count", 1)
            seg_off = (ext_no - seg["start_extent"]) * self.ext + within
            seg_left = (seg["start_extent"] + seg["extent_count"]) * self.ext - off
            if count <= 1:
                pv, pe = stripes[0], stripes[1]
                k = min(n, seg_left)
                src = self.pvs.get(pv)
                out.append((src[0] if src else None, (src[1] if src else 0) + pe * self.ext + seg_off, k))
            else:
                ss = seg.get("stripe_size", 128) * 512
                c, w = divmod(seg_off, ss)
                k = min(n, ss - w, seg_left)
                i, row = c % count, c // count
                pv, pe = stripes[2 * i], stripes[2 * i + 1]
                src = self.pvs.get(pv)
                out.append((src[0] if src else None, (src[1] if src else 0) + pe * self.ext + row * ss + w, k))
            off += k
            n -= k
        return out


class ThinPool:
    """An LVM thin pool: device-mapper thin metadata (btrees in the _tmeta volume) maps each thin
    volume's blocks onto the _tdata volume."""
    MAGIC = 27022010

    def __init__(self, meta, data, chunk_sectors=0):
        self.meta, self.data = meta, data
        sb = meta.read(0, 4096)
        if len(sb) < 512 or u64(sb, 32) != self.MAGIC:
            raise ValueError("the thin pool's metadata is unreadable")
        self.map_root = u64(sb, 320)
        self.block = (u32(sb, 336) or chunk_sectors or 128) * 512
        self.nodes = {}
        self.dev_roots = {}
        for k, v in self._walk(self.map_root):
            self.dev_roots[k] = v

    def _node(self, blk):
        nd = self.nodes.get(blk)
        if nd is None:
            b = self.meta.read(blk * 4096, 4096)
            if len(b) < 32:
                raise ValueError("thin metadata block %d unreadable" % blk)
            flags, nr, mx, vs = u32(b, 4), u32(b, 16), u32(b, 20), u32(b, 24)
            if u64(b, 8) != blk or not flags & 3 or nr > mx or 32 + mx * (8 + vs) > 4096 or vs < 8:
                raise ValueError("thin metadata block %d is damaged" % blk)
            keys = list(struct.unpack_from("<%dQ" % nr, b, 32))
            vo = 32 + 8 * mx
            vals = [u64(b, vo + i * vs) for i in range(nr)]
            nd = (bool(flags & 2), keys, vals)
            if len(self.nodes) > 8192:
                self.nodes.clear()
            self.nodes[blk] = nd
        return nd

    def _walk(self, root, depth=0):
        leaf, keys, vals = self._node(root)
        if leaf:
            yield from zip(keys, vals)
        elif depth < 12:
            for v in vals:
                yield from self._walk(v, depth + 1)

    def lookup(self, dev, vblock):
        """(data block or None, how many following virtual blocks map contiguously, at least 1)."""
        root = self.dev_roots.get(dev)
        if root is None:
            return None, 1
        blk = root
        for _ in range(12):
            leaf, keys, vals = self._node(blk)
            i = bisect.bisect_right(keys, vblock) - 1
            if not leaf:
                if i < 0:
                    return None, 1
                blk = vals[i]
                continue
            if i < 0 or keys[i] != vblock:
                nxt = keys[i + 1] - vblock if i + 1 < len(keys) else 1
                return None, max(1, nxt)
            d0 = vals[i] >> 24
            run = 1
            while i + run < len(keys) and keys[i + run] == vblock + run and vals[i + run] >> 24 == d0 + run:
                run += 1
            return d0, run
        return None, 1


class ThinVolume(MappedSource):
    def __init__(self, pool, dev, size, label):
        if dev not in pool.dev_roots:
            raise ValueError("its block map isn't in the thin pool's metadata")
        self.pool, self.dev = pool, dev
        MappedSource.__init__(self, size, label)
        self.members = getattr(pool.data, "members", [])
        self.missing = getattr(pool.data, "missing", [])

    def pieces(self, off, n):
        out = []
        bs = self.pool.block
        while n > 0:
            vb, w = divmod(off, bs)
            db, run = self.pool.lookup(self.dev, vb)
            k = min(n, run * bs - w)
            if db is None:
                out.append((None, off, k))                  # never written: reads as zeros
            else:
                out.append((self.pool.data, db * bs + w, k))
            off += k
            n -= k
        return out


def lvm_volumes(pv_list):
    """pv_list: [(source, uuid, metadata text)] -> [(LvmVolume or None, message)]."""
    groups = {}
    for src, uuid, text in pv_list:
        cfg = lvm_parse(text)
        for vgname, vg in cfg.items():
            if isinstance(vg, dict) and "physical_volumes" in vg:
                g = groups.setdefault(vg.get("id", vgname), {"vg": vg, "name": vgname, "pvs": {}})
                if vg.get("seqno", 0) > g["vg"].get("seqno", 0):
                    g["vg"], g["name"] = vg, vgname
                g["pvs"][uuid] = src
    out = []
    for g in groups.values():
        vg = g["vg"]
        vg["_name"] = g["name"]
        pvs = {}
        for pvname, pv in vg.get("physical_volumes", {}).items():
            src = g["pvs"].get(str(pv.get("id", "")).replace("-", ""))
            if src is not None:
                pvs[pvname] = (src, pv.get("pe_start", 2048) * 512)
        lvs = {k: v for k, v in vg.get("logical_volumes", {}).items() if isinstance(v, dict)}
        plain, hidden = {}, set()
        for lvname, lv in lvs.items():
            if lv.get("segment1", {}).get("type") in ("striped", "linear"):
                try:
                    plain[lvname] = LvmVolume(vg, lvname, lv, pvs)
                except ValueError:
                    pass
        pools = {}
        for lvname, lv in lvs.items():
            seg = lv.get("segment1", {})
            if seg.get("type") != "thin-pool":
                continue
            hidden.update((seg.get("metadata"), seg.get("pool"), "lvol0_pmspare"))
            meta, data = plain.get(seg.get("metadata")), plain.get(seg.get("pool"))
            if meta is None or data is None:
                out.append((None, "thin pool %s/%s: its metadata or data volume can't be read" % (g["name"], lvname)))
                continue
            try:
                pools[lvname] = ThinPool(meta, data, seg.get("chunk_size", 0))
            except (ValueError, struct.error) as e:
                out.append((None, "thin pool %s/%s: %s" % (g["name"], lvname, e)))
        for lvname, lv in lvs.items():
            status = lv.get("status", [])
            typ = lv.get("segment1", {}).get("type")
            if lvname in hidden or typ == "thin-pool":
                continue
            if "VISIBLE" not in status and typ not in (None, "striped", "linear"):
                continue
            if typ == "thin":
                seg = lv["segment1"]
                pool = pools.get(seg.get("thin_pool"))
                if pool is None:
                    continue
                size = seg.get("extent_count", 0) * vg.get("extent_size", 8192) * 512
                try:
                    v = ThinVolume(pool, seg.get("device_id"), size, "LVM thin '%s/%s'" % (g["name"], lvname))
                except ValueError as e:
                    out.append((None, "volume %s/%s: %s" % (g["name"], lvname, e)))
                    continue
                out.append((v, ""))
                continue
            try:
                v = plain.get(lvname) or LvmVolume(vg, lvname, lv, pvs)
            except ValueError as e:
                out.append((None, "volume %s/%s: %s" % (g["name"], lvname, e)))
                continue
            msg = ""
            if v.missing:
                msg = "%s: %d of its disks are missing; files on them will be zeros" % (v.label, len(set(v.missing)))
            out.append((v, msg))
    return out


# ---- Btrfs

def lzo1x_decompress(src, limit):
    """LZO1X, as used by Btrfs compression."""
    out = bytearray()
    ip, n = 0, len(src)
    state = 0

    def run_length(base):
        nonlocal ip
        zeros = 0
        while src[ip] == 0:
            zeros += 1
            ip += 1
        v = zeros * 255 + base + src[ip]
        ip += 1
        return v

    def copy_match(dist_back, t):
        start = len(out) - dist_back
        if start < 0:
            raise ValueError("bad LZO data")
        if dist_back >= t:
            out.extend(out[start:start + t])
        else:
            for k in range(t):
                out.append(out[start + k])

    if src[0] > 17:
        t = src[0] - 17
        ip = 1
        if t < 4:
            out += src[ip:ip + t]
            ip += t
            state = t
        else:
            out += src[ip:ip + t]
            ip += t
            state = 4
    while ip < n and len(out) < limit:
        t = src[ip]
        ip += 1
        if t < 16:
            if state == 0:
                if t == 0:
                    t = run_length(15)
                t += 3
                out += src[ip:ip + t]
                ip += t
                state = 4
                continue
            elif state != 4:
                nxt = t & 3
                dist = 1 + (t >> 2) + (src[ip] << 2)
                ip += 1
                copy_match(dist, 2)
            else:
                nxt = t & 3
                dist = 1 + 0x800 + (t >> 2) + (src[ip] << 2)
                ip += 1
                copy_match(dist, 3)
        elif t >= 64:
            nxt = t & 3
            dist = 1 + ((t >> 2) & 7) + (src[ip] << 3)
            ip += 1
            copy_match(dist, (t >> 5) + 1)
        elif t >= 32:
            t = (t & 31) + 2
            if t == 2:
                t = run_length(31) + 2
            v = src[ip] | src[ip + 1] << 8
            ip += 2
            nxt = v & 3
            copy_match(1 + (v >> 2), t)
        else:
            far = (t & 8) << 11
            t = (t & 7) + 2
            if t == 2:
                t = run_length(7) + 2
            v = src[ip] | src[ip + 1] << 8
            ip += 2
            nxt = v & 3
            dist = far + (v >> 2)
            if dist == 0:
                break                               # end of stream
            copy_match(dist + 0x4000, t)
        state = nxt
        if nxt:
            out += src[ip:ip + nxt]
            ip += nxt
    return bytes(out[:limit])


def btrfs_lzo(data, ram, sector=4096):
    total = u32(data, 0)
    p = 4
    out = []
    got = 0
    while p + 4 <= min(total, len(data)) and got < ram:
        left = sector - (p % sector)
        if left < 4:
            p += left
            continue
        seg = u32(data, p)
        p += 4
        piece = lzo1x_decompress(data[p:p + seg], min(sector, ram - got))
        out.append(piece)
        got += len(piece)
        p += seg
    return b"".join(out)


def _zstd_module():
    for name in ("compression.zstd", "zstandard", "pyzstd"):
        try:
            return __import__(name, fromlist=["x"])
        except ImportError:
            continue
    return None


def btrfs_decompress(kind, data, ram, sector=4096):
    if kind == 1:
        return zlib.decompressobj().decompress(data)[:ram]
    if kind == 2:
        return btrfs_lzo(data, ram, sector)
    if kind == 3:
        z = _zstd_module()
        if z is None:
            raise ValueError("Zstandard compressed (this copy of Meetchi has no Zstandard support)")
        if hasattr(z, "ZstdDecompressor"):
            return z.ZstdDecompressor().decompressobj().decompress(data)[:ram]
        return z.decompress(data)[:ram]
    raise ValueError("unknown Btrfs compression %d" % kind)


class BtrfsTable:
    def __init__(self):
        self.inodes = {}     # ino -> [size, mtime, mode, gen]
        self.refs = {}       # ino -> {(parent, name)}
        self.ext = {}        # ino -> {file offset: (item bytes, gen)}

    def add(self, oid, typ, off, d, gen=0):
        if typ == 1 and len(d) >= 160:
            old = self.inodes.get(oid)
            if old is None or gen >= old[3]:
                self.inodes[oid] = [u64(d, 16), u64(d, 136), u32(d, 52), gen]
        elif typ == 12:
            p = 0
            while p + 10 <= len(d):
                nl = u16(d, p + 8)
                self.refs.setdefault(oid, set()).add((off, d[p + 10:p + 10 + nl].decode("utf-8", "replace")))
                p += 10 + nl
        elif typ == 13:
            p = 0
            while p + 18 <= len(d):
                nl = u16(d, p + 16)
                self.refs.setdefault(oid, set()).add((u64(d, p), d[p + 18:p + 18 + nl].decode("utf-8", "replace")))
                p += 18 + nl
        elif typ == 108 and len(d) >= 21:
            e = self.ext.setdefault(oid, {})
            if off not in e or gen >= e[off][1]:
                e[off] = (d, gen)


class Btrfs:
    FS_TREE = 5

    def __init__(self, src, start, extra=()):
        sb = src.read(start + 0x10000, 4096)
        if sb[0x40:0x48] != b"_BHRfS_M":
            raise ValueError("not a Btrfs volume")
        self.src, self.start, self.sb = src, start, sb
        self.kind = "Btrfs"
        self.nodesize, self.sectorsize = u32(sb, 0x94), u32(sb, 0x90)
        self.fsid = sb[0x20:0x30]
        self.meta_fsid = sb[0x23b:0x24b] if u64(sb, 0xbc) & 0x400 else self.fsid
        self.vol_size = u64(sb, 0x70)
        self.label = sb[0x12b:0x22b].split(b"\0")[0].decode("utf-8", "replace")
        self.gen = u64(sb, 0x48)
        self.devices = {u64(sb, 0xc9): (src, start)}
        for s2, st2 in extra:                       # other disks of a multi-disk Btrfs
            b2 = s2.read(st2 + 0x10000, 4096)
            if b2[0x40:0x48] == b"_BHRfS_M" and b2[0x20:0x30] == self.fsid:
                self.devices[u64(b2, 0xc9)] = (s2, st2)
        self.ndevices = u64(sb, 0x88)
        self.chunks = []
        self.bad = 0
        n = u32(sb, 0xa0)
        arr = sb[0x32b:0x32b + n]
        p = 0
        while p + 17 + 48 <= len(arr):
            logical = u64(arr, p + 9)
            p += 17
            num = u16(arr, p + 44)
            self._add_chunk(logical, arr[p:p + 48 + 32 * num])
            p += 48 + 32 * num
        for oid, typ, off, d in self.tree(u64(sb, 0x58)):
            if typ == 228:
                self._add_chunk(off, d)
        if not self.chunks:
            raise ValueError("Btrfs chunk map unreadable")

    def _add_chunk(self, logical, item):
        if len(item) < 48:
            return
        num = u16(item, 44)
        stripes = [(u64(item, 48 + 32 * i), u64(item, 56 + 32 * i)) for i in range(num) if 48 + 32 * i + 16 <= len(item)]
        ch = (logical, u64(item, 0), u64(item, 24), u64(item, 16), num, u16(item, 46), stripes)
        if all(c[0] != logical for c in self.chunks):
            self.chunks.append(ch)
            self.chunks.sort()

    def _chunk(self, logical):
        import bisect
        i = bisect.bisect_right([c[0] for c in self.chunks], logical) - 1
        if i >= 0 and logical < self.chunks[i][0] + self.chunks[i][1]:
            return self.chunks[i]
        return None

    def pieces(self, logical, n):
        """[(source, physical offset, length)] for a logical range."""
        out = []
        while n > 0:
            ch = self._chunk(logical)
            if ch is None:
                out.append((None, 0, n))
                break
            start, length, typ, slen, num, sub, stripes = ch
            rel = logical - start
            k = min(n, start + length - logical)
            if typ & (0x08 | 0x40 | 0x80 | 0x100):          # striped profiles
                snr, within = divmod(rel, slen)
                k = min(k, slen - within)
                if typ & 0x08:
                    idx, row = snr % num, snr // num
                    cands = [idx]
                elif typ & 0x40:
                    factor = num // (sub or 2)
                    row = snr // factor
                    cands = [(snr % factor) * (sub or 2) + c for c in range(sub or 2)]
                else:
                    data = num - (2 if typ & 0x100 else 1)
                    si = snr % data
                    row = snr // data
                    cands = [(row + si) % num]
                phys = row * slen + within
            else:                                         # single, DUP, RAID1, RAID1C3/4
                cands = list(range(len(stripes)))
                phys = rel
            for c in cands:
                if c < len(stripes) and stripes[c][0] in self.devices:
                    src, st = self.devices[stripes[c][0]]
                    out.append((src, st + stripes[c][1] + phys, k))
                    break
            else:
                out.append((None, 0, k))
            logical += k
            n -= k
        return out

    def read_logical(self, logical, n):
        return b"".join(bytes(k) if s is None else s.read(o, k) for s, o, k in self.pieces(logical, n))

    def node(self, logical):
        nd = self.read_logical(logical, self.nodesize)
        if len(nd) < self.nodesize or nd[0x20:0x30] not in (self.fsid, self.meta_fsid) or u64(nd, 0x30) != logical:
            self.bad += 1
            return None
        return nd

    @staticmethod
    def leaf_items(nd):
        for i in range(u32(nd, 0x60)):
            o = 0x65 + 25 * i
            if o + 25 > len(nd):
                break
            doff, dsz = u32(nd, o + 17), u32(nd, o + 21)
            yield u64(nd, o), nd[o + 8], u64(nd, o + 9), nd[0x65 + doff:0x65 + doff + dsz]

    def tree(self, root, seen=None):
        stack = [root]
        seen = set() if seen is None else seen
        while stack:
            lg = stack.pop()
            if not lg or lg in seen:
                continue
            seen.add(lg)
            nd = self.node(lg)
            if nd is None:
                continue
            if nd[0x64] == 0:
                for it in self.leaf_items(nd):
                    yield it
            else:
                for i in range(u32(nd, 0x60)):
                    o = 0x65 + 33 * i
                    if o + 33 <= len(nd):
                        stack.append(u64(nd, o + 17))
            check_stop()

    def roots(self, tree_root=None):
        """tree id -> {"bytenr", "flags", "name", "parent", "dirid"} from the root tree."""
        out = {}
        for oid, typ, off, d in self.tree(tree_root or u64(self.sb, 0x50)):
            if typ == 132 and len(d) >= 239 and (oid == 5 or 256 <= oid < (1 << 64) - 256):
                r = out.setdefault(oid, {})
                r.update(bytenr=u64(d, 176), flags=u64(d, 208), gen=u64(d, 160))
                if len(d) >= 279:
                    r.update(uuid=d[247:263], parent_uuid=d[263:279])
            elif typ == 144 and len(d) >= 18:
                nl = u16(d, 16)
                r = out.setdefault(oid, {})
                r.update(parent=off, dirid=u64(d, 0), name=d[18:18 + nl].decode("utf-8", "replace"))
        return {k: v for k, v in out.items() if "bytenr" in v}

    def table(self, bytenr, seen=None, t=None):
        t = t or BtrfsTable()
        for oid, typ, off, d in self.tree(bytenr, seen):
            t.add(oid, typ, off, d)
        return t

    def older_roots(self):
        """Root trees from the backup copies in the superblock (newest first, older than now)."""
        out = []
        for i in range(4):
            o = 0xb2b + 168 * i
            tr, gen = u64(self.sb, o), u64(self.sb, o + 8)
            if tr and gen < self.gen:
                out.append((gen, tr))
        return [tr for _g, tr in sorted(out, reverse=True)]

    def write_file(self, t, ino, size, f):
        ext = t.ext.get(ino, {})
        pos = 0
        for fo in sorted(ext):
            if fo >= size or pos >= size:
                break
            it = ext[fo][0]
            comp, typ = it[16], it[20]
            if fo > pos:
                _zero_fill(f, fo - pos)
                pos = fo
            if typ == 0:
                data = it[21:]
                if comp:
                    data = btrfs_decompress(comp, data, u64(it, 8), self.sectorsize)
                data = data[:size - fo]
                if fo + len(data) > pos:
                    f.write(data[pos - fo:])
                    pos = fo + len(data)
                continue
            if len(it) < 53:
                continue
            dbn, dnb, xoff, nb = u64(it, 21), u64(it, 29), u64(it, 37), u64(it, 45)
            end = min(fo + nb, size)
            if end <= pos:
                continue
            skip = pos - fo
            if dbn == 0 or typ == 2:
                _zero_fill(f, end - pos)
            elif comp:
                data = btrfs_decompress(comp, self.read_logical(dbn, dnb), u64(it, 8), self.sectorsize)
                piece = data[xoff + skip:xoff + (end - fo)]
                f.write(piece + bytes(end - pos - len(piece)))
            else:
                lg, left = dbn + xoff + skip, end - pos
                while left > 0:
                    check_stop()
                    k = min(left, 4 << 20)
                    f.write(self.read_logical(lg, k))
                    lg += k
                    left -= k
            pos = end
        if pos < size:
            _zero_fill(f, size - pos)

    def extents_of(self, t, ino):
        out = []
        for d, _g in t.ext.get(ino, {}).values():
            if len(d) >= 53 and d[20] in (1, 2) and u64(d, 21):
                out.append((u64(d, 21), u64(d, 21) + u64(d, 29)))
        return out

    def deep_tables(self, ids):
        """Every old file system tree leaf still on the disks, for the 'thorough' option."""
        tables = {}
        targets = []
        for devid, (src, st) in self.devices.items():
            for ch in self.chunks:
                start, length, typ, slen, num, sub, stripes = ch
                if not typ & 4 or typ & (0x08 | 0x40 | 0x80 | 0x100):     # metadata, not striped
                    continue
                for sd, so in stripes:
                    if sd == devid:
                        targets.append((src, st + so, length, start))
        total = sum(t[2] for t in targets) or 1
        prog = Progress("Searching    ", total)
        done = 0
        ns = self.nodesize
        for src, phys, length, logical in targets:
            pos = 0
            while pos < length:
                check_stop()
                k = min(8 << 20, length - pos)
                data = src.read(phys + pos, k)
                for o in range(0, len(data) - ns + 1, ns):
                    if data[o + 0x20:o + 0x30] not in (self.fsid, self.meta_fsid) or data[o + 0x64] != 0:
                        continue
                    if u64(data, o + 0x30) != logical + pos + o:
                        continue
                    owner = u64(data, o + 0x58)
                    if owner not in ids:
                        continue
                    gen = u64(data, o + 0x50)
                    t = tables.setdefault(owner, BtrfsTable())
                    for oid, typ, off, d in self.leaf_items(data[o:o + ns]):
                        t.add(oid, typ, off, d, gen)
                pos += k
                done += k
                prog.show(done, "")
        prog.show(total, "", force=True)
        prog.done()
        return tables


def btrfs_dirs(tables):
    dirs = {}
    for t in tables:
        for ino, refs in t.refs.items():
            meta = t.inodes.get(ino)
            if meta and (meta[2] & 0o170000) == 0o040000 and ino not in dirs and refs:
                dirs[ino] = sorted(refs)[0]
    return dirs


def btrfs_path(dirs, parent):
    comps, seen = [], set()
    while parent != 256:
        if parent in seen or parent not in dirs or len(comps) > 255:
            return ["Lost folders", "folder %d" % parent] + comps[::-1]
        seen.add(parent)
        parent, name = dirs[parent]
        comps.append(safe_name(name))
    return comps[::-1]


def recover_btrfs(src, start, outdir, vi, a, exts, size=None, extra=()):
    try:
        fs = Btrfs(src, start, extra)
    except ValueError as e:
        print("  cannot open Btrfs: %s" % e)
        return vi, []
    vi += 1
    print("\nVolume %d: Btrfs%s, %s, node %d bytes%s" % (
        vi, (" '%s'" % fs.label) if fs.label else "", human(fs.vol_size), fs.nodesize,
        "" if len(fs.devices) >= fs.ndevices else ", %d of %d disks present" % (len(fs.devices), fs.ndevices)))
    roots = fs.roots()
    if not roots:
        print("  The Btrfs root tree is unreadable; trying the backup copies.")
        for tr in fs.older_roots():
            roots = fs.roots(tr)
            if roots:
                break
    # where each subvolume sits (Synology shared folders are subvolumes)
    live = {}
    seen = set()
    for tid, r in roots.items():
        try:
            live[tid] = fs.table(r["bytenr"], seen)
        except Exception as e:
            print("  subvolume %d unreadable: %s" % (tid, e))
    live_dirs = {tid: btrfs_dirs([t]) for tid, t in live.items()}

    def subvol_path(tid, depth=0):
        r = roots.get(tid, {})
        if tid == 5 or "parent" not in r or depth > 64:
            return [] if tid == 5 else ["subvolume %d" % tid]
        p = r["parent"]
        base = subvol_path(p, depth + 1)
        pdirs = live_dirs.get(p, {})
        return base + (btrfs_path(pdirs, r["dirid"]) if r["dirid"] != 256 else []) + [safe_name(r["name"])]
    snapshots = {tid for tid, r in roots.items() if r.get("flags", 0) & 1 and tid != 5}
    older = {}
    for tr in fs.older_roots():
        try:
            for tid, r in fs.roots(tr).items():
                if tid in live and r["bytenr"] != roots[tid]["bytenr"]:
                    older.setdefault(tid, []).append(fs.table(r["bytenr"], seen))
        except Exception:
            continue
    deep = {}
    if getattr(a, "thorough", False):
        print("  Searching the whole volume for old folder records...")
        deep = fs.deep_tables(set(live))
    live_ext = _Intervals([e for tid, t in live.items() for ino in t.ext for e in fs.extents_of(t, ino)])
    files = []
    n_live = n_del = n_snap = 0
    live_rel = set()
    for tid in sorted(live, key=lambda x: (x in snapshots, x)):
        t = live[tid]
        is_snap = tid in snapshots
        base = subvol_path(tid)
        origin = None
        if is_snap:                     # a snapshot shares most records with the folder it was taken of
            pu = roots[tid].get("parent_uuid")
            origin = next((x for x, r in roots.items() if pu and r.get("uuid") == pu and x in live), None)
        dirs = btrfs_dirs([t] + older.get(tid, []) + ([deep[tid]] if tid in deep else []) +
                          ([live[origin]] if origin is not None else []))
        sources = [(t, False)] + [(ot, True) for ot in older.get(tid, [])] + ([(deep[tid], True)] if tid in deep else [])
        done_inos = set()
        for tbl, is_old in sources:
            for ino, meta in tbl.inodes.items():
                if (meta[2] & 0o170000) != 0o100000 or ino in done_inos:
                    continue
                if is_old and ino in t.inodes:
                    continue
                done_inos.add(ino)
                size, mtime = meta[0], meta[1] or None
                refs = tbl.refs.get(ino) or t.refs.get(ino) or \
                    (live[origin].refs.get(ino) if origin is not None else None) or {(0, "file %d" % ino)}
                if is_old:
                    ext = fs.extents_of(tbl, ino)
                    tot = sum(e - s for s, e in ext)
                    used = sum(live_ext.overlap(s, e) for s, e in ext)
                    cond = "good" if not used else "possibly overwritten %d%%" % (100 * used // max(tot, 1))
                else:
                    cond = "good"
                for parent, name in sorted(refs):
                    rel = btrfs_path(dirs, parent) + [safe_name(name)]
                    comps = base + rel
                    if is_snap and not is_old:
                        key = ("/".join(rel), size)
                        if key in live_rel:
                            continue
                        top = "Snapshots"
                        n_snap += 1
                    elif is_old:
                        top = "Deleted"
                        n_del += 1
                    else:
                        top = "Existing"
                        n_live += 1
                        live_rel.add(("/".join(rel), size))
                    files.append(MacFile(top, comps, size, mtime, cond, "subvolume %d inode %d" % (tid, ino),
                                         lambda f, tbl=tbl, ino=ino, size=size: fs.write_file(tbl, ino, size, f),
                                         top != "Existing"))
    msg = "%d existing files, %d deleted files found" % (n_live, n_del)
    if snapshots:
        msg += ", %d more in %d snapshot(s)" % (n_snap, len(snapshots))
    return vi, [recover_listing(src, files, outdir, vi, a, exts, counts=msg)]


# ---- XFS

class XFS:
    def __init__(self, src, start):
        sb = src.read(start, 512)
        if sb[:4] != b"XFSB":
            raise ValueError("not an XFS volume")
        self.src, self.start, self.sb = src, start, sb
        self.kind = "XFS"
        self.bs = be32(sb, 4)
        self.vol_size = be64(sb, 8) * self.bs
        self.rootino = be64(sb, 56)
        self.agblocks, self.agcount = be32(sb, 84), be32(sb, 88)
        self.isize, self.inopb = be16(sb, 104), be16(sb, 106)
        self.label = sb[108:120].split(b"\0")[0].decode("utf-8", "replace")
        self.blocklog, self.inopblog, self.agblklog = sb[120], sb[123], sb[124]
        self.dirblk = self.bs << sb[192]
        self.v5 = (be16(sb, 100) & 0xF) == 5
        self.ftype = bool(be32(sb, 216) & 1) if self.v5 else bool(be32(sb, 200) & 0x200)
        self.bigtime = self.v5 and bool(be32(sb, 216) & 8)
        self.core = 176 if self.v5 else 100

    def fsb(self, b):
        """File system block number -> byte offset."""
        ag, agb = b >> self.agblklog, b & ((1 << self.agblklog) - 1)
        return self.start + (ag * self.agblocks + agb) * self.bs

    def inode(self, ino):
        ag = ino >> (self.agblklog + self.inopblog)
        agb = (ino >> self.inopblog) & ((1 << self.agblklog) - 1)
        k = ino & ((1 << self.inopblog) - 1)
        off = self.start + (ag * self.agblocks + agb) * self.bs + k * self.isize
        d = self.src.read(off, self.isize)
        if d[:2] != b"IN":
            return None
        return d

    def mtime(self, d):
        if self.bigtime and be64(d, 120) & 8:
            return be64(d, 40) // 1000000000 - (1 << 31)
        v = be32(d, 40)
        return v - (1 << 32) if v >= 1 << 31 else v

    def fork(self, d):
        size = d[82] * 8 if d[82] else self.isize - self.core
        return d[self.core:self.core + size]

    @staticmethod
    def _rec(b, o):
        l0, l1 = be64(b, o), be64(b, o + 8)
        return (l0 >> 9) & ((1 << 54) - 1), ((l0 & 0x1FF) << 43) | (l1 >> 21), l1 & ((1 << 21) - 1), l0 >> 63

    def extents(self, d):
        """[(file block, fs block, count, unwritten)] of an inode's data."""
        fmt = d[5]
        fork = self.fork(d)
        if fmt == 2:
            n = be32(d, 76)
            return [self._rec(fork, 16 * i) for i in range(n) if 16 * i + 16 <= len(fork)]
        if fmt == 3:
            level, nrec = be16(fork, 0), be16(fork, 2)
            maxr = (len(fork) - 4) // 16
            ptrs = [be64(fork, 4 + maxr * 8 + 8 * i) for i in range(nrec)]
            out = []
            hdr = 72 if self.v5 else 24
            stack = [(p, level - 1) for p in reversed(ptrs)]
            seen = set()
            while stack:
                p, lvl = stack.pop()
                if p in seen or len(seen) > 1 << 20:
                    continue
                seen.add(p)
                blk = self.src.read(self.fsb(p), self.bs)
                if blk[:4] not in (b"BMAP", b"BMA3"):
                    continue
                n = be16(blk, 6)
                if be16(blk, 4) == 0:
                    out += [self._rec(blk, hdr + 16 * i) for i in range(n)]
                else:
                    mr = (self.bs - hdr) // 16
                    kids = [be64(blk, hdr + mr * 8 + 8 * i) for i in range(n)]
                    stack += [(c, lvl - 1) for c in reversed(kids)]
            return out
        return []

    def write_file(self, d, f):
        size = be64(d, 56)
        pos = 0
        for fb, sb_, cnt, unwritten in sorted(self.extents(d)):
            off = fb * self.bs
            if off >= size:
                break
            if off > pos:
                _zero_fill(f, off - pos)
                pos = off
            n = min(cnt * self.bs, size - off) - (pos - off)
            if n <= 0:
                continue
            if unwritten:
                _zero_fill(f, n)
            else:
                _copy_span(self.src, f, self.fsb(sb_) + (pos - off), n)
            pos += n
        if pos < size:
            _zero_fill(f, size - pos)

    def listdir(self, d):
        """[(name, inode)] of a directory inode."""
        out = []
        if d[5] == 1:                                  # short form, inside the inode
            fork = self.fork(d)
            count, i8 = fork[0], fork[1]
            w = 8 if i8 else 4
            p = 2 + w
            for _ in range(count or i8):
                if p + 3 > len(fork):
                    break
                nl = fork[p]
                name = fork[p + 3:p + 3 + nl]
                p += 3 + nl + (1 if self.ftype else 0)
                ino = int.from_bytes(fork[p:p + w], "big")
                p += w
                out.append((name.decode("utf-8", "replace"), ino))
            return out
        leaf_start = (32 << 30) // self.bs
        hdr = 64 if self.v5 else 16
        for fb, sb_, cnt, _u in self.extents(d):
            if fb >= leaf_start:
                continue
            raw = self.src.read(self.fsb(sb_), cnt * self.bs)
            for o in range(0, len(raw), self.dirblk):
                blk = raw[o:o + self.dirblk]
                magic = blk[:4]
                if magic not in (b"XD2B", b"XD2D", b"XDB3", b"XDD3"):
                    continue
                end = len(blk)
                if magic in (b"XD2B", b"XDB3"):
                    count = be32(blk, end - 8)
                    end = end - 8 - 8 * count
                p = hdr
                while p + 8 <= end:
                    if be16(blk, p) == 0xFFFF:
                        ln = be16(blk, p + 2)
                        p += ln if ln >= 8 else 8
                        continue
                    ino, nl = be64(blk, p), blk[p + 8]
                    name = blk[p + 9:p + 9 + nl]
                    sz = (8 + 1 + nl + (1 if self.ftype else 0) + 2 + 7) & ~7
                    p += sz
                    if name not in (b".", b".."):
                        out.append((name.decode("utf-8", "replace"), ino))
        return out

    def walk(self):
        stack = [(self.rootino, [])]
        seen = set()
        while stack:
            check_stop()
            ino, comps = stack.pop()
            if ino in seen:
                continue
            seen.add(ino)
            d = self.inode(ino)
            if d is None:
                continue
            for name, child in self.listdir(d):
                cd = self.inode(child)
                if cd is None:
                    continue
                mode = be16(cd, 2) & 0o170000
                if mode == 0o040000:
                    stack.append((child, comps + [safe_name(name)]))
                elif mode == 0o100000:
                    yield comps + [safe_name(name)], child, cd


def recover_xfs(src, start, outdir, vi, a, exts, size=None, extra=()):
    try:
        fs = XFS(src, start)
    except ValueError as e:
        print("  cannot open XFS: %s" % e)
        return vi, []
    vi += 1
    print("\nVolume %d: XFS%s, %s, block %d bytes" % (vi, (" '%s'" % fs.label) if fs.label else "",
                                                     human(fs.vol_size), fs.bs))
    files = []
    for comps, ino, d in fs.walk():
        files.append(MacFile("Existing", comps, be64(d, 56), fs.mtime(d) or None, "good", "inode %d" % ino,
                             lambda f, d=d: fs.write_file(d, f)))
    return vi, [recover_listing(src, files, outdir, vi, a, exts,
                                counts="%d existing files found (XFS keeps no record of deleted ones)" % len(files))]


# ---- ZFS (TrueNAS, FreeNAS, Proxmox, Ubuntu on ZFS)

ZFS_UB_MAGIC = 0x00BAB10C
ZFS_LABEL = 256 << 10
ZFS_START = 4 << 20                     # labels and boot area before the first allocatable byte


def nvlist_xdr(b, p=0, depth=0):
    """Decode an XDR packed nvlist (the format of ZFS labels). Returns (dict, next offset)."""
    p += 8                                  # version, flags
    out = {}
    while p + 8 <= len(b):
        esize, dsize = be32(b, p), be32(b, p + 4)
        if esize == 0 and dsize == 0:
            return out, p + 8
        start = p
        p += 8
        ln = be32(b, p)
        name = b[p + 4:p + 4 + ln].decode("utf-8", "replace")
        p += 4 + ((ln + 3) & ~3)
        typ, nel = be32(b, p), be32(b, p + 4)
        p += 8
        if typ == 19 and depth < 16:                         # nvlist
            out[name], p = nvlist_xdr(b, p, depth + 1)
            continue
        if typ == 20 and depth < 16:                         # nvlist array
            arr = []
            for _ in range(nel):
                v, p = nvlist_xdr(b, p, depth + 1)
                arr.append(v)
            out[name] = arr
            continue
        if typ == 9:                                         # string
            sl = be32(b, p)
            out[name] = b[p + 4:p + 4 + sl].decode("utf-8", "replace")
        elif typ in (7, 8, 18):                              # int64, uint64, hrtime
            out[name] = be64(b, p)
        elif typ in (2, 3, 4, 5, 6, 21, 22, 23):             # small ints, boolean value
            out[name] = be32(b, p)
        elif typ == 16:                                      # uint64 array
            out[name] = [be64(b, p + 8 * i) for i in range(nel)]
        elif typ == 1:
            out[name] = True
        p = start + esize
    return out, p


def zfs_label(src, off):
    """The label nvlist of a ZFS disk (or partition) at off, or None."""
    for lo in (0, ZFS_LABEL):
        b = src.read(off + lo + 16384, 112 << 10)
        if b[:4] == b"\x01\x01\x00\x00" and b[4:12] == b"\0\0\0\0\0\0\0\x01":
            try:
                nv, _ = nvlist_xdr(b, 4)
            except (IndexError, struct.error):
                continue
            if "pool_guid" in nv and "vdev_tree" in nv:
                return nv
    return None


def fletcher4(b):
    n = len(b) // 4
    a = s2 = s3 = s4 = 0
    m = (1 << 64) - 1
    w = struct.unpack_from("<%dI" % n, b)
    for i in range(0, n, 2048):
        for x in w[i:i + 2048]:
            a += x
            s2 += a
            s3 += s2
            s4 += s3
        a &= m
        s2 &= m
        s3 &= m
        s4 &= m
    return (a, s2, s3, s4)


def fletcher2(b):
    a0 = a1 = b0 = b1 = 0
    m = (1 << 64) - 1
    w = struct.unpack_from("<%dQ" % (len(b) // 8), b)
    for i in range(0, len(w) - 1, 2):
        a0 = (a0 + w[i]) & m
        a1 = (a1 + w[i + 1]) & m
        b0 = (b0 + a0) & m
        b1 = (b1 + a1) & m
    return (a0, a1, b0, b1)


def lz4_block(src, limit):
    """LZ4 block format (no frame), as ZFS uses it."""
    try:
        import lz4.block
        return lz4.block.decompress(src, uncompressed_size=limit)
    except ImportError:
        pass
    except Exception:
        raise ValueError("bad LZ4 data")
    out = bytearray()
    ip, n = 0, len(src)
    while ip < n:
        tok = src[ip]
        ip += 1
        lit = tok >> 4
        if lit == 15:
            while True:
                x = src[ip]
                ip += 1
                lit += x
                if x != 255:
                    break
        out += src[ip:ip + lit]
        ip += lit
        if ip >= n or len(out) >= limit:
            break
        off = src[ip] | (src[ip + 1] << 8)
        ip += 2
        ml = tok & 15
        if ml == 15:
            while True:
                x = src[ip]
                ip += 1
                ml += x
                if x != 255:
                    break
        ml += 4
        if not off or off > len(out):
            raise ValueError("bad LZ4 match")
        st = len(out) - off
        if off >= ml:
            out += out[st:st + ml]
        else:
            for k in range(ml):
                out.append(out[st + k])
    return bytes(out[:limit])


def lzjb(src, limit):
    out = bytearray()
    ip, copymask, copymap = 0, 128, 0
    while len(out) < limit and ip < len(src):
        copymask <<= 1
        if copymask == 256:
            copymask = 1
            copymap = src[ip]
            ip += 1
        if copymap & copymask:
            if ip + 1 >= len(src):
                break
            ml = (src[ip] >> 2) + 3
            off = ((src[ip] << 8) | src[ip + 1]) & 0x3FF
            ip += 2
            st = len(out) - off
            if st < 0 or not off:
                raise ValueError("bad LZJB data")
            for k in range(ml):
                out.append(out[st + k])
        else:
            out.append(src[ip])
            ip += 1
    return bytes(out[:limit])


def zle(src, limit, n=64):
    out = bytearray()
    ip = 0
    while ip < len(src) and len(out) < limit:
        ln = src[ip] + 1
        ip += 1
        if ln <= n:
            out += src[ip:ip + ln]
            ip += ln
        else:
            out += bytes(ln - n)
    return bytes(out[:limit])


def zfs_decompress(comp, data, lsize):
    if comp in (0, 2, 4) or (comp == 1 and len(data) == lsize):
        return data[:lsize] + bytes(max(0, lsize - len(data)))
    if comp in (1, 15):                                  # on (= lz4 on new pools), lz4
        cl = be32(data, 0)
        return lz4_block(data[4:4 + cl], lsize)
    if comp == 3:
        return lzjb(data, lsize)
    if 5 <= comp <= 13:
        return zlib.decompressobj().decompress(data, lsize)
    if comp == 14:
        return zle(data, lsize)
    if comp == 16:
        z = _zstd_module()
        if z is None:
            raise ValueError("this file uses zstd compression; install the 'zstandard' Python package")
        cl = be32(data, 0)
        body = data[8:8 + cl]
        if body[:4] != b"\x28\xb5\x2f\xfd":
            body = b"\x28\xb5\x2f\xfd" + body            # OpenZFS writes zstd frames without the magic number
        return z.ZstdDecompressor().decompressobj().decompress(body)[:lsize]
    raise ValueError("unknown ZFS compression %d" % comp)


class ZBlkptr:
    __slots__ = ("raw", "dvas", "lsize", "psize", "comp", "embedded", "cksum", "type", "level", "birth", "fill",
                 "crypt", "hole", "csum")

    def __init__(self, raw):
        self.raw = raw
        prop = u64(raw, 48)
        self.embedded = bool(prop >> 39 & 1)
        self.crypt = bool(prop >> 61 & 1)
        self.type = prop >> 48 & 0xFF
        self.level = prop >> 56 & 0x1F
        self.birth = u64(raw, 80)
        self.fill = u64(raw, 88)
        self.comp = prop >> 32 & 0x7F
        if self.embedded:
            self.lsize = (prop & 0x1FFFFFF) + 1
            self.psize = (prop >> 25 & 0x7F) + 1
            self.cksum = 0
            self.dvas = []
        else:
            self.lsize = ((prop & 0xFFFF) + 1) << 9
            self.psize = ((prop >> 16 & 0xFFFF) + 1) << 9
            self.cksum = prop >> 40 & 0xFF
            self.dvas = []
            for i in range(3):
                w0, w1 = u64(raw, 16 * i), u64(raw, 16 * i + 8)
                if w0 & 0xFFFFFF:                            # asize
                    self.dvas.append((w0 >> 32, (w1 & ((1 << 63) - 1)) << 9, bool(w1 >> 63), (w0 & 0xFFFFFF) << 9))
        self.hole = not self.embedded and not self.dvas
        self.csum = struct.unpack_from("<4Q", raw, 96)

    def key(self):
        return self.raw[:48] + self.raw[80:88]


class ZVdev:
    """A top-level vdev: a disk, a mirror or a raidz group, built from its label's vdev_tree."""

    def __init__(self, tree, leaves):
        self.type = tree.get("type", "disk")
        self.ashift = tree.get("ashift", 9) or 9
        self.nparity = tree.get("nparity", 1)
        kids = sorted(tree.get("children", []), key=lambda c: c.get("id", 0))
        if self.type in ("disk", "file"):
            self.kids = [leaves.get(tree.get("guid"))]
        else:
            self.kids = [self._leaf(c, leaves) for c in kids]
        self.missing = sum(1 for k in self.kids if k is None)

    @staticmethod
    def _leaf(c, leaves):
        if c.get("type") in ("disk", "file"):
            return leaves.get(c.get("guid"))
        # replacing / spare: any child that is present
        for cc in c.get("children", []):
            s = ZVdev._leaf(cc, leaves)
            if s is not None:
                return s
        return None

    def read(self, off, size):
        """Generator of candidate reads (several for a mirror)."""
        if self.type in ("disk", "file", "mirror", "replacing", "spare"):
            for k in self.kids:
                if k is not None:
                    yield k.read(ZFS_START + off, size)
            return
        if self.type == "raidz":
            yield self._raidz(off, size)
            return
        raise ValueError("ZFS %s groups aren't supported yet" % self.type)

    def _raidz(self, offset, size):
        ash, dcols, npar = self.ashift, len(self.kids), self.nparity
        unit = 1 << ash
        b, s = offset >> ash, (size + unit - 1) >> ash
        f, o = b % dcols, (b // dcols) << ash
        q, r = divmod(s, dcols - npar)
        bc = 0 if r == 0 else r + npar
        acols = bc if q == 0 else dcols
        cols = []
        for c in range(acols):
            col, coff = f + c, o
            if col >= dcols:
                col -= dcols
                coff += unit
            cols.append([col, coff, ((q + 1) if c < bc else q) << ash])
        if npar == 1 and offset & (1 << 20) and len(cols) > 1:
            cols[0][0], cols[1][0] = cols[1][0], cols[0][0]
            cols[0][1], cols[1][1] = cols[1][1], cols[0][1]
        data = []
        lost = None
        for i, (dev, coff, csz) in enumerate(cols):
            k = self.kids[dev]
            if 0 < i < npar:
                data.append(None)                           # only P is used for rebuilding
                continue
            if k is None:
                if i >= npar:
                    lost = i
                data.append(None)
            else:
                data.append(k.read(ZFS_START + coff, csz))
        if lost is not None and data[0] is not None:
            csz = cols[lost][2]
            acc = int.from_bytes(data[0][:csz], "little")
            for i in range(npar, len(cols)):
                if i != lost and data[i] is not None:
                    acc ^= int.from_bytes(data[i][:csz].ljust(csz, b"\0"), "little")
            data[lost] = acc.to_bytes(csz, "little")
        return b"".join(d if d is not None else bytes(cols[i][2]) for i, d in enumerate(data) if i >= npar)


class ZPool:
    def __init__(self, parts):
        """parts: [(source, partition start)] of disks that may belong to one pool."""
        labels = []
        for s, off in parts:
            nv = zfs_label(s, off)
            if nv:
                labels.append((nv, s, off))
        if not labels:
            raise ValueError("no ZFS label found")
        best = max(labels, key=lambda x: x[0].get("txg", 0))[0]
        self.name = best.get("name", "?")
        self.guid = best["pool_guid"]
        leaves = {}
        trees = {}
        for nv, s, off in labels:
            if nv.get("pool_guid") != self.guid:
                continue
            size = getattr(s, "size", 0) - off
            leaves[nv.get("guid")] = SubSource(s, off, size)
            t = nv.get("vdev_tree", {})
            if t.get("id", 0) not in trees or nv.get("txg", 0) > trees[t.get("id", 0)][0]:
                trees[t.get("id", 0)] = (nv.get("txg", 0), t)
        self.ndisks_seen = len(leaves)
        self.vdev_children = best.get("vdev_children", len(trees))
        self.vdevs = {i: ZVdev(t, leaves) for i, (_tx, t) in trees.items()}
        self.missing = sum(v.missing for v in self.vdevs.values()) + max(0, self.vdev_children - len(trees))
        self.cache = OrderedDict()
        self.ubs = self._uberblocks(labels)
        if not self.ubs:
            raise ValueError("no uberblock (pool root) found")
        self.mos = None
        for ub in self.ubs:
            try:
                self.mos = ZObjset(self, self.read_bp(ub["rootbp"]))
                self.ub = ub
                self.root_dir = self.mos.zap(1).get("root_dataset")
                if self.root_dir:
                    break
            except (ValueError, IndexError, struct.error):
                self.mos = None
        if self.mos is None:
            raise ValueError("the pool's root is unreadable")

    def _uberblocks(self, labels):
        found = {}
        for nv, s, off in labels:
            if nv.get("pool_guid") != self.guid:
                continue
            ash = nv.get("vdev_tree", {}).get("ashift", 9) or 9
            shift = min(max(ash, 10), 13)
            size = getattr(s, "size", 0) - off
            for lo in (0, ZFS_LABEL, size - 2 * ZFS_LABEL, size - ZFS_LABEL):
                if lo < 0:
                    continue
                ring = s.read(off + lo + (128 << 10), 128 << 10)
                for i in range(0, len(ring) - 168, 1 << shift):
                    if u64(ring, i) != ZFS_UB_MAGIC:
                        continue
                    txg = u64(ring, i + 16)
                    if txg in found or u64(ring, i + 24) == 0:
                        continue
                    found[txg] = {"txg": txg, "time": u64(ring, i + 32), "rootbp": ZBlkptr(ring[i + 40:i + 168])}
        return [found[t] for t in sorted(found, reverse=True)]

    def _verify(self, bp, data):
        if bp.cksum == 7:
            return fletcher4(data) == bp.csum
        if bp.cksum == 8:
            h = hashlib.sha256(data).digest()
            return struct.unpack(">4Q", h) == bp.csum
        if bp.cksum == 6:
            return fletcher2(data) == bp.csum
        return True

    def read_bp(self, bp, verify=True):
        """The logical contents of a block pointer."""
        if bp.embedded:
            r = bp.raw
            payload = r[0:48] + r[56:80] + r[88:128]
            return zfs_decompress(bp.comp, payload[:bp.psize], bp.lsize)
        if bp.hole:
            return bytes(bp.lsize)
        if bp.crypt:
            raise ValueError("this dataset is encrypted (ZFS native encryption isn't supported)")
        key = bp.key()
        hit = self.cache.get(key)
        if hit is not None:
            self.cache.move_to_end(key)
            return hit
        err = "unreadable block"
        for vdev, off, gang, _asize in bp.dvas:
            v = self.vdevs.get(vdev)
            if v is None:
                continue
            try:
                for raw in v.read(off, 512 if gang else bp.psize):
                    if gang:
                        data = b"".join(self.read_bp(ZBlkptr(raw[128 * i:128 * i + 128]), verify)
                                        for i in range(3) if ZBlkptr(raw[128 * i:128 * i + 128]).birth)
                    else:
                        data = raw[:bp.psize]
                        if len(data) < bp.psize:
                            continue
                        if verify and not self._verify(bp, data):
                            err = "checksum mismatch"
                            continue
                    out = zfs_decompress(bp.comp, data, bp.lsize)
                    if bp.lsize <= 1 << 20 and bp.level + (bp.type != 19) > 0:     # cache metadata only
                        self.cache[key] = out
                        if len(self.cache) > 4096:
                            self.cache.popitem(last=False)
                    return out
            except (ValueError, zlib.error, IndexError, struct.error) as e:
                err = str(e)
        raise ValueError(err)

    def data_ok(self, bp):
        """True if a data block still matches its checksum (it hasn't been overwritten)."""
        if bp.embedded or bp.hole:
            return True
        for vdev, off, gang, _a in bp.dvas:
            v = self.vdevs.get(vdev)
            if v is None or gang:
                continue
            try:
                for raw in v.read(off, bp.psize):
                    if self._verify(bp, raw[:bp.psize]):
                        return True
            except ValueError:
                pass
        return False

    def datasets(self, mos=None):
        """[(name, objset blkptr, dataset obj, kind, guid)] for every file system and snapshot."""
        mos = mos or self.mos
        out = []
        root = mos.zap(1).get("root_dataset")
        seen = set()

        def walk(dirobj, name, depth):
            if dirobj in seen or depth > 32:
                return
            seen.add(dirobj)
            dd = mos.dnode(dirobj)
            bonus = dd.bonus
            head, child_zap = u64(bonus, 8), u64(bonus, 32)
            if head:
                ds = mos.dnode(head).bonus
                out.append((name, ZBlkptr(ds[128:256]), head, "fs", u64(ds, 112)))
                snaps = u64(ds, 32)
                if snaps:
                    try:
                        for sn, sobj in sorted(mos.zap(snaps).items()):
                            sds = mos.dnode(sobj).bonus
                            out.append((name + "@" + sn, ZBlkptr(sds[128:256]), sobj, "snap", u64(sds, 112)))
                    except ValueError:
                        pass
            if child_zap:
                try:
                    kids = mos.zap(child_zap)
                except ValueError:
                    kids = {}
                for cn, cobj in sorted(kids.items()):
                    if cn.startswith("$"):
                        continue
                    try:
                        walk(cobj, name + "/" + cn, depth + 1)
                    except (ValueError, IndexError, struct.error):
                        pass
        walk(root, self.name, 0)
        return out


class ZDnode:
    __slots__ = ("os", "raw", "type", "indshift", "nlevels", "bps", "bonustype", "bonus", "blksz", "maxblkid",
                 "spill", "flags")

    def __init__(self, os_, raw):
        self.os, self.raw = os_, raw
        self.type, self.indshift, self.nlevels, nbp = raw[0], raw[1], raw[2], raw[3]
        self.bonustype, self.flags = raw[4], raw[7]
        self.blksz = u16(raw, 8) << 9
        bonuslen = u16(raw, 10)
        self.maxblkid = u64(raw, 16)
        self.bps = [ZBlkptr(raw[64 + 128 * i:192 + 128 * i]) for i in range(nbp)]
        b0 = 64 + 128 * nbp
        self.bonus = raw[b0:b0 + bonuslen]
        self.spill = ZBlkptr(raw[len(raw) - 128:]) if self.flags & 4 else None

    def block(self, blkid, verify=True):
        """Data block blkid (None for a hole)."""
        bp = self.blkptr(blkid, verify)
        if bp is None:
            return None
        return self.os.pool.read_bp(bp, verify)

    def blkptr(self, blkid, verify=True):
        if blkid > self.maxblkid and self.nlevels:
            return None
        shift = self.indshift - 7
        lvl = self.nlevels - 1
        top = blkid >> (shift * lvl) if lvl else blkid
        if top >= len(self.bps):
            return None
        bp = self.bps[top]
        while lvl > 0:
            if bp.hole:
                return None
            ind = self.os.pool.read_bp(bp, verify)
            lvl -= 1
            i = (blkid >> (shift * lvl)) & ((1 << shift) - 1)
            bp = ZBlkptr(ind[128 * i:128 * i + 128])
        return None if bp.hole else bp

    def data(self, limit=64 << 20):
        out = []
        for i in range(min(self.maxblkid + 1, max(1, limit // max(self.blksz, 512)))):
            b = self.block(i)
            out.append(b if b is not None else bytes(self.blksz))
        return b"".join(out)


class ZObjset:
    def __init__(self, pool, raw):
        self.pool = pool
        if len(raw) < 1024:
            raise ValueError("objset too small")
        self.meta = ZDnode(self, raw[:512])
        self.ostype = u64(raw, 704)
        self.dn_cache = {}

    def dnode(self, obj):
        hit = self.dn_cache.get(obj)
        if hit is not None:
            return hit
        bs = self.meta.blksz
        blk, within = divmod(obj * 512, bs)
        b = self.meta.block(blk)
        if b is None:
            raise ValueError("object %d is free" % obj)
        raw = b[within:within + 512]
        if not raw or raw[0] == 0:
            raise ValueError("object %d is free" % obj)
        extra = raw[12]
        if extra:
            raw = b[within:within + 512 * (extra + 1)]
        dn = ZDnode(self, raw)
        if len(self.dn_cache) > 20000:
            self.dn_cache.clear()
        self.dn_cache[obj] = dn
        return dn

    def zap(self, obj, raw_values=False):
        """A ZAP object as {name: value}. Values are u64 unless raw_values (then (intlen, [ints]))."""
        dn = self.dnode(obj)
        b0 = dn.block(0)
        if b0 is None:
            return {}
        kind = u64(b0, 0)
        out = {}
        if kind == 0x8000000000000003:                       # micro ZAP
            for p in range(64, len(b0) - 63, 64):
                name = b0[p + 14:p + 64].split(b"\0")[0]
                if name:
                    v = u64(b0, p)
                    out[name.decode("utf-8", "surrogateescape")] = (8, [v]) if raw_values else v
            return out
        if kind != 0x8000000000000001:
            raise ValueError("not a ZAP object")
        bs = dn.blksz
        zt_blk, zt_num, zt_shift = u64(b0, 16), u64(b0, 24), u64(b0, 32)
        if zt_num == 0:
            n = 1 << zt_shift
            ptrs = struct.unpack_from("<%dQ" % n, b0, bs // 2)
        else:
            ptrs = []
            for i in range(zt_num):
                blk = dn.block(zt_blk + i)
                if blk is not None:
                    ptrs.extend(struct.unpack_from("<%dQ" % (len(blk) // 8), blk))
        nhash = bs // 32
        c0 = 48 + 2 * nhash
        nchunks = (bs - c0) // 24
        for lb in sorted(set(ptrs)):
            leaf = dn.block(lb)
            if leaf is None or u64(leaf, 0) != 0x8000000000000000 or u32(leaf, 24) != 0x2AB1EAF:
                continue

            def arr(chunk, nbytes):
                buf = bytearray()
                guard = 0
                while chunk != 0xFFFF and len(buf) < nbytes and chunk < nchunks and guard < 4096:
                    p = c0 + 24 * chunk
                    buf += leaf[p + 1:p + 22]
                    chunk = u16(leaf, p + 22)
                    guard += 1
                return bytes(buf[:nbytes])
            for c in range(nchunks):
                p = c0 + 24 * c
                if leaf[p] != 252:
                    continue
                ilen, nchunk, nnum, vchunk, vnum = leaf[p + 1], u16(leaf, p + 4), u16(leaf, p + 6), \
                    u16(leaf, p + 8), u16(leaf, p + 10)
                name = arr(nchunk, nnum).rstrip(b"\0").decode("utf-8", "surrogateescape")
                vb = arr(vchunk, vnum * ilen)
                ints = [int.from_bytes(vb[i:i + ilen], "big") for i in range(0, len(vb), ilen)] if ilen else []
                if raw_values:
                    out[name] = (ilen, ints)
                elif ints:
                    out[name] = ints[0]
        return out


class ZPL:
    """One ZFS file system (dataset or snapshot)."""

    def __init__(self, pool, bp):
        self.pool = pool
        self.os = ZObjset(pool, pool.read_bp(bp))
        if self.os.ostype != 2:
            raise ValueError("not a file system (a ZFS volume or something else)")
        master = self.os.zap(1)
        self.root = master.get("ROOT")
        if not self.root:
            raise ValueError("no root folder")
        self.sa = {}
        self.layouts = {}
        sa_master = master.get("SA_ATTRS")
        if sa_master:
            m = self.os.zap(sa_master)
            if m.get("REGISTRY"):
                for name, v in self.os.zap(m["REGISTRY"]).items():
                    self.sa[v & 0xFFFF] = (name, v >> 24 & 0xFFFF)
            if m.get("LAYOUTS"):
                for k, (ilen, ints) in self.os.zap(m["LAYOUTS"], raw_values=True).items():
                    try:
                        self.layouts[int(k)] = ints
                    except ValueError:
                        pass

    def attrs(self, dn):
        """{'size', 'mtime', 'mode', 'parent'} from a file's bonus (system attributes or an old znode)."""
        b = dn.bonus
        if dn.bonustype == 17 and len(b) >= 104:              # old znode_phys
            return {"mtime": u64(b, 16), "mode": u64(b, 72), "size": u64(b, 80), "parent": u64(b, 88)}
        if dn.bonustype != 44 or len(b) < 8 or u32(b, 0) != 0x2F505A:
            return {}
        info = u16(b, 4)
        layout, hdr = info & 0x3FF, (info >> 10) * 8
        attrs = self.layouts.get(layout)
        if attrs is None:
            return {}
        out = {}
        p = hdr
        li = 0
        for a_ in attrs:
            name, ln = self.sa.get(a_, ("?", 0))
            if ln == 0:
                ln = u16(b, 6 + 2 * li)
                li += 1
            if p + ln > len(b):
                break
            if name == "ZPL_SIZE":
                out["size"] = u64(b, p)
            elif name == "ZPL_MTIME":
                out["mtime"] = u64(b, p)
            elif name == "ZPL_MODE":
                out["mode"] = u64(b, p)
            elif name == "ZPL_PARENT":
                out["parent"] = u64(b, p)
            p += (ln + 7) & ~7
        return out

    def listdir(self, obj):
        try:
            return {n: v & ((1 << 48) - 1) for n, v in self.os.zap(obj).items()}
        except (ValueError, IndexError, struct.error):
            return {}

    def walk(self, limit=10 ** 7):
        """(path components, object number, dnode, attrs) for every regular file."""
        stack = [(self.root, [])]
        seen = {self.root}
        n = 0
        while stack and n < limit:
            obj, path = stack.pop()
            for name, child in sorted(self.listdir(obj).items()):
                if child in seen:
                    continue
                try:
                    dn = self.os.dnode(child)
                except (ValueError, IndexError, struct.error):
                    continue
                if dn.type == 20:
                    seen.add(child)
                    stack.append((child, path + [safe_name(name)]))
                elif dn.type == 19:
                    at = self.attrs(dn)
                    if (at.get("mode", 0o100000) & 0o170000) == 0o100000:
                        n += 1
                        yield path + [safe_name(name)], child, dn, at

    def write_file(self, dn, size, f):
        left = size
        bs = dn.blksz or 512
        i = 0
        while left > 0:
            try:
                b = dn.block(i, verify=False)
            except ValueError:
                b = None
            if b is None:
                b = bytes(min(bs, left))
            f.write(b[:left])
            left -= min(len(b), left)
            if len(b) == 0:
                break
            i += 1

    def condition(self, dn, size):
        """'good', or how much of an older copy of a file has been overwritten since."""
        nblk = (size + max(dn.blksz, 512) - 1) // max(dn.blksz, 512)
        bad = tot = 0
        for i in range(min(nblk, 4096)):
            try:
                bp = dn.blkptr(i)
            except ValueError:
                bad += 1
                tot += 1
                continue
            if bp is None:
                continue
            tot += 1
            if not self.pool.data_ok(bp):
                bad += 1
        return "good" if not bad else "possibly overwritten %d%%" % (100 * bad // max(tot, 1))


def recover_zfs(src, start, outdir, vi, a, exts, size=None, extra=()):
    try:
        pool = ZPool([(src, start)] + list(extra))
    except (ValueError, IndexError, struct.error) as e:
        print("  cannot open ZFS pool: %s" % e)
        return vi, []
    if pool.name in ("boot-pool", "freenas-boot", "bpool") and not getattr(a, "all_pools", False):
        print("\nSkipping ZFS pool '%s': the NAS operating system, not your files" % pool.name)
        return vi, []
    print("\nZFS pool '%s': %d disk(s) found%s" % (
        pool.name, pool.ndisks_seen, (", %d missing" % pool.missing) if pool.missing else ""))
    try:
        sets = pool.datasets()
    except (ValueError, IndexError, struct.error) as e:
        print("  the pool's list of file systems is unreadable: %s" % e)
        return vi, []
    older_pools = []
    for ub in pool.ubs[1:]:
        if ub["txg"] >= pool.ub["txg"]:
            continue
        try:
            mos = ZObjset(pool, pool.read_bp(ub["rootbp"]))
            older_pools.append(mos)
        except (ValueError, IndexError, struct.error):
            continue
        if len(older_pools) >= 64:
            break
    out = []
    for name, bp, dsobj, kind, guid in sets:
        if kind != "fs" or "/.system" in name or name.endswith("/ix-applications"):
            continue
        try:
            fs = ZPL(pool, bp)
        except ValueError as e:
            if "not a file system" not in str(e):
                print("  %s: %s" % (name, e))
            continue
        vi += 1
        print("\nVolume %d: ZFS file system '%s'" % (vi, name))
        base = [safe_name(x) for x in name.split("/")[1:]]       # where it is mounted under the pool
        files = []
        live = {}
        for comps, obj, dn, at in fs.walk():
            sz = at.get("size", 0)
            live[obj] = ("/".join(comps), sz)
            files.append(MacFile("Existing", base + comps, sz, at.get("mtime") or None, "good", "object %d" % obj,
                                 lambda f, dn=dn, sz=sz: fs.write_file(dn, sz, f)))
        n_live = len(files)
        live_paths = set(live.values())
        # deleted files: still listed in the pool's older states (each transaction leaves one behind)
        n_del = 0
        done_bp = {bp.key()}
        found_old = set()
        for mos in older_pools:
            try:
                ds = mos.dnode(dsobj).bonus
                obp = ZBlkptr(ds[128:256])
                if obp.key() in done_bp:
                    continue
                done_bp.add(obp.key())
                ofs = ZPL(pool, obp)
                for comps, obj, dn, at in ofs.walk():
                    sz = at.get("size", 0)
                    key = ("/".join(comps), sz)
                    if key in live_paths or (obj, key) in found_old or live.get(obj) == key:
                        continue
                    if obj in live and (live[obj][1] == sz or live[obj][0] == key[0]):
                        continue                          # an earlier version of a file that is still there
                    found_old.add((obj, key))
                    cond = ofs.condition(dn, sz)
                    files.append(MacFile("Deleted", base + comps, sz, at.get("mtime") or None, cond, "object %d" % obj,
                                         lambda f, ofs=ofs, dn=dn, sz=sz: ofs.write_file(dn, sz, f), True))
                    n_del += 1
            except (ValueError, IndexError, struct.error):
                continue
        # snapshots: files that are only in a snapshot
        n_snap = 0
        snaps = [s for s in sets if s[0].startswith(name + "@")]
        for sname, sbp, _o, _k, _g in snaps:
            try:
                sfs = ZPL(pool, sbp)
            except ValueError:
                continue
            tag = safe_name(sname.split("@", 1)[1])
            for comps, obj, dn, at in sfs.walk():
                sz = at.get("size", 0)
                if ("/".join(comps), sz) in live_paths:
                    continue
                files.append(MacFile("Snapshots", [tag] + base + comps, sz, at.get("mtime") or None, "good",
                                     "snapshot %s object %d" % (tag, obj),
                                     lambda f, sfs=sfs, dn=dn, sz=sz: sfs.write_file(dn, sz, f), True))
                n_snap += 1
        msg = "%d existing files, %d deleted files found" % (n_live, n_del)
        if snaps:
            msg += ", %d more in %d snapshot(s)" % (n_snap, len(snaps))
        out.append(recover_listing(src, files, outdir, vi, a, exts, counts=msg))
    return vi, out


# ---- Targeted rescue of a failing drive: read only what is needed, once, into an image

class CachedSource:
    """Reads through an image file and its map. Areas already rescued come from the image; others are read
    from the failing drive once (if it is attached), saved into the image and marked in the map. Failed reads
    are not retried sector by sector (on a failing drive that can take minutes per sector): the area is marked
    bad and reads as zeros."""
    UNIT = 64 << 10

    def __init__(self, image, map_path=None, device=None, fetch=True):
        self.map_path = map_path or image + ".map"
        self.dev = Source(device) if device else None
        exists = os.path.exists(self.map_path)
        if self.dev is not None:
            size = self.dev.size
        else:
            size = os.path.getsize(image) if os.path.exists(image) else 0
            if exists:
                with open(self.map_path) as f:
                    for line in f:
                        parts = line.split()
                        if len(parts) == 3 and not line.startswith("#") and parts[2] in "?*-+/":
                            try:
                                size = max(size, int(parts[0], 16) + int(parts[1], 16))
                            except ValueError:
                                pass
        self.size = size
        self.rmap = RescueMap.load(self.map_path, size) if exists else RescueMap(size)
        if not exists and self.dev is None:
            self.rmap.set(0, size, "+")             # a plain image with no map: all of it is there
        self.fd = os.open(image, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
        self.sector, self.device, self.read_errors = 512, False, 0
        self.fetch = fetch
        self.fetched = self.failed = 0
        self.fetch_time = 0.0
        self.saved = time.time()
        self.zero = bytes(1 << 20)

    @property
    def bad(self):
        return True

    def _img_read(self, off, n):
        os.lseek(self.fd, off, os.SEEK_SET)
        out = bytearray()
        while len(out) < n:
            b = os.read(self.fd, n - len(out))
            if not b:
                break
            out += b
        return bytes(out) + bytes(n - len(out))

    def _img_write(self, off, data):
        if data == self.zero[:len(data)]:
            return                                  # leave a hole
        os.lseek(self.fd, off, os.SEEK_SET)
        os.write(self.fd, data)

    def _get(self, s, e):
        """Make [s, e) available, fetching unrescued parts from the drive."""
        if self.dev is None or not self.fetch:
            return
        pos = s
        while pos < e:
            B = self.rmap.blocks
            _bs, be, st = B[self.rmap._find(pos)]
            seg_e = min(be, e)
            if st in ("?", "*"):
                p = pos
                while p < seg_e:
                    k = min(seg_e - p, 1 << 20)
                    t0 = time.time()
                    try:
                        data = self.dev._read_exact(p, k)
                        self._img_write(p, data)
                        self.rmap.set(p, p + k, "+")
                        self.fetched += k
                    except OSError:
                        self.rmap.set(p, p + k, "-")
                        self.failed += k
                    dt = time.time() - t0
                    self.fetch_time += dt
                    if dt > 10:
                        sys.stdout.write("\n  [slow spot: %s at %.2f GB took %d s%s]\n" % (
                            human(k), p / 1e9, dt, ", unreadable" if self.rmap.blocks[self.rmap._find(p)][2] == "-"
                            else ""))
                        sys.stdout.flush()
                    p += k
                self.checkpoint()
            pos = seg_e

    def read(self, off, n):
        if off < 0:
            n += off
            off = 0
        if n <= 0 or off >= self.size:
            return b""
        n = min(n, self.size - off)
        a = off - off % self.UNIT
        e = min(-(-(off + n) // self.UNIT) * self.UNIT, self.size)
        self._get(a, e)
        return self._img_read(off, n)

    def status(self, off, n):
        """Set of map states covering [off, off+n)."""
        out = set()
        B = self.rmap.blocks
        i = self.rmap._find(off)
        while i < len(B) and B[i][0] < off + n:
            out.add(B[i][2])
            i += 1
        return out

    def damaged(self, off, n):
        return self.status(off, n) != {"+"}

    def checkpoint(self, force=False):
        if force or time.time() - self.saved > 30:
            self.rmap.save(self.map_path)
            self.saved = time.time()

    def close(self):
        self.checkpoint(True)
        os.close(self.fd)

    def summary(self):
        speed = self.fetched / self.fetch_time if self.fetch_time else 0
        return "read from the drive this run: %s (%s/s), unreadable: %s; in the image so far: %s" % (
            human(self.fetched), human(speed), human(self.failed), human(self.rmap.total("+")))


def _old_inode_ok(raw):
    """True if raw looks like a live inode record of a regular file or folder that uses extents."""
    if len(raw) < 128:
        return False
    mode = u16(raw, 0) & 0xF000
    if mode not in (0x8000, 0x4000) or u32(raw, 20) or not 0 < u16(raw, 26) < 65000:
        return False
    if not u32(raw, 32) & 0x80000 or u16(raw, 40) != 0xF30A:
        return False
    return u16(raw, 42) <= 4 and u16(raw, 46) <= 5


def rescue_find_volume(cs, offset=None):
    """(start, Ext4) of the data volume: the given offset, or the biggest ext4 partition."""
    if offset is not None:
        return offset, Ext4(cs, offset)
    best = None
    for p in find_partitions(cs):
        fs_name, _ = detect_fs(cs, p["start"], p["size"])
        if fs_name.startswith("ext") and (best is None or p["size"] > best["size"]):
            best = p
    if best is None:
        raise ValueError("no ext4 volume found")
    return best["start"], Ext4(cs, best["start"])


def rescue_records(cs, fs, P):
    """Step 1: read the old file tables, stopping in each table where the records run out."""
    n = len(fs.itab)
    tbl = fs.ipg * fs.isz
    ch = 64 << 10
    found = [0, 0]
    t0 = time.time()
    for g in range(n):
        base = P + fs.itab[g] * fs.bs
        for off in range(0, tbl, ch):
            if cs.status(base + off, ch) == {"-"}:
                break
            b = cs.read(base + off, ch)
            if not any(b):
                break
            for i in range(0, len(b), fs.isz):
                if _old_inode_ok(b[i:i + 128]):
                    found[0 if u16(b, i) & 0xF000 == 0x8000 else 1] += 1
        if time.time() - t0 > 1 or g == n - 1:
            el = time.time() - t0
            eta = el / (g + 1) * (n - g - 1)
            sys.stdout.write("\r  table %d of %d   %d file records, %d folder records   elapsed %s  left about %s   " % (
                g + 1, n, found[0], found[1], _hms(el), _hms(eta)))
            sys.stdout.flush()
    print()
    return found


def _hms(s):
    s = int(s)
    return "%d:%02d:%02d" % (s // 3600, s // 60 % 60, s % 60)


def rescue_scan_tables(cs, fs, P):
    """Every old file and folder record in the rescued tables (reads only what is in the image)."""
    files, dirs = {}, {}
    was = cs.fetch
    cs.fetch = False
    tbl = fs.ipg * fs.isz
    ch = 64 << 10
    for g in range(len(fs.itab)):
        base = P + fs.itab[g] * fs.bs
        for off in range(0, tbl, ch):
            if cs.status(base + off, ch) != {"+"}:
                break
            b = cs.read(base + off, ch)
            if not any(b):
                break
            for i in range(0, len(b), fs.isz):
                raw = b[i:i + fs.isz]
                if _old_inode_ok(raw):
                    no = g * fs.ipg + (off + i) // fs.isz + 1
                    if no < 12:
                        continue                    # reserved records: the new, empty volume's own
                    ino = Inode(no, raw)
                    (dirs if ino.is_dir else files)[no] = ino
    cs.fetch = was
    return files, dirs


def _dir_entries(fs, ino):
    """[(name, inode, type)] including '..'."""
    data = fs.copy(ino, None)
    out, off = [], 0
    while off + 8 <= len(data):
        no, rl, nl = u32(data, off), u16(data, off + 4), data[off + 6]
        if rl < 8 or off + rl > len(data):
            off = (off // fs.bs + 1) * fs.bs
            continue
        if no and nl:
            out.append((data[off + 8:off + 8 + nl].decode("utf-8", "replace"), no, data[off + 7]))
        off += rl
    return out


class OldTree:
    """The old file system's folders, rebuilt from surviving folder records ('..' links give the parents)."""

    def __init__(self, fs, files, dirs, progress=True):
        self.fs, self.files, self.dirs = fs, files, dirs
        self.children = {}
        self.parent = {}
        self.name = {}
        t0 = time.time()
        for k, (no, ino) in enumerate(sorted(dirs.items())):
            try:
                ents = _dir_entries(fs, ino)
            except (ValueError, IndexError, struct.error):
                continue
            kids = []
            for nm, cno, ft in ents:
                if nm == "..":
                    self.parent[no] = cno
                elif nm != ".":
                    kids.append((nm, cno))
                    self.name.setdefault(cno, (no, nm))
            self.children[no] = kids
            if progress and time.time() - t0 > 1:
                sys.stdout.write("\r  reading folders: %d of %d   " % (k + 1, len(dirs)))
                sys.stdout.flush()
                t0 = time.time()
        if progress:
            print("\r  folders read: %d                " % len(dirs))

    def path(self, no):
        comps, cur, seen = [], no, set()
        while cur not in seen and len(comps) < 64:
            seen.add(cur)
            if cur in self.name:
                p, nm = self.name[cur]
                comps.append(safe_name(nm))
                if p == 2:
                    break
                cur = p
            else:
                if cur != no or cur in self.dirs:
                    comps.append(self.guess_name(cur))
                break
        return list(reversed(comps))

    def guess_name(self, no):
        kids = dict(self.children.get(no, ()))
        if "data" in kids and dict(self.children.get(kids["data"], ())).get("db"):
            return "restsdk"
        return "folder_%d" % no

    def find(self, name):
        """Folders that contain an entry called name."""
        return [d for d, kids in self.children.items() if any(n == name for n, _ in kids)]

    def mch(self):
        """(db folder, files folder) of a My Cloud Home, if their records survived."""
        dbs = self.find("index.db")
        db = files = None
        best = -1
        for d in dbs:
            no = dict(self.children[d])["index.db"]
            ino = self.files.get(no) or self.fs.inode(no)
            sz = ino.size if ino is not None else 0
            if sz > best:
                db, best = d, sz
        if db is not None:
            data = self.parent.get(db)
            files = dict(self.children.get(data, ())).get("files")
        if files is None:                          # the files folder: one-character subfolders
            for d, kids in self.children.items():
                one = [k for n, k in kids if len(n) == 1 and k in self.dirs]
                if len(one) >= 8 and len(one) >= len(kids) * 0.8:
                    files = d
                    break
        return db, files


PRIORITY_EXTS = [
    {"jpg", "jpeg", "heic", "heif", "png", "dng", "cr2", "cr3", "nef", "arw", "raf", "rw2", "orf", "gif", "webp",
     "tif", "tiff", "bmp"},
    {"mp4", "mov", "m4v", "3gp", "avi", "mkv", "mts", "m2ts", "wmv", "mpg", "mpeg", "webm"},
    {"pdf", "doc", "docx", "xls", "xlsx", "ppt", "pptx", "txt", "odt", "ods", "rtf", "csv", "pages", "numbers",
     "key", "zip"},
]


def priority_rank(name):
    ext = os.path.splitext(name or "")[1].lower().lstrip(".")
    for i, s in enumerate(PRIORITY_EXTS):
        if ext in s:
            return i
    return len(PRIORITY_EXTS)


class _FileView:
    """Read an ext4 file by offset (for reading the details stored inside it)."""

    def __init__(self, fs, ino):
        self.fs, self.ino = fs, ino
        self.ext = fs.extents(ino)
        self.size = ino.size

    def read(self, off, n):
        out = bytearray()
        end = min(off + n, self.size)
        bs = self.fs.bs
        pos = off
        for lb, pb, cnt, un in self.ext:
            s, e = lb * bs, (lb + cnt) * bs
            if e <= pos or s >= end:
                continue
            if s > pos:
                out += bytes(s - pos)
                pos = s
            k = min(e, end) - pos
            out += bytes(k) if un else self.fs.src.read(self.fs.start + pb * bs + (pos - s), k)
            pos += k
        if pos < end:
            out += bytes(end - pos)
        return bytes(out)

    def damaged(self, off, n):
        return False


def _real_ext(name):
    e = os.path.splitext(name or "")[1].lower().lstrip(".")
    return e if 1 <= len(e) <= 5 and e.isalnum() and not e.isdigit() else ""


def rescue_sniff(fs, tree, files, progress=True):
    """{inode: type} from each file's stored name, or from its first bytes."""
    out = {}
    t0 = time.time()
    for k, (no, ino) in enumerate(files.items()):
        e = _real_ext(tree.name.get(no, (0, ""))[1])
        if not e:
            try:
                e = guess_ext(fs.copy(ino, None, limit=4096)) if ino.size else "empty"
            except (ValueError, IndexError, struct.error):
                e = "bin"
        out[no] = e
        if progress and time.time() - t0 > 1:
            sys.stdout.write("\r  checking file types: %d of %d   " % (k + 1, len(files)))
            sys.stdout.flush()
            t0 = time.time()
    if progress:
        print("\r  file types checked: %d                 " % len(files))
    return out


def rescue_save_by_type(cs, fs, tree, files, types, outdir, a, exts):
    """Files without their real names: kept names where the old folders still give them, otherwise sorted by
    type and named from the date stored inside (photos and videos)."""
    saver = Saver(os.path.join(outdir, "Rescued"), os.path.join(outdir, "Rescued_report.csv"), a.list_only, cs, True)
    todo = [(no, ino) for no, ino in files.items() if ino.size and (exts is None or types[no] in exts)]
    todo.sort(key=lambda t: (priority_rank("x." + types[t[0]]), -t[1].mtime, t[0]))
    total = sum(i.size for _, i in todo)
    print("  to rescue: %d files (%s), photos first, then videos, then documents" % (len(todo), human(total)))
    prog = Progress("Rescuing     ", total or 1)
    done = 0
    for no, ino in todo:
        ext = types[no]
        nm = tree.name.get(no, (0, ""))[1]
        if _real_ext(nm):
            comps = tree.path(no)
        else:
            meta = {}
            if not a.list_only and priority_rank("x." + ext) <= 1:
                try:
                    meta = file_metadata(_FileView(fs, ino), 0, ino.size, ext)
                except Exception:
                    meta = {}
            folders, name, _why = smart_path(ext, meta, no)
            if not _why and priority_rank("x." + ext) <= 1 and ino.mtime:
                lt = time.localtime(ino.mtime)
                folders = [folders[0], "%04d" % lt.tm_year, "%04d-%02d" % (lt.tm_year, lt.tm_mon)]
                name = time.strftime("%Y-%m-%d %H.%M.%S", lt) + " (file date)." + ext
            comps = folders + [name]
        cond = (lambda ino=ino: "has unreadable parts" if fs.damaged(ino) else "good")
        saver.save(comps, ino.size, ino.mtime or None, cond, "inode %d" % no, lambda f, ino=ino: fs.copy(ino, f))
        done += ino.size
        prog.show(done, comps[-1][:40])
    prog.show(done, "", force=True)
    prog.done()
    saver.close()
    print("  report: %s" % os.path.join(outdir, "Rescued_report.csv"))


class _OldFS:
    """An Ext4 whose walk() and lookup() follow the rebuilt old folders, for recover_mch."""

    def __init__(self, fs, tree):
        self._fs, self.tree = fs, tree

    def __getattr__(self, k):
        return getattr(self._fs, k)

    def lookup(self, path, start=2):
        return None

    def walk(self, start=2, prefix=()):
        stack, seen = [(start, list(prefix))], set()
        while stack:
            no, comps = stack.pop()
            if no in seen:
                continue
            seen.add(no)
            for nm, cno in self.tree.children.get(no, ()):
                if cno in self.tree.dirs:
                    stack.append((cno, comps + [nm]))
                elif cno in self.tree.files:
                    yield comps + [nm], cno


def cmd_rescue(a):
    if a.drive and a.drive.lower() in ("-", "none"):
        a.drive = None
    if a.drive and not getattr(a, "allow_same_disk", False):
        _check_same_disk([a.drive], os.path.dirname(os.path.abspath(a.image)))
        if a.out and not getattr(a, "list_only", False):
            _check_same_disk([a.drive], a.out)
    cs = CachedSource(a.image, a.map, a.drive)
    if a.drive:
        print("Drive : %s\nImage : %s\nMap   : %s" % (a.drive, a.image, cs.map_path))
        print("Everything read is kept in the image, so no part of the drive is read twice.")
        print("Press Ctrl+C at any time; run the same command again to carry on.\n")
    try:
        print("Opening the data volume%s..." % ("" if a.offset is not None else " (looking through the partitions)"))
        sys.stdout.flush()
        P, fs = rescue_find_volume(cs, a.offset)
        cs.checkpoint(True)
        print("Data volume at offset %d: %s, %d file tables" % (P, human(fs.vol_size), len(fs.itab)))
        if a.step == "records":
            print("\nStep 1: reading the old file tables (only as far as each one holds records)")
            f, d = rescue_records(cs, fs, P)
            print("  found %d file records and %d folder records" % (f, d))
            print("\nNext: python meetchi.py rescue %s %s --step folders" % (a.drive or "DRIVE", a.image))
            return
        files, dirs = rescue_scan_tables(cs, fs, P)
        print("Old records in the image: %d files (%s), %d folders" % (
            len(files), human(sum(i.size for i in files.values())), len(dirs)))
        if not files:
            print("No old file records yet. Run the 'records' step first.")
            return
        tree = OldTree(fs, files, dirs)
        db, filesdir = tree.mch()
        print("  My Cloud Home index (index.db): %s" % ("found" if db else "not found"))
        print("  My Cloud Home files folder:     %s" % ("found" if filesdir else "not found"))
        if a.step == "folders":
            if db:
                ents = dict(tree.children[db])
                for nm in ("index.db", "index.db-wal"):
                    if nm in ents:
                        ino = fs.inode(ents[nm])
                        print("  reading %s (%s)..." % (nm, human(ino.size)))
                        fs.copy(ino, _Collector())
                        print("    %s" % ("complete" if not fs.damaged(ino) else "has unreadable parts"))
            ranks = [0] * (len(PRIORITY_EXTS) + 1)
            sizes = [0] * (len(PRIORITY_EXTS) + 1)
            if not db:
                print("  The index with the real names didn't survive, so each file's type is read from its first "
                      "bytes (one small read per file).")
                types = rescue_sniff(fs, tree, files)
            for no, ino in files.items():
                r = priority_rank("x." + types[no]) if not db else priority_rank(tree.name.get(no, (0, ""))[1])
                ranks[r] += 1
                sizes[r] += ino.size
            for lab, k, sz in zip(("photos", "videos", "documents", "other or unknown"), ranks, sizes):
                print("  %-18s %7d files  %s" % (lab, k, human(sz)))
            print("\nNext: python meetchi.py rescue %s %s --step files --out FOLDER" % (a.drive or "DRIVE", a.image))
            return
        if not a.out:
            sys.exit("--out FOLDER is needed for the files step")
        exts = set(x.strip().lower().lstrip(".") for x in a.types.split(",")) if a.types else None
        a.list_only = getattr(a, "list_only", False)
        a.contains = None
        a.priority = True
        a.resume = True
        os.makedirs(long_path(a.out), exist_ok=True)
        ofs = _OldFS(fs, tree)
        if db and filesdir:
            recover_mch(cs, ofs, db, filesdir, a.out, a, exts)
        else:
            types = rescue_sniff(fs, tree, files)
            rescue_save_by_type(cs, fs, tree, files, types, a.out, a, exts)
    except KeyboardInterrupt:
        RUN["stopped"] = True
        print("\nStopped. Everything read so far is kept; run the same command to carry on.")
    finally:
        print(cs.summary())
        cs.close()


# ---- BitLocker

BDE_METHODS = {0x8000: ("AES-CBC 128 + diffuser", 16), 0x8001: ("AES-CBC 256 + diffuser", 32),
               0x8002: ("AES-CBC 128", 16), 0x8003: ("AES-CBC 256", 32),
               0x8004: ("XTS-AES 128", 32), 0x8005: ("XTS-AES 256", 64)}


def bde_entries(data, start=0, end=None):
    """BitLocker metadata entries: [(entry type, value type, value bytes)]."""
    end = len(data) if end is None else end
    out = []
    p = start
    while p + 8 <= end:
        size = u16(data, p)
        if size < 8 or p + size > end:
            break
        out.append((u16(data, p + 2), u16(data, p + 4), data[p + 8:p + size]))
        p += size
    return out


def bde_recovery_key(text):
    """The 16-byte key inside a 48-digit recovery password, or None if it isn't one."""
    digits = re.sub(r"[^0-9]", "", text)
    if len(digits) != 48:
        return None
    out = b""
    for i in range(8):
        v = int(digits[6 * i:6 * i + 6])
        if v % 11 or v // 11 > 0xFFFF:
            return None
        out += (v // 11).to_bytes(2, "little")
    return out


def bde_stretch(first_hash, salt):
    """BitLocker's key stretching: one million rounds of SHA-256 (takes a few seconds)."""
    import hashlib
    last = bytes(32)
    tail = first_hash + salt
    sha = hashlib.sha256
    for i in range(0x100000):
        last = sha(last + tail + i.to_bytes(8, "little")).digest()
        if not i & 0xFFFF:
            check_stop()
    return last


def bde_ccm_decrypt(key, value):
    """AES-CCM encrypted key value: nonce (12), MAC (16), data. Returns the plain data or None."""
    if len(value) < 28 + 8:
        return None
    nonce = value[:12]
    plain = aes_ctr(key, b"\x02" + nonce + b"\x00\x00\x00", value[12:])
    data = plain[16:]
    if len(data) < 8 or u16(data, 0) != len(data) or u16(data, 4) != 1:
        return None
    return data


def bde_diffuser_decrypt(sector):
    """The Elephant diffuser used by Windows Vista and 7 (AES-CBC + diffuser methods)."""
    import array
    d = array.array("I")
    d.frombytes(sector)
    if sys.byteorder == "big":
        d.byteswap()
    n = len(d)
    rot = lambda x, r: ((x << r) | (x >> (32 - r))) & 0xFFFFFFFF if r else x
    for _ in range(3):                                    # diffuser B
        for i in range(n):
            d[i] = (d[i] + (d[(i + 2) % n] ^ rot(d[(i + 5) % n], (0, 10, 0, 25)[i % 4]))) & 0xFFFFFFFF
    for _ in range(5):                                    # diffuser A
        for i in range(n):
            d[i] = (d[i] + (d[(i - 2) % n] ^ rot(d[(i - 5) % n], (9, 0, 13, 0)[i % 4]))) & 0xFFFFFFFF
    if sys.byteorder == "big":
        d.byteswap()
    return d.tobytes()


class BitLocker:
    """A BitLocker (Windows 7 and later) volume: unlocks it and decrypts sectors."""

    def __init__(self, src, start, size):
        self.src, self.start, self.size = src, start, size
        hdr = src.read(start, 512)
        if hdr[3:11] != b"-FVE-FS-":
            raise ValueError("not a BitLocker volume")
        self.sector = u16(hdr, 11) or 512
        self.meta = None
        for o in (u64(hdr, 0xB0), u64(hdr, 0xB8), u64(hdr, 0xC0)):
            b = src.read(start + o, 65536) if o else b""
            if b[:8] == b"-FVE-FS-" and u16(b, 10) == 2:
                self.meta = b
                break
        if self.meta is None:
            raise ValueError("BitLocker metadata not found (only Windows 7 and later drives are supported)")
        m = self.meta
        self.enc_size = u64(m, 16)
        self.header_sectors = u32(m, 28)
        self.meta_offsets = [u64(m, 32), u64(m, 40), u64(m, 48)]
        self.header_backup = u64(m, 56)
        msize = u32(m, 64)
        self.method = u32(m, 100) & 0xFFFF
        self.entries = bde_entries(m, 112, min(64 + msize, len(m)))
        self.description = ""
        for et, vt, val in self.entries:
            if et == 7 and vt == 2:
                self.description = val.decode("utf-16-le", "replace").rstrip("\0")
        self.fvek = None

    def protectors(self):
        out = []
        for et, vt, val in self.entries:
            if et == 2 and vt == 8 and len(val) >= 28:
                out.append((u16(val, 26), bde_entries(val, 28)))
        return out

    def describe_protectors(self):
        names = {0x0000: "none (BitLocker is suspended)", 0x0100: "TPM chip", 0x0200: "startup key file",
                 0x0500: "TPM and PIN", 0x0800: "recovery key", 0x2000: "password"}
        return [names.get(p, "type 0x%04x" % p) for p, _e in self.protectors()]

    def _unlock_vmk(self, secret):
        """Volume master key from a recovery key or password (or none at all when BitLocker is suspended)."""
        import hashlib
        rk = bde_recovery_key(secret) if secret else None
        for ptype, props in self.protectors():
            if ptype == 0x0000:                           # suspended: the key is stored in the clear
                clear = next((v for et, vt, v in props if vt == 1), None)
                enc = next((v for et, vt, v in props if vt == 5), None)
                if clear and enc:
                    d = bde_ccm_decrypt(clear[4:], enc)
                    if d:
                        return d[12:44]
            if ptype not in (0x0800, 0x2000) or not secret:
                continue
            stretch = next((v for et, vt, v in props if vt == 3), None)
            enc = next((v for et, vt, v in props if vt == 5), None)
            if not stretch or not enc:
                continue
            salt = stretch[4:20]
            if ptype == 0x0800:
                if rk is None:
                    continue
                first = hashlib.sha256(rk).digest()
            else:
                first = hashlib.sha256(hashlib.sha256(secret.encode("utf-16-le")).digest()).digest()
            key = bde_stretch(first, salt)
            d = bde_ccm_decrypt(key, enc)
            if d:
                return d[12:44]
        return None

    def unlock(self, secret):
        vmk = self._unlock_vmk(secret)
        if vmk is None:
            return False
        for et, vt, val in self.entries:
            if et == 3 and vt == 5:
                d = bde_ccm_decrypt(vmk, val)
                if d:
                    self.method = u16(d, 8) or self.method
                    keylen = BDE_METHODS.get(self.method, ("", 16))[1]
                    k = d[12:]
                    self.fvek = k[:keylen]
                    self.tweak = k[32:32 + keylen] if self.method in (0x8000, 0x8001) else None
                    return True
        return False

    def decrypt_sector(self, data, off):
        """Decrypt one sector that is stored at byte offset `off` of the volume."""
        m = self.method
        if m in (0x8004, 0x8005):
            return aes_xts_decrypt(self.fvek, (off // self.sector).to_bytes(16, "little"), data)
        iv = aes_ecb_encrypt(self.fvek, off.to_bytes(16, "little"))
        plain = aes_cbc_decrypt(self.fvek, iv, data)
        if m in (0x8000, 0x8001):
            plain = bde_diffuser_decrypt(plain)
            sk = aes_ecb_encrypt(self.tweak, off.to_bytes(16, "little")) + \
                aes_ecb_encrypt(self.tweak, off.to_bytes(15, "little") + b"\x80")
            plain = _xor(plain, (sk * (len(plain) // 32 + 1))[:len(plain)])
        return plain


class BitLockerSource(MappedSource):
    """The decrypted contents of an unlocked BitLocker volume, readable like a drive."""

    def __init__(self, bl):
        MappedSource.__init__(self, bl.size, "BitLocker (%s)" % BDE_METHODS.get(bl.method, ("?",))[0])
        self.bl = bl
        self.members = [bl.src]
        self.sector = bl.sector

    def _sector(self, off):
        bl = self.bl
        ss = bl.sector
        for mo in bl.meta_offsets:                        # the metadata blocks read as zeros
            if mo and mo <= off < mo + 65536:
                return bytes(ss)
        where = off
        if off < bl.header_sectors * ss:                  # the real boot sectors are kept elsewhere
            where = bl.header_backup + off
        raw = bl.src.read(bl.start + where, ss)
        if where >= bl.enc_size and bl.enc_size:
            return raw                                    # beyond the encrypted part (still encrypting)
        if len(raw) < ss:
            raw += bytes(ss - len(raw))
        return bl.decrypt_sector(raw, where)

    def pieces(self, off, n):
        ss = self.bl.sector
        a = off - off % ss
        out = []
        p = a
        while p < off + n:
            out.append(self._sector(p))
            p += ss
        data = b"".join(out)[off - a:off - a + n]
        return [(lambda o, k, d=data: d, 0, n)]


# ---- lost partitions

LOST_PATTERN = re.compile(
    rb"NTFS    |EXFAT   |FAT32   |FAT1[26]   |NXSB|H\+\x00\x04|HX\x00\x05|_BHRfS_M|XFSB|"
    rb"\x53\xef[\x00-\x07]\x00[\x01-\x03]\x00|\xfc\x4e\x2b\xa9\x01\x00\x00\x00|LABELONE")


def _lost_candidates(src, tok, p, cache):
    """(file system, start, size, boot) for a signature found at byte p, or None."""
    def rd(off, n):
        return src.read(off, n)
    if tok == b"NTFS    ":
        off = p - 3
        if off % 512:
            return None
        bs = rd(off, 512)
        if not (ntfs_boot_ok(bs) and bs[510:512] == b"\x55\xaa"):
            return None
        bps, tot = u16(bs, 11), u64(bs, 0x28)
        spc = bs[13] if bs[13] <= 128 else 1 << (256 - bs[13])
        cl = bps * spc
        for start in (off, off - tot * bps):
            if start >= 0 and (rd(start + u64(bs, 0x30) * cl, 4) == b"FILE" or
                               rd(start + u64(bs, 0x38) * cl, 4) == b"FILE"):
                return "NTFS", start, (tot + 1) * bps, off
        return None
    if tok in (b"EXFAT   ", b"FAT32   ", b"FAT12   ", b"FAT16   "):
        off = p - (3 if tok == b"EXFAT   " else 82 if tok == b"FAT32   " else 54)
        if off % 512 or off < 0:
            return None
        bps = u16(rd(off, 512), 11) or 512
        back = 12 if tok == b"EXFAT   " else u16(rd(off, 512), 50) if tok == b"FAT32   " else 0
        if back and off - back * bps >= 0 and rd(off - back * bps, 512)[3:11] == rd(off, 512)[3:11] and \
                rd(off - back * bps, 90)[11:90] == rd(off, 90)[11:90]:
            off -= back * bps                       # this was the backup boot sector
        try:
            fs = open_fat_like(src, off)
        except (ValueError, IndexError, ZeroDivisionError):
            return None
        return fs.kind, off, fs.vol_size, off
    if tok == b"NXSB":
        off = p - 32
        if off % 512:
            return None
        b = rd(off, 4096)
        bs = u32(b, 36)
        if u64(b, 8) != 1 or bs not in (4096, 8192, 16384, 32768, 65536) or not fletcher64_ok(rd(off, bs)):
            return None
        base, count = u64(b, 112), u32(b, 104)
        starts = [off] + ([off - (base + i) * bs for i in range(count)] if not base >> 63 and count < 1 << 12 else [])
        for s in starts:
            if s < 0 or s in cache:
                continue
            cache.add(s)
            try:
                c = APFS(src, s)
                if c.volumes():
                    return "APFS", s, c.vol_size, s
            except ValueError:
                continue
        return None
    if tok in (b"H+\x00\x04", b"HX\x00\x05"):
        if p % 512:
            return None
        h = rd(p, 512)
        bsz, total = be32(h, 40), be32(h, 44)
        if bsz < 512 or bsz & (bsz - 1) or not total:
            return None
        for s in (p - 1024, p + 1024 - total * bsz):
            if s < 0:
                continue
            try:
                fs = HFSPlus(src, s, total * bsz)
                recs, live = fs.catalog(deep=False)
                if live:
                    return fs.kind, s, total * bsz, s
            except (ValueError, IndexError):
                continue
        return None
    if tok == b"_BHRfS_M":
        sb = p - 0x40
        s = sb - u64(rd(sb, 64), 0x30)
        if s < 0 or s % 512:
            return None
        try:
            fs = Btrfs(src, s)
            if fs.roots():
                return "Btrfs", s, fs.vol_size, s
        except (ValueError, IndexError):
            pass
        return None
    if tok == b"XFSB":
        if p % 512:
            return None
        sb = rd(p, 512)
        bs, agblocks, sect = be32(sb, 4), be32(sb, 84), be16(sb, 102) or 512
        agf = rd(p + sect, 16)
        seq = be32(agf, 8) if agf[:4] == b"XAGF" else 0
        s = p - seq * agblocks * bs
        try:
            fs = XFS(src, s)
            root = fs.inode(fs.rootino)
            if root is not None and fs.listdir(root) is not None:
                return "XFS", s, fs.vol_size, s
        except (ValueError, IndexError):
            pass
        return None
    if tok.startswith(b"\x53\xef"):
        base = p - 56
        if base % 512:
            return None
        sb = rd(base, 1024)
        log = u32(sb, 24)
        if log > 6:
            return None
        bs = 1024 << log
        bpg, first, grp = u32(sb, 32), u32(sb, 20), u16(sb, 90)
        if bpg != 8 * bs or first not in (0, 1):
            return None
        s = base - (1024 if grp == 0 else (first + grp * bpg) * bs)
        if s < 0:
            return None
        try:
            fs = Ext4(src, s, base - s)
            root = fs.inode(2)
            if root is not None and fs.listdir(root):
                return "ext2/3/4", s, fs.vol_size, s
        except (ValueError, IndexError, KeyError, AttributeError):
            pass
        return None
    if tok.startswith(b"\xfc\x4e\x2b\xa9"):
        b = rd(p, 512)
        s = p - u64(b, 144) * 512
        if s < 0 or u64(b, 144) > 16:                        # v1.1 and v1.2 superblocks only
            return None
        size = (u64(b, 128) + u64(b, 136)) * 512
        if md_superblock(src, s, size):
            return "RAID member", s, size, s
        return None
    if tok == b"LABELONE":
        b = rd(p, 512)
        s = p - u64(b, 8) * 512
        if s >= 0 and u64(b, 8) < 4 and lvm_label(src, s):
            return "LVM", s, 0, s
    return None


def find_lost_volumes(src, known=()):
    """Search the whole drive for file systems that no partition table points to any more:
    deleted or overwritten partitions, and the old file system of a reformatted drive."""
    known = set(known)
    found = {}
    cache = set()
    blk = 32 * MiB
    prog = Progress("Searching for lost partitions", src.size)
    pos = 0
    while pos < src.size:
        check_stop()
        buf = src.read(pos, blk + 128)
        for m in LOST_PATTERN.finditer(buf):
            if m.start() >= blk:
                break
            try:
                r = _lost_candidates(src, m.group(0), pos + m.start(), cache)
            except Exception:
                r = None
            if r is None:
                continue
            fs, start, size, boot = r
            if (start, fs) in known or (start, fs) in found:
                continue
            found[(start, fs)] = {"start": start, "size": size, "type": "Lost partition", "fs": fs, "boot": boot}
        pos += blk
        prog.show(min(pos, src.size), "%d found" % len(found))
    prog.show(src.size, "%d found" % len(found), force=True)
    prog.done()
    # a volume found inside another found volume of the same kind is usually its own backup copy
    out = []
    for v in sorted(found.values(), key=lambda x: x["start"]):
        out.append(v)
    return out


# ---- putting the layers together

def discover_volumes(sources, quiet=False, lost=False, unlock=None):
    """Partitions of every disk given, with RAID arrays assembled and LVM volumes opened.
    Each entry: {"src", "start", "size", "type", "fs", "boot", "extra"}."""
    say = (lambda *x: None) if quiet else print
    vols = []
    members = {}
    lvm_pvs = []
    for s in sources:
        ps = find_partitions(s)
        if lost:
            extra = find_lost_volumes(s, [(p["start"], p["fs"]) for p in ps if p["fs"] != "unknown"])
            for x in extra:
                say("Lost partition found at offset %d: %s, %s" % (x["start"], x["fs"], human(x["size"] or 0)))
            ps += extra
        if not ps:
            ps = [{"start": 0, "size": s.size, "type": "Whole disk", "fs": "unknown", "boot": 0}]
        for p in ps:
            p["src"] = s
            if p["fs"] == "BitLocker":
                try:
                    bl = BitLocker(s, p["start"], p["size"])
                except ValueError as e:
                    say("BitLocker volume at %d: %s" % (p["start"], e))
                    vols.append(p)
                    continue
                say("BitLocker volume at offset %d (%s), unlocks with: %s" % (
                    p["start"], human(p["size"]), ", ".join(bl.describe_protectors()) or "unknown"))
                ok = bl.unlock(None)                   # suspended BitLocker needs no key
                if not ok and unlock is not None:
                    secret = unlock()
                    if secret:
                        say("  checking the key (this takes a few seconds)...")
                        ok = bl.unlock(secret)
                        if not ok:
                            say("  That recovery key or password doesn't unlock this drive.")
                if ok:
                    dec = BitLockerSource(bl)
                    fs, boot = detect_fs(dec, 0, dec.size)
                    say("  unlocked (%s), contains %s" % (BDE_METHODS.get(bl.method, ("?",))[0], fs))
                    vols.append({"src": dec, "start": 0, "size": dec.size, "type": dec.label, "fs": fs,
                                 "boot": boot})
                else:
                    RUN["result"]["bitlocker_locked"] = RUN["result"].get("bitlocker_locked", 0) + 1
                    vols.append(p)
                continue
            md = md_superblock(s, p["start"], p["size"])
            if md and md["role"] < 0xFFFE:
                p["fs"] = "RAID member"
                members.setdefault(md["uuid"], []).append((md, s, p))
                continue
            lv = lvm_label(s, p["start"]) if p["fs"] in ("unknown", "LVM") else None
            if lv:
                p["fs"] = "LVM"
                lvm_pvs.append((SubSource(s, p["start"], p["size"], p["type"]), lv[0], lv[1]))
                continue
            if p["fs"] != "unknown" or len(ps) > 1 or p["type"] != "Whole disk":
                vols.append(p)
    arrays = []
    for uuid, lst in members.items():
        best = {}
        for md, s, p in lst:
            if md["role"] not in best or md["events"] > best[md["role"]][0]["events"]:
                best[md["role"]] = (md, s, p)
        info = max(best.values(), key=lambda x: x[0]["events"])[0]
        subs = {}
        for role, (md, s, p) in best.items():
            if md["version"] == "0.90":
                size = md["data_size"] or p["size"]
            else:
                size = md["data_size"] or (p["start"] + p["size"] - md["data_offset"])
            subs[role] = SubSource(s, md["data_offset"], size, p["type"])
        try:
            arr = MdArray(info, subs)
        except ValueError as e:
            say("RAID array: %s" % e)
            continue
        miss = len(arr.missing)
        say("%s: %d of %d disks present%s" % (arr.label, len(subs), arr.n if arr.level != 0xFFFFFFFF else len(subs),
                                              "" if arr.usable() else " (too many missing: files will have gaps)"))
        if miss and arr.usable() and arr.level in (4, 5, 6):
            say("  the missing disk's data is rebuilt from parity")
        arrays.append(arr)
    big = max((a_.size for a_ in arrays), default=0)
    for arr in arrays:
        if arr.info["version"] == "0.90" and arr.level == 1 and arr.size < 20 << 30 and big > 4 * arr.size:
            say("Skipping %s (%s): the NAS operating system, not your files" % (arr.label, human(arr.size)))
            continue
        lv = lvm_label(arr, 0)
        if lv:
            lvm_pvs.append((arr, lv[0], lv[1]))
            continue
        fs, boot = detect_fs(arr, 0, arr.size)
        vols.append({"src": arr, "start": 0, "size": arr.size, "type": arr.label, "fs": fs, "boot": boot})
    if lvm_pvs:
        for lv, msg in lvm_volumes(lvm_pvs):
            if msg:
                say(msg)
            if lv is None:
                continue
            fs, boot = detect_fs(lv, 0, lv.size)
            vols.append({"src": lv, "start": 0, "size": lv.size, "type": lv.label, "fs": fs, "boot": boot})
    # one entry per multi-disk Btrfs or ZFS pool
    seen_fsid = {}
    out = []
    for v in vols:
        if v["fs"] == "ZFS":
            nv = zfs_label(v["src"], v["start"]) or {}
            key = ("zfs", nv.get("pool_guid"))
            if key in seen_fsid:
                seen_fsid[key]["extra"].append((v["src"], v["start"]))
                continue
            v["extra"] = []
            seen_fsid[key] = v
        if v["fs"] == "Btrfs":
            fsid = v["src"].read(v["start"] + 0x10020, 16)
            if fsid in seen_fsid:
                seen_fsid[fsid]["extra"].append((v["src"], v["start"]))
                continue
            v["extra"] = []
            seen_fsid[fsid] = v
        out.append(v)
    return out


EXT_GROUPS = {
    "photos": "jpg,jpeg,png,gif,bmp,heic,heif,tif,tiff,webp,dng,cr2,cr3,nef,arw,orf,rw2,raf,srw,pef,psd",
    "videos": "mp4,mov,avi,mkv,m4v,3gp,wmv,mts,m2ts,mpg,mpeg,webm,flv,vob",
    "music": "mp3,m4a,wav,flac,aac,ogg,wma,aiff,opus",
    "documents": "pdf,doc,docx,xls,xlsx,ppt,pptx,txt,rtf,odt,ods,odp,csv,pages,numbers,key,md,epub",
    "archives": "zip,rar,7z,tar,gz,bz2,xz,iso",
    "email": "pst,ost,eml,msg,mbox",
}


def selected(key):
    sel = RUN["select"]
    return sel is None or key in sel


def parse_exts(text):
    """'photos,pdf' -> set of extensions. Groups: photos, videos, music, documents, archives, email."""
    if not text:
        return None
    out = set()
    for e in text.split(","):
        e = e.strip().lower().lstrip(".")
        out.update(EXT_GROUPS[e].split(",") if e in EXT_GROUPS else [e])
    return out


def _parse_date_filter(s, end=False):
    """Parse YYYY-MM-DD or YYYY-MM-DD HH:MM into a Unix timestamp, or raise SystemExit.
    With end=True, a date without a time means the end of that day."""
    if not s:
        return None
    try:
        return time.mktime(time.strptime(s.strip(), "%Y-%m-%d %H:%M"))
    except (ValueError, OverflowError):
        pass
    try:
        t = time.strptime(s.strip(), "%Y-%m-%d")
        if end:
            return time.mktime((t.tm_year, t.tm_mon, t.tm_mday + 1, 0, 0, 0, 0, 0, -1)) - 0.001
        return time.mktime(t)
    except (ValueError, OverflowError):
        sys.exit("Invalid date '%s'. Use YYYY-MM-DD or 'YYYY-MM-DD HH:MM'." % s)


def _match_exclude(path, patterns):
    """True if the path, or the name of the file or any folder in it, matches any fnmatch pattern in patterns."""
    if not patterns:
        return False
    import fnmatch
    full = path.lower()
    names = full.split("/") + [full]
    for pat in patterns:
        p = pat.strip().lower().rstrip("/")
        if p and any(fnmatch.fnmatchcase(n, p) for n in names):
            return True
    return False


class RecoverFilter:
    """The size, date and exclude options of 'recover', shared by every file system."""

    def __init__(self, a):
        self.min_size = getattr(a, "min_size", 0) or 0
        self.max_size = getattr(a, "max_size", 0) or 0
        self.after = _parse_date_filter(getattr(a, "after", None))
        self.before = _parse_date_filter(getattr(a, "before", None), end=True)
        self.exclude = [p for p in (getattr(a, "exclude", None) or "").split(",") if p.strip()]

    def path_ok(self, path):
        return not _match_exclude(path, self.exclude)

    def info_ok(self, size, mtime):
        """mtime is a Unix time. A file with no known date is left out when a date option is used."""
        size = size or 0
        if size < self.min_size or (self.max_size and size > self.max_size):
            return False
        if self.after is None and self.before is None:
            return True
        if not mtime:
            return False
        return (self.after is None or mtime >= self.after) and (self.before is None or mtime <= self.before)

    def ok(self, path, size, mtime):
        return self.info_ok(size, mtime) and self.path_ok(path)


def cmd_recover(a):
    RecoverFilter(a)                                # stop on an invalid date before touching the drive
    if not a.list_only and not getattr(a, "allow_same_disk", False):
        _check_same_disk([a.image] + (getattr(a, "also", None) or []), a.outdir)
    top_src = open_source(a.image, a.map)
    src = top_src
    alsos = [open_source(p) for p in (getattr(a, "also", None) or [])]
    try:
        _cmd_recover_body(a, top_src, alsos)
    finally:
        top_src.close()
        for al in alsos:
            al.close()


def _cmd_recover_body(a, top, alsos):
    src = top
    os.makedirs(long_path(a.outdir), exist_ok=True)
    RUN["outputs"].append(a.outdir)
    if getattr(a, "select", None):
        with open(a.select, encoding="utf-8") as f:
            RUN["select"] = {line.rstrip("\n") for line in f if line.strip()}
    if a.offset is not None:
        bs = src.read(a.boot_at if a.boot_at is not None else a.offset, 512)
        found = detect_fs(src, a.offset, 0)[0]
        kind = ("NTFS" if ntfs_boot_ok(bs) else "exFAT" if bs[3:11] == b"EXFAT   "
                else found if found.startswith("FAT") or found in ("APFS", "HFS+", "HFSX") else "ext4")
        vols = [{"start": a.offset, "boot": a.boot_at if a.boot_at is not None else a.offset, "fs": kind}]
    else:
        secret_cache = []

        def unlock():
            if not secret_cache:
                secret_cache.append(getattr(a, "recovery_key", None) or get_secret(a, "BitLocker recovery key or password"))
            return secret_cache[0]
        parts = discover_volumes([src] + alsos, lost=getattr(a, "search_lost", False), unlock=unlock)
        vols = []
        ext_parts = []
        for p in parts:
            if p["fs"].startswith("NTFS"):
                vols.append(p)
            elif p["fs"].startswith("ext"):
                ext_parts.append(p)
            elif p["fs"].startswith(("FAT", "exFAT")) or p["fs"] in ("APFS", "HFS+", "HFSX", "Btrfs", "XFS", "ZFS"):
                vols.append(p)
            elif p["fs"] in ENCRYPTED_HELP:
                print("Partition at %d (%s): %s" % (p["start"], human(p["size"]), ENCRYPTED_HELP[p["fs"]]))
            else:
                print("Skipping partition at %d (%s, %s). Use 'carve' if it held your files."
                      % (p["start"], p["fs"], human(p["size"])))
        # On a WD My Cloud Home only the partition with the restsdk folder holds user data
        mch = []
        for p in ext_parts:
            try:
                if is_mch(Ext4(p.get("src", src), p["start"])):
                    mch.append(p)
            except ValueError:
                pass
        if mch:
            print("WD My Cloud Home / SanDisk ibi disk detected (%d system partitions skipped)." % (len(ext_parts) - len(mch)))
            ext_parts = mch
        vols += ext_parts
        if not vols and RUN["result"].get("bitlocker_locked"):
            print("The drive is locked with BitLocker. Give its 48-digit recovery key (or BitLocker password) to "
                  "unlock it: from your Microsoft account (aka.ms/myrecoverykey), a printout, or a saved file.")
            sys.exit(5)
        if not vols and not getattr(a, "search_lost", False):
            print("No readable partition found. Searching the whole drive for lost partitions...")
            for v in discover_volumes([src] + alsos, lost=True):
                if v.get("type") == "Lost partition" or v.get("src") is not src:
                    if v["fs"].startswith(("NTFS", "ext", "FAT", "exFAT")) or v["fs"] in (
                            "APFS", "HFS+", "HFSX", "Btrfs", "XFS", "ZFS"):
                        vols.append(v)
        if not vols:
            print("No readable NTFS, FAT, exFAT, ext4, APFS, HFS+, Btrfs, XFS or ZFS volume found. Use 'carve' (deep scan) to find files by content.")
            sys.exit(3)
    exts = parse_exts(a.ext)
    grand = {"files": 0, "bytes": 0, "failed": 0}
    vn = 0
    for v in vols:
        src = v.get("src", top)
        if v.get("type") and not v["type"].startswith(("No partition", "Whole disk", "Lost")) and src is not top:
            print("\n[%s]" % v["type"])
        if v.get("type") == "Lost partition":
            print("\n[Lost %s partition at offset %d]" % (v["fs"], v["start"]))
        if v.get("fs") in ("APFS", "HFS+", "HFSX", "Btrfs", "XFS", "ZFS"):
            fn = {"APFS": recover_apfs, "Btrfs": recover_btrfs, "XFS": recover_xfs,
                  "ZFS": recover_zfs}.get(v["fs"], recover_hfs)
            if v["fs"] in ("Btrfs", "XFS", "ZFS"):
                vn, svs = fn(src, v["start"], a.outdir, vn, a, exts, v.get("size"), v.get("extra", ()))
            else:
                vn, svs = fn(src, v["start"], a.outdir, vn, a, exts, v.get("size"))
            for sv in svs:
                grand["files"] += sv.files
                grand["bytes"] += sv.bytes
                grand["failed"] += sv.failed
            continue
        vn += 1
        vi = vn
        print("\nVolume %d at offset %d" % (vi, v["start"]))
        if v.get("fs", "").startswith(("FAT", "exFAT")):
            try:
                ffs = open_fat_like(src, v["start"])
            except ValueError as e:
                print("  cannot open: %s" % e)
                continue
            print("  %s, cluster %d bytes, volume %s" % (ffs.kind, ffs.cs, human(ffs.vol_size)))
            sv = recover_fat(src, ffs, a.outdir, vi, a, exts)
            grand["files"] += sv.files
            grand["bytes"] += sv.bytes
            grand["failed"] += sv.failed
            continue
        if v.get("fs", "").startswith("ext"):
            try:
                efs = Ext4(src, v["start"])
            except ValueError as e:
                print("  cannot open: %s" % e)
                continue
            print("  ext4, block %d bytes, volume %s%s" % (efs.bs, human(efs.vol_size),
                                                         (", label '%s'" % efs.label) if efs.label else ""))
            if efs.used_backup:
                print("  main superblock damaged or overwritten; using a backup copy")
            sv = recover_ext(src, efs, a.outdir, vi, a, exts)
            grand["files"] += sv.files
            grand["bytes"] += sv.bytes
            grand["failed"] += sv.failed
            continue
        try:
            fs = NTFS(src, v["start"], v.get("boot"))
        except ValueError as e:
            print("  cannot open: %s" % e)
            continue
        print("  cluster %d bytes, volume %s, MFT %s" % (fs.cs, human(fs.vol_size), human(fs.mft_size)))
        fs.scan()
        root = os.path.join(a.outdir, "Volume%d" % vi)
        report_path = os.path.join(a.outdir, "Volume%d_report.csv" % vi)
        chosen = []
        n_live = n_del = 0
        flt = RecoverFilter(a)
        for r, comps, name, deleted, orphan in fs.files(a.include_system):
            if deleted:
                n_del += 1
            else:
                n_live += 1
            if a.deleted_only and not deleted:
                continue
            if a.existing_only and deleted:
                continue
            if exts is not None and os.path.splitext(name)[1].lower().lstrip(".") not in exts:
                continue
            if r.size > fs.vol_size:
                continue
            full = "/".join(comps + [name])
            if a.contains and a.contains.lower() not in full.lower():
                continue
            if not flt.ok(full, r.size, r.mtime or r.best_name()[4]):
                continue
            if not selected(("Deleted/" if deleted else "Existing/") + full):
                continue
            chosen.append((r, comps, name, deleted))
        print("  %d existing files, %d deleted files found; %d selected (%s)" % (
            n_live, n_del, len(chosen), human(sum(c[0].size for c in chosen))))
        used = set()
        prog = Progress("Recovering   ", sum(c[0].size for c in chosen) or 1)
        done_bytes = 0
        with open(long_path(report_path), "w", newline="", encoding="utf-8-sig") as rf:
            w = csv.writer(rf)
            w.writerow(["State", "Path", "Size", "Modified", "Condition", "Saved as", "MFT record"])
            for r, comps, name, deleted in chosen:
                state_dir = "Deleted" if deleted else "Existing"
                d = os.path.join(root, state_dir, *comps)
                out = os.path.join(d, name)
                key = out.lower()
                k = 1
                while key in used:
                    stem, ext = os.path.splitext(name)
                    out = os.path.join(d, "%s (recovered %d)%s" % (stem, k, ext))
                    key = out.lower()
                    k += 1
                used.add(key)
                cond = fs.condition(r, deleted)
                count_found(name)
                mt = r.mtime or (r.best_name()[4])
                saved = ""
                if not a.list_only:
                    if a.resume and os.path.isfile(long_path(out)) and os.path.getsize(long_path(out)) == r.size:
                        w.writerow([state_dir, "/".join(comps + [name]), r.size,
                                    time.strftime("%Y-%m-%d %H:%M", time.localtime(mt)) if mt else "",
                                    cond, "(from earlier run)", r.recno])
                        done_bytes += r.size
                        continue
                    try:
                        os.makedirs(long_path(d), exist_ok=True)
                        errs = src.read_errors
                        fs.extract(r, out)
                        if src.read_errors > errs:
                            cond = ("" if cond == "good" else cond + "; ") + \
                                "%d unreadable sectors while copying (zero filled)" % (src.read_errors - errs)
                        if mt:
                            try:
                                os.utime(long_path(out), (r.atime or mt, mt))
                            except (OSError, OverflowError, ValueError):
                                pass
                        saved = os.path.relpath(out, a.outdir)
                        grand["files"] += 1
                        grand["bytes"] += r.size
                    except Exception as e:
                        try:
                            if os.path.exists(long_path(out)):
                                os.remove(long_path(out))
                        except OSError:
                            pass
                        saved = "FAILED: %s" % e
                        grand["failed"] += 1
                w.writerow([state_dir, "/".join(comps + [name]), r.size,
                            time.strftime("%Y-%m-%d %H:%M", time.localtime(mt)) if mt else "",
                            cond, saved, r.recno])
                done_bytes += r.size
                prog.show(done_bytes, name[:40])
        prog.show(done_bytes, "", force=True)
        prog.done()
        print("  report: %s" % report_path)
    if a.list_only:
        print("\nList only: nothing copied. Open the report CSV, then rerun without --list-only (add filters if you like).")
    else:
        print("\nRecovered %d files (%s) into %s. Failed: %d." % (
            grand["files"], human(grand["bytes"]), a.outdir, grand["failed"]))
        if any(not v.get("fs", "NTFS").startswith("ext") for v in vols):
            print("Deleted files whose report says 'possibly overwritten' may be partly or wholly corrupt.")
        if getattr(a, "json", False) or getattr(a, "sha256", False):
            mp, sp = write_json_manifest(a.outdir, include_sha256=getattr(a, "sha256", False))
            print("Manifest: %s" % mp)
            if sp:
                print("SHA-256 : %s" % sp)
        if getattr(a, "verify", False):
            verify_directory(a.outdir, move_corrupt=getattr(a, "move_corrupt", False),
                             write_json=getattr(a, "json", False))


# --------------------------------------------------------------------------
# stage 4: signature carving
# --------------------------------------------------------------------------

class Lazy:
    """Random access window over the source starting at st, read in cached 1 MiB chunks."""
    CH = MiB

    def __init__(self, src, st, maxlen):
        self.src, self.st = src, st
        self.n = max(0, min(maxlen, src.size - st))
        self.cache = OrderedDict()

    def _chunk(self, i):
        c = self.cache.get(i)
        if c is None:
            c = self.src.read(self.st + i * self.CH, min(self.CH, self.n - i * self.CH))
            self.cache[i] = c
            if len(self.cache) > 16:
                self.cache.popitem(last=False)
        else:
            self.cache.move_to_end(i)
        return c

    def get(self, off, n):
        if off < 0 or n < 0 or off + n > self.n:
            return None
        out = bytearray()
        while n > 0:
            i, o = divmod(off, self.CH)
            c = self._chunk(i)[o:o + n]
            out += c
            off += len(c)
            n -= len(c)
            if not c:
                return None
        return bytes(out)

    def find(self, sub, off, end=None):
        end = self.n if end is None else min(end, self.n)
        L = len(sub)
        while off < end:
            ci = off // self.CH
            base = ci * self.CH
            data = self._chunk(ci)
            if base + self.CH < self.n and L > 1:
                data = data + self._chunk(ci + 1)[:L - 1]
            k = data.find(sub, off - base)
            if k != -1:
                return base + k if base + k < end else -1
            off = base + self.CH
        return -1


def carve_jpeg(z):
    h = z.get(0, 4)
    if not h or h[3] < 0xC0:
        return None
    j = 2
    saw_sos = False
    while True:
        b = z.get(j, 4)
        if not b or b[0] != 0xFF:
            return None
        m = b[1]
        if m == 0xFF:
            j += 1
            continue
        if m in (0xD8, 0x01) or 0xD0 <= m <= 0xD7:
            j += 2
            continue
        if m == 0xD9:
            return (j + 2, "jpg") if saw_sos else None
        L = be16(b, 2)
        if L < 2:
            return None
        j += 2 + L
        if m == 0xDA:
            saw_sos = True
            while True:
                k = z.find(b"\xff", j)
                if k < 0:
                    return None
                nb = z.get(k + 1, 1)
                if nb is None:
                    return None
                n = nb[0]
                if n == 0 or 0xD0 <= n <= 0xD7:
                    j = k + 2
                    continue
                if n == 0xFF:
                    j = k + 1
                    continue
                j = k
                break


def carve_png(z):
    j = 8
    while True:
        b = z.get(j, 8)
        if not b:
            return None
        L, t = be32(b, 0), b[4:8]
        if L > 0x7FFFFFFF or not t.isalpha():
            return None
        j += 12 + L
        if t == b"IEND":
            return j, "png"


def carve_gif(z):
    h = z.get(0, 13)
    if not h:
        return None
    j = 13
    if h[10] & 0x80:
        j += 3 * (2 << (h[10] & 7))

    def subblocks(j):
        while True:
            b = z.get(j, 1)
            if b is None:
                return None
            j += 1
            if b[0] == 0:
                return j
            j += b[0]

    frames = 0
    while True:
        b = z.get(j, 1)
        if b is None:
            return None
        if b[0] == 0x3B:
            return (j + 1, "gif") if frames else None
        if b[0] == 0x21:
            j = subblocks(j + 2)
        elif b[0] == 0x2C:
            d = z.get(j, 10)
            if d is None:
                return None
            j += 10
            if d[9] & 0x80:
                j += 3 * (2 << (d[9] & 7))
            j = subblocks(j + 1)
            frames += 1
        else:
            return None
        if j is None:
            return None


def carve_bmp(z):
    h = z.get(0, 30)
    if not h:
        return None
    size, res, doff, dib = u32(h, 2), u32(h, 6), u32(h, 10), u32(h, 14)
    if res != 0 or dib not in (12, 40, 52, 56, 108, 124) or not (54 <= doff < size) or size > 300 * MiB:
        return None
    w, planes, bpp = u32(h, 18), u16(h, 26), u16(h, 28)
    if planes != 1 or bpp not in (1, 4, 8, 16, 24, 32) or not 0 < w < 30000:
        return None
    return size, "bmp"


def carve_riff(z):
    h = z.get(0, 12)
    if not h:
        return None
    kind = {b"WAVE": "wav", b"AVI ": "avi", b"WEBP": "webp"}.get(h[8:12])
    if not kind:
        return None
    size = u32(h, 4) + 8
    return (size, kind) if size > 12 else None


ISO_TOP = {b"ftyp", b"moov", b"mdat", b"free", b"skip", b"wide", b"uuid", b"meta", b"pdin", b"moof",
           b"mfra", b"sidx", b"styp", b"emsg", b"prft", b"pnot", b"PICT", b"junk", b"iinf", b"idat"}


def carve_isobmff(z):
    h = z.get(0, 12)
    if not h or not 8 <= be32(h, 0) <= 512:
        return None
    brand = h[8:12]
    j, seen = 0, set()
    while j < z.n:
        b = z.get(j, 16)
        if b is None:
            break
        size, t = be32(b, 0), b[4:8]
        if t not in ISO_TOP:
            break
        if size == 1:
            size = be64(b, 8)
        elif size == 0:
            return None
        if size < 8:
            break
        seen.add(t)
        j += size
    if j > z.n:
        return None
    b = brand.strip().lower()
    if b in (b"heic", b"heix", b"mif1", b"msf1", b"hevc", b"heim"):
        ext = "heic"
    elif b == b"avif":
        ext = "avif"
    elif b == b"qt":
        ext = "mov"
    elif b == b"crx":
        ext = "cr3"
    elif b.startswith(b"m4a"):
        ext = "m4a"
    elif b.startswith(b"3g"):
        ext = "3gp"
    else:
        ext = "mp4"
    if ext in ("heic", "avif"):
        return (j, ext) if b"meta" in seen else None
    if b"mdat" in seen and b"moov" not in seen and ext in ("mp4", "mov", "3gp"):
        return j, ext, "no index: won't play until repaired (Repair a video)"
    return (j, ext) if b"moov" in seen and b"mdat" in seen else None


TIFF_TYPE_SIZE = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4,
                  16: 8, 17: 8, 18: 8}


def tiff_extent(get, limit):
    """(end of the file, make, has DNG tag) for a TIFF-based file (TIFF, DNG and most camera RAW)."""
    h = get(0, 16)
    if not h or len(h) < 8:
        return None
    if h[:2] == b"II":
        u16_, u32_ = u16, u32
    elif h[:2] == b"MM":
        u16_, u32_ = be16, be32
    else:
        return None
    end = 8
    make = b""
    dng = False
    data_blocks = 0
    pana = {}                                     # Panasonic RW2: raw data offset, sensor size
    todo = [u32_(h, 4)]
    seen = set()
    while todo and len(seen) < 64:
        off = todo.pop()
        if off in seen or not 8 <= off < limit:
            continue
        seen.add(off)
        cnt_b = get(off, 2)
        if not cnt_b or len(cnt_b) < 2:
            continue
        n = u16_(cnt_b, 0)
        if not 0 < n < 1000:
            continue
        ifd = get(off, 2 + 12 * n + 4)
        if not ifd or len(ifd) < 2 + 12 * n + 4:
            continue
        end = max(end, off + 2 + 12 * n + 4)
        offs, counts = {}, {}
        for i in range(n):
            e = 2 + 12 * i
            tag, typ, cnt = u16_(ifd, e), u16_(ifd, e + 2), u32_(ifd, e + 4)
            size = TIFF_TYPE_SIZE.get(typ, 1) * cnt
            if size > 4:
                vo = u32_(ifd, e + 8)
                if vo + size <= limit:
                    end = max(end, vo + size)
                vals_raw = get(vo, min(size, 4096)) if tag in (0x111, 0x117, 0x144, 0x145, 0x14A) else b""
            else:
                vo = None
                vals_raw = ifd[e + 8:e + 12]
            if tag in (0x111, 0x117, 0x144, 0x145, 0x14A, 0x201, 0x202, 0x8769, 0x8825, 0xA005):
                w = 2 if typ == 3 else 4
                rd = u16_ if w == 2 else u32_
                vals = [rd(vals_raw, w * k) for k in range(min(cnt, len(vals_raw) // w))]
                if tag in (0x111, 0x144, 0x201):
                    offs[tag] = vals
                elif tag in (0x117, 0x145, 0x202):
                    counts[tag] = vals
                else:
                    todo += vals
            if tag == 0x10F and vo is not None:
                make = get(vo, min(cnt, 64)) or b""
            elif tag == 0x10F:
                make = ifd[e + 8:e + 8 + cnt]
            if tag == 0xC612:
                dng = True
            if h[:4] == b"IIU\x00" and tag in (0x02, 0x03, 0x117, 0x118) and size <= 4:
                pana[tag] = u32_(ifd, e + 8) if typ == 4 else u16_(ifd, e + 8)
        for a_, b_ in ((0x111, 0x117), (0x144, 0x145), (0x201, 0x202)):
            for o, c in zip(offs.get(a_, []), counts.get(b_, [])):
                if o + c <= limit:
                    end = max(end, o + c)
                    data_blocks += 1
        nxt = u32_(ifd, 2 + 12 * n)
        if nxt:
            todo.append(nxt)
    if pana.get(0x118):                           # RW2 keeps its raw data at its own offset tag
        length = pana.get(0x117) or pana.get(0x02, 0) * pana.get(0x03, 0) * 2
        if length and pana[0x118] + length <= limit:
            end = max(end, pana[0x118] + length)
            data_blocks += 1
    if not data_blocks:
        return None
    return end, make, dng


def carve_tiff(z):
    h = z.get(0, 12)
    if not h:
        return None
    r = tiff_extent(z.get, z.n)
    if r is None:
        return None
    end, make, dng = r
    mk = make.split(b"\0")[0].strip().upper()
    if h[8:10] == b"CR":
        ext = "cr2"
    elif h[:4] in (b"IIRO", b"IIRS", b"MMOR"):
        ext = "orf"
    elif h[:4] == b"IIU\x00":
        ext = "rw2"
    elif dng:
        ext = "dng"
    elif mk.startswith(b"NIKON"):
        ext = "nef"
    elif mk.startswith(b"SONY"):
        ext = "arw"
    elif mk.startswith(b"PENTAX") or mk.startswith(b"RICOH"):
        ext = "pef"
    elif mk.startswith(b"SAMSUNG"):
        ext = "srw"
    elif mk.startswith(b"CANON"):
        ext = "cr2"
    else:
        ext = "tif"
    if end < 512:
        return None
    return end, ext


def carve_raf(z):
    h = z.get(0, 108)
    if not h or not h.startswith(b"FUJIFILMCCD-RAW"):
        return None
    end = 108
    for o in (84, 92, 100):
        a_, n = be32(h, o), be32(h, o + 4)
        if a_ and n and a_ + n <= z.n:
            end = max(end, a_ + n)
    return (end, "raf") if end > 4096 else None


def carve_pdf(z):
    def next_header(lo, hi):
        """Offset of another PDF starting on a sector boundary in [lo, hi), else -1."""
        k = lo
        while True:
            k = z.find(b"%PDF-", k, hi)
            if k < 0 or (z.st + k) % 512 == 0:
                return k
            k += 1

    j, last = 5, None
    while True:
        window = None if last is None else last + 4 * MiB
        k = z.find(b"%%EOF", j, window)
        h = next_header(j, k if k >= 0 else (window if window is not None else z.n))
        if h >= 0:                      # the next file begins before another %%EOF
            break
        if k < 0:
            break
        last = k + 5
        j = last
    if last is None:
        return None
    tail = z.get(last, 2) or b""
    if tail[:1] in (b"\r", b"\n"):
        last += 2 if tail == b"\r\n" else 1
    return last, "pdf"


def carve_zip(z):
    j = 4
    while True:
        k = z.find(b"PK\x05\x06", j)
        if k < 0:
            return None
        e = z.get(k, 22)
        if e is None:
            return None
        cd_size, cd_off, clen = u32(e, 12), u32(e, 16), u16(e, 20)
        if cd_off + cd_size == k or cd_off == 0xFFFFFFFF:
            end = k + 22 + clen
            names = z.get(cd_off, min(cd_size, 512 * 1024)) if cd_off != 0xFFFFFFFF else z.get(0, 4096)
            names = names or b""
            ext = "zip"
            if b"word/" in names:
                ext = "docx"
            elif b"xl/" in names:
                ext = "xlsx"
            elif b"ppt/" in names:
                ext = "pptx"
            elif b"AndroidManifest.xml" in names:
                ext = "apk"
            else:
                mt = z.get(30, 80) or b""
                if b"mimetypeapplication/epub" in mt:
                    ext = "epub"
                elif b"opendocument.text" in mt:
                    ext = "odt"
                elif b"opendocument.spreadsheet" in mt:
                    ext = "ods"
            return end, ext
        j = k + 4


def carve_ole(z):
    h = z.get(0, 512)
    if not h:
        return None
    shift = u16(h, 30)
    if shift not in (9, 12):
        return None
    ss = 1 << shift
    nfat, difat_start, ndifat = u32(h, 44), u32(h, 68), u32(h, 72)
    if nfat == 0 or nfat > 100000:
        return None
    fat_secs = [u32(h, 76 + 4 * i) for i in range(109)]
    s, guard = difat_start, 0
    while s < 0xFFFFFFFA and guard < ndifat + 1:
        d = z.get((s + 1) * ss, ss)
        if d is None:
            return None
        fat_secs += [u32(d, 4 * i) for i in range(ss // 4 - 1)]
        s = u32(d, ss - 4)
        guard += 1
    fat_secs = [x for x in fat_secs if x < 0xFFFFFFFA][:nfat]
    maxidx = 0
    per = ss // 4
    for fi, fsec in enumerate(fat_secs):
        d = z.get((fsec + 1) * ss, ss)
        if d is None:
            return None
        for i in range(per - 1, -1, -1):
            if u32(d, 4 * i) != 0xFFFFFFFF:
                maxidx = max(maxidx, fi * per + i)
                break
    size = (maxidx + 2) * ss
    ext = "ole"
    lim = min(size, 64 * MiB)
    for key, e in ((b"W\0o\0r\0d\0D\0o\0c\0u\0m\0e\0n\0t\0", "doc"),
                   (b"W\0o\0r\0k\0b\0o\0o\0k\0", "xls"), (b"B\0o\0o\0k\0\0\0", "xls"),
                   (b"P\0o\0w\0e\0r\0P\0o\0i\0n\0t\0 \0D\0o\0c\0", "ppt"),
                   (b"_\0_\0s\0u\0b\0s\0t\0g\0", "msg")):
        if z.find(key, 0, lim) >= 0:
            ext = e
            break
    return size, ext


def carve_sqlite(z):
    h = z.get(0, 100)
    if not h:
        return None
    ps = be16(h, 16)
    ps = 65536 if ps == 1 else ps
    pc = be32(h, 28)
    if ps < 512 or ps & (ps - 1) or pc == 0:
        return None
    return ps * pc, "sqlite"


def carve_7z(z):
    h = z.get(0, 32)
    if not h:
        return None
    total = 32 + u64(h, 12) + u64(h, 20)
    return (total, "7z") if total < 64 * (1 << 30) else None


_MP3_BR = {3: [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320],
           2: [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160]}
_MP3_SR = {3: [44100, 48000, 32000], 2: [22050, 24000, 16000], 0: [11025, 12000, 8000]}


def carve_mp3(z):
    h = z.get(0, 10)
    if not h or h[3] > 4 or any(x & 0x80 for x in h[6:10]):
        return None
    tag = (h[6] << 21) | (h[7] << 14) | (h[8] << 7) | h[9]
    j = 10 + tag + (10 if h[5] & 0x10 else 0)
    frames = 0
    while True:
        b = z.get(j, 4)
        if b is None:
            break
        if b[0] == 0 and frames == 0:       # padding after the tag
            k = j
            while k < j + 65536:
                c = z.get(k, 1)
                if c is None or c[0] != 0:
                    break
                k += 1
            if k == j:
                break
            j = k
            continue
        if b[0] != 0xFF or b[1] & 0xE0 != 0xE0:
            break
        ver, layer = (b[1] >> 3) & 3, (b[1] >> 1) & 3
        bri, sri, pad = b[2] >> 4, (b[2] >> 2) & 3, (b[2] >> 1) & 1
        if ver == 1 or layer != 1 or bri in (0, 15) or sri == 3:
            break
        br = _MP3_BR[3 if ver == 3 else 2][bri] * 1000
        sr = _MP3_SR[ver][sri]
        flen = (144 if ver == 3 else 72) * br // sr + pad
        j += flen
        frames += 1
    if frames < 10:
        return None
    if z.get(j, 3) == b"TAG":
        j += 128
    return j, "mp3"


# signature, offset of signature within file, type name, handler, max size
CARVERS = [
    (b"\xff\xd8\xff", 0, "jpg", carve_jpeg, 200 * MiB),
    (b"\x89PNG\r\n\x1a\n", 0, "png", carve_png, 500 * MiB),
    (b"GIF87a", 0, "gif", carve_gif, 100 * MiB),
    (b"GIF89a", 0, "gif", carve_gif, 100 * MiB),
    (b"BM", 0, "bmp", carve_bmp, 300 * MiB),
    (b"RIFF", 0, "riff", carve_riff, 4 << 30),
    (b"ftyp", 4, "mp4", carve_isobmff, 64 << 30),
    (b"%PDF-", 0, "pdf", carve_pdf, 1 << 30),
    (b"PK\x03\x04", 0, "zip", carve_zip, 4 << 30),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", 0, "ole", carve_ole, 1 << 30),
    (b"SQLite format 3\x00", 0, "sqlite", carve_sqlite, 4 << 30),
    (b"7z\xbc\xaf\x27\x1c", 0, "7z", carve_7z, 64 << 30),
    (b"ID3", 0, "mp3", carve_mp3, 200 * MiB),
    (b"II*\x00", 0, "tiff", carve_tiff, 500 * MiB),
    (b"MM\x00*", 0, "tiff", carve_tiff, 500 * MiB),
    (b"IIRO", 0, "tiff", carve_tiff, 500 * MiB),
    (b"IIRS", 0, "tiff", carve_tiff, 500 * MiB),
    (b"MMOR", 0, "tiff", carve_tiff, 500 * MiB),
    (b"IIU\x00", 0, "tiff", carve_tiff, 500 * MiB),
    (b"FUJIFILMCCD-RAW", 0, "raf", carve_raf, 500 * MiB),
]
TYPE_GROUPS = {"jpg": ["jpg"], "png": ["png"], "gif": ["gif"], "bmp": ["bmp"],
               "wav": ["riff"], "avi": ["riff"], "webp": ["riff"],
               "mp4": ["mp4"], "mov": ["mp4"], "heic": ["mp4"], "m4a": ["mp4"], "3gp": ["mp4"],
               "pdf": ["pdf"], "zip": ["zip"], "docx": ["zip"], "xlsx": ["zip"], "pptx": ["zip"],
               "doc": ["ole"], "xls": ["ole"], "ppt": ["ole"], "sqlite": ["sqlite"], "7z": ["7z"],
               "mp3": ["mp3"], "tif": ["tiff"], "tiff": ["tiff"], "raw": ["tiff", "raf", "mp4"],
               "dng": ["tiff"], "cr2": ["tiff"], "cr3": ["mp4"], "nef": ["tiff"], "arw": ["tiff"], "orf": ["tiff"],
               "rw2": ["tiff"], "pef": ["tiff"], "srw": ["tiff"], "raf": ["raf"]}


# --------------------------------------------------------------------------
# video repair: MP4/MOV files whose index (moov) is missing, e.g. a recording
# cut off by a flat battery, or a video carved from a damaged drive
# --------------------------------------------------------------------------

MP4_CONTAINERS = {b"moov", b"trak", b"mdia", b"minf", b"stbl", b"dinf", b"edts", b"udta"}


def mp4_children(data, start=0, end=None):
    """[(type, payload start, payload end, box start)] of the boxes in data[start:end]."""
    end = len(data) if end is None else end
    out = []
    p = start
    while p + 8 <= end:
        size, typ = be32(data, p), data[p + 4:p + 8]
        hdr = 8
        if size == 1:
            size, hdr = be64(data, p + 8), 16
        elif size == 0:
            size = end - p
        if size < hdr or p + size > end:
            break
        out.append((typ, p + hdr, p + size, p))
        p += size
    return out


def mp4_find(data, path, start=0, end=None):
    """Payload (start, end) of the first box along a path like [b"moov", b"mvhd"]."""
    for typ, s, e, _b in mp4_children(data, start, end):
        if typ == path[0]:
            return (s, e) if len(path) == 1 else mp4_find(data, path[1:], s, e)
    return None


def mp4_box(typ, payload):
    if len(payload) + 8 < 1 << 32:
        return be32b(len(payload) + 8) + typ + payload
    return be32b(1) + typ + (len(payload) + 16).to_bytes(8, "big") + payload


def be32b(v):
    return int(v).to_bytes(4, "big")


def _top_boxes(f, size):
    """Top level boxes of a file: [(type, offset, size, header length)]."""
    out = []
    p = 0
    while p + 8 <= size:
        f.seek(p)
        h = f.read(16)
        sz, typ = be32(h, 0), h[4:8]
        hl = 8
        if sz == 1 and len(h) >= 16:
            sz, hl = be64(h, 8), 16
        elif sz == 0:
            sz = size - p
        if sz < hl or not re.match(rb"^[A-Za-z0-9 \xa9_-]{4}$", typ):
            break
        out.append((typ, p, min(sz, size - p), hl))
        p += sz
    return out


class RefTrack:
    def __init__(self, moov, s, e):
        self.raw = moov[s - 8:e] if be32(moov, s - 8) == e - s + 8 else None
        self.box = (s, e)
        md = mp4_find(moov, [b"mdia", b"mdhd"], s, e)
        v = moov[md[0]]
        self.timescale = be32(moov, md[0] + (20 if v == 1 else 12))
        hd = mp4_find(moov, [b"mdia", b"hdlr"], s, e)
        self.handler = moov[hd[0] + 8:hd[0] + 12]
        st = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"stsd"], s, e)
        self.stsd = moov[st[0]:st[1]]
        self.codec = self.stsd[12:16]
        entry = self.stsd[8:]
        self.channels = be16(entry, 24) if self.handler == b"soun" else 0
        self.bits = be16(entry, 26) if self.handler == b"soun" else 0
        self.rate = be32(entry, 32) >> 16 if self.handler == b"soun" else 0
        tt = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"stts"], s, e)
        self.delta = be32(moov, tt[0] + 12) if tt and be32(moov, tt[0] + 4) else 1
        sz = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"stsz"], s, e)
        self.sizes = []
        if sz:
            fixed, n = be32(moov, sz[0] + 4), be32(moov, sz[0] + 8)
            self.sizes = [fixed] * min(n, 4096) if fixed else [be32(moov, sz[0] + 12 + 4 * i) for i in range(min(n, 4096))]
        self.has_ctts = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"ctts"], s, e) is not None
        self.moov, self.s, self.e = moov, s, e
        self.starts, self.ends = set(), set()      # first two bytes and last byte of real frames
        self.chunk_bytes = 0                       # usual size of a sound chunk (PCM)
        sc = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"stsc"], s, e)
        szb = mp4_find(moov, [b"mdia", b"minf", b"stbl", b"stsz"], s, e)
        if sc and szb and be32(moov, szb[0] + 4):
            import math
            per = {be32(moov, sc[0] + 12 + 12 * i) for i in range(min(be32(moov, sc[0] + 4), 4096))}
            g = 0
            for v in per:
                g = math.gcd(g, v)
            self.chunk_bytes = g * be32(moov, szb[0] + 4)

    def sample_offsets(self, limit=4000):
        """[(file offset, size)] of the reference's own samples."""
        m, s, e = self.moov, self.s, self.e
        base = [b"mdia", b"minf", b"stbl"]
        co = mp4_find(m, base + [b"stco"], s, e)
        wide = co is None
        co = co or mp4_find(m, base + [b"co64"], s, e)
        sc = mp4_find(m, base + [b"stsc"], s, e)
        if not co or not sc or not self.sizes:
            return []
        nch = be32(m, co[0] + 4)
        chunks = [be64(m, co[0] + 8 + 8 * i) if wide else be32(m, co[0] + 8 + 4 * i) for i in range(min(nch, limit))]
        runs = [(be32(m, sc[0] + 8 + 12 * i), be32(m, sc[0] + 12 + 12 * i)) for i in range(be32(m, sc[0] + 4))]
        out, si = [], 0
        for ci, off in enumerate(chunks):
            per = 1
            for first, n in runs:
                if first - 1 <= ci:
                    per = n
            for _ in range(per):
                if si >= len(self.sizes):
                    return out
                out.append((off, self.sizes[si]))
                off += self.sizes[si]
                si += 1
        return out

    def learn(self, f):
        for off, size in self.sample_offsets()[:3000]:
            if size < 3:
                continue
            f.seek(off)
            b = f.read(size)
            self.starts.add(b[:2])
            self.ends.add(b[-1])

    def learn_av1(self, f):
        """Learn which OBU header bytes and sequence header this camera writes, to tell its frames from noise."""
        heads, seqs = set(), set()
        for off, size in self.sample_offsets()[:600]:
            f.seek(off)
            b = f.read(min(size, 1 << 22))
            q = 0
            while q < len(b):
                o = _av1_obu(b, q, len(b))
                if not o:
                    break
                heads.add(b[q])
                if o[0] == 1:
                    seqs.add(b[q:q + o[2]])
                q += o[2]
        if heads:
            AV1_REF["heads"] = frozenset(heads)
            AV1_REF["seqs"] = seqs

    @property
    def video_kind(self):
        if self.codec in (b"avc1", b"avc3"):
            return "h264"
        if self.codec in (b"hvc1", b"hev1"):
            return "hevc"
        if self.codec in PRORES_CODECS:
            return "prores"
        if self.codec == b"av01":
            return "av1"
        return None


PRORES_CODECS = {b"apcn", b"apch", b"apcs", b"apco", b"ap4h", b"ap4x", b"aprn", b"aprh"}


def _leb128(d, p, end):
    v = 0
    for i in range(8):
        if p + i >= end:
            return None, 0
        b = d[p + i]
        v |= (b & 0x7F) << (7 * i)
        if not b & 0x80:
            return v, i + 1
    return None, 0


AV1_FIRST_BYTES = frozenset((t << 3) | 2 | x for t in (1, 3, 4, 5, 6) for x in (0, 4))
AV1_REF = {}                    # learned from the reference video: OBU header bytes and sequence headers


def _av1_obu(d, p, end):
    """(type, header length, total length) of an AV1 OBU at p, or None. MP4 stores OBUs with sizes."""
    if p + 2 > end:
        return None
    h = d[p]
    if h & 0x81 or not h & 2 or h not in AV1_REF.get("heads", AV1_FIRST_BYTES):
        return None
    t = (h >> 3) & 15
    if t not in (1, 3, 4, 5, 6, 7, 8, 15):
        return None
    hl = 2 if h & 4 else 1
    size, n = _leb128(d, p + hl, end)
    if size is None or (n > 1 and d[p + hl + n - 1] == 0) or (t != 4 and size == 0 and t != 1):
        return None
    if t == 6 and p + hl + n < end and d[p + hl + n] & 0x80:      # a frame OBU never repeats an old frame
        return None
    if t == 1 and AV1_REF.get("seqs") and p + hl + n + size <= end and \
            bytes(d[p:p + hl + n + size]) not in AV1_REF["seqs"]:
        return None
    return t, hl + n, hl + n + size


def _av1_shows(d, p):
    """True if this frame (header) OBU puts a picture on screen."""
    o = _av1_obu(d, p, p + 16)
    if not o or o[0] not in (3, 6, 7) or o[1] >= o[2]:
        return False
    b = d[p + o[1]]
    return bool(b & 0x80) or bool((b >> 4) & 1)          # show_existing_frame, else show_frame


def _av1_repeat(d, p, kind):
    """A tiny AV1 frame header that shows an earlier frame again (a whole frame in 3 bytes or so)."""
    if kind != "av1":
        return False
    o = _av1_obu(d, p, p + 16)
    return bool(o) and o[0] == 3 and o[1] < o[2] and bool(d[p + o[1]] & 0x80) and bool(AV1_REF.get("heads"))


def _unit_size(d, p, kind, end):
    if kind == "prores":
        return be32(d, p)
    if kind == "av1":
        o = _av1_obu(d, p, end)
        return o[2] if o else 0
    return 4 + be32(d, p)


def _sample_start_ok(d, p, kind):
    if kind == "prores":
        return True
    if kind == "av1":
        o = _av1_obu(d, p, p + 16)
        return bool(o) and o[0] in (1, 3, 5, 6)
    return _nal_starts_picture(d, p, kind, True)[1]


def _nal_ok(d, p, kind, end):
    if kind == "prores":
        return p + 8 <= end and d[p + 4:p + 8] == b"icpf" and 64 <= be32(d, p) <= min(end - p, 512 << 20)
    if kind == "av1":
        o = _av1_obu(d, p, end)
        return bool(o) and 2 <= o[2] <= end - p and o[2] <= 64 << 20
    if p + 6 > end:
        return False
    ln = be32(d, p)
    if not 2 <= ln <= end - p - 4 or ln > 64 << 20:
        return False
    h = d[p + 4]
    if h & 0x80:
        return False
    if kind == "h264":
        t = h & 0x1F
        return t in (1, 5, 6, 7, 8, 9, 10, 11, 12) and (t not in (5, 7, 8) or h & 0x60)
    t = (h >> 1) & 0x3F
    return (t <= 21 or 32 <= t <= 40) and (d[p + 4] & 1) == 0 and (d[p + 5] >> 3) == 0 and (d[p + 5] & 7) >= 1


def _nal_cut_off(d, p, kind, end, biggest):
    """A video unit whose header is fine but whose length runs past the end: the last, half-written frame."""
    if end - p > biggest or p + 8 > end:
        return False
    if kind == "prores":
        return d[p + 4:p + 8] == b"icpf" and end - p < be32(d, p) <= biggest
    if kind == "av1":
        o = _av1_obu(d, p, end)
        return bool(o) and o[0] in (1, 3, 6) and end - p < o[2] <= biggest
    if d[p] != 0:
        return False
    ln = be32(d, p)
    if ln <= end - p - 4 or ln > biggest:
        return False
    fake = d[p:p + 7]
    return _nal_ok(be32b(2) + fake[4:7] + bytes(1), 0, kind, 8) and _nal_starts_picture(d, p, kind, True)[1]


def _nal_starts_picture(d, p, kind, prev_vcl):
    """(starts a new picture, is picture data). For AV1, prev_vcl means 'a shown frame is already in this sample'."""
    if kind == "prores":
        return True, True
    if kind == "av1":
        t = _av1_obu(d, p, p + 16)[0]
        return (t in (1, 3, 5, 6) and prev_vcl), t in (3, 4, 6, 7)
    h = d[p + 4]
    if kind == "h264":
        t = h & 0x1F
        if t in (1, 5):
            return bool(d[p + 5] & 0x80) and True, True        # first_mb_in_slice == 0
        return (t in (6, 7, 8, 9) and prev_vcl), False
    t = (h >> 1) & 0x3F
    if t <= 31:
        return bool(d[p + 6] & 0x80), True                   # first_slice_segment_in_pic_flag
    return (t in (32, 33, 34, 35, 39) and prev_vcl), False


def _is_key(d, p, kind):
    if kind == "prores":
        return True
    if kind == "av1":
        o = _av1_obu(d, p, p + 16)
        if not o or o[0] not in (3, 6) or o[1] >= o[2]:
            return False
        b = d[p + o[1]]
        return not b & 0x80 and ((b >> 5) & 3) == 0           # KEY_FRAME
    h = d[p + 4]
    if kind == "h264":
        return (h & 0x1F) == 5
    return 16 <= ((h >> 1) & 0x3F) <= 21


def _aac_frame_end_ok(b):
    """The last byte of an AAC frame ends with the END element (111) and zero padding
    (or with the end of it, when it started in the byte before)."""
    for pad in range(6):
        if (b & ((1 << pad) - 1)) == 0 and ((b >> pad) & 7) == 7:
            return True
    return b in (0x80, 0xC0)


def _split_aac(d, a, b, stereo, ref_sizes, starts=None, ends=None):
    """Frame boundaries inside an AAC chunk [a, b). Returns a list of sizes, or None."""
    if b - a < 2:
        return None
    mu = (sum(ref_sizes) / len(ref_sizes)) if ref_sizes else 300.0
    lo = max(4, int(min(ref_sizes) * 0.25)) if ref_sizes else 4
    hi = int(max(ref_sizes) * 2.5) + 16 if ref_sizes else 4096
    first = (0x20, 0x21) if stereo else (0x00, 0x01)
    loose = {k for k in range(a + 1, b) if d[k] in first and _aac_frame_end_ok(d[k - 1])}
    if starts and len(starts) < 64:
        strict = {k for k in range(a + 1, b - 1) if d[k:k + 2] in starts and (not ends or d[k - 1] in ends)}
    else:
        strict = set(loose)
    extra = {k: (0.0 if k in strict else 0.35) for k in strict | loose}
    extra[b] = 0.0
    pts = [a] + sorted(strict | loose) + [b]
    # cheapest path from a to b, each frame a plausible size
    best = {a: (0.0, None)}
    import bisect
    for i, k in enumerate(pts):
        if k not in best:
            continue
        cost = best[k][0]
        j = bisect.bisect_left(pts, k + lo)
        while j < len(pts) and pts[j] - k <= hi:
            nk = pts[j]
            c = cost + ((nk - k - mu) / max(mu, 1.0)) ** 2 + 0.05 + extra.get(nk, 0.0)
            if nk not in best or c < best[nk][0]:
                best[nk] = (c, k)
            j += 1
    if b not in best:
        return None
    sizes, k = [], b
    while best[k][1] is not None:
        sizes.append(k - best[k][1])
        k = best[k][1]
    return sizes[::-1]


def _stbl(samples, key_flags, delta, stsd, video):
    """Sample table for samples given as [(file offset, size)]."""
    n = len(samples)
    stts = mp4_box(b"stts", be32b(0) + be32b(1) + be32b(n) + be32b(delta))
    stsc = mp4_box(b"stsc", be32b(0) + be32b(1) + be32b(1) + be32b(1) + be32b(1))
    stsz = mp4_box(b"stsz", be32b(0) + be32b(0) + be32b(n) + b"".join(be32b(s) for _o, s in samples))
    co64 = mp4_box(b"co64", be32b(0) + be32b(n) + b"".join(o.to_bytes(8, "big") for o, _s in samples))
    parts = [mp4_box(b"stsd", stsd), stts]
    if video and key_flags and not all(key_flags):
        keys = [i + 1 for i, k in enumerate(key_flags) if k]
        parts.append(mp4_box(b"stss", be32b(0) + be32b(len(keys)) + b"".join(be32b(i) for i in keys)))
    parts += [stsc, stsz, co64]
    return mp4_box(b"stbl", b"".join(parts))


def _rebuild_trak(ref, stbl, duration_media, duration_movie):
    """A copy of the reference track with a new sample table and durations."""
    m = ref.moov

    def build(s, e, path):
        out = b""
        for typ, cs, ce, _b in mp4_children(m, s, e):
            if typ == b"stbl":
                out += stbl
            elif typ == b"edts":
                continue
            elif typ in MP4_CONTAINERS:
                out += mp4_box(typ, build(cs, ce, path + [typ]))
            elif typ == b"tkhd":
                body = bytearray(m[cs:ce])
                if body[0] == 1:
                    body[28:36] = duration_movie.to_bytes(8, "big")
                else:
                    body[20:24] = be32b(min(duration_movie, 0xFFFFFFFF))
                out += mp4_box(typ, bytes(body))
            elif typ == b"mdhd":
                body = bytearray(m[cs:ce])
                if body[0] == 1:
                    body[24:32] = duration_media.to_bytes(8, "big")
                else:
                    body[16:20] = be32b(min(duration_media, 0xFFFFFFFF))
                out += mp4_box(typ, bytes(body))
            else:
                out += m[cs - 8:ce] if be32(m, cs - 8) == ce - cs + 8 else mp4_box(typ, m[cs:ce])
        return out
    return mp4_box(b"trak", build(ref.s, ref.e, [b"trak"]))


class _Win:
    """A read-only window onto part of a memory-mapped file that behaves like bytes."""

    def __init__(self, mm, start, end):
        self.mm, self.start, self.n = mm, start, end - start

    def __len__(self):
        return self.n

    def __getitem__(self, k):
        if isinstance(k, slice):
            a = 0 if k.start is None else max(0, k.start)
            b = self.n if k.stop is None else min(k.stop, self.n)
            return self.mm[self.start + a:self.start + b] if b > a else b""
        if k < 0:
            k += self.n
        if not 0 <= k < self.n:
            raise IndexError(k)
        return self.mm[self.start + k]

    def find(self, sub, pos=0, end=None):
        r = self.mm.find(sub, self.start + pos, self.start + (self.n if end is None else end))
        return r - self.start if r >= 0 else -1


def repair_video(broken, reference, out, log=print):
    """Rebuild the index of a video whose index is missing, using a good video from the same camera."""
    with open(long_path(reference), "rb") as f:
        rsize = os.fstat(f.fileno()).st_size
        boxes = _top_boxes(f, rsize)
        mv = [b for b in boxes if b[0] == b"moov"]
        ft = [b for b in boxes if b[0] == b"ftyp"]
        if not mv:
            raise ValueError("The reference video has no index either. Choose a video that plays.")
        f.seek(mv[0][1])
        moov = f.read(mv[0][2])
        ftyp = b""
        if ft:
            f.seek(ft[0][1])
            ftyp = f.read(ft[0][2])
    mvhd = mp4_find(moov, [b"moov", b"mvhd"], 0)
    movie_ts = be32(moov, mvhd[0] + (20 if moov[mvhd[0]] == 1 else 12))
    tracks = [RefTrack(moov, s, e) for typ, s, e, _b in mp4_children(moov, 8) if typ == b"trak"]
    vid = next((t for t in tracks if t.handler == b"vide" and t.video_kind), None)
    aud = next((t for t in tracks if t.handler == b"soun"), None)
    if aud is not None and aud.codec == b"mp4a":
        with open(long_path(reference), "rb") as f:
            aud.learn(f)
        if len(aud.starts) >= 64:             # too varied to help
            aud.starts, aud.ends = set(), set()
    AV1_REF.clear()
    if vid is not None and vid.video_kind == "av1":
        with open(long_path(reference), "rb") as f:
            vid.learn_av1(f)
    if vid is None:
        raise ValueError("The reference video uses a format this repair doesn't support (H.264, H.265, ProRes and "
                         "AV1 only).")
    import mmap
    bf = open(long_path(broken), "rb")
    with bf as f:
        size = os.fstat(f.fileno()).st_size
        boxes = _top_boxes(f, size)
        md = [b for b in boxes if b[0] == b"mdat"]
        if md:
            start, end = md[0][1] + md[0][3], min(md[0][1] + md[0][2], size)
            if any(b[0] == b"moov" for b in boxes):
                log("Note: this video still has an index. If it doesn't play, the index may be damaged; "
                    "rebuilding it anyway.")
        else:
            f.seek(0)
            head = f.read(1 << 20)
            i = head.find(b"mdat")
            if i < 4:
                raise ValueError("No video data (mdat) found in this file.")
            start, end = i + 4, size
        if end - start < 64:
            raise ValueError("The video data is empty.")
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            return _repair_video_data(_Win(mm, start, end), vid, aud, moov, mvhd, movie_ts, ftyp, out, log)
        finally:
            mm.close()


def _repair_video_data(d, vid, aud, moov, mvhd, movie_ts, ftyp, out, log):
    kind = vid.video_kind
    pcm = aud is not None and aud.codec in (b"sowt", b"twos", b"lpcm", b"ipcm", b"in24", b"in32", b"fl32", b"raw ")
    aac = aud is not None and aud.codec == b"mp4a"
    v_samples, v_keys, a_samples = [], [], []
    n = len(d)
    stereo = aud is not None and aud.channels >= 2
    biggest = max(vid.sizes or [4 << 20]) * 3

    def pcm_next_video(k):
        """Position of the next video frame a whole number of PCM chunks after k, or None."""
        step = aud.chunk_bytes or 0
        if not step:
            return None
        for j in range(1, 257):
            c = k + j * step
            if c >= n:
                return n if c - step < n else None
            if _nal_ok(d, c, kind, n) and _sample_start_ok(d, c, kind):
                return c
        return None

    def audio_start(k):
        if aud is None or k >= n:
            return False
        if aac:
            return d[k:k + 2] in aud.starts or d[k] in ((0x20, 0x21) if stereo else (0x00, 0x01))
        if pcm:
            return pcm_next_video(k) is not None
        return False

    def follows_ok(nx):
        return nx >= n - 4 or _nal_ok(d, nx, kind, n) or _nal_cut_off(d, nx, kind, n, biggest) or audio_start(nx)

    shown = False                           # AV1: a shown frame is already in the sample being collected
    p = 0
    cur = None              # [offset, size] of the picture being collected
    prev_vcl = False
    gaps = 0
    first_in_run = True
    while p < n:
        check_stop()
        if _nal_ok(d, p, kind, n) and (first_in_run or follows_ok(p + _unit_size(d, p, kind, n))):
            first_in_run = False
            usize = _unit_size(d, p, kind, n)
            new_pic, vcl = _nal_starts_picture(d, p, kind, shown if kind == "av1" else prev_vcl)
            if cur is None or (new_pic if kind == "av1" else (new_pic and (prev_vcl or not vcl))):
                shown = False
                if cur is not None and cur[2]:
                    v_samples.append((cur[0], cur[1]))
                    v_keys.append(cur[3])
                    cur = None
                if cur is None:
                    cur = [p, 0, False, False]
            cur[1] = p + usize - cur[0]
            if kind == "av1" and _av1_shows(d, p):
                shown = True
            cur[2] = cur[2] or vcl
            cur[3] = cur[3] or (vcl and _is_key(d, p, kind))
            prev_vcl = vcl
            p += usize
            continue
        if _nal_cut_off(d, p, kind, n, biggest):
            break
        first_in_run = True
        # not a video unit: audio (or garbage) until the next run of video units
        if cur is not None and cur[2]:
            v_samples.append((cur[0], cur[1]))
            v_keys.append(cur[3])
        cur = None
        prev_vcl = False
        q = p + 1
        if pcm and aud.chunk_bytes:             # PCM sound comes in chunks of a fixed size
            q = pcm_next_video(p) or n
            if q > p + 1:
                a_samples.append((p, (q - p) // max(1, aud.channels * aud.bits // 8) * max(1, aud.channels * aud.bits // 8)))
                p = q
                continue
        while q < n:
            if kind == "av1":                   # AV1 units start with an OBU header byte, not a length
                heads = AV1_REF.get("heads", AV1_FIRST_BYTES)
                while q < n and d[q] not in heads:
                    q += 1
            else:
                q = d.find(b"\x00", q)
            if q < 0 or q >= n:
                q = n
                break
            if _nal_cut_off(d, q, kind, n, biggest):
                break
            if _nal_ok(d, q, kind, n):
                ln = _unit_size(d, q, kind, n)
                nx = q + ln
                if nx >= n or _nal_ok(d, nx, kind, n) or nx + 4 > n:
                    break
                # a single-unit frame followed straight away by sound
                if audio_start(nx) and _sample_start_ok(d, q, kind) and \
                        _nal_starts_picture(d, q, kind, True)[1] and (ln >= 20 or _av1_repeat(d, q, kind)):
                    break
            q += 1
        if aud is not None:
            if pcm:
                fs = max(1, aud.channels * aud.bits // 8)
                k = (q - p) // fs * fs
                if k:
                    a_samples.append((p, k))
            elif aac:
                sizes = _split_aac(d, p, q, aud.channels >= 2, aud.sizes, aud.starts, aud.ends)
                if sizes:
                    o = p
                    for s in sizes:
                        a_samples.append((o, s))
                        o += s
                else:
                    gaps += 1
        else:
            gaps += 1
        p = q
    if cur is not None and cur[2]:
        v_samples.append((cur[0], cur[1]))
        v_keys.append(cur[3])
    if not v_samples:
        raise ValueError("No video frames were found. Is the reference from the same camera and settings?")
    # the end of an interrupted recording is often a half-written frame: drop it
    if v_samples and v_samples[-1][0] + v_samples[-1][1] > n - 8:
        v_samples.pop()
        v_keys.pop()
    # write: ftyp, mdat (copied), new moov
    mdat_hdr = be32b(1) + b"mdat" + (len(d) + 16).to_bytes(8, "big")
    base = len(ftyp) + len(mdat_hdr)
    vs = [(base + o, s) for o, s in v_samples]
    v_dur = len(vs) * vid.delta
    traks = [_rebuild_trak(vid, _stbl(vs, v_keys, vid.delta, vid.stsd, True), v_dur,
                           v_dur * movie_ts // max(vid.timescale, 1))]
    movie_dur = v_dur * movie_ts // max(vid.timescale, 1)
    audio_note = ""
    if aud is not None and a_samples:
        if pcm:
            fs = max(1, aud.channels * aud.bits // 8)
            # one entry per chunk is enough: PCM samples are all the same size
            cnt = sum(s // fs for _o, s in a_samples)
            stsz = mp4_box(b"stsz", be32b(0) + be32b(fs) + be32b(cnt))
            stsc_entries = []
            for i, (_o, s) in enumerate(a_samples):
                if not stsc_entries or stsc_entries[-1][1] != s // fs:
                    stsc_entries.append((i + 1, s // fs))
            stsc = mp4_box(b"stsc", be32b(0) + be32b(len(stsc_entries)) +
                           b"".join(be32b(c) + be32b(k) + be32b(1) for c, k in stsc_entries))
            co64 = mp4_box(b"co64", be32b(0) + be32b(len(a_samples)) +
                           b"".join((base + o).to_bytes(8, "big") for o, _s in a_samples))
            stts = mp4_box(b"stts", be32b(0) + be32b(1) + be32b(cnt) + be32b(1))
            stbl = mp4_box(b"stbl", mp4_box(b"stsd", aud.stsd) + stts + stsc + stsz + co64)
            a_dur = cnt
        else:
            asm = [(base + o, s) for o, s in a_samples]
            stbl = _stbl(asm, None, aud.delta, aud.stsd, False)
            a_dur = len(asm) * aud.delta
        traks.append(_rebuild_trak(aud, stbl, a_dur, a_dur * movie_ts // max(aud.timescale, 1)))
        movie_dur = max(movie_dur, a_dur * movie_ts // max(aud.timescale, 1))
    elif aud is not None:
        audio_note = " The sound couldn't be rebuilt, so the video is silent."
    mh = bytearray(moov[mvhd[0]:mvhd[1]])
    if mh[0] == 1:
        mh[24:32] = movie_dur.to_bytes(8, "big")
    else:
        mh[16:20] = be32b(min(movie_dur, 0xFFFFFFFF))
    new_moov = mp4_box(b"moov", mp4_box(b"mvhd", bytes(mh)) + b"".join(traks))
    with open(long_path(out), "wb") as o:
        o.write(ftyp)
        o.write(mdat_hdr)
        pos = 0
        while pos < len(d):
            check_stop()
            k = min(8 << 20, len(d) - pos)
            o.write(d[pos:pos + k])
            pos += k
        o.write(new_moov)
    secs = v_dur / max(vid.timescale, 1)
    msg = "Rebuilt %d video frames (%d:%02d)%s." % (len(vs), secs // 60, secs % 60,
                                                   (" and %d sound frames" % len(a_samples)) if a_samples else "")
    if vid.has_ctts:
        msg += " This camera stores frames out of order, so motion may look jerky in places."
    if gaps and aud is not None and aac:
        msg += " %d stretches of sound couldn't be split and were left out." % gaps
    log(msg + audio_note)
    return len(vs), len(a_samples)


def cmd_version(a):
    def has(mod):
        try:
            __import__(mod)
            return "yes"
        except Exception:
            return "no"
    print("Meetchi %s (Python %s, %s)" % (VERSION, sys.version.split()[0], sys.platform))
    print("  fast encryption (cryptography): %s" % ("yes" if have_fast_aes() else "no"))
    print("  Zstandard (Btrfs, ZFS):         %s" % ("yes" if _zstd_module() else "no"))
    print("  fast LZ4 (ZFS):                 %s" % has("lz4.block"))
    print("  previews (Pillow):              %s" % has("PIL.ImageTk"))
    print("  window (tkinter):               %s" % has("tkinter"))


def cmd_repair_video(a):
    try:
        repair_video(a.broken, a.reference, a.out)
    except (ValueError, OSError) as e:
        print("Can't repair this video: %s" % e)
        sys.exit(3)
    print("Saved: %s" % a.out)


# --------------------------------------------------------------------------
# naming deep scan results from the details stored inside each file
# --------------------------------------------------------------------------

CATEGORY = {}
for _c, _exts in (("Photos", "jpg png gif bmp heic avif webp tif cr3 cr2 nef arw dng orf rw2 pef srw raf"), ("Videos", "mp4 mov avi 3gp m4v"),
                  ("Music", "mp3 m4a wav"), ("Documents", "pdf docx xlsx pptx doc xls ppt odt ods epub msg")):
    for _e in _exts.split():
        CATEGORY[_e] = _c


def _parse_tiff(t):
    """EXIF tags (make, model, dates) from a TIFF block."""
    import struct
    if t[:2] == b"II":
        bo = "<"
    elif t[:2] == b"MM":
        bo = ">"
    else:
        return {}
    out = {}

    def ifd(off, depth):
        if depth > 3 or off + 2 > len(t):
            return
        n = struct.unpack_from(bo + "H", t, off)[0]
        for i in range(min(n, 400)):
            e = off + 2 + 12 * i
            if e + 12 > len(t):
                return
            tag, typ, cnt = struct.unpack_from(bo + "HHI", t, e)
            if typ == 2 and tag in (0x010F, 0x0110, 0x0132, 0x9003, 0x9004) and cnt < 256:
                vo = e + 8 if cnt <= 4 else struct.unpack_from(bo + "I", t, e + 8)[0]
                s = t[vo:vo + cnt].split(b"\0")[0].decode("ascii", "replace").strip()
                if s:
                    out[tag] = s
            elif tag == 0x8769 and typ in (4, 13):
                ifd(struct.unpack_from(bo + "I", t, e + 8)[0], depth + 1)

    try:
        ifd(struct.unpack_from(bo + "I", t, 4)[0], 0)
    except Exception:
        pass
    return out


def _exif_meta(data):
    t = None
    i = data.find(b"Exif\x00\x00")
    if data[:2] in (b"II", b"MM"):               # TIFF and camera RAW: the file itself is the TIFF
        t = data[:4 * MiB]
        if data[:4] == b"IIU\x00" or data[:4] in (b"IIRO", b"IIRS", b"MMOR"):
            t = data[:2] + (b"*\x00" if data[:1] == b"I" else b"\x00*") + data[4:4 * MiB]
    elif i >= 0:
        t = data[i + 6:i + 6 + 131072]
    elif b"CMT1" in data[:262144]:                # Canon CR3: TIFF blocks in CMT1 (camera) and CMT2 (EXIF) boxes
        tags = {}
        for box in (b"CMT1", b"CMT2"):
            j = data.find(box)
            if j > 4:
                tags.update(_parse_tiff(data[j + 4:j - 4 + be32(data, j - 4)]))
        return _meta_from_tags(tags)
    else:
        i = data.find(b"eXIf")                 # PNG
        if i >= 0:
            t = data[i + 4:i + 4 + 131072]
    if not t:
        return {}
    return _meta_from_tags(_parse_tiff(t))


def _meta_from_tags(tags):
    meta = {}
    for tag in (0x9003, 0x9004, 0x0132):
        m = re.match(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)", tags.get(tag, ""))
        if m:
            meta["date"] = tuple(int(x) for x in m.groups())
            break
    make, model = tags.get(0x010F, ""), tags.get(0x0110, "")
    if model:
        meta["camera"] = model if make.split(" ")[0].lower() in model.lower() else ("%s %s" % (make, model)).strip()
    elif make:
        meta["camera"] = make
    return meta


def _mvhd_date(src, st, size):
    """Creation date from an MP4/MOV 'mvhd' box (seconds since 1904)."""
    j = 0
    while j + 16 <= size:
        h = src.read(st + j, 16)
        bsz, typ = be32(h, 0), h[4:8]
        if bsz == 1:
            bsz = be64(h, 8)
        if bsz < 8:
            return None
        if typ == b"moov":
            moov = src.read(st + j, min(bsz, 16 * MiB))
            k = moov.find(b"mvhd")
            if k < 0 or k + 16 > len(moov):
                return None
            ver = moov[k + 4]
            secs = be64(moov, k + 8) if ver == 1 else be32(moov, k + 8)
            t = secs - 2082844800
            if 631152000 < t < time.time() + 86400 * 400:          # 1990 .. next year
                return tuple(time.localtime(t)[:6])
            return None
        j += bsz
    return None


def _pdf_string(raw):
    if raw.startswith(b"<"):
        try:
            raw = bytes.fromhex(raw[1:-1].decode())
        except ValueError:
            return ""
    else:
        raw = raw[1:-1]
        out, i = bytearray(), 0
        while i < len(raw):
            c = raw[i]
            if c == 0x5C and i + 1 < len(raw):
                n = raw[i + 1]
                if 0x30 <= n <= 0x37:
                    m = re.match(rb"[0-7]{1,3}", raw[i + 1:i + 4])
                    out.append(int(m.group(), 8) & 0xFF)
                    i += 1 + len(m.group())
                    continue
                out.append({0x6E: 10, 0x72: 13, 0x74: 9}.get(n, n))
                i += 2
                continue
            out.append(c)
            i += 1
        raw = bytes(out)
    if raw[:2] == b"\xfe\xff":
        return raw[2:].decode("utf-16-be", "replace")
    return raw.decode("latin-1")


def _pdf_meta(data):
    meta = {}
    for key, name in ((b"Title", "title"), (b"Author", "author"), (b"CreationDate", "created")):
        m = re.search(rb"/" + key + rb"\s*(\((?:\\.|[^\\)])*\)|<[0-9A-Fa-f\s]*>)", data, re.S)
        if m:
            v = _pdf_string(m.group(1)).strip()
            if v:
                meta[name] = v
    m = re.match(r"D:(\d{4})(\d\d)(\d\d)(\d\d)?(\d\d)?(\d\d)?", meta.pop("created", ""))
    if m:
        meta["date"] = tuple(int(x or 0) for x in m.groups())
    return meta


def _office_meta(blob):
    import html
    import zipfile
    meta = {}
    try:
        z = zipfile.ZipFile(io_bytes(blob))
        names = set(z.namelist())
        xml = z.read("docProps/core.xml").decode("utf-8", "replace") if "docProps/core.xml" in names else \
            z.read("meta.xml").decode("utf-8", "replace") if "meta.xml" in names else ""
    except Exception:
        return meta
    for tag, name in (("dc:title", "title"), ("dc:creator", "author"), ("meta:initial-creator", "author"),
                      ("dcterms:created", "created"), ("meta:creation-date", "created")):
        m = re.search(r"<%s[^>]*>(.*?)</%s>" % (tag, tag), xml, re.S)
        if m and m.group(1).strip() and name not in meta:
            meta[name] = html.unescape(m.group(1).strip())
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", meta.pop("created", ""))
    if m:
        meta["date"] = tuple(int(x) for x in m.groups())
    return meta


def io_bytes(b):
    import io
    return io.BytesIO(b)


def _id3_meta(data):
    if data[:3] != b"ID3" or len(data) < 10:
        return {}
    ver = data[3]
    end = 10 + ((data[6] << 21) | (data[7] << 14) | (data[8] << 7) | data[9])
    j, meta = 10, {}
    while j + 10 <= min(end, len(data)):
        fid = data[j:j + 4]
        if not fid.strip(b"\0"):
            break
        sz = ((data[j + 4] << 21) | (data[j + 5] << 14) | (data[j + 6] << 7) | data[j + 7]) if ver >= 4 \
            else be32(data, j + 4)
        body = data[j + 10:j + 10 + sz]
        if fid in (b"TIT2", b"TPE1", b"TALB") and body:
            enc, txt = body[0], body[1:]
            codec = {0: "latin-1", 1: "utf-16", 2: "utf-16-be", 3: "utf-8"}.get(enc, "latin-1")
            v = txt.decode(codec, "replace").split("\x00")[0].strip()
            if v:
                meta[{b"TIT2": "title", b"TPE1": "artist", b"TALB": "album"}[fid]] = v
        j += 10 + sz
    return meta


def file_metadata(src, st, size, ext):
    try:
        if ext in ("jpg", "heic", "avif", "png", "tif", "webp", "cr3", "cr2", "nef", "arw", "dng", "orf", "rw2",
                   "pef", "srw", "raf"):
            return _exif_meta(src.read(st, min(size, 4 * MiB)))
        if ext in ("mp4", "mov", "3gp", "m4v", "m4a"):
            d = _mvhd_date(src, st, size)
            return {"date": d} if d else {}
        if ext == "pdf":
            data = src.read(st, min(size, 2 * MiB))
            if size > 2 * MiB:
                data += src.read(st + size - 2 * MiB, 2 * MiB)
            return _pdf_meta(data)
        if ext in ("docx", "xlsx", "pptx", "odt", "ods") and size <= 200 * MiB:
            return _office_meta(src.read(st, size))
        if ext == "mp3":
            return _id3_meta(src.read(st, min(size, 1 * MiB)))
    except Exception:
        pass
    return {}


def _clean(s, limit=80):
    s = re.sub(r"\s+", " ", safe_name(s)).strip(" ._")
    return s[:limit].rstrip(" ._")


def smart_path(ext, meta, st):
    """Folder and file name for a carved file, from its own metadata when it has some."""
    cat = CATEGORY.get(ext, "Other")
    d = meta.get("date")
    if cat in ("Photos", "Videos"):
        if d and 1990 <= d[0] <= time.localtime().tm_year + 1:
            name = "%04d-%02d-%02d %02d.%02d.%02d" % d
            if meta.get("camera"):
                name += " " + _clean(meta["camera"], 40)
            return [cat, "%04d" % d[0], "%04d-%02d" % (d[0], d[1])], name + "." + ext, "date taken"
        return [cat, "Undated"], "%s_%012X.%s" % (ext, st, ext), ""
    if cat == "Music" and (meta.get("title") or meta.get("artist")):
        artist, title = _clean(meta.get("artist", ""), 60), _clean(meta.get("title", ""), 80)
        name = " - ".join(x for x in (artist, title) if x)
        return [cat] + ([artist] if artist else []), name + "." + ext, "song tags"
    if cat == "Documents" and meta.get("title"):
        title = _clean(meta["title"])
        if title and not re.match(r"(?i)^(untitled|microsoft (word|excel|powerpoint)|document\d*)$", title):
            author = _clean(meta.get("author", ""), 40)
            return [cat], title + (" - " + author if author else "") + "." + ext, "document title"
    if cat == "Other":
        return [cat, ext], "%s_%012X.%s" % (ext, st, ext), ""
    return [cat, ext], "%s_%012X.%s" % (ext, st, ext), ""


def _scan_buf_hits(buf, pos, blk, align, next_free, carvers):
    hits = []
    for sig, soff, kind, fn, mx in carvers:
        i = buf.find(sig, soff)
        while i != -1:
            st = pos + i - soff
            if st >= pos + blk:
                break
            if st % align == 0 and st >= next_free:
                hits.append((st, kind, fn, mx))
            i = buf.find(sig, i + 1)
    return hits


def cmd_carve(a):
    if a.align < 1:
        sys.exit("--align must be at least 1.")
    if not getattr(a, "allow_same_disk", False):
        _check_same_disk([a.image], a.outdir)
    src = open_source(a.image, a.map)
    carvers = CARVERS
    if a.types:
        want = set()
        for t in a.types.split(","):
            t = t.strip().lower().lstrip(".")
            if t not in TYPE_GROUPS:
                sys.exit("Unknown type %s. Known: %s" % (t, ", ".join(sorted(TYPE_GROUPS))))
            want.update(TYPE_GROUPS[t])
        carvers = [c for c in CARVERS if c[2] in want]
    skip_vols = []
    if a.unallocated_only:
        for p in find_partitions(src):
            if p["fs"].startswith("NTFS"):
                try:
                    fs = NTFS(src, p["start"], p["boot"])
                    print("Reading allocation bitmap of NTFS volume at %d ..." % p["start"])
                    fs.scan(show=False)
                    if fs.bitmap:
                        skip_vols.append(fs)
                except ValueError:
                    pass

    def allocated(off):
        for fs in skip_vols:
            if fs.start <= off < fs.start + fs.vol_size:
                return fs.cluster_allocated((off - fs.start) // fs.cs)
        return False

    align = a.align
    start = a.start - a.start % align
    end = min(a.end or src.size, src.size)
    blk = 32 * MiB
    os.makedirs(long_path(a.outdir), exist_ok=True)
    RUN["outputs"].append(a.outdir)
    state_path = os.path.join(a.outdir, ".carve-state.json")
    report_path = os.path.join(a.outdir, "carve_report.csv")
    resuming = bool(getattr(a, "resume", False) and os.path.exists(long_path(state_path)))
    used = set()
    named = 0
    counts = {}
    next_free = start
    pos = start
    if resuming:
        import json
        try:
            with open(long_path(state_path), encoding="utf-8") as sf:
                st_data = json.load(sf)
            pos = max(start, int(st_data.get("pos", start)))
            next_free = max(start, int(st_data.get("next_free", pos)))
            counts = dict(st_data.get("counts", {}))
            named = int(st_data.get("named", 0))
            print("Resuming carve from offset %d (%d files already carved)" % (pos, sum(counts.values())))
        except (OSError, ValueError, TypeError):
            resuming = False

    def _save_carve_state(cur_pos):
        import json
        tmp = state_path + ".tmp"
        try:
            with open(long_path(tmp), "w", encoding="utf-8") as sf:
                json.dump({"pos": cur_pos, "next_free": next_free, "counts": counts, "named": named}, sf)
            os.replace(long_path(tmp), long_path(state_path))
        except OSError:
            pass

    report_exists = resuming and os.path.exists(long_path(report_path)) and os.path.getsize(long_path(report_path)) > 0
    report = open(long_path(report_path), "a" if report_exists else "w", newline="", encoding="utf-8")
    w = csv.writer(report)
    if not report_exists:
        w.writerow(["File", "Type", "Offset", "Size", "Condition", "Named from"])
    prog = Progress("Carving      ", max(1, end - start))
    last_ckpt = time.time()
    completed = False
    try:
        from concurrent.futures import ThreadPoolExecutor
        workers = getattr(a, "workers", 0) or min(8, (os.cpu_count() or 2))
        while pos < end:
            buf = src.read(pos, blk + 64)
            if workers > 1 and len(carvers) >= 4:
                chunk_sz = max(1, (len(carvers) + workers - 1) // workers)
                slices = [carvers[i:i + chunk_sz] for i in range(0, len(carvers), chunk_sz)]
                with ThreadPoolExecutor(max_workers=len(slices)) as ex:
                    hits = [h for sub in ex.map(lambda cs: _scan_buf_hits(buf, pos, blk, align, next_free, cs), slices) for h in sub]
            else:
                hits = _scan_buf_hits(buf, pos, blk, align, next_free, carvers)
            hits.sort(key=lambda h: h[0])
            for st, kind, fn, mx in hits:
                if st < next_free or st >= end:
                    continue
                if skip_vols and allocated(st):
                    continue
                try:
                    res = fn(Lazy(src, st, mx))
                except Exception:
                    res = None
                if not res:
                    continue
                size, ext = res[:2]
                note = res[2] if len(res) > 2 else ""
                if size < 64 or size > mx or st + size > src.size:
                    continue
                if a.plain_names:
                    folders, name, why = [ext], "%s_%012X.%s" % (ext, st, ext), ""
                elif note:
                    folders, name, why = ["Videos", "Need repair"], "%s_%012X.%s" % (ext, st, ext), ""
                else:
                    folders, name, why = smart_path(ext, file_metadata(src, st, size, ext), st)
                d = os.path.join(a.outdir, *folders)
                os.makedirs(long_path(d), exist_ok=True)
                stem, dot_ext = os.path.splitext(name)
                k = 2
                while os.path.join(d, name).lower() in used or os.path.exists(long_path(os.path.join(d, name))):
                    name = "%s (%d)%s" % (stem, k, dot_ext)
                    k += 1
                used.add(os.path.join(d, name).lower())
                if why:
                    named += 1
                out_path = long_path(os.path.join(d, name))
                try:
                    with open(out_path, "wb") as f:
                        done = 0
                        while done < size:
                            k = min(8 * MiB, size - done)
                            f.write(src.read(st + done, k))
                            done += k
                except Exception:
                    try:
                        if os.path.exists(out_path):
                            os.remove(out_path)
                    except OSError:
                        pass
                    raise
                cond = "has unreadable sectors" if src.damaged(st, size) else "good"
                if note:
                    cond = note if cond == "good" else cond + "; " + note
                w.writerow([os.path.join(*(folders + [name])), ext, st, size, cond, why or "no details inside"])
                counts[ext] = counts.get(ext, 0) + 1
                count_found(name)
                if (kind != "riff" or ext != "avi") and not note:     # a video without an index has no
                    next_free = st + -(-size // align) * align            # reliable length: keep looking inside
            pos += blk
            if time.time() - last_ckpt >= 30:
                _save_carve_state(pos)
                last_ckpt = time.time()
            prog.show(min(pos, end) - start, "%d files" % sum(counts.values()))
        completed = True
    except KeyboardInterrupt:
        RUN["stopped"] = True
        _save_carve_state(pos)
        print("\nStopped at offset %d. Resume with --resume (or --start %d)" % (pos, pos))
    finally:
        report.close()
        src.close()
        if completed and os.path.exists(long_path(state_path)):
            try:
                os.remove(long_path(state_path))
            except OSError:
                pass
    prog.done()
    print("Carved: " + (", ".join("%s %d" % kv for kv in sorted(counts.items())) or "nothing"))
    total = sum(counts.values())
    if total and not a.plain_names:
        print("Named %d of %d files from the details stored inside them (date taken, camera, title, artist); "
              "the rest keep a numbered name." % (named, total))
    print("Fragmented files (common for large videos) may be incomplete. Report: %s"
          % os.path.join(a.outdir, "carve_report.csv"))
    if getattr(a, "json", False) or getattr(a, "sha256", False):
        mp, sp = write_json_manifest(a.outdir, include_sha256=getattr(a, "sha256", False))
        print("Manifest: %s" % mp)
        if sp:
            print("SHA-256 : %s" % sp)
    if getattr(a, "verify", False):
        verify_directory(a.outdir, move_corrupt=getattr(a, "move_corrupt", False),
                         write_json=getattr(a, "json", False))


# --------------------------------------------------------------------------
# disks
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# iPhone / iPad backups made by iTunes or Finder
# --------------------------------------------------------------------------

IOS_SKIP_PREFIXES = ("Media/PhotoData/", "Library/Caches/", "Library/Cookies/", "tmp/")


def ios_backup_roots():
    """Folders where iTunes / Finder keep iPhone and iPad backups on this computer."""
    home = os.path.expanduser("~")
    cands = [os.path.join(home, "Library", "Application Support", "MobileSync", "Backup"),       # macOS
             os.path.join(home, "Apple", "MobileSync", "Backup"),                                  # Windows, Store iTunes
             os.path.join(os.environ.get("APPDATA", ""), "Apple Computer", "MobileSync", "Backup")]  # Windows iTunes
    return [c for c in cands if c and os.path.isdir(c)]


def find_ios_backups(path=None):
    """Backup folders (each holds Manifest.db) at or under path, or in the usual places."""
    roots = [path] if path else ios_backup_roots()
    found = []
    for r in roots:
        if os.path.isfile(os.path.join(r, "Manifest.db")) or os.path.isfile(os.path.join(r, "Manifest.plist")):
            found.append(r)
            continue
        try:
            for n in sorted(os.listdir(r)):
                p = os.path.join(r, n)
                if os.path.isfile(os.path.join(p, "Manifest.plist")):
                    found.append(p)
        except OSError:
            pass
    return found


def _ios_friendly(domain, rel):
    """Readable folder for a file in a backup, e.g. CameraRollDomain -> Photos and videos."""
    if domain == "CameraRollDomain":
        if rel.startswith("Media/DCIM/"):
            return ["Photos and videos"] + rel[len("Media/DCIM/"):].split("/")
        return ["Photos and videos", "Other"] + rel.split("/")
    if "whatsapp" in domain.lower():
        return ["WhatsApp"] + rel.split("/")
    if domain == "MediaDomain":
        if rel.startswith("Library/SMS/Attachments/"):
            return ["Messages attachments"] + rel[len("Library/SMS/Attachments/"):].split("/")
        if rel.startswith("Media/Recordings/"):
            return ["Voice memos"] + rel[len("Media/Recordings/"):].split("/")
        return ["Media"] + rel.split("/")
    if domain == "HomeDomain":
        if rel.startswith("Library/SMS/"):
            return ["Messages"] + rel[len("Library/SMS/"):].split("/")
        if rel.startswith("Library/Notes/") or rel.startswith("Library/AddressBook/") or \
                rel.startswith("Library/Calendar/") or rel.startswith("Library/CallHistory"):
            return ["iPhone data"] + rel[len("Library/"):].split("/")
        return ["iPhone data", "Home"] + rel.split("/")
    for prefix, top in (("AppDomainGroup-", "Apps"), ("AppDomainPlugin-", "Apps"), ("AppDomain-", "Apps")):
        if domain.startswith(prefix):
            return [top, domain[len(prefix):]] + rel.split("/")
    return ["System", domain] + rel.split("/")


def _ios_file_info(blob):
    """Size and modification time from a Manifest.db 'file' column (a keyed-archiver plist)."""
    import plistlib
    try:
        pl = plistlib.loads(blob)
        objs = pl.get("$objects", [])
        top = pl.get("$top", {}).get("root")
        idx = top.data if hasattr(top, "data") else 1
        mb = objs[idx] if idx < len(objs) else objs[1]
        return mb.get("Size"), mb.get("LastModified")
    except Exception:
        return None, None


# --------------------------------------------------------------------------
# AES, for encrypted iPhone backups and BitLocker. Uses the 'cryptography' package when it is
# installed (fast; the Meetchi apps include it), otherwise a small pure Python version (slow).
# --------------------------------------------------------------------------

def _aes_tables():
    def mul0(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1
            b >>= 1
        return r
    rotl = lambda b, n: ((b << n) | (b >> (8 - n))) & 0xFF
    sbox = [0] * 256
    inv = [0] * 256
    for x in range(256):
        y = next((y for y in range(1, 256) if mul0(x, y) == 1), 0) if x else 0
        s_ = y ^ rotl(y, 1) ^ rotl(y, 2) ^ rotl(y, 3) ^ rotl(y, 4) ^ 0x63
        sbox[x] = s_
        inv[s_] = x

    def xt(a):
        return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else a << 1

    def mul(a, b):
        r = 0
        while b:
            if b & 1:
                r ^= a
            a = xt(a)
            b >>= 1
        return r
    te = [0] * 256
    td = [0] * 256
    for i in range(256):
        s = sbox[i]
        te[i] = (mul(s, 2) << 24) | (s << 16) | (s << 8) | mul(s, 3)
        v = inv[i]
        td[i] = (mul(v, 14) << 24) | (mul(v, 9) << 16) | (mul(v, 13) << 8) | mul(v, 11)
    return sbox, inv, te, td, mul


_AES_T = None


class PyAES:
    """AES block cipher (FIPS 197), table based."""

    def __init__(self, key):
        global _AES_T
        if _AES_T is None:
            _AES_T = _aes_tables()
        self.sbox, self.inv, te, td, mul = _AES_T
        rot = lambda t, n: [((x >> n) | (x << (32 - n))) & 0xFFFFFFFF for x in t]
        self.te = [te, rot(te, 8), rot(te, 16), rot(te, 24)]
        self.td = [td, rot(td, 8), rot(td, 16), rot(td, 24)]
        nk = len(key) // 4
        if nk not in (4, 6, 8):
            raise ValueError("AES key must be 16, 24 or 32 bytes")
        self.nr = nk + 6
        w = [int.from_bytes(key[4 * i:4 * i + 4], "big") for i in range(nk)]
        rcon = 1
        sb = self.sbox
        for i in range(nk, 4 * (self.nr + 1)):
            t = w[i - 1]
            if i % nk == 0:
                t = ((t << 8) & 0xFFFFFFFF) | (t >> 24)
                t = (sb[t >> 24] << 24) | (sb[(t >> 16) & 255] << 16) | (sb[(t >> 8) & 255] << 8) | sb[t & 255]
                t ^= rcon << 24
                rcon = ((rcon << 1) ^ 0x1B) & 0xFF if rcon & 0x80 else rcon << 1
            elif nk > 6 and i % nk == 4:
                t = (sb[t >> 24] << 24) | (sb[(t >> 16) & 255] << 16) | (sb[(t >> 8) & 255] << 8) | sb[t & 255]
            w.append(w[i - nk] ^ t)
        self.ek = w
        # decryption round keys: reverse order, InvMixColumns on the middle ones
        dk = []
        for r in range(self.nr, -1, -1):
            rk = w[4 * r:4 * r + 4]
            if 0 < r < self.nr:
                rk = [self._inv_mix(x, mul) for x in rk]
            dk += rk
        self.dk = dk

    @staticmethod
    def _inv_mix(x, mul):
        b = [(x >> 24) & 255, (x >> 16) & 255, (x >> 8) & 255, x & 255]
        o = [mul(b[0], 14) ^ mul(b[1], 11) ^ mul(b[2], 13) ^ mul(b[3], 9),
             mul(b[0], 9) ^ mul(b[1], 14) ^ mul(b[2], 11) ^ mul(b[3], 13),
             mul(b[0], 13) ^ mul(b[1], 9) ^ mul(b[2], 14) ^ mul(b[3], 11),
             mul(b[0], 11) ^ mul(b[1], 13) ^ mul(b[2], 9) ^ mul(b[3], 14)]
        return (o[0] << 24) | (o[1] << 16) | (o[2] << 8) | o[3]

    def encrypt(self, block):
        T0, T1, T2, T3 = self.te
        k = self.ek
        s0, s1, s2, s3 = (int.from_bytes(block[i:i + 4], "big") ^ k[i // 4] for i in (0, 4, 8, 12))
        for r in range(1, self.nr):
            o = 4 * r
            t0 = T0[s0 >> 24] ^ T1[(s1 >> 16) & 255] ^ T2[(s2 >> 8) & 255] ^ T3[s3 & 255] ^ k[o]
            t1 = T0[s1 >> 24] ^ T1[(s2 >> 16) & 255] ^ T2[(s3 >> 8) & 255] ^ T3[s0 & 255] ^ k[o + 1]
            t2 = T0[s2 >> 24] ^ T1[(s3 >> 16) & 255] ^ T2[(s0 >> 8) & 255] ^ T3[s1 & 255] ^ k[o + 2]
            t3 = T0[s3 >> 24] ^ T1[(s0 >> 16) & 255] ^ T2[(s1 >> 8) & 255] ^ T3[s2 & 255] ^ k[o + 3]
            s0, s1, s2, s3 = t0, t1, t2, t3
        sb = self.sbox
        o = 4 * self.nr
        out = b""
        for a, b_, c, d, kk in ((s0, s1, s2, s3, k[o]), (s1, s2, s3, s0, k[o + 1]),
                                (s2, s3, s0, s1, k[o + 2]), (s3, s0, s1, s2, k[o + 3])):
            v = (sb[a >> 24] << 24) | (sb[(b_ >> 16) & 255] << 16) | (sb[(c >> 8) & 255] << 8) | sb[d & 255]
            out += (v ^ kk).to_bytes(4, "big")
        return out

    def decrypt(self, block):
        T0, T1, T2, T3 = self.td
        k = self.dk
        s0, s1, s2, s3 = (int.from_bytes(block[i:i + 4], "big") ^ k[i // 4] for i in (0, 4, 8, 12))
        for r in range(1, self.nr):
            o = 4 * r
            t0 = T0[s0 >> 24] ^ T1[(s3 >> 16) & 255] ^ T2[(s2 >> 8) & 255] ^ T3[s1 & 255] ^ k[o]
            t1 = T0[s1 >> 24] ^ T1[(s0 >> 16) & 255] ^ T2[(s3 >> 8) & 255] ^ T3[s2 & 255] ^ k[o + 1]
            t2 = T0[s2 >> 24] ^ T1[(s1 >> 16) & 255] ^ T2[(s0 >> 8) & 255] ^ T3[s3 & 255] ^ k[o + 2]
            t3 = T0[s3 >> 24] ^ T1[(s2 >> 16) & 255] ^ T2[(s1 >> 8) & 255] ^ T3[s0 & 255] ^ k[o + 3]
            s0, s1, s2, s3 = t0, t1, t2, t3
        ib = self.inv
        o = 4 * self.nr
        out = b""
        for a, b_, c, d, kk in ((s0, s3, s2, s1, k[o]), (s1, s0, s3, s2, k[o + 1]),
                                (s2, s1, s0, s3, k[o + 2]), (s3, s2, s1, s0, k[o + 3])):
            v = (ib[a >> 24] << 24) | (ib[(b_ >> 16) & 255] << 16) | (ib[(c >> 8) & 255] << 8) | ib[d & 255]
            out += (v ^ kk).to_bytes(4, "big")
        return out


def _crypto_lib():
    if os.environ.get("MEETCHI_PURE_AES"):          # for testing the pure Python path
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
        return Cipher, algorithms, modes
    except Exception:
        return None


def have_fast_aes():
    return _crypto_lib() is not None


def _xor(a, b):
    return (int.from_bytes(a, "big") ^ int.from_bytes(b, "big")).to_bytes(len(a), "big")


def aes_ecb_encrypt(key, data):
    lib = _crypto_lib()
    if lib:
        C, A, M = lib
        e = C(A.AES(key), M.ECB()).encryptor()
        return e.update(data) + e.finalize()
    a = PyAES(key)
    return b"".join(a.encrypt(data[i:i + 16]) for i in range(0, len(data), 16))


def aes_ecb_decrypt(key, data):
    lib = _crypto_lib()
    if lib:
        C, A, M = lib
        d = C(A.AES(key), M.ECB()).decryptor()
        return d.update(data) + d.finalize()
    a = PyAES(key)
    return b"".join(a.decrypt(data[i:i + 16]) for i in range(0, len(data), 16))


def aes_cbc_decrypt(key, iv, data):
    data = data[:len(data) // 16 * 16]
    lib = _crypto_lib()
    if lib:
        C, A, M = lib
        d = C(A.AES(key), M.CBC(iv)).decryptor()
        return d.update(data) + d.finalize()
    a = PyAES(key)
    out = []
    prev = iv
    for i in range(0, len(data), 16):
        blk = data[i:i + 16]
        out.append(_xor(a.decrypt(blk), prev))
        prev = blk
    return b"".join(out)


def aes_ctr(key, counter_block, data):
    """CTR mode with a full 16-byte big-endian counter block."""
    lib = _crypto_lib()
    if lib:
        C, A, M = lib
        e = C(A.AES(key), M.CTR(counter_block)).encryptor()
        return e.update(data) + e.finalize()
    a = PyAES(key)
    c = int.from_bytes(counter_block, "big")
    out = []
    for i in range(0, len(data), 16):
        ks = a.encrypt(((c + i // 16) & ((1 << 128) - 1)).to_bytes(16, "big"))
        out.append(_xor(data[i:i + 16], ks[:len(data[i:i + 16])]))
    return b"".join(out)


def aes_xts_decrypt(key, tweak, data):
    """XTS-AES: key is both halves (32 or 64 bytes); tweak is the 16-byte data unit number."""
    lib = _crypto_lib()
    if lib:
        C, A, M = lib
        d = C(A.AES(key), M.XTS(tweak)).decryptor()
        return d.update(data) + d.finalize()
    half = len(key) // 2
    k1, k2 = PyAES(key[:half]), PyAES(key[half:])
    t = int.from_bytes(k2.encrypt(tweak), "little")
    out = []
    for i in range(0, len(data) // 16 * 16, 16):
        tb = t.to_bytes(16, "little")
        out.append(_xor(k1.decrypt(_xor(data[i:i + 16], tb)), tb))
        t <<= 1
        if t >> 128:
            t = (t & ((1 << 128) - 1)) ^ 0x87
    return b"".join(out)


def aes_key_unwrap(kek, wrapped):
    """RFC 3394 key unwrap. Returns None if the integrity check fails (wrong password)."""
    n = len(wrapped) // 8 - 1
    a = wrapped[:8]
    r = [wrapped[8 * (i + 1):8 * (i + 2)] for i in range(n)]
    lib = _crypto_lib()
    dec = (lambda b: aes_ecb_decrypt(kek, b)) if lib else PyAES(kek).decrypt
    for j in range(5, -1, -1):
        for i in range(n, 0, -1):
            t = (n * j + i).to_bytes(8, "big")
            b = dec(_xor(a, t) + r[i - 1])
            a, r[i - 1] = b[:8], b[8:]
    if a != b"\xa6" * 8:
        return None
    return b"".join(r)


def aes_cbc_decrypt_stream(key, fin, fout, size, chunk=4 << 20):
    """Decrypt AES-CBC (zero IV) from fin to fout, keeping only the first `size` bytes."""
    iv = bytes(16)
    left = size
    while left > 0:
        check_stop()
        data = fin.read(chunk)
        if not data:
            break
        data = data[:len(data) // 16 * 16]
        if not data:
            break
        plain = aes_cbc_decrypt(key, iv, data)
        iv = data[-16:]
        fout.write(plain[:left])
        left -= min(left, len(plain))


# ---- encrypted iPhone and iPad backups

def _ios_tlv(blob):
    i = 0
    while i + 8 <= len(blob):
        n = be32(blob, i + 4)
        yield blob[i:i + 4], blob[i + 8:i + 8 + n]
        i += 8 + n


class IosKeybag:
    def __init__(self, blob):
        self.attrs, self.classes = {}, {}
        self.uuid = self.wrap = None
        cur = None
        for tag, val in _ios_tlv(blob):
            v = be32(val, 0) if len(val) == 4 else val
            if tag == b"UUID" and self.uuid is None:
                self.uuid = val
            elif tag == b"WRAP" and self.wrap is None:
                self.wrap = v
            elif tag == b"UUID":
                if cur and b"CLAS" in cur:
                    self.classes[cur[b"CLAS"]] = cur
                cur = {b"UUID": val}
            elif tag in (b"CLAS", b"WRAP", b"WPKY", b"KTYP", b"PBKY") and cur is not None:
                cur[tag] = v
            else:
                self.attrs[tag] = v
        if cur and b"CLAS" in cur:
            self.classes[cur[b"CLAS"]] = cur

    def unlock(self, password):
        """True if the password is right. Takes a few seconds: Apple makes guessing slow on purpose."""
        import hashlib
        pw = password.encode("utf-8")
        if b"DPSL" in self.attrs and b"DPIC" in self.attrs:
            pw = hashlib.pbkdf2_hmac("sha256", pw, self.attrs[b"DPSL"], self.attrs[b"DPIC"], 32)
        key = hashlib.pbkdf2_hmac("sha1", pw, self.attrs[b"SALT"], self.attrs[b"ITER"], 32)
        unlocked = 0
        for c in self.classes.values():
            if b"WPKY" in c and (c.get(b"WRAP", 0) & 2):
                k = aes_key_unwrap(key, c[b"WPKY"])
                if k is None:
                    return False
                c[b"KEY"] = k
                unlocked += 1
        return unlocked > 0

    def unwrap(self, cls, wrapped):
        c = self.classes.get(cls)
        if not c or b"KEY" not in c:
            return None
        return aes_key_unwrap(c[b"KEY"], wrapped)


def ios_open_encrypted(bdir, manifest, password):
    """Unlock an encrypted backup. Returns (keybag, path of a decrypted copy of Manifest.db) or raises."""
    import tempfile
    kb = IosKeybag(manifest["BackupKeyBag"])
    if not kb.unlock(password):
        raise ValueError("wrong password")
    mk = manifest.get("ManifestKey")
    if not mk:
        raise ValueError("this backup has no ManifestKey (made before iOS 10.2), which isn't supported")
    key = kb.unwrap(u32(mk, 0), mk[4:])
    if key is None:
        raise ValueError("the backup's index key couldn't be unwrapped")
    fd, tmp = tempfile.mkstemp(prefix="meetchi_manifest_", suffix=".db")
    with os.fdopen(fd, "wb") as out, open(os.path.join(bdir, "Manifest.db"), "rb") as fin:
        aes_cbc_decrypt_stream(key, fin, out, os.path.getsize(os.path.join(bdir, "Manifest.db")))
    return kb, tmp


def _ios_file_record(blob):
    """Size, modification time, wrapped key and protection class from a Manifest.db 'file' column."""
    import plistlib
    try:
        pl = plistlib.loads(blob)
        objs = pl.get("$objects", [])
        top = pl.get("$top", {}).get("root")
        idx = top.data if hasattr(top, "data") else 1
        mb = objs[idx] if idx < len(objs) else objs[1]
        ek = mb.get("EncryptionKey")
        if hasattr(ek, "data"):
            ek = objs[ek.data]
        if isinstance(ek, dict):
            ek = ek.get("NS.data")
        return mb.get("Size"), mb.get("LastModified"), ek, mb.get("ProtectionClass")
    except Exception:
        return None, None, None, None


def get_secret(a, what):
    """A password or recovery key: from a one-time file the window wrote, the environment, or a prompt."""
    path = getattr(a, "secret_file", None) or RUN.get("secret_file")
    RUN["secret_file"] = None
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                value = f.read().rstrip("\r\n")
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        return value
    if getattr(a, "password", None):
        return a.password
    env = os.environ.get("MEETCHI_SECRET")
    if env:
        return env
    if sys.stdin and sys.stdin.isatty():
        import getpass
        return getpass.getpass("%s: " % what)
    return None


def cmd_ios_backup(a):
    import plistlib
    import shutil
    import sqlite3
    backups = find_ios_backups(a.backup)
    if not backups:
        print("No iPhone or iPad backup found%s." % (" in %s" % a.backup if a.backup else
                                                       " in the usual places; choose the backup folder"))
        sys.exit(3)
    os.makedirs(long_path(a.outdir), exist_ok=True)
    RUN["outputs"].append(a.outdir)
    if getattr(a, "select", None):
        with open(a.select, encoding="utf-8") as f:
            RUN["select"] = {line.rstrip("\n") for line in f if line.strip()}
    exts = parse_exts(a.ext)
    total_files = 0
    secret = None
    locked = 0
    for bi, bdir in enumerate(backups, 1):
        info = {}
        for n in ("Info.plist", "Manifest.plist"):
            try:
                with open(os.path.join(bdir, n), "rb") as f:
                    info.update(plistlib.load(f))
            except Exception:
                pass
        name = info.get("Device Name") or info.get("Display Name") or os.path.basename(bdir.rstrip("/\\"))
        when = info.get("Last Backup Date") or info.get("Date")
        label = "%s%s" % (name, (" " + when.strftime("%Y-%m-%d")) if hasattr(when, "strftime") else "")
        print("\nBackup %d: %s (%s, iOS %s)" % (bi, label, info.get("Product Type", "device"),
                                               info.get("Product Version", "?")))
        db = os.path.join(bdir, "Manifest.db")
        if not os.path.isfile(db):
            print("  No Manifest.db: this is a very old backup format (before iOS 10), which isn't supported.")
            continue
        kb = tmp_db = None
        if info.get("IsEncrypted"):
            if secret is None:
                secret = get_secret(a, "Backup password") or ""
            if not secret:
                print("  This backup is encrypted. Meetchi needs the password that was set for it in iTunes or "
                      "Finder ('Encrypt local backup').")
                locked += 1
                continue
            print("  Encrypted backup: checking the password (this takes a few seconds)...")
            try:
                kb, tmp_db = ios_open_encrypted(bdir, info, secret)
            except (ValueError, KeyError, TypeError) as e:
                print("  Can't open it: %s." % e)
                locked += 1
                continue
            if not have_fast_aes():
                print("  Note: decrypting without the 'cryptography' package is slow (about 1 MB a second). "
                      "The Meetchi app includes it; for the script, run: pip install cryptography")
            db = tmp_db
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db.replace("?", "%3f"), uri=True)
            rows = con.execute("SELECT fileID, domain, relativePath, flags, file FROM Files WHERE flags = 1").fetchall()
            con.close()
        except sqlite3.DatabaseError as e:
            print("  Can't read Manifest.db (%s). The backup may be encrypted or damaged." % e)
            continue
        finally:
            if tmp_db:
                try:
                    os.remove(tmp_db)
                except OSError:
                    pass
        out_root = os.path.join(a.outdir, safe_name(label))
        saver = Saver(out_root, os.path.join(a.outdir, "iPhone_backup%d_report.csv" % bi), a.list_only,
                      None, a.resume)
        todo = []
        for fid, domain, rel, flags, blob in rows:
            if not rel or (not a.include_system and (rel.startswith(IOS_SKIP_PREFIXES) or domain.startswith(
                    ("SysContainerDomain", "SysSharedContainerDomain", "SystemPreferencesDomain",
                     "KeychainDomain", "ManagedPreferencesDomain", "DatabaseDomain", "RootDomain",
                     "WirelessDomain", "KeyboardDomain", "InstallDomain", "HealthDomain")))):
                continue
            comps = [safe_name(c) for c in _ios_friendly(domain, rel) if c]
            if exts is not None and os.path.splitext(comps[-1])[1].lower().lstrip(".") not in exts:
                continue
            if a.contains and a.contains.lower() not in "/".join(comps).lower():
                continue
            if not selected("/".join(comps)):
                continue
            srcp = os.path.join(bdir, fid[:2], fid)
            if not os.path.isfile(srcp):
                srcp2 = os.path.join(bdir, fid)                   # some older backups are flat
                srcp = srcp2 if os.path.isfile(srcp2) else None
            size, mtime, ek, pcls = _ios_file_record(blob)
            todo.append((comps, srcp, size, mtime, fid, ek, pcls))
        total = sum((os.path.getsize(s) if s else 0) for _, s, _, _, _, _, _ in todo)
        print("  %d files selected (%s)" % (len(todo), human(total)))
        prog = Progress("Copying      ", total or 1)
        done = 0
        for comps, srcp, size, mtime, fid, ek, pcls in todo:
            if srcp is None:
                saver.w.writerow(["/".join(comps), size or "", "", "missing from the backup folder", "", fid])
                continue
            sz = os.path.getsize(srcp)
            if kb is not None:
                fkey = kb.unwrap(pcls if pcls is not None else u32(ek, 0), ek[4:]) if ek and len(ek) > 8 else None
                if fkey is None:
                    saver.w.writerow(["/".join(comps), size or "", "", "its key couldn't be unwrapped", "", fid])
                    continue
                sz = size if size is not None else sz

                def write(f, srcp=srcp, fkey=fkey, sz=sz):
                    with open(long_path(srcp), "rb") as s:
                        aes_cbc_decrypt_stream(fkey, s, f, sz)
                saver.save(comps, sz, mtime, "good", fid, write)
                done += os.path.getsize(srcp)
                prog.show(done, comps[-1][:40])
                continue
            cond = "good" if size in (None, sz) else "size differs from backup record"

            def write(f, srcp=srcp):
                with open(long_path(srcp), "rb") as s:
                    shutil.copyfileobj(s, f, 8 * MiB)

            saver.save(comps, sz, mtime, cond, fid, write)
            done += sz
            prog.show(done, comps[-1][:40])
        prog.show(done, "", force=True)
        prog.done()
        saver.close()
        total_files += saver.files
        print("  report: %s" % os.path.join(a.outdir, "iPhone_backup%d_report.csv" % bi))
    if not a.list_only:
        print("\nCopied %d files into %s" % (total_files, a.outdir))
    if locked and not total_files:
        sys.exit(5)                       # the window asks for the password and tries again


# --------------------------------------------------------------------------
# drive health (SMART), explained in plain words
# --------------------------------------------------------------------------

def find_smartctl():
    import shutil
    p = shutil.which("smartctl")
    if p:
        return p
    for c in (r"C:\Program Files\smartmontools\bin\smartctl.exe", "/usr/local/sbin/smartctl",
              "/opt/homebrew/bin/smartctl", "/usr/sbin/smartctl"):
        if os.path.exists(c):
            return c
    return None


def assess_smart(j):
    """Verdict ('good', 'warning', 'failing') and plain-language findings from smartctl --json output."""
    items, verdict = [], "good"

    def bump(v):
        nonlocal verdict
        order = {"good": 0, "warning": 1, "failing": 2}
        if order[v] > order[verdict]:
            verdict = v

    st = j.get("smart_status", {})
    if st.get("passed") is False:
        bump("failing")
        items.append(("failing", "The drive's own self-check says it is failing."))
    attrs = {a.get("id"): a.get("raw", {}).get("value", 0) for a in
             j.get("ata_smart_attributes", {}).get("table", [])}
    pend, offl, unc = attrs.get(197, 0), attrs.get(198, 0), attrs.get(187, 0)
    realloc, crc = attrs.get(5, 0), attrs.get(199, 0)
    if pend:
        bump("failing")
        items.append(("failing", "%d areas of the disk can't be read and are waiting to be replaced "
                                 "(pending sectors)." % pend))
    if offl or unc:
        bump("failing")
        items.append(("failing", "%d read errors the drive could not correct." % max(offl, unc)))
    if realloc:
        bump("failing" if realloc > 100 else "warning")
        items.append(("warning", "The drive has already replaced %d damaged areas (reallocated sectors)." % realloc))
    if crc:
        bump("warning")
        items.append(("warning", "%d errors on the connection between the drive and the computer. Try another "
                                 "cable or USB port." % crc))
    nv = j.get("nvme_smart_health_information_log") or {}
    if nv:
        if nv.get("critical_warning"):
            bump("failing")
            items.append(("failing", "The SSD reports a critical warning."))
        if nv.get("media_errors"):
            bump("warning")
            items.append(("warning", "The SSD has recorded %d media errors." % nv["media_errors"]))
        used = nv.get("percentage_used", 0)
        if used >= 100:
            bump("warning")
            items.append(("warning", "The SSD is worn out (%d%% of its rated life used)." % used))
        elif used:
            items.append(("info", "%d%% of the SSD's rated life is used." % used))
    temp = (j.get("temperature") or {}).get("current")
    if temp:
        if temp >= 55:
            bump("warning")
            items.append(("warning", "It is running hot (%d \u00b0C). Let it cool, and keep it out of enclosures "
                                     "without airflow." % temp))
        else:
            items.append(("info", "Temperature %d \u00b0C." % temp))
    hours = (j.get("power_on_time") or {}).get("hours")
    if hours:
        items.append(("info", "It has been switched on for %s hours in total (about %.1f years)." %
                      ("{:,}".format(hours), hours / 8766.0)))
    model = j.get("model_name") or j.get("model_family") or ""
    if verdict == "good":
        items.insert(0, ("good", "No warning signs found."))
    return verdict, items, model


def drive_health(dev):
    """Health of a drive: (verdict, findings, model, how it was checked)."""
    import json
    smart = find_smartctl()
    if smart:
        d = dev
        m = re.match(r"^\\\\\.\\PhysicalDrive(\d+)$", dev)
        if m:
            d = "/dev/pd" + m.group(1)                       # smartctl's name for Windows drives
        if d.startswith("/dev/rdisk"):
            d = d.replace("/dev/rdisk", "/dev/disk")
        for extra in ([], ["-d", "sat"]):
            try:
                r = subprocess.run([smart, "-j", "-a"] + extra + [d], capture_output=True, text=True, timeout=60)
                j = json.loads(r.stdout or "{}")
            except Exception:
                continue
            if j.get("smart_status") or j.get("ata_smart_attributes") or j.get("nvme_smart_health_information_log"):
                v, items, model = assess_smart(j)
                return v, items, model, "smartctl"
    if IS_WIN:
        m = re.match(r"^\\\\\.\\PhysicalDrive(\d+)$", dev)
        if m:
            try:
                out = subprocess.run(["powershell", "-NoProfile", "-Command",
                                      "$p = Get-PhysicalDisk | Where-Object { [string]$_.DeviceId -eq '%s' }; "
                                      "$c = $p | Get-StorageReliabilityCounter; [pscustomobject]@{ Health = "
                                      "[string]$p.HealthStatus; Model = $p.FriendlyName; Unc = $c.ReadErrorsUncorrected; "
                                      "Temp = $c.Temperature; Wear = $c.Wear; Hours = $c.PowerOnHours } | "
                                      "ConvertTo-Json" % m.group(1)],
                                     capture_output=True, text=True, timeout=60, creationflags=0x08000000).stdout
                w = json.loads(out or "{}")
                j = {"smart_status": {"passed": None if w.get("Health") in (None, "", "Healthy") else False},
                     "temperature": {"current": w.get("Temp")} if w.get("Temp") else {},
                     "power_on_time": {"hours": w.get("Hours")} if w.get("Hours") else {},
                     "ata_smart_attributes": {"table": [{"id": 187, "raw": {"value": w.get("Unc") or 0}}]},
                     "model_name": w.get("Model", "")}
                if w.get("Wear"):
                    j["nvme_smart_health_information_log"] = {"percentage_used": w["Wear"]}
                if w:
                    v, items, model = assess_smart(j)
                    if w.get("Health") not in (None, "", "Healthy"):
                        items.insert(0, ("failing", "Windows reports the drive's health as '%s'." % w["Health"]))
                    return v, items, model, "Windows"
            except Exception:
                pass
    return "unknown", [("info", "This drive doesn't report its health here. Drives in USB enclosures often "
                                "hide it. Installing smartmontools (smartctl) can help.")], "", ""


def cmd_health(a):
    v, items, model, how = drive_health(a.device)
    RUN["result"]["health"] = {"verdict": v, "items": items, "model": model, "how": how}
    print("Drive health: %s%s" % (v.upper(), (" (" + model + ")") if model else ""))
    for kind, text in items:
        print("  - " + text)
    if v == "failing":
        print("Advice: clone the drive first (the 'image' command, or 'It's slow, noisy or shows errors' in the "
              "window), then recover from the copy.")


# --------------------------------------------------------------------------
# guided mode
# --------------------------------------------------------------------------

def is_admin():
    try:
        if IS_WIN:
            import ctypes
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        return os.geteuid() == 0
    except Exception:
        return False


def list_disks():
    """[(path, description, size)] for physical disks, best effort."""
    import json
    out = []
    try:
        if IS_WIN:
            r = subprocess.run(["powershell", "-NoProfile", "-Command",
                                "Get-PhysicalDisk | Select-Object DeviceId,FriendlyName,Size,BusType,MediaType,"
                                "HealthStatus | ConvertTo-Json"], capture_output=True, text=True, timeout=60,
                               creationflags=0x08000000)
            data = json.loads(r.stdout or "[]")
            if isinstance(data, dict):
                data = [data]
            system = set()
            try:
                r2 = subprocess.run(["powershell", "-NoProfile", "-Command",
                                     "Get-Disk | Where-Object { $_.IsSystem -or $_.IsBoot } | "
                                     "Select-Object -ExpandProperty Number"],
                                    capture_output=True, text=True, timeout=60, creationflags=0x08000000)
                system = {x.strip() for x in r2.stdout.split()}
            except Exception:
                pass
            for d in sorted(data, key=lambda x: int(x.get("DeviceId") or 0)):
                bus = d.get("BusType")
                bus = {7: "USB", 11: "SATA", 17: "NVMe", 3: "ATA", 12: "SD"}.get(bus, bus)
                media = d.get("MediaType")
                media = {3: "HDD", 4: "SSD", 5: "SCM"}.get(media, media)
                kind = ", ".join(str(x) for x in (bus, media) if x and x not in ("Unspecified", 0))
                health = d.get("HealthStatus")
                health = {0: "Healthy", 1: "Warning", 2: "Unhealthy"}.get(health, health)
                note = "  [Windows system drive]" if str(d.get("DeviceId")) in system else ""
                out.append(("\\\\.\\PhysicalDrive%s" % d.get("DeviceId"),
                            "%s  (%s, health: %s)%s" % (d.get("FriendlyName"), kind, health, note),
                            int(d.get("Size") or 0)))
        elif sys.platform == "darwin":
            r = subprocess.run(["diskutil", "list"], capture_output=True, text=True, timeout=60)
            units = {"B": 1, "KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}
            cur = None
            for line in r.stdout.splitlines():
                m = re.match(r"^(/dev/disk\d+)\s+\((.*)\):", line)
                if m:
                    cur = [m.group(1).replace("/dev/disk", "/dev/rdisk"), m.group(2), 0]
                    out.append(cur)
                    continue
                m = re.match(r"^\s+0:\s+(.*?)\s+\*?([\d.]+)\s+(B|KB|MB|GB|TB)\s+disk\d+\s*$", line)
                if m and cur is not None and not cur[2]:
                    cur[1] = "%s, %s" % (cur[1], m.group(1).strip())
                    cur[2] = int(float(m.group(2)) * units[m.group(3)])
            out = [tuple(x) for x in out if "synthesized" not in x[1] and "disk image" not in x[1]]
        else:
            r = subprocess.run(["lsblk", "-J", "-b", "-d", "-o", "NAME,SIZE,MODEL,TRAN,TYPE"],
                               capture_output=True, text=True, timeout=60)
            for d in json.loads(r.stdout or "{}").get("blockdevices", []):
                if d.get("type") == "disk" and int(d.get("size") or 0) > 0 and \
                        not d["name"].startswith(("zram", "loop", "ram")):
                    out.append(("/dev/" + d["name"], "%s  (%s)" % ((d.get("model") or "").strip(), d.get("tran")),
                                int(d.get("size") or 0)))
    except Exception as e:
        print("  (could not list disks automatically: %s)" % e)
    return out


def ask(prompt, default=None, choices=None):
    while True:
        try:
            s = input("%s%s: " % (prompt, " [%s]" % default if default is not None else "")).strip().strip('"')
        except EOFError:
            sys.exit("\nNo input, stopping.")
        if not s and default is not None:
            s = str(default)
        if choices and s.lower() not in choices:
            print("  Please answer one of: %s" % ", ".join(choices))
            continue
        if s:
            return s


def free_space(path):
    import shutil
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    try:
        return shutil.disk_usage(p).free
    except OSError:
        return None


def _ns(**kw):
    base = dict(map=None, offset=None, boot_at=None, deleted_only=False, existing_only=False, ext=None,
                contains=None, min_size=0, include_system=False, list_only=False, resume=True)
    base.update(kw)
    return argparse.Namespace(**base)


def cmd_wizard(a):
    line = "=" * 72
    print(line)
    print(" Meetchi %s  guided recovery" % VERSION)
    print(line)
    print("""
 Before you start:
  * If the drive clicks, grinds, beeps or does not spin, STOP. Software cannot fix
    that and running it can make things worse. Use a professional recovery lab.
  * If Windows offers to format or initialise the drive, always click Cancel.
  * Save recovered files to a DIFFERENT drive from the one you are recovering.
  * Nothing is ever written to the drive you are recovering from.
""")
    if not is_admin():
        print(" WARNING: not running as Administrator/root. Reading a whole drive needs it.")
        print("          On Windows, right click the launcher and choose 'Run as administrator'.\n")
    disks = list_disks()
    if disks:
        print(" Drives found:")
        for i, (path, desc, size) in enumerate(disks, 1):
            print("  %2d) %-22s %10s  %s" % (i, path, human(size) if size else "", desc))
    print("   i) recover from an image file made earlier")
    print("   p) type a drive path yourself\n")
    choice = ask(" Which drive holds the lost files", choices=[str(i) for i in range(1, len(disks) + 1)] + ["i", "p"])
    if choice == "i":
        source = ask(" Path of the image file")
    elif choice == "p":
        source = ask(" Drive path (e.g. \\\\.\\PhysicalDrive2 or /dev/sdb)")
    else:
        source = disks[int(choice) - 1][0]
    try:
        src = Source(source)
    except OSError as e:
        sys.exit(" Cannot open %s: %s" % (source, e))
    print("\n Opened %s (%s). Looking for partitions..." % (source, human(src.size)))
    parts = find_partitions(src)
    known = 0
    for n, p in enumerate(parts, 1):
        print("   %d) %s  %s  %s" % (n, human(p["size"]), p["fs"], p["type"]))
        if p["fs"] != "unknown":
            known += 1
        if p["fs"].startswith("ext"):
            try:
                if is_mch(Ext4(src, p["start"])):
                    print("      WD My Cloud Home / SanDisk ibi data: names and folders will be rebuilt")
            except ValueError:
                pass
    if not parts:
        print("   no partition table found (it may be damaged; the tool will search for lost volumes)")
    os.close(src.fd)

    print("\n Where should the recovered files be saved? Pick a folder on another drive,")
    print(" e.g. E:\\Recovered or a network share like P:\\Recovered")
    dest = ask(" Destination folder")
    fs_free = free_space(dest)
    if fs_free is not None:
        print("   free space there: %s" % human(fs_free))

    print("""
 How is the drive behaving?
   1) It works but files are missing, deleted or the drive shows as RAW/unformatted
   2) It is slow, freezes, or shows read errors  (clone it to an image first, safer)
   3) Just show me what can be recovered, copy nothing yet
""")
    mode = ask(" Choose", default="1", choices=["1", "2", "3"])
    work = source
    if mode == "2" and src.device:
        img = ask(" Where should the image file go (needs %s free, NOT on the failing drive)" % human(src.size),
                  default=os.path.join(dest, "drive.img"))
        f = free_space(img)
        if f is not None and f < src.size:
            print("   WARNING: only %s free there; the image needs %s." % (human(f), human(src.size)))
            if ask(" Continue anyway? (y/n)", default="n", choices=["y", "n"]) != "y":
                sys.exit(" Stopped. Free up space or choose another location.")
        os.makedirs(os.path.dirname(os.path.abspath(img)), exist_ok=True)
        cmd_image(argparse.Namespace(source=source, dest=img, map=None, retries=2, sector=0, block_kib=1024))
        work = img

    what = ask("\n Which files? all / photos / videos / documents / music / or extensions like jpg,pdf",
               default="all")
    ext = None if what.lower() == "all" else what
    print()
    try:
        cmd_recover(_ns(image=work, outdir=dest, ext=ext, list_only=(mode == "3")))
        found = True
    except SystemExit:
        found = False
    if not found or ask("\n Also run a deep signature scan for files without names? "
                        "(slow, finds photos/videos/documents when the file system is badly damaged) (y/n)",
                        default="n" if found else "y", choices=["y", "n"]) == "y":
        if not found:
            print(" No file system could be read, so trying a deep signature scan.")
        cmd_carve(argparse.Namespace(image=work, outdir=os.path.join(dest, "Carved"), map=None,
                                     types=None, unallocated_only=found, align=512, start=0, end=0,
                                     plain_names=False))
    print("\n Finished. Open the report CSV files in %s to see every file and its condition." % dest)


# --------------------------------------------------------------------------
# graphical interface (tkinter ships with Python on Windows, macOS and Linux)
# --------------------------------------------------------------------------

ICON_PNG = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAPnElEQVR42t2beXBcVXbGf2/pTf1aLbVkqbV732TLRjaLsZiY"
    "LZjFpnDwQCwzVIExjHE8kwzgyQyVEJhKJslkQiXl1OAMMAuLDQQIGQa8YMBsBtt4w5sseW3ta29S7zd/yJLVek/dkixXMb5/"
    "dHe95b7+zr33nO875z6J9E1yrvtxpZJI3CmEuA5EAYJiEHbE+StE/w96j/V9gxjynOg/nOqcGPKc7v4wgjZkcYg4HygkNnds"
    "evFcWnCpzrkeXb88IYlnJCGmDgXwWwLe6FxcIDbHkB7v3vRCw4gM4PyrxydJQnpFgqtSAfwWg++9v/eYD6Sf+ja/uOHChSkM"
    "kP2D9VVSXPyPgLzLAPzA79/5siyr2LgxOqQBctc9cX08wRbAdJmB7/t+x5dtvXugEZT+ab/2sQkIaQvguEzBA0yz9ESd4SMH"
    "3+87IPfNBAl5EzDuMgbf93td5rLqFUlLwLX28XsE0qZLDT7XFGGq3U+RJUSuJYJdjgHgjyu0h000hC0c92m0RUyXCnzfd6cU"
    "SkzyvvtKpwpICaSnpUsA3qrEucnVyo25LSzM7qTI2sNwWn3IymftWWxvyWV7i4tQXB5L8CBEdsIsPQH8reRc9+N5cjy+ZyzB"
    "K1KC9RNP8L2iszjUGBfT/FGVNxryef5UESeDtrEA33em26JE8hX7/AVrgO+M5cg/UnaaxybUYpETXGyzKAmuyPJzf1kD4zNC"
    "HOjSCETViwWPEMIUTSiHZAFVY73mq7LaGeumSILlxU3sXLSHVRPrkREXA743AghxlyoJUSQYW4d3PKixKKdNByIqJI77NWqD"
    "dloiZvxRFRBoapx8S5gp9iBTHUFMkhjSEHY1ztPlddyc186avdNoC6ujAo8QCInpUvaax/wgtLH09plKlI0V+7nO1UEwrvBO"
    "k5t3m/P4oiOLnriS0qPb5BjX5nRxe0ErSwpasSvxIY3h6bayctcMjvtsIwZ//odXyl7zI3Gp4rzTFKEnrhKJS6OK85oSY2VZ"
    "A2sneXCZo4ZG6Iqo3PvFTA50aiMFD4LepXSpSI43aho1eIQgEFP4VW0J1+yYz4unC0kYaLcsc4xNC44wzREcMXgQ55ngt5zh"
    "+aMqPzk4kXu/KKc9bDI0wksLjpFrjowI/PkZ8KdDbz9pcXLrzjnUBWw6IxRnhNkwvxZZJIYNHkDKfuRvxEjAO9QomhKjMWQd"
    "EXhJgpklRdxQUc78KRMY53Tgzsoi78M7iCgO/LKL491ZvFEr88bhMPEUTi3PGuHNqsNM0vTM8u8OlPHfte5hgUcIpOxH/loM"
    "F/xke4CX5+zmRNDByv2VwwIvIbG4cjbrlt7C+Lxxuj+cueUW3bFuNYeXPKX87NMeYgnjdV1qC/HHRYfIsSQ7x2BMpur9ChpD"
    "ZoajbeThgl88rpnXr/iKYmuI6Zr/vDtKDb40J4dNT6zll6tWGoIfqmXE2lnt3sfBe/0sLDEbxvmz3RbW7Jmsc4x2NcH6WR6G"
    "K+zkdOAlYP2kGn4x/RB55jAAJinBNLsvJfjKiRN45YlHqRhfMiTQhBCGnr3fucXqeXXhcR6utBvG+Z3NTn5bl6e77+7SNsZr"
    "4WFpG8U275qnhgJvl2O8PHc3i3NbcJouiBqrnKA1bGZXV7Yh+KunTOKFHz6EZrUmM8F4nPouL6dbO2jxBWj1B+k8uYPGiIWG"
    "sIWIkNGUOPIAm8gizp/lthAwlbK3Mawzwu52jerxrdjUC85Plnp1/o5GZ1qGKw8FfpItyJYrP+eqrE60QYpOlgS35rcagi/O"
    "cfHLh6oxKUrSPWc7Ojnc0ITdbKaipJCKkkJmFxcw1+HjCoePSocPTY6z35/JmZ5kLy+JOE/OOExVmU3nD3xRlQ01BbpZsHx8"
    "O1Ylnpbey0bgF+e28Ebll0zICKJizMvzLGGsclzn8P7twWpcmpY0zb/xNKLKCnNLisjR7EiSftpLEuSaI8zP9CJLggN+R9Ly"
    "UBNhNn6nHVXWx/nfncwjGJOTnaspxvVuX9pIIA8+UZXVxq/Kv2acKZzSUdnkOFdldSY7ysrZujV/pL6JwmwnhVmZw3aCJdYQ"
    "xdYQh/wXDBm3uLBMu5sbr6jQxXl/RObdepeun5sLvGlJnjz4xKedOfz57oX82jOek90ZJISxk3KoMe50tyTF+XVLb9FN+2x7"
    "Bi57xojlb44pSrY5xumQnUjZnQSve4Fo8W38YPmdhiTnD54sXR/X5vnTkjzZKJbXBDSeqpnGsj1XIaeQpgtcHf33lZcWJYW6"
    "WCJBeyBIUbZz1DmAwpIKzs38B/xTHgal1y9MLHAzvbRYN7U/a84kPmiwxmthss2xlCRPTUVvp2oB3Z9qDlvxxRQy1Si5pgj5"
    "ljDNYTM3VJQnXdfQ5aXUlW0ILBqLsfm9bXx14BvUZgtVJXGqZ8cwnV+QcXsp4emPEMudR3EgSKPXl9TXjZVzOHr6bNLoBmMS"
    "NT4rM5zJ7HBaZohdrRlDhno1Fbcvseip5ucdTh49OItCS4glBc39IzFv8oSk6zoD3ZSU6Kdld0+Y6sef5FBNbX9p4p3jCq9+"
    "o/LmChPKjGoipUtB6o0iLs2O52xXkgHmT59sOLVr/XoDFGlhaMkYkufIqYSNq09dDZoBCGgIWXjuVCnNoV51lp/lHOTVJUNv"
    "//If/tgPvsSdR7G7l8jsa5LZ2LWcSNld/eD78vaD+3FnZxmu65Zuk4EviaVkuHIqVWczyMYEY4qhchvnzEwKfbJk7Dx3HzrS"
    "q97ceWx9fgPbnt9AUX6v7/jySJ1xBVeSSAwIffmuLEOGFxgUCgFsaiKlqlVTSVrZgAMIHSXt/RCDrhWIlA5OCJH2msFG6Ddw"
    "QgzB8AyflFLSq6kkbTCu6LrTlJihnm/t8mE/P5KyJA35n66cPZMdu/ZQ39zKzQ882lsIae5llVfNnjmksQbOp5bOLkOGZ1f1"
    "MzYUk1PKdjmVpG0Lm3Ud5ltChj6juctrMML6Vn3HbcyeOrkfeB/4immTqV5y29AzbqAf6vQaMjy3Te+z2sJKymSOmkrSekIW"
    "XYdTtW7DDvfU1HH1tMkX9hloGXQEguRo9mSpa7Pw2rP/1B8GAa6eO5vvLr4Jk6rqntceCJA1iEjtOXrckOFNydSz13MBc8pM"
    "lppK0tYMoKL9BnAEscmxC+nt8yOx48A3PLrkAhMszHJyyNOgMwCASVVZueRWVi65Ne3a93R0Mau4MOnY9j37dOA1Nc7kQQYQ"
    "Ao51WVKm8eRUaazWsIn6ULKkNUmCa3K8ukhw9Ew9p5paLogXWSZH06jv9I6aCZ7r6CJH01DlC969rr6RY2c8unW9MC+AMoi1"
    "ng6Y8YaVlDlMOV0C84t2PZm5vV8KX+g4IRI8+9a7SdeVurLoDHbTEeweMfj2QBBfT4gSV/Lz//21tw05wB2lXXrS1qSlTeDK"
    "6bK321pydB0vLWzpr+0PzN5u3XuA/XWnk66dWeSmodOLp6NrRCPf5PUzozA/6fjXNbVs3/21DrxDjXF7iX6mbfE40mav5XSp"
    "6w9acnXhUFPjVJc16VLXQgh+9Nxv6PAHBiRPJGYVF5BAsO+shzZ/YAAxSfb2bYEA+856ACgvcieRqa5AgPUbnkcM4gBCCO6f"
    "2k6GmlyJ9kYUPmrU0qbuFeuc+U+lys1HBRTZwsxx+pMeUJ4Z5Pdn3EQSclKWxt/dw6GTZ7jjmnkoA9au02ZjnEOjo7ubM229"
    "KbEWf4AWX4Bmr59mrw9VUZmcl0t2hk0nnlb/839w9PQ5HXinOcZzVWewqclG/e0JF9vPOdKm7hXrnHlPpStanArauL+sISlX"
    "Z1fj2JQ4H7Zk6/J09e0dfHn0BIvmziLDYkmaDU6bDbczk3yng3EOjbxMDbczE7czE6fNqqPQXYEAa/71P/nqSI2hpH26soEF"
    "+cGke2IJWPtpCd6InDZ1Lw+nYlMXtPF2vT6t/eDERhbmdhnm7b8+Ucc9z/yC/bWnhlzrsiQNqRn61vyynzzDrsPHDcFfX+Dj"
    "e1M7dPe9fjKbM37T8OoWzvtWi+GUq4psIXYu2qsTSK1hM7ftnI0naDFMXUuSxM2VFfxw+VImFriH5QTr6ht5dvNbbDVweH3g"
    "S+1httx6ApclriuMXPv2FJqC6vAqVs77Vovh1uoenniOvy/Xj2it38ayT2fRGjalLFFPLy3mxso5zJ8+mfxsJ+7zGr+pvZPm"
    "Ti97j9Wwfc++QWtdDz7fFuWtm+qYZMD8frrbza+P5Ay7Vik5Vz4khluolBG8tuCb3mlvYIS//HwGnm7LiEvUIynRl2lhXr3+"
    "lCH4Dxs0VmwrJTEQTxqeI4+kSpsQ8P29U6nv0WuEyY4e3lt0iKo+41wC8IsKfLy/+IQh+HMBE2s+KR4ReIQYSg0OXaJuDZm4"
    "b9cMfFG9cMm1RNl83TGeqTiFdl6ajgV4hznOz6/0sOn6U7o1D9AZVqj+oIyOkDziEr3krF4lRrMJsdIV4JUFR5JKZsky1MSG"
    "425+fyqPQEQeFXi7GuP+KR2sndlsCLwP/D3byjjQbh3V/gTJuWJVFwjnaHZgTncEefnaYxTahi6iBGO9RYv/O5fNZy0OumNS"
    "SvB2JcHC/AC3l3ZxR3EXdtPQew3PBUys2F5Gjdc8us0ZQvgk54pVB0HMHu0OzHGWCP91ZS1V49KrvlgCTvht1PqtNHb37h8C"
    "MMsJCjKiTMkMMSUzrFN1Ru3jBjvf/6SY9pByMTtTjknOFQ++hhDLL2b7qSwSrJ7SxOPlHjKUi98dmqoFozL/uD+PF464Ruzw"
    "9A6fHYpl1lxVQvqLi9l7K5DY0+HgjTO5uMwxpjt7kmjzWLRYAjbXZfPAR6XsbNAGYBv9niQBv5HGLV+jRZRQs0BkXOTe2/5j"
    "E7QQD01pZnlZOw5T/KKA+6IKr9dlsfFoDqeHSW+HvSFLSlwhATjufeDnEmL9WIAf6NSsSpwb8r3cXORlYZ6fUntkWKBP+818"
    "3mxnq8fBhw1a2szuKHejHQ3u3DpTAshevtoZl8O1IOWOFXijUOeyRJmeGaLIHibHHEOVe++PC4m2kIInYOaY10JnSLnkW/ES"
    "kljW8/G2t/pXauY991cjeOlSgf827UMU8Fn3zq3XAaI/1RM+fOCQpXyuCyGuvpzBA+2mmHJ7+Fxtx8CXpnodTpblMeCdyxh8"
    "RJaku7yfv1ene20OgL17E+Hyqa+bE6pbkph3uY28JEl3Bj7e8vFAyPri35EjInL04LuWGRVtQBVCWC6HNZ+Q5cXdH2/ZP5KX"
    "p8lYem+hqqr/AuIeIYT6Jwj+qIT8ZGDn+2+O5u3xCzX2ZdXFqkh8F8GNQAVC5ALWbxN4gQhIAg/QIERipySL/w1+tG1/Omz/"
    "DwuTqWDH5fH1AAAAAElFTkSuQmCC")


def gui_available():
    import importlib.util
    if importlib.util.find_spec("tkinter") is None:
        return False
    if not IS_WIN and sys.platform != "darwin" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return False
    return True


def worker_command(args):
    """Command that runs this tool with args, for both the .py file and packaged builds."""
    if getattr(sys, "frozen", False):
        return [sys.executable] + args
    return [sys.executable, os.path.abspath(__file__)] + args


def open_in_file_manager(path):
    try:
        if IS_WIN:
            os.startfile(path)
        elif sys.platform == "darwin":
            subprocess.Popen(["open", path])
        else:
            subprocess.Popen(["xdg-open", path])
    except Exception:
        pass


class Job:
    """One run of this tool in the background, with administrator rights when it reads a drive."""

    def __init__(self, args, needs_admin, on_exit, secret=None):
        import tempfile
        import threading
        self.dir = tempfile.mkdtemp(prefix="meetchi_")
        self.status = os.path.join(self.dir, "status.json")
        self.stopf = os.path.join(self.dir, "stop")
        self.log = os.path.join(self.dir, "log.txt")
        open(self.log, "w").close()
        extra = ["--status", self.status, "--stop-file", self.stopf, "--log", self.log]
        if secret:              # a password or recovery key: a private one-time file the worker deletes
            sp = os.path.join(self.dir, "secret")
            fd = os.open(sp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(secret)
            extra += ["--secret-file", sp]
        if not IS_WIN and hasattr(os, "getuid") and os.getuid() != 0:
            extra += ["--owner", "%d:%d" % (os.getuid(), os.getgid())]
        self.cmd = worker_command(extra + args)
        self.needs_admin, self.on_exit = needs_admin, on_exit
        self.returncode = None
        self.log_pos = 0
        threading.Thread(target=self._run, daemon=True).start()

    def _note(self, text):
        with open(self.log, "a", encoding="utf-8") as f:
            f.write(text + "\n")

    def _run(self):
        import shlex
        import shutil
        quiet = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            if IS_WIN or is_admin() or not self.needs_admin:
                kw = {"creationflags": 0x08000000} if IS_WIN else {}       # no console window
                self.returncode = subprocess.call(self.cmd, **dict(quiet, **kw))
            elif sys.platform == "darwin":
                sh = " ".join(shlex.quote(c) for c in self.cmd)
                script = 'do shell script "%s" with administrator privileges' % (
                    sh.replace("\\", "\\\\").replace('"', '\\"'))
                self.returncode = subprocess.call(["osascript", "-e", script], **quiet)
                if self.returncode and not os.path.exists(self.status):
                    self._note("Administrator permission was not given.")
                    self.returncode = 126
            elif shutil.which("pkexec"):
                self.returncode = subprocess.call(["pkexec"] + self.cmd, **quiet)
                if self.returncode in (126, 127) and not os.path.exists(self.status):
                    self._note("Administrator permission was not given.")
            else:
                self._note("Reading a whole drive needs administrator rights. Start this program with sudo.")
                self.returncode = 126
        except Exception as e:
            self._note("Could not start: %s" % e)
            self.returncode = 1
        self.on_exit(self.returncode)

    def stop(self):
        open(self.stopf, "w").close()

    def read_status(self):
        import json
        try:
            with open(self.status) as f:
                return json.load(f)
        except (OSError, ValueError):
            return None

    def new_log(self):
        try:
            with open(self.log, encoding="utf-8", errors="replace") as f:
                f.seek(self.log_pos)
                text = f.read()
                self.log_pos = f.tell()
            return text
        except OSError:
            return ""


def read_reports(outdir):
    """Rows from every report the recover command wrote: (key, path, size, modified, condition, ok)."""
    rows = []
    try:
        names = sorted(n for n in os.listdir(outdir) if n.endswith("_report.csv") and n != "carve_report.csv")
    except OSError:
        return rows
    for n in names:
        with open(os.path.join(outdir, n), encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                path = r.get("Path", "")
                key = (r["State"] + "/" + path) if r.get("State") else path
                cond = r.get("Condition", "")
                try:
                    size = int(r.get("Size") or 0)
                except ValueError:
                    size = 0
                rows.append((key, path if not r.get("State") else r["State"] + "/" + path, size,
                             r.get("Modified", ""), cond, "missing" not in cond))
    return rows


def config_dir():
    if IS_WIN:
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Application Support")
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    d = os.path.join(base, "Meetchi")
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        pass
    return d


def category_of(name):
    ext = os.path.splitext(name)[1].lower().lstrip(".")
    for cat in ("photos", "videos", "music", "documents", "archives", "email"):
        if ext in EXT_GROUPS[cat].split(","):
            return cat
    return "other"


# ---- drives, described the way people recognise them

def _ps(script, timeout=90):
    r = subprocess.run(["powershell", "-NoProfile", "-Command", script], capture_output=True, text=True,
                       timeout=timeout, creationflags=0x08000000)
    return r.stdout


WIN_DRIVES_PS = r"""
$pd = @{}; Get-PhysicalDisk | ForEach-Object { $pd[[string]$_.DeviceId] = $_ }
@(Get-Disk | ForEach-Object {
  $d = $_; $p = $pd[[string]$d.Number]
  $vols = @(Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue | ForEach-Object {
    $v = $null
    if ($_.DriveLetter) { $v = Get-Volume -DriveLetter $_.DriveLetter -ErrorAction SilentlyContinue }
    [pscustomobject]@{ Letter = [string]$_.DriveLetter; Size = $_.Size; Label = [string]$v.FileSystemLabel;
                       FS = [string]$v.FileSystem; Free = $v.SizeRemaining }
  })
  [pscustomobject]@{ Number = $d.Number; Name = [string]$d.FriendlyName; Size = $d.Size; Bus = [string]$d.BusType;
                     Media = [string]$p.MediaType; Health = [string]$d.HealthStatus;
                     System = [bool]($d.IsSystem -or $d.IsBoot); Vols = $vols }
}) | ConvertTo-Json -Depth 4
"""


def _drive(path, name, size, kind="", health="", system=False, volumes=None, used=None):
    return {"path": path, "name": name or "Unknown drive", "size": size or 0, "kind": kind, "health": health,
            "system": system, "volumes": volumes or [], "used": used}


def describe_drives():
    """Drives with names, letters, labels, used space, type and health, best effort per system."""
    import json
    out = []
    try:
        if IS_WIN:
            data = json.loads(_ps(WIN_DRIVES_PS) or "[]")
            if isinstance(data, dict):
                data = [data]
            for d in sorted(data, key=lambda x: int(x.get("Number") or 0)):
                vols, used = [], 0
                for v in d.get("Vols") or []:
                    letter = (v.get("Letter") or "").replace("\x00", "").strip()     # no letter comes as a NUL
                    label = (v.get("Label") or "").replace("\x00", "").strip()
                    if letter or label:
                        vols.append({"letter": letter, "label": label,
                                     "fs": v.get("FS") or "", "size": v.get("Size") or 0, "free": v.get("Free")})
                    if v.get("Free") is not None and v.get("Size"):
                        used += max(0, int(v["Size"]) - int(v["Free"]))
                media = d.get("Media") or ""
                kind = " ".join(x for x in (d.get("Bus"), media) if x and x not in ("Unspecified", "Unknown"))
                out.append(_drive("\\\\.\\PhysicalDrive%s" % d.get("Number"), d.get("Name"), int(d.get("Size") or 0),
                                  kind, d.get("Health") or "", bool(d.get("System")), vols, used or None))
        elif sys.platform == "darwin":
            import plistlib
            lst = plistlib.loads(subprocess.run(["diskutil", "list", "-plist"], capture_output=True,
                                                timeout=60).stdout)
            for disk in lst.get("AllDisksAndPartitions", []):
                ident = disk.get("DeviceIdentifier", "")
                try:
                    info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", ident], capture_output=True,
                                                         timeout=60).stdout)
                except Exception:
                    info = {}
                if info.get("VirtualOrPhysical") == "Virtual" or "synthesized" in str(info.get("DeviceTreePath", "")):
                    continue
                vols = [{"letter": "", "label": p.get("VolumeName", ""), "fs": p.get("Content", ""),
                         "size": p.get("Size", 0), "free": None}
                        for p in disk.get("Partitions", []) if p.get("VolumeName")]
                kind = " ".join(x for x in (info.get("BusProtocol"), "SSD" if info.get("SolidState") else "")
                                if x)
                out.append(_drive("/dev/r" + ident, info.get("MediaName") or ident, disk.get("Size", 0), kind,
                                  info.get("SMARTStatus", ""), bool(info.get("Internal")) and ident == "disk0", vols))
        else:
            cols = "NAME,SIZE,MODEL,TRAN,TYPE,FSTYPE,LABEL,MOUNTPOINT,ROTA,FSUSED"
            r = subprocess.run(["lsblk", "-J", "-b", "-o", cols], capture_output=True, text=True, timeout=60)
            if r.returncode:
                r = subprocess.run(["lsblk", "-J", "-b", "-o", cols.rsplit(",", 1)[0]], capture_output=True,
                                   text=True, timeout=60)
            for d in json.loads(r.stdout or "{}").get("blockdevices", []):
                if d.get("type") != "disk" or not int(d.get("size") or 0) or \
                        d["name"].startswith(("zram", "loop", "ram")):
                    continue
                vols, used, system = [], 0, False
                for c in d.get("children") or []:
                    mp = c.get("mountpoint") or ""
                    system = system or mp in ("/", "/boot", "/boot/efi")
                    if c.get("label") or mp or c.get("fstype"):
                        vols.append({"letter": mp, "label": c.get("label") or "", "fs": c.get("fstype") or "",
                                     "size": int(c.get("size") or 0), "free": None})
                    used += int(c.get("fsused") or 0)
                rota = d.get("rota")
                kind = " ".join(x for x in ((d.get("tran") or "").upper(),
                                            "SSD" if rota in (False, "0", 0) else "HDD") if x)
                out.append(_drive("/dev/" + d["name"], (d.get("model") or "").strip() or d["name"],
                                  int(d.get("size") or 0), kind, "", system, vols, used or None))
    except Exception:
        out = []
    if not out:
        out = [_drive(p, desc, size) for p, desc, size in list_disks()]
    return out


def disk_of_path(path):
    """Physical drive a folder is on, in the same form as describe_drives() paths, or None."""
    p = os.path.abspath(path)
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    try:
        if IS_WIN:
            letter = os.path.splitdrive(p)[0].rstrip(":")
            if len(letter) != 1:
                return None                         # network share
            n = _ps("(Get-Partition -DriveLetter %s).DiskNumber" % letter, 30).strip()
            return "\\\\.\\PhysicalDrive%s" % n if n.isdigit() else None
        if sys.platform == "darwin":
            import plistlib
            dev = subprocess.run(["df", "-P", p], capture_output=True, text=True).stdout.splitlines()[-1].split()[0]
            info = plistlib.loads(subprocess.run(["diskutil", "info", "-plist", dev], capture_output=True).stdout)
            whole = info.get("ParentWholeDisk", "")
            stores = info.get("APFSPhysicalStores") or []
            if stores:
                pstore = stores[0].get("APFSPhysicalStore", "")
                whole = re.sub(r"s\d+$", "", pstore) or whole
            return "/dev/r" + whole if whole else None
        st = os.stat(p)
        sysp = os.path.realpath("/sys/dev/block/%d:%d" % (os.major(st.st_dev), os.minor(st.st_dev)))
        if os.path.exists(os.path.join(sysp, "partition")):
            sysp = os.path.dirname(sysp)
        return "/dev/" + os.path.basename(sysp) if os.path.exists(sysp) else None
    except Exception:
        return None


def same_disk(source, dest):
    """True when the destination folder is on the drive being recovered."""
    if not source or not is_device(source):
        return False
    d = disk_of_path(dest)
    if not d:
        return False
    src = source
    if IS_WIN and re.match(r"^\\\\\.\\[A-Za-z]:$", src):
        n = _ps("(Get-Partition -DriveLetter %s).DiskNumber" % src[4], 30).strip()
        src = "\\\\.\\PhysicalDrive%s" % n
    norm = lambda x: x.replace("/dev/rdisk", "/dev/disk").lower()
    return norm(src) == norm(d)


def _check_same_disk(sources, dest, allow=False):
    if allow:
        return
    for s in sources:
        if same_disk(s, dest):
            sys.exit(
                "Refusing to write to the same physical drive being recovered (%s -> %s).\n"
                "Choose a destination on a different drive, or pass --allow-same-disk to override." % (s, dest)
            )


# ---- keeping the computer awake, and telling the user when it's done

class Awake:
    def __init__(self):
        self.proc = None

    def start(self):
        try:
            if IS_WIN:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
            elif sys.platform == "darwin":
                self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
            else:
                import shutil
                if shutil.which("systemd-inhibit"):
                    self.proc = subprocess.Popen(["systemd-inhibit", "--what=idle:sleep", "--who=Meetchi",
                                                  "--why=Recovering files", "--mode=block", "sleep", "infinity"],
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            self.proc = None

    def stop(self):
        try:
            if IS_WIN:
                import ctypes
                ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            if self.proc:
                self.proc.terminate()
        except Exception:
            pass
        self.proc = None


def notify(root, title, text):
    try:
        root.bell()
        if IS_WIN:
            import ctypes
            ctypes.windll.user32.FlashWindow(int(root.wm_frame(), 16), True)
        elif sys.platform == "darwin":
            subprocess.Popen(["osascript", "-e", 'display notification "%s" with title "%s"' % (
                text.replace('"', "'"), title.replace('"', "'"))])
        else:
            import shutil
            if shutil.which("notify-send"):
                subprocess.Popen(["notify-send", title, text])
    except Exception:
        pass


def pil_available():
    try:
        __import__("PIL.ImageTk")
        return True
    except Exception:
        return False


def summarise(dest):
    """Counts from every report in the results folder, for the finish screen."""
    s = {"files": 0, "bytes": 0, "damaged": [], "cats": {}, "carved": 0}
    reports = []
    try:
        reports = [os.path.join(dest, n) for n in os.listdir(dest) if n.endswith("_report.csv")]
    except OSError:
        pass
    carve = os.path.join(dest, "Carved", "carve_report.csv")
    if os.path.exists(carve):
        reports.append(carve)
    for rp in reports:
        with open(rp, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                saved = r.get("Saved as", r.get("File", ""))
                if not saved or saved.startswith("FAILED"):
                    continue
                path = r.get("Path") or r.get("File") or ""
                try:
                    size = int(r.get("Size") or 0)
                except ValueError:
                    size = 0
                s["files"] += 1
                s["bytes"] += size
                if rp == carve:
                    s["carved"] += 1
                cat = category_of(path)
                c = s["cats"].setdefault(cat, [0, 0])
                c[0] += 1
                c[1] += size
                if r.get("Condition", "good") != "good":
                    s["damaged"].append((path, r.get("Condition", "")))
    return s


COPIES_DIR = "Copies of other files"
REPORT_NAME = "Meetchi report.html"


def recovered_files(dest):
    """Every recovered file under the results folder (not reports, not moved copies)."""
    out = []
    for root, dirs, files in os.walk(dest):
        rel_root = os.path.relpath(root, dest)
        if rel_root.split(os.sep)[0] == COPIES_DIR:
            continue
        for n in files:
            if root == dest and (n.endswith(".csv") or n == REPORT_NAME or n.startswith(".meetchi")):
                continue
            if n == "carve_report.csv":
                continue
            out.append(os.path.join(root, n))
    return out


def find_duplicates(dest, progress=None, workers=None):
    """Groups of identical files: [(the one to keep, [copies])]. Same size first, then 64 KiB prefix, then SHA-1."""
    from concurrent.futures import ThreadPoolExecutor
    max_w = workers or min(8, (os.cpu_count() or 2) * 2)
    by_size = {}
    for p in recovered_files(dest):
        try:
            sz = os.path.getsize(long_path(p))
        except OSError:
            continue
        if sz:
            by_size.setdefault(sz, []).append(p)
    # Fast pre-filter: parallel 64 KiB prefix hash for files sharing a size
    def _prefix_hash(item):
        sz, p = item
        try:
            with open(long_path(p), "rb") as f:
                return sz, p, hashlib.sha1(f.read(65536)).digest()
        except OSError:
            return None

    by_prefix = {}
    candidates = [(sz, p) for sz, lst in by_size.items() if len(lst) > 1 for p in lst]
    if max_w > 1 and len(candidates) > 1:
        with ThreadPoolExecutor(max_workers=max_w) as ex:
            pref_res = ex.map(_prefix_hash, candidates)
    else:
        pref_res = map(_prefix_hash, candidates)
    for item in pref_res:
        if item is not None:
            sz, p, ph = item
            by_prefix.setdefault((sz, ph), []).append(p)

    def _full_hash(item):
        sz, p = item
        h = hashlib.sha1()
        try:
            with open(long_path(p), "rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
            return sz, p, h.hexdigest()
        except OSError:
            return None

    groups = {}
    todo = [(sz, p) for (sz, _ph), lst in by_prefix.items() if len(lst) > 1 for p in lst]
    if max_w > 1 and len(todo) > 1:
        with ThreadPoolExecutor(max_workers=max_w) as ex:
            for n, res in enumerate(ex.map(_full_hash, todo)):
                if res is not None:
                    sz, p, digest = res
                    groups.setdefault((sz, digest), []).append(p)
                if progress:
                    progress(n + 1, len(todo))
    else:
        for n, item in enumerate(todo):
            res = _full_hash(item)
            if res is not None:
                sz, p, digest = res
                groups.setdefault((sz, digest), []).append(p)
            if progress:
                progress(n + 1, len(todo))

    def rank(p):
        r = os.path.relpath(p, dest).replace(os.sep, "/")
        lower = "/" + r.lower() + "/"
        return (("/deleted/" in lower) + ("/carved/" in lower) * 2 + ("/snapshots/" in lower), len(r), r)
    out = []
    for lst in groups.values():
        if len(lst) > 1:
            lst.sort(key=rank)
            out.append((lst[0], lst[1:]))
    return out


def move_copies(dest, dups):
    import shutil
    moved = 0
    for keep, copies in dups:
        for c in copies:
            rel = os.path.relpath(c, dest)
            target = os.path.join(dest, COPIES_DIR, rel)
            try:
                os.makedirs(long_path(os.path.dirname(target)), exist_ok=True)
                shutil.move(long_path(c), long_path(target))
                moved += 1
            except OSError:
                pass
    return moved


def write_html_report(dest):
    """A page summarising the recovery, with every file listed and linked. Returns its path."""
    import html
    from urllib.parse import quote
    s = summarise(dest)
    rows = []
    reports = []
    try:
        reports = sorted(os.path.join(dest, n) for n in os.listdir(dest) if n.endswith("_report.csv"))
    except OSError:
        pass
    carve = os.path.join(dest, "Carved", "carve_report.csv")
    if os.path.exists(carve):
        reports.append(carve)
    tops = [d for d in os.listdir(dest) if os.path.isdir(os.path.join(dest, d))] if os.path.isdir(dest) else []
    existing_rels = set()
    for root_dir, _dirs, files in os.walk(dest):
        for fn in files:
            existing_rels.add(os.path.relpath(os.path.join(root_dir, fn), dest).replace(os.sep, "/"))
    for rp in reports:
        prefix = os.path.basename(rp)[:-len("_report.csv")]
        with open(long_path(rp), encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                saved = r.get("Saved as") if rp != carve else r.get("File")
                if not saved or saved.startswith("FAILED") or saved.endswith("(from earlier run)"):
                    continue
                path = ((r.get("State") + "/") if r.get("State") else "") + (r.get("Path") or r.get("File") or "")
                saved_norm = saved.replace(os.sep, "/")
                cands = ["Carved/" + saved_norm] if rp == carve else \
                    [saved_norm, prefix + "/" + saved_norm] + [t + "/" + saved_norm for t in tops]
                cands += [COPIES_DIR + "/" + c for c in cands]
                real = next((c for c in cands if c in existing_rels), None)
                link = quote(real) if real else ""
                rows.append((path, r.get("Size", ""), r.get("Modified", ""), r.get("Condition", "good"), link,
                             category_of(path)))
    names = dict(CATS)
    cats = "".join("<tr><td>%s</td><td>%d</td><td>%s</td></tr>" % (html.escape(names.get(c, c.title())), n, human(sz))
                   for c, (n, sz) in sorted(s["cats"].items(), key=lambda kv: -kv[1][0]))
    body = []
    for path, size, mod, cond, link, cat in rows:
        try:
            hs = human(int(size))
        except ValueError:
            hs = size
        name = html.escape(path)
        cell = '<a href="%s">%s</a>' % (link, name) if link else name
        body.append('<tr data-c="%s" class="%s"><td>%s</td><td data-s="%s">%s</td><td>%s</td><td>%s</td></tr>' % (
            cat, "ok" if cond == "good" else "bad", cell, html.escape(str(size or 0)), hs, html.escape(mod or ""), html.escape(tr(cond))))
    page = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>Meetchi report</title>
<style>
body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:24px;color:#163a3d;background:#f4f7f6}
h1{color:#0e6b6f;margin:0 0 4px}.muted{color:#66807f}table{border-collapse:collapse;background:#fff}
td,th{padding:5px 10px;border-bottom:1px solid #e2ebe9;text-align:left;font-size:14px}
th{background:#e6f0ee;cursor:pointer}tr.bad td{color:#a4541a}#q{padding:6px;width:320px;margin:12px 0}
.cards td{font-size:15px}
</style></head><body>
<h1>Meetchi recovery report</h1>
<div class="muted">%s &middot; saved in %s</div>
<h2>%d files recovered (%s)</h2>
<table class="cards"><tr><th>Kind</th><th>Files</th><th>Size</th></tr>%s</table>
<p>%s</p>
<input id="q" placeholder="Search names and folders" oninput="f()">
<label><input type="checkbox" id="bad" onchange="f()"> Only files that may be damaged</label>
<table id="t"><thead><tr><th onclick="s(0)">File</th><th onclick="s(1)">Size</th><th onclick="s(2)">Modified</th>
<th onclick="s(3)">Condition</th></tr></thead><tbody>%s</tbody></table>
<script>
function f(){var q=document.getElementById('q').value.toLowerCase(),b=document.getElementById('bad').checked;
for(var r of document.querySelectorAll('#t tbody tr')){var t=r.cells[0].textContent.toLowerCase();
r.style.display=(t.indexOf(q)>=0&&(!b||r.className=='bad'))?'':'none';}}
var dir=1;function s(c){var tb=document.querySelector('#t tbody'),rs=Array.from(tb.rows);dir=-dir;
rs.sort(function(a,b){var x=c==1?+a.cells[1].dataset.s:a.cells[c].textContent,y=c==1?+b.cells[1].dataset.s:b.cells[c].textContent;
return (x>y?1:x<y?-1:0)*dir});rs.forEach(function(r){tb.appendChild(r)});}
</script></body></html>""" % (
        html.escape(time.strftime("%d %B %Y %H:%M")), html.escape(dest), s["files"], human(s["bytes"]), cats,
        ("%d files may be damaged (shown in orange)." % len(s["damaged"])) if s["damaged"] else "All recovered files look complete.",
        "\n".join(body))
    out = os.path.join(dest, REPORT_NAME)
    with open(long_path(out), "w", encoding="utf-8") as f:
        f.write(page)
    return out


def sha256_file(path):
    """Return hex SHA-256 digest of a file, or None if unreadable."""
    h = hashlib.sha256()
    try:
        with open(long_path(path), "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def write_json_manifest(dest, include_sha256=False, workers=None):
    """Write manifest.json (and optional SHA256SUMS.txt) from recovery/carve CSV reports."""
    import json
    from concurrent.futures import ThreadPoolExecutor
    s = summarise(dest)
    reports = []
    try:
        reports = sorted(os.path.join(dest, n) for n in os.listdir(dest) if n.endswith("_report.csv"))
    except OSError:
        pass
    carve = os.path.join(dest, "Carved", "carve_report.csv")
    if os.path.exists(carve):
        reports.append(carve)
    tops = [d for d in os.listdir(dest) if os.path.isdir(os.path.join(dest, d))] if os.path.isdir(dest) else []
    existing_rels = set()
    for root_dir, _dirs, files in os.walk(dest):
        for fn in files:
            existing_rels.add(os.path.relpath(os.path.join(root_dir, fn), dest).replace(os.sep, "/"))
    entries = []
    for rp in reports:
        prefix = os.path.basename(rp)[:-len("_report.csv")]
        with open(long_path(rp), encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                saved = r.get("Saved as") if rp != carve else r.get("File")
                if not saved or saved.startswith("FAILED") or saved.endswith("(from earlier run)"):
                    continue
                path = ((r.get("State") + "/") if r.get("State") else "") + (r.get("Path") or r.get("File") or "")
                saved_norm = saved.replace(os.sep, "/")
                cands = ["Carved/" + saved_norm] if rp == carve else \
                    [saved_norm, prefix + "/" + saved_norm] + [t + "/" + saved_norm for t in tops]
                cands += [COPIES_DIR + "/" + c for c in cands]
                real = next((c for c in cands if c in existing_rels), None)
                try:
                    sz = int(r.get("Size", 0) or 0)
                except ValueError:
                    sz = 0
                entries.append({
                    "path": path,
                    "saved_as": real or saved_norm,
                    "size": sz,
                    "modified": r.get("Modified", ""),
                    "condition": r.get("Condition", "good"),
                    "category": category_of(path),
                    "_exists": real is not None,
                })
    sums_path = None
    if include_sha256:
        max_w = workers or min(8, (os.cpu_count() or 2) * 2)
        to_hash = [(i, os.path.join(dest, e["saved_as"])) for i, e in enumerate(entries) if e["_exists"]]
        if max_w > 1 and len(to_hash) > 1:
            with ThreadPoolExecutor(max_workers=max_w) as ex:
                digests = list(ex.map(lambda item: sha256_file(item[1]), to_hash))
        else:
            digests = [sha256_file(item[1]) for item in to_hash]
        sum_lines = []
        for (idx, _p), dig in zip(to_hash, digests):
            if dig:
                entries[idx]["sha256"] = dig
                sum_lines.append("%s  %s\n" % (dig, entries[idx]["saved_as"]))
        sums_path = os.path.join(dest, "SHA256SUMS.txt")
        with open(long_path(sums_path), "w", encoding="utf-8") as sf:
            sf.writelines(sum_lines)
    for e in entries:
        e.pop("_exists", None)
    manifest = {
        "version": VERSION,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "outdir": os.path.abspath(dest),
        "summary": {
            "files": s["files"],
            "bytes": s["bytes"],
            "damaged_count": len(s["damaged"]),
            "categories": {k: {"files": v[0], "bytes": v[1]} for k, v in s["cats"].items()},
        },
        "entries": entries,
    }
    out = os.path.join(dest, "manifest.json")
    with open(long_path(out), "w", encoding="utf-8") as mf:
        json.dump(manifest, mf, indent=2)
    return out, sums_path


def cmd_report(a):
    p = write_html_report(a.outdir)
    print("Report: %s" % p)
    if getattr(a, "json", False) or getattr(a, "sha256", False):
        mp, sp = write_json_manifest(a.outdir, include_sha256=getattr(a, "sha256", False))
        print("Manifest: %s" % mp)
        if sp:
            print("SHA-256 : %s" % sp)
    if getattr(a, "verify", False):
        verify_directory(a.outdir, move_corrupt=getattr(a, "move_corrupt", False),
                         write_json=getattr(a, "json", False))


CORRUPT_DIR = "_Corrupt or incomplete"


def verify_file(path):
    """Structurally verify a recovered/carved file. Returns (status, detail).
    status is one of: 'valid', 'truncated', 'corrupt', 'unverified'."""
    ext = os.path.splitext(path)[1].lower().lstrip(".")
    lp = long_path(path)
    try:
        sz = os.path.getsize(lp)
    except OSError as e:
        return "corrupt", str(e)
    if sz == 0:
        return "corrupt", "empty file (0 bytes)"

    try:
        if ext in ("jpg", "jpeg"):
            with open(lp, "rb") as f:
                head = f.read(2)
                if head != b"\xff\xd8":
                    return "corrupt", "missing JPEG SOI header"
                f.seek(max(0, sz - 64))
                tail = f.read(64)
            if b"\xff\xd9" not in tail:
                return "truncated", "missing JPEG EOI marker"
            return "valid", "JPEG SOI/EOI ok"

        if ext == "png":
            with open(lp, "rb") as f:
                if f.read(8) != b"\x89PNG\r\n\x1a\n":
                    return "corrupt", "missing PNG signature"
                saw_ihdr = saw_iend = False
                while True:
                    hdr = f.read(8)
                    if not hdr:
                        break
                    if len(hdr) < 8:
                        return "truncated", "truncated PNG chunk header"
                    length = int.from_bytes(hdr[:4], "big")
                    ctype = hdr[4:8]
                    if length > 256 * MiB:
                        return "corrupt", "implausible PNG chunk length"
                    data = f.read(length)
                    crc_b = f.read(4)
                    if len(data) < length or len(crc_b) < 4:
                        return "truncated", "truncated PNG chunk data"
                    if zlib.crc32(ctype + data) != int.from_bytes(crc_b, "big"):
                        return "corrupt", "PNG CRC mismatch in %s" % ctype.decode("ascii", "replace")
                    if not saw_ihdr and ctype != b"IHDR":
                        return "corrupt", "first PNG chunk is not IHDR"
                    if ctype == b"IHDR":
                        saw_ihdr = True
                    elif ctype == b"IEND":
                        saw_iend = True
                        break
            if not saw_ihdr:
                return "corrupt", "missing PNG IHDR"
            if not saw_iend:
                return "truncated", "missing PNG IEND"
            return "valid", "PNG chunks and CRCs ok"

        if ext == "gif":
            with open(lp, "rb") as f:
                head = f.read(6)
                if head not in (b"GIF87a", b"GIF89a"):
                    return "corrupt", "missing GIF header"
                f.seek(max(0, sz - 16))
                tail = f.read(16)
            if not tail.rstrip(b"\x00").endswith(b";"):
                return "truncated", "missing GIF trailer"
            return "valid", "GIF header and trailer ok"

        if ext == "pdf":
            with open(lp, "rb") as f:
                head = f.read(1024)
                if b"%PDF-" not in head:
                    return "corrupt", "missing %PDF- header"
                f.seek(max(0, sz - 2048))
                tail = f.read(2048)
            if b"%%EOF" not in tail:
                return "truncated", "missing %%EOF marker"
            return "valid", "PDF header and EOF ok"

        if ext in ("zip", "docx", "xlsx", "pptx", "odt", "ods", "odp"):
            import zipfile
            try:
                with zipfile.ZipFile(lp, "r") as zf:
                    bad = zf.testzip()
                    if bad is not None:
                        return "corrupt", "bad CRC in archive member %s" % bad
                return "valid", "ZIP central directory and CRCs ok"
            except zipfile.BadZipFile as e:
                return "corrupt", "invalid ZIP: %s" % e

        if ext in ("sqlite", "db"):
            with open(lp, "rb") as f:
                if f.read(16) != b"SQLite format 3\x00":
                    return "corrupt", "missing SQLite header"
            import sqlite3
            try:
                uri = "file:%s?mode=ro" % path.replace("\\", "/").replace("?", "%3F").replace("#", "%23")
                conn = sqlite3.connect(uri, uri=True)
                try:
                    res = conn.execute("PRAGMA quick_check").fetchone()
                    if res and res[0] == "ok":
                        return "valid", "SQLite quick_check ok"
                    return "corrupt", "SQLite quick_check: %s" % (res[0] if res else "failed")
                finally:
                    conn.close()
            except sqlite3.Error as e:
                return "corrupt", "SQLite error: %s" % e

        if ext in ("wav", "avi", "webp"):
            with open(lp, "rb") as f:
                hdr = f.read(12)
            if len(hdr) < 12 or hdr[:4] != b"RIFF":
                return "corrupt", "missing RIFF header"
            declared = int.from_bytes(hdr[4:8], "little") + 8
            if sz < declared:
                return "truncated", "RIFF truncated (%d < %d)" % (sz, declared)
            return "valid", "RIFF size ok"

        if ext in ("mp4", "mov", "m4a", "3gp"):
            boxes = set()
            with open(lp, "rb") as f:
                pos = 0
                while pos + 8 <= sz:
                    f.seek(pos)
                    bh = f.read(8)
                    if len(bh) < 8:
                        break
                    bsz = int.from_bytes(bh[:4], "big")
                    btype = bh[4:8]
                    if bsz == 1:
                        ext_sz = f.read(8)
                        if len(ext_sz) < 8:
                            return "truncated", "truncated 64-bit MP4 box"
                        bsz = int.from_bytes(ext_sz, "big")
                    elif bsz == 0:
                        bsz = sz - pos
                    if bsz < 8 or pos + bsz > sz:
                        return "truncated", "truncated MP4 box %s" % btype.decode("ascii", "replace")
                    boxes.add(btype)
                    pos += bsz
            if b"ftyp" not in boxes:
                return "corrupt", "missing ftyp box"
            if b"moov" not in boxes or b"mdat" not in boxes:
                return "truncated", "missing moov or mdat box"
            return "valid", "MP4 ftyp/moov/mdat ok"

        if ext == "mp3":
            with open(lp, "rb") as f:
                head = f.read(4)
            if head[:3] == b"ID3" or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
                return "valid", "MP3 header ok"
            return "corrupt", "missing ID3 or MPEG sync"
    except OSError as e:
        return "corrupt", str(e)

    return "unverified", "format not checked"


def verify_directory(dest, move_corrupt=False, workers=None, write_json=False):
    """Verify all recovered/carved files in dest, write verify_report.csv, optionally move broken files."""
    import json
    import shutil
    from concurrent.futures import ThreadPoolExecutor
    files = [p for p in recovered_files(dest)
             if os.path.relpath(p, dest).split(os.sep)[0] != CORRUPT_DIR]
    max_w = workers or min(8, (os.cpu_count() or 2) * 2)
    if max_w > 1 and len(files) > 1:
        with ThreadPoolExecutor(max_workers=max_w) as ex:
            results = list(ex.map(verify_file, files))
    else:
        results = [verify_file(p) for p in files]

    counts = {"valid": 0, "truncated": 0, "corrupt": 0, "unverified": 0}
    rep_path = os.path.join(dest, "verify_report.csv")
    entries = []
    moved = 0
    with open(long_path(rep_path), "w", newline="", encoding="utf-8-sig") as rf:
        w = csv.writer(rf)
        w.writerow(["File", "Size", "Status", "Detail", "Moved to"])
        for p, (status, detail) in zip(files, results):
            counts[status] = counts.get(status, 0) + 1
            rel = os.path.relpath(p, dest)
            try:
                sz = os.path.getsize(long_path(p))
            except OSError:
                sz = 0
            moved_to = ""
            if move_corrupt and status in ("corrupt", "truncated"):
                target = os.path.join(dest, CORRUPT_DIR, rel)
                try:
                    os.makedirs(long_path(os.path.dirname(target)), exist_ok=True)
                    shutil.move(long_path(p), long_path(target))
                    moved_to = os.path.relpath(target, dest)
                    moved += 1
                except OSError:
                    pass
            w.writerow([rel, sz, status, detail, moved_to])
            entries.append({"file": rel.replace(os.sep, "/"), "size": sz, "status": status, "detail": detail,
                            "moved_to": moved_to.replace(os.sep, "/") if moved_to else ""})

    if write_json:
        jpath = os.path.join(dest, "verify_manifest.json")
        with open(long_path(jpath), "w", encoding="utf-8") as jf:
            json.dump({"version": VERSION, "summary": counts, "entries": entries}, jf, indent=2)

    print("Verified %d files: valid=%d, truncated=%d, corrupt=%d, unverified=%d" % (
        len(files), counts["valid"], counts["truncated"], counts["corrupt"], counts["unverified"]))
    if move_corrupt and moved:
        print("Moved %d broken files into '%s'." % (moved, CORRUPT_DIR))
    print("Verify report: %s" % rep_path)
    return counts, rep_path


def cmd_verify(a):
    verify_directory(a.outdir, move_corrupt=a.move_corrupt, workers=getattr(a, "workers", None),
                     write_json=getattr(a, "json", False))


def cmd_duplicates(a):
    dups = find_duplicates(a.outdir, workers=getattr(a, "workers", None))
    n = sum(len(c) for _k, c in dups)
    size = sum(os.path.getsize(c) for _k, cs in dups for c in cs)
    print("%d files are exact copies of other recovered files (%s)." % (n, human(size)))
    for keep, copies in dups[:50]:
        print("  %s" % os.path.relpath(keep, a.outdir))
        for c in copies:
            print("    same as: %s" % os.path.relpath(c, a.outdir))
    if a.move and n:
        print("Moved %d copies into '%s'." % (move_copies(a.outdir, dups), COPIES_DIR))


def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    if IS_WIN:
        try:                                  # crisp text on high-resolution screens
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    if IS_WIN and not is_admin():
        import ctypes
        args = worker_command(["gui"])
        params = subprocess.list2cmdline(args[1:])
        if ctypes.windll.shell32.ShellExecuteW(None, "runas", args[0], params, None, 1) > 32:
            return          # the elevated copy takes over
    root = tk.Tk()
    App(root, tk, ttk, filedialog, messagebox)
    root.mainloop()


# --------------------------------------------------------------------------
# languages: English text is the key; translations can live in this file or in
# JSON files under <settings folder>/languages/<code>.json ({"_name": "Español", ...})
# --------------------------------------------------------------------------

TA = {
    "_name": "தமிழ்",
    "%d  %s": "{0}  {1}",
    "%s…": "{0}…",
    "Drive": "டிரைவ்", "Options": "விருப்பங்கள்", "Scan": "ஸ்கேன்", "Choose files": "கோப்புகளைத் தேர்வுசெய்",
    "Done": "முடிந்தது", "All": "அனைத்தும்", "Photos": "புகைப்படங்கள்", "Videos": "வீடியோக்கள்",
    "Documents": "ஆவணங்கள்", "Music": "இசை", "Archives": "சுருக்கக் கோப்புகள்", "Email": "மின்னஞ்சல்",
    "Other": "மற்றவை", "Language": "மொழி", "%s (%d)": "{0} ({1})",
    "good": "நன்று", "possibly overwritten %d%%": "மேலெழுதப்பட்டிருக்கலாம் {0}%",
    "has unreadable sectors": "படிக்க முடியாத பகுதிகள் உள்ளன", "MFT entry damaged": "MFT பதிவு சேதமடைந்துள்ளது",
    "incomplete (cluster chain broken)": "முழுமையில்லை", "size differs from database": "அளவு வேறுபடுகிறது",
    "Tamil letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them "
    "properly.": "Linux-இல் தமிழ் எழுத்துகள் சரியாகத் தெரியாமல் போகலாம் (Tk கருவியின் வரம்பு). Windows, Mac-இல் "
                 "சரியாகத் தெரியும்.", "Appearance": "தோற்றம்", "Automatic": "தானியங்கி", "Light": "வெளிச்சம்", "Dark": "இருண்ட",
    "Recover files from hard drives, SSDs, USB sticks, memory cards and iPhone backups":
        "ஹார்ட் டிரைவ், SSD, USB ஸ்டிக், மெமரி கார்டு, iPhone காப்புப்பிரதிகளிலிருந்து கோப்புகளை மீட்டெடுங்கள்",
    "‹  Back": "‹  பின்செல்", "Next  ›": "அடுத்து  ›",
    "Which drive are your files on?": "உங்கள் கோப்புகள் எந்த டிரைவில் உள்ளன?",
    "Connect the drive first. If it clicks, grinds or does not spin, stop here and use a professional recovery "
    "service. If Windows offers to format the drive, always say no.":
        "முதலில் டிரைவை இணைக்கவும். அது கிளிக் சத்தம் இட்டால், உரசும் சத்தம் வந்தால் அல்லது சுழலவில்லை என்றால், "
        "இங்கேயே நிறுத்தி ஒரு தொழில்முறை மீட்பு சேவையை அணுகவும். டிரைவை ஃபார்மேட் செய்யுமாறு Windows கேட்டால், "
        "எப்போதும் வேண்டாம் என்று சொல்லுங்கள்.",
    "Contains": "உள்ளடக்கம்", "Size": "அளவு", "Used": "பயன்பாட்டில்", "Type": "வகை", "Health": "ஆரோக்கியம்",
    "Refresh": "புதுப்பி", "Or recover from:": "அல்லது இதிலிருந்து மீட்டெடு:",
    "iPhone/iPad backup…": "iPhone/iPad காப்புப்பிரதி…", "Disk image file…": "டிஸ்க் இமேஜ் கோப்பு…",
    "Drive letter…": "டிரைவ் எழுத்து…", "Check drive health": "டிரைவின் ஆரோக்கியத்தைச் சரிபார்",
    "nothing this computer can read": "இந்தக் கணினியால் படிக்கக்கூடியது எதுவும் இல்லை",
    "[your system drive]": "[உங்கள் கணினியின் முதன்மை டிரைவ்]",
    "This is the drive your computer runs from. Recovery from it is slower and less complete while it is in use, "
    "and you must save files to a different drive.":
        "உங்கள் கணினி இயங்குவது இந்த டிரைவிலிருந்துதான். அது பயன்பாட்டில் இருக்கும்போது மீட்பு மெதுவாகவும் "
        "முழுமையில்லாமலும் இருக்கும்; மீட்ட கோப்புகளை வேறொரு டிரைவில் சேமிக்க வேண்டும்.",
    "SSDs usually erase deleted files within moments (TRIM), so deleted files are rarely recoverable. Files on a "
    "damaged or unreadable SSD usually are.":
        "SSD-கள் நீக்கப்பட்ட கோப்புகளைப் பொதுவாகச் சில நொடிகளிலேயே அழித்துவிடும் (TRIM), எனவே நீக்கப்பட்ட "
        "கோப்புகளை மீட்பது அரிது. ஆனால் சேதமடைந்த அல்லது படிக்க முடியாத SSD-யில் உள்ள கோப்புகளைப் பெரும்பாலும் "
        "மீட்கலாம்.",
    "Windows reports this drive's health as '%s'. Choose 'It's slow, noisy or shows errors' on the next page.":
        "இந்த டிரைவின் நிலை '{0}' என்று Windows தெரிவிக்கிறது. அடுத்த பக்கத்தில் 'மெதுவாக இயங்குகிறது…' என்ற "
        "விருப்பத்தைத் தேர்வுசெய்யவும்.",
    "Selected: %s": "தேர்வு: {0}",
    "Backups found on this computer:": "இந்தக் கணினியில் கண்ட காப்புப்பிரதிகள்:",
    "Choose one of these, or another backup folder. It can also be a backup you recovered from another drive.":
        "இவற்றில் ஒன்றையோ வேறொரு காப்புப்பிரதி கோப்புறையையோ தேர்வுசெய்யவும். வேறொரு டிரைவிலிருந்து நீங்கள் "
        "மீட்டெடுத்த காப்புப்பிரதியாகவும் இருக்கலாம்.",
    "Choose the iPhone or iPad backup folder, or the Backup folder that holds several. It can also be a backup you "
    "recovered from another drive.":
        "iPhone அல்லது iPad காப்புப்பிரதி கோப்புறையையோ, பலவற்றைக் கொண்ட Backup கோப்புறையையோ தேர்வுசெய்யவும். "
        "வேறொரு டிரைவிலிருந்து நீங்கள் மீட்டெடுத்த காப்புப்பிரதியாகவும் இருக்கலாம்.",
    "On a Mac, give Meetchi Full Disk Access in System Settings > Privacy & Security if the folder appears empty.":
        "Mac-இல் கோப்புறை காலியாகத் தெரிந்தால், System Settings > Privacy & Security பகுதியில் Meetchi-க்கு "
        "Full Disk Access அனுமதி கொடுக்கவும்.",
    "iPhone or iPad backup folder": "iPhone அல்லது iPad காப்புப்பிரதி கோப்புறை",
    "No iPhone or iPad backup was found there. A backup folder contains a file called Manifest.plist.":
        "அங்கே iPhone அல்லது iPad காப்புப்பிரதி எதுவும் இல்லை. காப்புப்பிரதி கோப்புறையில் Manifest.plist என்ற "
        "கோப்பு இருக்கும்.",
    "iPhone/iPad backup in %s": "{0} இல் உள்ள iPhone/iPad காப்புப்பிரதி",
    "Choose a disk image file": "டிஸ்க் இமேஜ் கோப்பைத் தேர்வுசெய்யவும்",
    "Disk image %s": "டிஸ்க் இமேஜ் {0}",
    "Drive letter to recover from (for example E).": "மீட்டெடுக்க வேண்டிய டிரைவ் எழுத்து (எ.கா. E).",
    "Use this for a BitLocker drive after unlocking it in Windows.":
        "BitLocker டிரைவை Windows-இல் திறந்த பிறகு இதைப் பயன்படுத்தவும்.",
    "Drive %s:": "டிரைவ் {0}:",
    "Recovering from: %s": "மீட்டெடுக்கப்படுவது: {0}",
    "Where should recovered files be saved?": "மீட்ட கோப்புகளை எங்கே சேமிக்க வேண்டும்?",
    "Choose folder…": "கோப்புறையைத் தேர்வுசெய்…",
    "What are you looking for?": "நீங்கள் எதைத் தேடுகிறீர்கள்?", "Everything": "எல்லாம்",
    "Only files that were deleted": "நீக்கப்பட்ட கோப்புகள் மட்டும்",
    "How is the drive behaving?": "டிரைவ் எப்படி இயங்குகிறது?",
    "It works, but files are missing, deleted, or it shows as RAW / asks to be formatted":
        "இயங்குகிறது, ஆனால் கோப்புகள் காணவில்லை, நீக்கப்பட்டுவிட்டன, அல்லது RAW எனக் காட்டுகிறது / ஃபார்மேட் "
        "செய்யக் கேட்கிறது",
    "It's slow, freezes, makes noises or shows read errors  (Meetchi copies the whole drive first, then works on "
    "the copy)":
        "மெதுவாக இயங்குகிறது, உறைகிறது, சத்தம் இடுகிறது அல்லது படிப்புப் பிழைகள் காட்டுகிறது  (Meetchi முதலில் "
        "முழு டிரைவையும் நகலெடுத்து, அந்த நகலில் வேலை செய்யும்)",
    "Save the drive copy as:": "டிரைவ் நகலைச் சேமிக்கும் இடம்:",
    "Recover everything straight away, without showing the list first":
        "பட்டியலைக் காட்டாமல் எல்லாவற்றையும் உடனே மீட்டெடு",
    "Also run a deep scan for files whose names are lost (slow; finds photos, videos and documents by their "
    "content)":
        "பெயர்கள் தொலைந்த கோப்புகளுக்கும் ஆழ்ந்த ஸ்கேன் செய் (மெதுவானது; புகைப்படங்கள், வீடியோக்கள், ஆவணங்களை "
        "அவற்றின் உள்ளடக்கத்தைக் கொண்டு கண்டுபிடிக்கும்)",
    "Start scan  ›": "ஸ்கேன் தொடங்கு  ›", "▾  Advanced": "▾  மேம்பட்டவை", "▸  Advanced": "▸  மேம்பட்டவை",
    "The copy needs %s of free space, on a different healthy drive.":
        "இந்த நகலுக்கு வேறொரு நல்ல டிரைவில் {0} காலி இடம் தேவை.",
    "as much space as the drive": "டிரைவின் அளவுக்கு இணையான",
    "Folder to save recovered files": "மீட்ட கோப்புகளைச் சேமிக்கும் கோப்புறை",
    "Save the drive copy as": "டிரைவ் நகலைச் சேமிக்கும் இடம்",
    "This folder is on the drive you are recovering. Saving there would overwrite the files you want back. Choose "
    "a folder on another drive.":
        "இந்தக் கோப்புறை நீங்கள் மீட்டெடுக்கும் டிரைவிலேயே உள்ளது. அங்கே சேமித்தால் நீங்கள் திரும்பப் பெற "
        "விரும்பும் கோப்புகள் அழிந்துவிடும். வேறொரு டிரைவில் உள்ள கோப்புறையைத் தேர்வுசெய்யவும்.",
    "%s free there": "அங்கே {0} காலி இடம் உள்ளது",
    "Choose a folder to save the recovered files in.": "மீட்ட கோப்புகளைச் சேமிக்க ஒரு கோப்புறையைத் தேர்வுசெய்யவும்.",
    "Please choose a folder on a different drive from the one you are recovering.":
        "நீங்கள் மீட்டெடுக்கும் டிரைவ் அல்லாத வேறொரு டிரைவில் உள்ள கோப்புறையைத் தேர்வுசெய்யவும்.",
    "Can't use that folder: %s": "அந்தக் கோப்புறையைப் பயன்படுத்த முடியவில்லை: {0}",
    "Reading the iPhone backup": "iPhone காப்புப்பிரதியைப் படிக்கிறது",
    "Choose where to save the drive copy.": "டிரைவ் நகலை எங்கே சேமிப்பது என்று தேர்வுசெய்யவும்.",
    "The drive copy can't be saved on the drive being recovered.":
        "மீட்டெடுக்கப்படும் டிரைவிலேயே டிரைவ் நகலைச் சேமிக்க முடியாது.",
    "Only %s is free there but the copy needs %s. Continue anyway?":
        "அங்கே {0} மட்டுமே காலியாக உள்ளது, ஆனால் நகலுக்கு {1} தேவை. இருந்தாலும் தொடரவா?",
    "Copying the drive (bad areas last)": "டிரைவை நகலெடுக்கிறது (சேதமான பகுதிகள் கடைசியாக)",
    "Looking for files": "கோப்புகளைத் தேடுகிறது", "Recovering files": "கோப்புகளை மீட்டெடுக்கிறது",
    "Deep scan": "ஆழ்ந்த ஸ்கேன்", "Starting…": "தொடங்குகிறது…", "Stopping…": "நிறுத்துகிறது…",
    "You can leave this running. Meetchi keeps the computer awake and lets you know when it's done. If you stop "
    "it, it carries on from the same place next time.":
        "இதை இயங்க விட்டுவிடலாம். Meetchi கணினியைத் தூங்கவிடாமல் வைத்திருக்கும், முடிந்ததும் உங்களுக்குத் "
        "தெரிவிக்கும். நீங்கள் நிறுத்தினால், அடுத்த முறை அதே இடத்திலிருந்து தொடரும்.",
    "▸  Show details": "▸  விவரங்களைக் காட்டு", "▾  Hide details": "▾  விவரங்களை மறை",
    "Stop": "நிறுத்து", "Continue": "தொடர்", "Try again": "மீண்டும் முயல்",
    "%.1f%%    %s of %s    %s/s    about %s left    %s": "{0}%    {1} / {2}    {3}/வி    சுமார் {4} மீதம்    {5}",
    "Found so far:": "இதுவரை கிடைத்தவை:",
    "Stopped. Press Continue to carry on where it left off.":
        "நிறுத்தப்பட்டது. விட்ட இடத்திலிருந்து தொடர 'தொடர்' என்பதை அழுத்தவும்.",
    "This drive is encrypted, so its files can't be read directly.":
        "இந்த டிரைவ் மறையாக்கம் (encryption) செய்யப்பட்டுள்ளது, எனவே அதன் கோப்புகளை நேரடியாகப் படிக்க முடியாது.",
    "BitLocker: unlock it in Windows (enter the password or recovery key), then choose 'Drive letter' on the first "
    "page and enter its letter.":
        "BitLocker: Windows-இல் அதைத் திறக்கவும் (கடவுச்சொல் அல்லது மீட்பு விசையை உள்ளிடவும்), பிறகு முதல் "
        "பக்கத்தில் 'டிரைவ் எழுத்து' என்பதைத் தேர்வுசெய்து அதன் எழுத்தை உள்ளிடவும்.",
    "LUKS (Linux): unlock it with cryptsetup, then choose /dev/mapper/NAME.":
        "LUKS (Linux): cryptsetup மூலம் திறந்து, பிறகு /dev/mapper/NAME என்பதைத் தேர்வுசெய்யவும்.",
    "No readable iPhone or iPad backup was found there.":
        "அங்கே படிக்கக்கூடிய iPhone அல்லது iPad காப்புப்பிரதி எதுவும் இல்லை.",
    "No readable file system was found on this drive.":
        "இந்த டிரைவில் படிக்கக்கூடிய கோப்பு முறைமை (file system) எதுவும் இல்லை.",
    "Run a deep scan? It finds photos, videos and documents by their content and names them from the details "
    "inside them where it can.":
        "ஆழ்ந்த ஸ்கேன் செய்யவா? இது புகைப்படங்கள், வீடியோக்கள், ஆவணங்களை அவற்றின் உள்ளடக்கத்தைக் கொண்டு "
        "கண்டுபிடித்து, முடிந்தவரை அவற்றுக்குள் உள்ள விவரங்களைக் கொண்டு பெயரிடும்.",
    "Administrator permission is needed to read this drive.":
        "இந்த டிரைவைப் படிக்க நிர்வாகி (Administrator) அனுமதி தேவை.",
    "Something went wrong (code %s). Open 'Show details' to see why.":
        "ஏதோ தவறு நடந்தது (குறியீடு {0}). காரணத்தை அறிய 'விவரங்களைக் காட்டு' என்பதைத் திறக்கவும்.",
    "Scan finished: %d files found": "ஸ்கேன் முடிந்தது: {0} கோப்புகள் கிடைத்தன",
    "Recovery finished": "மீட்பு முடிந்தது",
    "choose files from the scan": "ஸ்கேனில் கிடைத்த கோப்புகளைத் தேர்வுசெய்ய", "carry on": "தொடர",
    "You have an unfinished recovery from %s:": "{0} அன்று தொடங்கிய முடிக்கப்படாத மீட்பு ஒன்று உள்ளது:",
    "saving to %s": "சேமிக்கும் இடம்: {0}", "Do you want to %s?": "{0} விரும்புகிறீர்களா?",
    "Found %d files (%s). Tick the ones you want back.":
        "{0} கோப்புகள் கிடைத்தன ({1}). திரும்பப் பெற விரும்புவதைத் தேர்வுசெய்யவும்.",
    "Search:": "தேடு:", "Still there": "இன்னும் உள்ளவை", "Deleted": "நீக்கப்பட்டவை",
    "Hide files that may be damaged": "சேதமடைந்திருக்கக்கூடிய கோப்புகளை மறை",
    "Name": "பெயர்", "Modified": "மாற்றிய தேதி", "Condition": "நிலை", "Folder": "கோப்புறை",
    "Preview": "முன்னோட்டம்", "Open": "திற", "Loading…": "ஏற்றுகிறது…",
    "Click a file to see its details.": "விவரங்களைப் பார்க்க ஒரு கோப்பைக் கிளிக் செய்யவும்.",
    "Tick all shown": "காட்டப்பட்ட அனைத்தையும் தேர்வுசெய்", "Untick all": "தேர்வுகளை நீக்கு",
    "Deep scan for more…": "மேலும் கண்டுபிடிக்க ஆழ்ந்த ஸ்கேன்…",
    "Recover ticked files  ›": "தேர்ந்தெடுத்தவற்றை மீட்டெடு  ›",
    "All folders (%d)": "அனைத்துக் கோப்புறைகளும் ({0})",
    "%d ticked (%s)%s": "{0} தேர்வு ({1}){2}",
    "(showing first 20,000; use search or folders to narrow)":
        "(முதல் 20,000 மட்டும் காட்டப்படுகிறது; தேடல் அல்லது கோப்புறைகளைக் கொண்டு குறைக்கவும்)",
    "Couldn't load a preview of this file.": "இந்தக் கோப்பின் முன்னோட்டத்தைக் காட்ட முடியவில்லை.",
    "No preview for this type here. Click Open to view it in its usual app.":
        "இந்த வகைக்கு இங்கே முன்னோட்டம் இல்லை. அதன் வழக்கமான செயலியில் பார்க்க 'திற' என்பதைக் கிளிக் செய்யவும்.",
    "Tick the files you want back first (click the box at the start of each row, or use 'Tick all shown').":
        "முதலில் திரும்பப் பெற விரும்பும் கோப்புகளைத் தேர்வுசெய்யவும் (ஒவ்வொரு வரிசையின் தொடக்கத்தில் உள்ள "
        "பெட்டியைக் கிளிக் செய்யவும், அல்லது 'காட்டப்பட்ட அனைத்தையும் தேர்வுசெய்' என்பதைப் பயன்படுத்தவும்).",
    "Recovering %d files": "{0} கோப்புகளை மீட்டெடுக்கிறது",
    "A deep scan reads the whole drive looking for photos, videos, music and documents by their content, including "
    "ones whose names are gone. It can take hours on a large drive. Start it?":
        "ஆழ்ந்த ஸ்கேன், பெயர்கள் தொலைந்தவை உட்பட புகைப்படங்கள், வீடியோக்கள், இசை, ஆவணங்களை அவற்றின் "
        "உள்ளடக்கத்தைக் கொண்டு தேட முழு டிரைவையும் படிக்கும். பெரிய டிரைவில் இதற்குப் பல மணிநேரம் ஆகலாம். தொடங்கவா?",
    "Recovered %d files (%s)": "{0} கோப்புகள் மீட்டெடுக்கப்பட்டன ({1})",
    "Saved in %s": "சேமித்த இடம்: {0}", "%d file": "{0} கோப்பு", "%d files": "{0} கோப்புகள்",
    "%d of these came from the deep scan and are in the Carved folder, named from the details inside them where "
    "possible.":
        "இவற்றில் {0} ஆழ்ந்த ஸ்கேனில் கிடைத்தவை; அவை Carved கோப்புறையில், முடிந்தவரை அவற்றுக்குள் உள்ள "
        "விவரங்களைக் கொண்டு பெயரிடப்பட்டுள்ளன.",
    "%d files may be damaged (part of them was unreadable or overwritten).":
        "{0} கோப்புகள் சேதமடைந்திருக்கலாம் (அவற்றின் ஒரு பகுதியைப் படிக்க முடியவில்லை அல்லது மேலெழுதப்பட்டுவிட்டது).",
    "Show them": "அவற்றைக் காட்டு", "All recovered files look complete.": "மீட்டெடுத்த அனைத்துக் கோப்புகளும் முழுமையாக உள்ளன.",
    "Open the folder": "கோப்புறையைத் திற", "Recover from another drive": "வேறொரு டிரைவிலிருந்து மீட்டெடு",
    "Files that may be damaged": "சேதமடைந்திருக்கக்கூடிய கோப்புகள்", "Close": "மூடு",
    "Checking the drive's health…": "டிரைவின் ஆரோக்கியம் சரிபார்க்கப்படுகிறது…",
    "Drive health": "டிரைவின் ஆரோக்கியம்", "Looks healthy": "நல்ல நிலையில் உள்ளது",
    "Some warning signs": "சில எச்சரிக்கை அறிகுறிகள்", "This drive is failing": "இந்த டிரைவ் பழுதடைந்து வருகிறது",
    "Health unknown": "நிலை தெரியவில்லை",
    "Open the report": "அறிக்கையைத் திற",
    "Checking for files that are copies of each other\u2026": "ஒன்றின் நகலான கோப்புகளைச் சரிபார்க்கிறது\u2026",
    "No file was recovered twice.": "எந்தக் கோப்பும் இருமுறை மீட்கப்படவில்லை.",
    "%d files are exact copies of other recovered files (%s).": "{0} கோப்புகள் மீட்கப்பட்ட மற்ற கோப்புகளின் சரியான நகல்கள் ({1}).",
    "Move the copies aside": "நகல்களை ஒதுக்கி வை",
    "Moved %d copies into the '%s' folder.": "{0} நகல்கள் '{1}' கோப்புறைக்கு நகர்த்தப்பட்டன.",
    "Copies of other files": "மற்ற கோப்புகளின் நகல்கள்",
    "Hide likely copies (%d)": "நகல்களாக இருக்கக்கூடியவற்றை மறை ({0})",
    "Photos as thumbnails\u2026": "புகைப்படங்களைச் சிறுபடங்களாகக் காட்டு\u2026",
    "Photos %d to %d of %d, loading\u2026": "புகைப்படங்கள் {0} முதல் {1} வரை, மொத்தம் {2}, ஏற்றுகிறது\u2026",
    "Photos %d to %d of %d (page %d of %d)": "புகைப்படங்கள் {0} முதல் {1} வரை, மொத்தம் {2} (பக்கம் {3}/{4})",
    "Next page  \u203a": "அடுத்த பக்கம்  \u203a",
    "\u2039  Previous page": "\u2039  முந்தைய பக்கம்",
    "Click a photo to tick or untick it.": "தேர்வுசெய்ய அல்லது நீக்க ஒரு புகைப்படத்தைக் கிளிக் செய்யவும்.",
    "(no preview)": "(முன்னோட்டம் இல்லை)",
    "There are no photos in the list as it is filtered now.": "இப்போதைய வடிகட்டலில் பட்டியலில் புகைப்படங்கள் இல்லை.",
    "This drive is locked with BitLocker. Enter its 48-digit recovery key.":
        "இந்த டிரைவ் BitLocker ஆல் பூட்டப்பட்டுள்ளது. அதன் 48 இலக்க மீட்பு விசையை உள்ளிடவும்.",
    "You can find it in your Microsoft account (aka.ms/myrecoverykey), on a printout, or in a file saved when "
    "BitLocker was turned on. A BitLocker password also works.":
        "அதை உங்கள் Microsoft கணக்கில் (aka.ms/myrecoverykey), அச்சிட்ட தாளில், அல்லது BitLocker இயக்கப்பட்டபோது "
        "சேமித்த கோப்பில் காணலாம். BitLocker கடவுச்சொல்லும் வேலை செய்யும்.",
    "This backup is encrypted. Enter the password that was set for it in iTunes or Finder ('Encrypt local "
    "backup'). It is not your iPhone passcode.":
        "இந்தக் காப்புப்பிரதி மறையாக்கப்பட்டுள்ளது. iTunes அல்லது Finder இல் ('Encrypt local backup') அமைத்த "
        "கடவுச்சொல்லை உள்ளிடவும். இது உங்கள் iPhone கடவுக்குறியீடு அல்ல.",
    "That didn't work. Check it and try again.": "அது வேலை செய்யவில்லை. சரிபார்த்து மீண்டும் முயலவும்.",
    "Repair a video\u2026": "வீடியோவைச் சரிசெய்\u2026",
    "A video won't play?": "வீடியோ இயங்கவில்லையா?",
    "Choose the video that won't play": "இயங்காத வீடியோவைத் தேர்வுசெய்யவும்",
    "Choose a video that plays": "இயங்கும் ஒரு வீடியோவைத் தேர்வுசெய்யவும்",
    "Save the repaired video as": "சரிசெய்த வீடியோவை இப்படிச் சேமி",
    "Now choose a video that does play, made by the same phone or camera with the same settings (for example "
    "another video from the same day). Meetchi copies its layout to rebuild the broken one.":
        "இப்போது அதே ஃபோன் அல்லது கேமராவில், அதே அமைப்புகளுடன் எடுத்த, இயங்கும் ஒரு வீடியோவைத் தேர்வுசெய்யவும் "
        "(உதாரணமாக அதே நாளில் எடுத்த மற்றொரு வீடியோ). உடைந்ததை மீண்டும் உருவாக்க Meetchi அதன் அமைப்பை நகலெடுக்கிறது.",
    "Choose a new name, so the original videos are kept.": "மூல வீடியோக்கள் அப்படியே இருக்க, புதிய பெயரைத் தேர்வுசெய்யவும்.",
    "This video couldn't be repaired:": "இந்த வீடியோவைச் சரிசெய்ய முடியவில்லை:",
    "Some videos found by the deep scan have lost their index and won't play. They are in Carved/Videos/Need repair. "
    "Use 'Repair a video' with a video from the same phone or camera that does play.":
        "ஆழ்ந்த தேடலில் கிடைத்த சில வீடியோக்கள் தங்கள் குறியீட்டை இழந்துவிட்டதால் இயங்காது. அவை Carved/Videos/Need repair "
        "இல் உள்ளன. அதே ஃபோன் அல்லது கேமராவின் இயங்கும் வீடியோவுடன் 'வீடியோவைச் சரிசெய்' ஐப் பயன்படுத்தவும்.",
    "Saved as %s": "{0} ஆகச் சேமிக்கப்பட்டது",
    "Recovering a NAS or RAID set? Connect all its drives and select them together (hold Ctrl, or Cmd on a "
    "Mac). One missing drive is fine for RAID 1, 5, 6 and 10.":
        "NAS அல்லது RAID தொகுப்பை மீட்கிறீர்களா? அதன் எல்லா டிரைவ்களையும் இணைத்து, அவற்றை ஒன்றாகத் தேர்வுசெய்யவும் "
        "(Ctrl அல்லது Mac இல் Cmd ஐ அழுத்திப் பிடிக்கவும்). RAID 1, 5, 6, 10 இல் ஒரு டிரைவ் இல்லாவிட்டாலும் பரவாயில்லை.",
    "%d drives together (a NAS or RAID set)": "{0} டிரைவ்கள் ஒன்றாக (NAS அல்லது RAID தொகுப்பு)",
    "%d disk images together (a NAS or RAID set)": "{0} டிஸ்க் இமேஜ்கள் ஒன்றாக (NAS அல்லது RAID தொகுப்பு)",
    "Choose a disk image file (several for a NAS or RAID set)":
        "டிஸ்க் இமேஜ் கோப்பைத் தேர்வுசெய்யவும் (NAS அல்லது RAID தொகுப்புக்குப் பல)",
    "With several drives, Meetchi reads them directly. Copying them first isn't available for drive sets yet.":
        "பல டிரைவ்கள் இருக்கும்போது Meetchi அவற்றை நேரடியாகப் படிக்கிறது. டிரைவ் தொகுப்புகளை முதலில் நகலெடுப்பது இன்னும் கிடைக்கவில்லை.",
    "Search the whole drive for deleted partitions and for what was on it before it was reformatted (slow)":
        "நீக்கப்பட்ட பகிர்வுகளையும், மறுவடிவமைப்புக்கு முன் டிரைவில் இருந்தவற்றையும் முழு டிரைவிலும் தேடு (மெதுவானது)",
    "Mac and NAS drives (APFS, Btrfs): read every block for more deleted files (slow)":
        "Mac, NAS டிரைவ்கள் (APFS, Btrfs): மேலும் நீக்கப்பட்ட கோப்புகளுக்கு ஒவ்வொரு பகுதியையும் படி (மெதுவானது)", "Select a drive in the list first.": "முதலில் பட்டியலில் ஒரு டிரைவைத் தேர்வுசெய்யவும்.",
    "Copy the drive first. Meetchi has chosen 'It's slow, freezes, makes noises or shows read errors' for you on "
    "the next page.":
        "முதலில் டிரைவை நகலெடுக்கவும். அடுத்த பக்கத்தில் 'மெதுவாக இயங்குகிறது…' என்ற விருப்பத்தை Meetchi "
        "உங்களுக்காகத் தேர்வுசெய்துவிட்டது.",
    "The drive's own self-check says it is failing.": "டிரைவின் சொந்தச் சுய பரிசோதனை அது பழுதடைந்து வருவதாகக் கூறுகிறது.",
    "%d areas of the disk can't be read and are waiting to be replaced (pending sectors).":
        "டிஸ்கின் {0} பகுதிகளைப் படிக்க முடியவில்லை; அவை மாற்றப்படக் காத்திருக்கின்றன (pending sectors).",
    "%d read errors the drive could not correct.": "டிரைவால் சரிசெய்ய முடியாத {0} படிப்புப் பிழைகள்.",
    "The drive has already replaced %d damaged areas (reallocated sectors).":
        "டிரைவ் ஏற்கனவே {0} சேதமடைந்த பகுதிகளை மாற்றியுள்ளது (reallocated sectors).",
    "%d errors on the connection between the drive and the computer. Try another cable or USB port.":
        "டிரைவுக்கும் கணினிக்கும் இடையிலான இணைப்பில் {0} பிழைகள். வேறொரு கேபிள் அல்லது USB போர்ட்டை முயற்சிக்கவும்.",
    "The SSD reports a critical warning.": "SSD ஒரு முக்கியமான எச்சரிக்கையைத் தெரிவிக்கிறது.",
    "The SSD has recorded %d media errors.": "SSD {0} மீடியா பிழைகளைப் பதிவு செய்துள்ளது.",
    "The SSD is worn out (%d%% of its rated life used).":
        "SSD தேய்ந்துவிட்டது (அதன் மதிப்பிடப்பட்ட ஆயுளில் {0}% பயன்படுத்தப்பட்டுவிட்டது).",
    "%d%% of the SSD's rated life is used.": "SSD-யின் மதிப்பிடப்பட்ட ஆயுளில் {0}% பயன்படுத்தப்பட்டுள்ளது.",
    "It is running hot (%d °C). Let it cool, and keep it out of enclosures without airflow.":
        "அது சூடாக இயங்குகிறது ({0} °C). குளிர விடவும்; காற்றோட்டம் இல்லாத பெட்டிகளில் வைக்க வேண்டாம்.",
    "Temperature %d °C.": "வெப்பநிலை {0} °C.",
    "It has been switched on for %s hours in total (about %.1f years).":
        "இது மொத்தம் {0} மணிநேரம் இயங்கியுள்ளது (சுமார் {1} ஆண்டுகள்).",
    "No warning signs found.": "எச்சரிக்கை அறிகுறிகள் எதுவும் இல்லை.",
    "This drive doesn't report its health here. Drives in USB enclosures often hide it. Installing smartmontools "
    "(smartctl) can help.":
        "இந்த டிரைவ் தனது நிலையை இங்கே தெரிவிக்கவில்லை. USB பெட்டிகளில் உள்ள டிரைவ்கள் பெரும்பாலும் இதை "
        "மறைக்கும். smartmontools (smartctl) நிறுவினால் உதவக்கூடும்.",
    "Windows reports the drive's health as '%s'.": "டிரைவின் நிலை '{0}' என்று Windows தெரிவிக்கிறது.",
}


# Hindi, Urdu and Arabic (machine-assisted; corrections from native speakers are welcome)
HI = {
    "This language's letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "Linux पर इस भाषा के अक्षर शायद ठीक से न दिखें (Tk टूलकिट की सीमा)। Windows और Mac पर ये ठीक दिखते हैं।",
    "_name": "हिन्दी",
    "%d  %s": "{0}  {1}",
    "%s…": "{0}…",
    "Drive": "ड्राइव",
    "Options": "विकल्प",
    "Scan": "स्कैन",
    "Choose files": "फ़ाइलें चुनें",
    "Done": "पूरा हुआ",
    "All": "सभी",
    "Photos": "फ़ोटो",
    "Videos": "वीडियो",
    "Documents": "दस्तावेज़",
    "Music": "संगीत",
    "Archives": "आर्काइव",
    "Email": "ईमेल",
    "Other": "अन्य",
    "Language": "भाषा",
    "%s (%d)": "{0} ({1})",
    "good": "ठीक",
    "possibly overwritten %d%%": "शायद ओवरराइट हो गया {0}%",
    "has unreadable sectors": "कुछ सेक्टर पढ़े नहीं जा सके",
    "MFT entry damaged": "MFT प्रविष्टि खराब है",
    "incomplete (cluster chain broken)": "अधूरी (क्लस्टर शृंखला टूटी हुई)",
    "size differs from database": "आकार डेटाबेस से अलग है",
    "Tamil letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "Linux पर तमिल अक्षर ठीक से न दिखें, ऐसा हो सकता है (Tk टूलकिट की सीमा)। Windows और Mac पर ये ठीक दिखते हैं।",
    "Appearance": "रूप",
    "Automatic": "अपने-आप",
    "Light": "हल्का",
    "Dark": "गहरा",
    "Recover files from hard drives, SSDs, USB sticks, memory cards and iPhone backups": "हार्ड ड्राइव, SSD, USB स्टिक, मेमोरी कार्ड और iPhone बैकअप से फ़ाइलें वापस पाएँ",
    "‹  Back": "‹  पीछे",
    "Next  ›": "आगे  ›",
    "Which drive are your files on?": "आपकी फ़ाइलें किस ड्राइव पर हैं?",
    "Connect the drive first. If it clicks, grinds or does not spin, stop here and use a professional recovery service. If Windows offers to format the drive, always say no.": "पहले ड्राइव जोड़ें। अगर वह खटखट या घरघराहट की आवाज़ करती है या घूमती नहीं, तो यहीं रुकें और किसी पेशेवर रिकवरी सेवा से संपर्क करें। अगर Windows ड्राइव को फ़ॉर्मेट करने को कहे, तो हमेशा मना करें।",
    "Contains": "इसमें है",
    "Size": "आकार",
    "Used": "उपयोग में",
    "Type": "प्रकार",
    "Health": "सेहत",
    "Refresh": "ताज़ा करें",
    "Or recover from:": "या यहाँ से वापस पाएँ:",
    "iPhone/iPad backup…": "iPhone/iPad बैकअप…",
    "Disk image file…": "डिस्क इमेज फ़ाइल…",
    "Drive letter…": "ड्राइव अक्षर…",
    "Check drive health": "ड्राइव की सेहत जाँचें",
    "nothing this computer can read": "ऐसा कुछ नहीं जिसे यह कंप्यूटर पढ़ सके",
    "[your system drive]": "[आपकी सिस्टम ड्राइव]",
    "This is the drive your computer runs from. Recovery from it is slower and less complete while it is in use, and you must save files to a different drive.": "यह वही ड्राइव है जिससे आपका कंप्यूटर चलता है। उपयोग के दौरान इससे रिकवरी धीमी और कम पूरी होती है, और फ़ाइलें किसी दूसरी ड्राइव पर ही सहेजनी होंगी।",
    "SSDs usually erase deleted files within moments (TRIM), so deleted files are rarely recoverable. Files on a damaged or unreadable SSD usually are.": "SSD आम तौर पर हटाई गई फ़ाइलों को कुछ ही पलों में मिटा देती हैं (TRIM), इसलिए हटाई गई फ़ाइलें शायद ही वापस मिलती हैं। खराब या न पढ़ी जा सकने वाली SSD की फ़ाइलें आम तौर पर मिल जाती हैं।",
    "Windows reports this drive's health as '%s'. Choose 'It's slow, noisy or shows errors' on the next page.": "Windows इस ड्राइव की सेहत '{0}' बताता है। अगले पेज पर 'यह धीमी है, अटकती है…' वाला विकल्प चुनें।",
    "Selected: %s": "चुना गया: {0}",
    "Backups found on this computer:": "इस कंप्यूटर पर मिले बैकअप:",
    "Choose one of these, or another backup folder. It can also be a backup you recovered from another drive.": "इनमें से कोई एक चुनें, या कोई दूसरा बैकअप फ़ोल्डर। यह किसी दूसरी ड्राइव से वापस पाया गया बैकअप भी हो सकता है।",
    "Choose the iPhone or iPad backup folder, or the Backup folder that holds several. It can also be a backup you recovered from another drive.": "iPhone या iPad का बैकअप फ़ोल्डर चुनें, या वह Backup फ़ोल्डर जिसमें कई बैकअप हैं। यह किसी दूसरी ड्राइव से वापस पाया गया बैकअप भी हो सकता है।",
    "On a Mac, give Meetchi Full Disk Access in System Settings > Privacy & Security if the folder appears empty.": "Mac पर, अगर फ़ोल्डर खाली दिखे तो System Settings > Privacy & Security में Meetchi को Full Disk Access दें।",
    "iPhone or iPad backup folder": "iPhone या iPad बैकअप फ़ोल्डर",
    "No iPhone or iPad backup was found there. A backup folder contains a file called Manifest.plist.": "वहाँ कोई iPhone या iPad बैकअप नहीं मिला। बैकअप फ़ोल्डर में Manifest.plist नाम की फ़ाइल होती है।",
    "iPhone/iPad backup in %s": "{0} में iPhone/iPad बैकअप",
    "Choose a disk image file": "डिस्क इमेज फ़ाइल चुनें",
    "Disk image %s": "डिस्क इमेज {0}",
    "Drive letter to recover from (for example E).": "जिस ड्राइव अक्षर से वापस पाना है (जैसे E)।",
    "Use this for a BitLocker drive after unlocking it in Windows.": "इसे BitLocker ड्राइव के लिए Windows में अनलॉक करने के बाद इस्तेमाल करें।",
    "Drive %s:": "ड्राइव {0}:",
    "Recovering from: %s": "यहाँ से वापस पा रहे हैं: {0}",
    "Where should recovered files be saved?": "वापस मिली फ़ाइलें कहाँ सहेजी जाएँ?",
    "Choose folder…": "फ़ोल्डर चुनें…",
    "What are you looking for?": "आप क्या ढूँढ रहे हैं?",
    "Everything": "सब कुछ",
    "Only files that were deleted": "केवल हटाई गई फ़ाइलें",
    "How is the drive behaving?": "ड्राइव कैसा व्यवहार कर रही है?",
    "It works, but files are missing, deleted, or it shows as RAW / asks to be formatted": "यह चलती है, पर फ़ाइलें गायब हैं या हटा दी गई हैं, या यह RAW दिखती है / फ़ॉर्मेट करने को कहती है",
    "It's slow, freezes, makes noises or shows read errors  (Meetchi copies the whole drive first, then works on the copy)": "यह धीमी है, अटकती है, आवाज़ करती है या पढ़ने में त्रुटियाँ दिखाती है  (Meetchi पहले पूरी ड्राइव की कॉपी बनाता है, फिर उस कॉपी पर काम करता है)",
    "Save the drive copy as:": "ड्राइव की कॉपी इस नाम से सहेजें:",
    "Recover everything straight away, without showing the list first": "पहले सूची दिखाए बिना सब कुछ सीधे वापस पाएँ",
    "Also run a deep scan for files whose names are lost (slow; finds photos, videos and documents by their content)": "उन फ़ाइलों के लिए गहरा स्कैन भी चलाएँ जिनके नाम खो गए हैं (धीमा; फ़ोटो, वीडियो और दस्तावेज़ उनकी सामग्री से ढूँढता है)",
    "Start scan  ›": "स्कैन शुरू करें  ›",
    "▾  Advanced": "▾  उन्नत",
    "▸  Advanced": "▸  उन्नत",
    "The copy needs %s of free space, on a different healthy drive.": "कॉपी के लिए किसी दूसरी ठीक ड्राइव पर {0} खाली जगह चाहिए।",
    "as much space as the drive": "ड्राइव जितनी जगह",
    "Folder to save recovered files": "वापस मिली फ़ाइलें सहेजने का फ़ोल्डर",
    "Save the drive copy as": "ड्राइव की कॉपी इस नाम से सहेजें",
    "This folder is on the drive you are recovering. Saving there would overwrite the files you want back. Choose a folder on another drive.": "यह फ़ोल्डर उसी ड्राइव पर है जिससे आप फ़ाइलें वापस पा रहे हैं। वहाँ सहेजने से वही फ़ाइलें ओवरराइट हो जाएँगी जो आप वापस चाहते हैं। किसी दूसरी ड्राइव पर फ़ोल्डर चुनें।",
    "%s free there": "वहाँ {0} खाली है",
    "Choose a folder to save the recovered files in.": "वापस मिली फ़ाइलें सहेजने के लिए एक फ़ोल्डर चुनें।",
    "Please choose a folder on a different drive from the one you are recovering.": "कृपया उस ड्राइव से अलग किसी ड्राइव पर फ़ोल्डर चुनें जिससे आप फ़ाइलें वापस पा रहे हैं।",
    "Can't use that folder: %s": "उस फ़ोल्डर का उपयोग नहीं हो सकता: {0}",
    "Reading the iPhone backup": "iPhone बैकअप पढ़ रहे हैं",
    "Choose where to save the drive copy.": "चुनें कि ड्राइव की कॉपी कहाँ सहेजनी है।",
    "The drive copy can't be saved on the drive being recovered.": "ड्राइव की कॉपी उसी ड्राइव पर नहीं सहेजी जा सकती जिससे फ़ाइलें वापस पाई जा रही हैं।",
    "Only %s is free there but the copy needs %s. Continue anyway?": "वहाँ केवल {0} खाली है, पर कॉपी के लिए {1} चाहिए। फिर भी जारी रखें?",
    "Copying the drive (bad areas last)": "ड्राइव की कॉपी बना रहे हैं (खराब हिस्से सबसे आख़िर में)",
    "Looking for files": "फ़ाइलें ढूँढ रहे हैं",
    "Recovering files": "फ़ाइलें वापस पा रहे हैं",
    "Deep scan": "गहरा स्कैन",
    "Starting…": "शुरू हो रहा है…",
    "Stopping…": "रोक रहे हैं…",
    "You can leave this running. Meetchi keeps the computer awake and lets you know when it's done. If you stop it, it carries on from the same place next time.": "इसे चलता छोड़ सकते हैं। Meetchi कंप्यूटर को जगाए रखता है और काम पूरा होने पर बताता है। अगर आप इसे रोकें, तो अगली बार वहीं से आगे बढ़ता है।",
    "▸  Show details": "▸  विवरण दिखाएँ",
    "▾  Hide details": "▾  विवरण छिपाएँ",
    "Stop": "रोकें",
    "Continue": "जारी रखें",
    "Try again": "फिर से कोशिश करें",
    "%.1f%%    %s of %s    %s/s    about %s left    %s": "{0}%    {2} में से {1}    {3}/से    लगभग {4} बाकी    {5}",
    "Found so far:": "अब तक मिला:",
    "Stopped. Press Continue to carry on where it left off.": "रुक गया। जहाँ छोड़ा था वहीं से आगे बढ़ने के लिए 'जारी रखें' दबाएँ।",
    "This drive is encrypted, so its files can't be read directly.": "यह ड्राइव एन्क्रिप्टेड है, इसलिए इसकी फ़ाइलें सीधे नहीं पढ़ी जा सकतीं।",
    "BitLocker: unlock it in Windows (enter the password or recovery key), then choose 'Drive letter' on the first page and enter its letter.": "BitLocker: इसे Windows में अनलॉक करें (पासवर्ड या रिकवरी कुंजी डालें), फिर पहले पेज पर 'ड्राइव अक्षर' चुनकर उसका अक्षर डालें।",
    "LUKS (Linux): unlock it with cryptsetup, then choose /dev/mapper/NAME.": "LUKS (Linux): इसे cryptsetup से अनलॉक करें, फिर /dev/mapper/NAME चुनें।",
    "No readable iPhone or iPad backup was found there.": "वहाँ पढ़ा जा सकने वाला कोई iPhone या iPad बैकअप नहीं मिला।",
    "No readable file system was found on this drive.": "इस ड्राइव पर पढ़ा जा सकने वाला कोई फ़ाइल सिस्टम नहीं मिला।",
    "Run a deep scan? It finds photos, videos and documents by their content and names them from the details inside them where it can.": "गहरा स्कैन चलाएँ? यह फ़ोटो, वीडियो और दस्तावेज़ उनकी सामग्री से ढूँढता है और जहाँ हो सके, उनके अंदर के विवरण से उनके नाम रखता है।",
    "Administrator permission is needed to read this drive.": "इस ड्राइव को पढ़ने के लिए एडमिनिस्ट्रेटर की अनुमति चाहिए।",
    "Something went wrong (code %s). Open 'Show details' to see why.": "कुछ गड़बड़ हो गई (कोड {0})। कारण जानने के लिए 'विवरण दिखाएँ' खोलें।",
    "Scan finished: %d files found": "स्कैन पूरा हुआ: {0} फ़ाइलें मिलीं",
    "Recovery finished": "रिकवरी पूरी हुई",
    "choose files from the scan": "स्कैन से फ़ाइलें चुनना",
    "carry on": "आगे बढ़ना",
    "You have an unfinished recovery from %s:": "{0} की एक अधूरी रिकवरी है:",
    "saving to %s": "यहाँ सहेजा जा रहा है: {0}",
    "Do you want to %s?": "क्या आप {0} चाहते हैं?",
    "Found %d files (%s). Tick the ones you want back.": "{0} फ़ाइलें मिलीं ({1})। जिन्हें वापस चाहते हैं, उन पर निशान लगाएँ।",
    "Search:": "खोजें:",
    "Still there": "अभी भी मौजूद",
    "Deleted": "हटाई गई",
    "Hide files that may be damaged": "जो फ़ाइलें खराब हो सकती हैं, उन्हें छिपाएँ",
    "Name": "नाम",
    "Modified": "बदलाव की तारीख़",
    "Condition": "हालत",
    "Folder": "फ़ोल्डर",
    "Preview": "पूर्वावलोकन",
    "Open": "खोलें",
    "Loading…": "लोड हो रहा है…",
    "Click a file to see its details.": "विवरण देखने के लिए किसी फ़ाइल पर क्लिक करें।",
    "Tick all shown": "दिखाई गई सभी पर निशान लगाएँ",
    "Untick all": "सभी निशान हटाएँ",
    "Deep scan for more…": "और के लिए गहरा स्कैन…",
    "Recover ticked files  ›": "निशान लगी फ़ाइलें वापस पाएँ  ›",
    "All folders (%d)": "सभी फ़ोल्डर ({0})",
    "%d ticked (%s)%s": "{0} पर निशान ({1}){2}",
    "(showing first 20,000; use search or folders to narrow)": "(पहली 20,000 दिखाई जा रही हैं; छाँटने के लिए खोज या फ़ोल्डर इस्तेमाल करें)",
    "Couldn't load a preview of this file.": "इस फ़ाइल का पूर्वावलोकन लोड नहीं हो सका।",
    "No preview for this type here. Click Open to view it in its usual app.": "इस प्रकार का पूर्वावलोकन यहाँ नहीं है। इसे इसकी सामान्य ऐप में देखने के लिए 'खोलें' पर क्लिक करें।",
    "Tick the files you want back first (click the box at the start of each row, or use 'Tick all shown').": "पहले वे फ़ाइलें चुनें जिन्हें आप वापस चाहते हैं (हर पंक्ति की शुरुआत के बॉक्स पर क्लिक करें, या 'दिखाई गई सभी पर निशान लगाएँ' इस्तेमाल करें)।",
    "Recovering %d files": "{0} फ़ाइलें वापस पा रहे हैं",
    "A deep scan reads the whole drive looking for photos, videos, music and documents by their content, including ones whose names are gone. It can take hours on a large drive. Start it?": "गहरा स्कैन पूरी ड्राइव पढ़कर फ़ोटो, वीडियो, संगीत और दस्तावेज़ उनकी सामग्री से ढूँढता है, उनके भी जिनके नाम खो चुके हैं। बड़ी ड्राइव पर इसमें घंटों लग सकते हैं। शुरू करें?",
    "Recovered %d files (%s)": "{0} फ़ाइलें वापस मिलीं ({1})",
    "Saved in %s": "यहाँ सहेजी गईं: {0}",
    "%d file": "{0} फ़ाइल",
    "%d files": "{0} फ़ाइलें",
    "%d of these came from the deep scan and are in the Carved folder, named from the details inside them where possible.": "इनमें से {0} गहरे स्कैन से मिलीं और Carved फ़ोल्डर में हैं, जहाँ हो सका उनके अंदर के विवरण से नाम रखे गए हैं।",
    "%d files may be damaged (part of them was unreadable or overwritten).": "{0} फ़ाइलें खराब हो सकती हैं (उनका कुछ हिस्सा पढ़ा नहीं जा सका या ओवरराइट हो गया था)।",
    "Show them": "उन्हें दिखाएँ",
    "All recovered files look complete.": "वापस मिली सभी फ़ाइलें पूरी लगती हैं।",
    "Open the folder": "फ़ोल्डर खोलें",
    "Recover from another drive": "किसी दूसरी ड्राइव से वापस पाएँ",
    "Files that may be damaged": "जो फ़ाइलें खराब हो सकती हैं",
    "Close": "बंद करें",
    "Checking the drive's health…": "ड्राइव की सेहत जाँच रहे हैं…",
    "Drive health": "ड्राइव की सेहत",
    "Looks healthy": "ठीक लगती है",
    "Some warning signs": "कुछ चेतावनी के संकेत",
    "This drive is failing": "यह ड्राइव ख़राब हो रही है",
    "Health unknown": "सेहत अज्ञात",
    "Open the report": "रिपोर्ट खोलें",
    "Checking for files that are copies of each other…": "एक-दूसरे की कॉपी वाली फ़ाइलें जाँच रहे हैं…",
    "No file was recovered twice.": "कोई फ़ाइल दो बार वापस नहीं मिली।",
    "%d files are exact copies of other recovered files (%s).": "{0} फ़ाइलें, वापस मिली दूसरी फ़ाइलों की हूबहू कॉपी हैं ({1})।",
    "Move the copies aside": "कॉपियाँ अलग रखें",
    "Moved %d copies into the '%s' folder.": "{0} कॉपियाँ '{1}' फ़ोल्डर में रख दी गईं।",
    "Copies of other files": "दूसरी फ़ाइलों की कॉपियाँ",
    "Hide likely copies (%d)": "संभावित कॉपियाँ छिपाएँ ({0})",
    "Photos as thumbnails…": "फ़ोटो छोटे चित्रों के रूप में…",
    "Photos %d to %d of %d, loading…": "फ़ोटो {0} से {1}, कुल {2}, लोड हो रहे हैं…",
    "Photos %d to %d of %d (page %d of %d)": "फ़ोटो {0} से {1}, कुल {2} (पेज {3}/{4})",
    "Next page  ›": "अगला पेज  ›",
    "‹  Previous page": "‹  पिछला पेज",
    "Click a photo to tick or untick it.": "निशान लगाने या हटाने के लिए किसी फ़ोटो पर क्लिक करें।",
    "(no preview)": "(पूर्वावलोकन नहीं)",
    "There are no photos in the list as it is filtered now.": "अभी की छँटाई में सूची में कोई फ़ोटो नहीं है।",
    "This drive is locked with BitLocker. Enter its 48-digit recovery key.": "यह ड्राइव BitLocker से लॉक है। इसकी 48 अंकों वाली रिकवरी कुंजी डालें।",
    "You can find it in your Microsoft account (aka.ms/myrecoverykey), on a printout, or in a file saved when BitLocker was turned on. A BitLocker password also works.": "यह आपको अपने Microsoft खाते (aka.ms/myrecoverykey) में, किसी प्रिंटआउट पर, या BitLocker चालू करते समय सहेजी गई फ़ाइल में मिलेगी। BitLocker पासवर्ड भी काम करता है।",
    "This backup is encrypted. Enter the password that was set for it in iTunes or Finder ('Encrypt local backup'). It is not your iPhone passcode.": "यह बैकअप एन्क्रिप्टेड है। वह पासवर्ड डालें जो iTunes या Finder में ('Encrypt local backup') इसके लिए रखा गया था। यह आपके iPhone का पासकोड नहीं है।",
    "That didn't work. Check it and try again.": "यह काम नहीं किया। जाँचकर फिर से कोशिश करें।",
    "Repair a video…": "वीडियो ठीक करें…",
    "A video won't play?": "कोई वीडियो नहीं चल रहा?",
    "Choose the video that won't play": "वह वीडियो चुनें जो नहीं चल रहा",
    "Choose a video that plays": "कोई ऐसा वीडियो चुनें जो चलता हो",
    "Save the repaired video as": "ठीक किया गया वीडियो इस नाम से सहेजें",
    "Now choose a video that does play, made by the same phone or camera with the same settings (for example another video from the same day). Meetchi copies its layout to rebuild the broken one.": "अब ऐसा वीडियो चुनें जो चलता हो, उसी फ़ोन या कैमरे से उन्हीं सेटिंग्स के साथ बनाया गया (जैसे उसी दिन का कोई दूसरा वीडियो)। टूटे वीडियो को फिर से बनाने के लिए Meetchi उसकी बनावट की नकल करता है।",
    "Choose a new name, so the original videos are kept.": "नया नाम चुनें, ताकि मूल वीडियो बने रहें।",
    "This video couldn't be repaired:": "यह वीडियो ठीक नहीं हो सका:",
    "Some videos found by the deep scan have lost their index and won't play. They are in Carved/Videos/Need repair. Use 'Repair a video' with a video from the same phone or camera that does play.": "गहरे स्कैन से मिले कुछ वीडियो का इंडेक्स खो गया है और वे नहीं चलते। वे Carved/Videos/Need repair में हैं। उसी फ़ोन या कैमरे के किसी चलने वाले वीडियो के साथ 'वीडियो ठीक करें' इस्तेमाल करें।",
    "Saved as %s": "{0} के रूप में सहेजा गया",
    "Recovering a NAS or RAID set? Connect all its drives and select them together (hold Ctrl, or Cmd on a Mac). One missing drive is fine for RAID 1, 5, 6 and 10.": "NAS या RAID सेट से फ़ाइलें वापस पा रहे हैं? उसकी सभी ड्राइव जोड़ें और उन्हें एक साथ चुनें (Ctrl दबाए रखें, Mac पर Cmd)। RAID 1, 5, 6 और 10 में एक ड्राइव कम हो तो भी चलेगा।",
    "%d drives together (a NAS or RAID set)": "{0} ड्राइव एक साथ (NAS या RAID सेट)",
    "%d disk images together (a NAS or RAID set)": "{0} डिस्क इमेज एक साथ (NAS या RAID सेट)",
    "Choose a disk image file (several for a NAS or RAID set)": "डिस्क इमेज फ़ाइल चुनें (NAS या RAID सेट के लिए कई)",
    "With several drives, Meetchi reads them directly. Copying them first isn't available for drive sets yet.": "कई ड्राइव होने पर Meetchi उन्हें सीधे पढ़ता है। ड्राइव सेट की पहले कॉपी बनाने की सुविधा अभी नहीं है।",
    "Search the whole drive for deleted partitions and for what was on it before it was reformatted (slow)": "हटाए गए पार्टीशन और फ़ॉर्मेट से पहले ड्राइव पर जो था, उसके लिए पूरी ड्राइव खोजें (धीमा)",
    "Mac and NAS drives (APFS, Btrfs): read every block for more deleted files (slow)": "Mac और NAS ड्राइव (APFS, Btrfs): और हटाई गई फ़ाइलों के लिए हर ब्लॉक पढ़ें (धीमा)",
    "Select a drive in the list first.": "पहले सूची में कोई ड्राइव चुनें।",
    "Copy the drive first. Meetchi has chosen 'It's slow, freezes, makes noises or shows read errors' for you on the next page.": "पहले ड्राइव की कॉपी बनाएँ। Meetchi ने अगले पेज पर आपके लिए 'यह धीमी है, अटकती है…' चुन दिया है।",
    "The drive's own self-check says it is failing.": "ड्राइव की अपनी जाँच कहती है कि यह ख़राब हो रही है।",
    "%d areas of the disk can't be read and are waiting to be replaced (pending sectors).": "डिस्क के {0} हिस्से पढ़े नहीं जा सकते और बदले जाने का इंतज़ार कर रहे हैं (pending sectors)।",
    "%d read errors the drive could not correct.": "{0} पढ़ने की त्रुटियाँ जिन्हें ड्राइव ठीक नहीं कर सकी।",
    "The drive has already replaced %d damaged areas (reallocated sectors).": "ड्राइव पहले ही {0} खराब हिस्सों को बदल चुकी है (reallocated sectors)।",
    "%d errors on the connection between the drive and the computer. Try another cable or USB port.": "ड्राइव और कंप्यूटर के बीच के कनेक्शन पर {0} त्रुटियाँ। कोई दूसरी केबल या USB पोर्ट आज़माएँ।",
    "The SSD reports a critical warning.": "SSD एक गंभीर चेतावनी दे रही है।",
    "The SSD has recorded %d media errors.": "SSD ने {0} मीडिया त्रुटियाँ दर्ज की हैं।",
    "The SSD is worn out (%d%% of its rated life used).": "SSD घिस चुकी है (इसकी अनुमानित उम्र का {0}% इस्तेमाल हो चुका है)।",
    "%d%% of the SSD's rated life is used.": "SSD की अनुमानित उम्र का {0}% इस्तेमाल हो चुका है।",
    "It is running hot (%d °C). Let it cool, and keep it out of enclosures without airflow.": "यह गर्म चल रही है ({0} °C)। इसे ठंडा होने दें, और बिना हवा वाले केस में न रखें।",
    "Temperature %d °C.": "तापमान {0} °C।",
    "It has been switched on for %s hours in total (about %.1f years).": "यह कुल {0} घंटे चालू रही है (लगभग {1} साल)।",
    "No warning signs found.": "चेतावनी का कोई संकेत नहीं मिला।",
    "This drive doesn't report its health here. Drives in USB enclosures often hide it. Installing smartmontools (smartctl) can help.": "यह ड्राइव यहाँ अपनी सेहत नहीं बताती। USB केस में लगी ड्राइव अक्सर इसे छिपा देती हैं। smartmontools (smartctl) इंस्टॉल करने से मदद मिल सकती है।",
    "Windows reports the drive's health as '%s'.": "Windows ड्राइव की सेहत '{0}' बताता है।",
}

UR = {
    "This language's letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "Linux پر اس زبان کے حروف شاید ٹھیک سے نظر نہ آئیں (Tk ٹول کٹ کی حد)۔ Windows اور Mac پر یہ ٹھیک دکھائی دیتے ہیں۔",
    "_name": "اردو",
    "%d  %s": "{0}  {1}",
    "%s…": "{0}…",
    "Drive": "ڈرائیو",
    "Options": "اختیارات",
    "Scan": "اسکین",
    "Choose files": "فائلیں منتخب کریں",
    "Done": "مکمل",
    "All": "سب",
    "Photos": "تصاویر",
    "Videos": "ویڈیوز",
    "Documents": "دستاویزات",
    "Music": "موسیقی",
    "Archives": "آرکائیوز",
    "Email": "ای میل",
    "Other": "دیگر",
    "Language": "زبان",
    "%s (%d)": "{0} ({1})",
    "good": "ٹھیک",
    "possibly overwritten %d%%": "شاید اوور رائٹ ہو گئی {0}%",
    "has unreadable sectors": "کچھ سیکٹر پڑھے نہیں جا سکے",
    "MFT entry damaged": "MFT اندراج خراب ہے",
    "incomplete (cluster chain broken)": "ادھوری (کلسٹر کی زنجیر ٹوٹی ہوئی)",
    "size differs from database": "سائز ڈیٹا بیس سے مختلف ہے",
    "Tamil letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "Linux پر تامل حروف شاید ٹھیک سے نظر نہ آئیں (Tk ٹول کٹ کی حد)۔ Windows اور Mac پر یہ ٹھیک دکھائی دیتے ہیں۔",
    "Appearance": "انداز",
    "Automatic": "خودکار",
    "Light": "ہلکا",
    "Dark": "گہرا",
    "Recover files from hard drives, SSDs, USB sticks, memory cards and iPhone backups": "ہارڈ ڈرائیو، SSD، USB اسٹک، میموری کارڈ اور iPhone بیک اپ سے فائلیں واپس حاصل کریں",
    "‹  Back": "‹  پیچھے",
    "Next  ›": "آگے  ›",
    "Which drive are your files on?": "آپ کی فائلیں کس ڈرائیو پر ہیں؟",
    "Connect the drive first. If it clicks, grinds or does not spin, stop here and use a professional recovery service. If Windows offers to format the drive, always say no.": "پہلے ڈرائیو لگائیں۔ اگر اس سے کھٹکھٹانے یا رگڑنے کی آواز آئے یا وہ گھومے نہیں تو یہیں رک جائیں اور کسی ماہر ریکوری سروس سے رجوع کریں۔ اگر Windows ڈرائیو کو فارمیٹ کرنے کا کہے تو ہمیشہ انکار کریں۔",
    "Contains": "اس میں ہے",
    "Size": "سائز",
    "Used": "استعمال شدہ",
    "Type": "قسم",
    "Health": "صحت",
    "Refresh": "تازہ کریں",
    "Or recover from:": "یا یہاں سے واپس حاصل کریں:",
    "iPhone/iPad backup…": "iPhone/iPad بیک اپ…",
    "Disk image file…": "ڈسک امیج فائل…",
    "Drive letter…": "ڈرائیو کا حرف…",
    "Check drive health": "ڈرائیو کی صحت جانچیں",
    "nothing this computer can read": "ایسا کچھ نہیں جو یہ کمپیوٹر پڑھ سکے",
    "[your system drive]": "[آپ کی سسٹم ڈرائیو]",
    "This is the drive your computer runs from. Recovery from it is slower and less complete while it is in use, and you must save files to a different drive.": "یہ وہی ڈرائیو ہے جس سے آپ کا کمپیوٹر چلتا ہے۔ استعمال کے دوران اس سے ریکوری سست اور کم مکمل ہوتی ہے، اور فائلیں کسی دوسری ڈرائیو پر محفوظ کرنی ہوں گی۔",
    "SSDs usually erase deleted files within moments (TRIM), so deleted files are rarely recoverable. Files on a damaged or unreadable SSD usually are.": "SSD عام طور پر حذف شدہ فائلوں کو چند لمحوں میں مٹا دیتی ہیں (TRIM)، اس لیے حذف شدہ فائلیں کم ہی واپس ملتی ہیں۔ خراب یا ناقابلِ مطالعہ SSD کی فائلیں عموماً مل جاتی ہیں۔",
    "Windows reports this drive's health as '%s'. Choose 'It's slow, noisy or shows errors' on the next page.": "Windows اس ڈرائیو کی صحت '{0}' بتاتا ہے۔ اگلے صفحے پر 'یہ سست ہے، اٹکتی ہے…' والا انتخاب کریں۔",
    "Selected: %s": "منتخب: {0}",
    "Backups found on this computer:": "اس کمپیوٹر پر ملنے والے بیک اپ:",
    "Choose one of these, or another backup folder. It can also be a backup you recovered from another drive.": "ان میں سے کوئی ایک منتخب کریں، یا کوئی دوسرا بیک اپ فولڈر۔ یہ کسی دوسری ڈرائیو سے واپس حاصل کیا گیا بیک اپ بھی ہو سکتا ہے۔",
    "Choose the iPhone or iPad backup folder, or the Backup folder that holds several. It can also be a backup you recovered from another drive.": "iPhone یا iPad کا بیک اپ فولڈر منتخب کریں، یا وہ Backup فولڈر جس میں کئی بیک اپ ہیں۔ یہ کسی دوسری ڈرائیو سے واپس حاصل کیا گیا بیک اپ بھی ہو سکتا ہے۔",
    "On a Mac, give Meetchi Full Disk Access in System Settings > Privacy & Security if the folder appears empty.": "Mac پر، اگر فولڈر خالی نظر آئے تو System Settings > Privacy & Security میں Meetchi کو Full Disk Access دیں۔",
    "iPhone or iPad backup folder": "iPhone یا iPad بیک اپ فولڈر",
    "No iPhone or iPad backup was found there. A backup folder contains a file called Manifest.plist.": "وہاں کوئی iPhone یا iPad بیک اپ نہیں ملا۔ بیک اپ فولڈر میں Manifest.plist نام کی فائل ہوتی ہے۔",
    "iPhone/iPad backup in %s": "{0} میں iPhone/iPad بیک اپ",
    "Choose a disk image file": "ڈسک امیج فائل منتخب کریں",
    "Disk image %s": "ڈسک امیج {0}",
    "Drive letter to recover from (for example E).": "جس ڈرائیو کے حرف سے واپس حاصل کرنا ہے (مثلاً E)۔",
    "Use this for a BitLocker drive after unlocking it in Windows.": "اسے BitLocker ڈرائیو کو Windows میں ان لاک کرنے کے بعد استعمال کریں۔",
    "Drive %s:": "ڈرائیو {0}:",
    "Recovering from: %s": "یہاں سے واپس حاصل کر رہے ہیں: {0}",
    "Where should recovered files be saved?": "واپس ملنے والی فائلیں کہاں محفوظ کی جائیں؟",
    "Choose folder…": "فولڈر منتخب کریں…",
    "What are you looking for?": "آپ کیا تلاش کر رہے ہیں؟",
    "Everything": "سب کچھ",
    "Only files that were deleted": "صرف حذف شدہ فائلیں",
    "How is the drive behaving?": "ڈرائیو کیسا برتاؤ کر رہی ہے؟",
    "It works, but files are missing, deleted, or it shows as RAW / asks to be formatted": "یہ چلتی ہے، لیکن فائلیں غائب یا حذف ہو گئی ہیں، یا یہ RAW دکھاتی ہے / فارمیٹ کرنے کا کہتی ہے",
    "It's slow, freezes, makes noises or shows read errors  (Meetchi copies the whole drive first, then works on the copy)": "یہ سست ہے، اٹکتی ہے، آواز کرتی ہے یا پڑھنے میں خرابیاں دکھاتی ہے  (Meetchi پہلے پوری ڈرائیو کی کاپی بناتا ہے، پھر اس کاپی پر کام کرتا ہے)",
    "Save the drive copy as:": "ڈرائیو کی کاپی اس نام سے محفوظ کریں:",
    "Recover everything straight away, without showing the list first": "پہلے فہرست دکھائے بغیر سب کچھ سیدھا واپس حاصل کریں",
    "Also run a deep scan for files whose names are lost (slow; finds photos, videos and documents by their content)": "ان فائلوں کے لیے گہرا اسکین بھی چلائیں جن کے نام کھو گئے ہیں (سست؛ تصاویر، ویڈیوز اور دستاویزات ان کے مواد سے ڈھونڈتا ہے)",
    "Start scan  ›": "اسکین شروع کریں  ›",
    "▾  Advanced": "▾  مزید اختیارات",
    "▸  Advanced": "◂  مزید اختیارات",
    "The copy needs %s of free space, on a different healthy drive.": "کاپی کے لیے کسی دوسری صحیح ڈرائیو پر {0} خالی جگہ چاہیے۔",
    "as much space as the drive": "ڈرائیو جتنی جگہ",
    "Folder to save recovered files": "واپس ملنے والی فائلیں محفوظ کرنے کا فولڈر",
    "Save the drive copy as": "ڈرائیو کی کاپی اس نام سے محفوظ کریں",
    "This folder is on the drive you are recovering. Saving there would overwrite the files you want back. Choose a folder on another drive.": "یہ فولڈر اسی ڈرائیو پر ہے جس سے آپ فائلیں واپس حاصل کر رہے ہیں۔ وہاں محفوظ کرنے سے وہی فائلیں اوور رائٹ ہو جائیں گی جو آپ واپس چاہتے ہیں۔ کسی دوسری ڈرائیو پر فولڈر منتخب کریں۔",
    "%s free there": "وہاں {0} خالی ہے",
    "Choose a folder to save the recovered files in.": "واپس ملنے والی فائلیں محفوظ کرنے کے لیے ایک فولڈر منتخب کریں۔",
    "Please choose a folder on a different drive from the one you are recovering.": "براہ کرم اس ڈرائیو کے علاوہ کسی دوسری ڈرائیو پر فولڈر منتخب کریں جس سے آپ فائلیں واپس حاصل کر رہے ہیں۔",
    "Can't use that folder: %s": "یہ فولڈر استعمال نہیں ہو سکتا: {0}",
    "Reading the iPhone backup": "iPhone بیک اپ پڑھا جا رہا ہے",
    "Choose where to save the drive copy.": "منتخب کریں کہ ڈرائیو کی کاپی کہاں محفوظ کرنی ہے۔",
    "The drive copy can't be saved on the drive being recovered.": "ڈرائیو کی کاپی اسی ڈرائیو پر محفوظ نہیں ہو سکتی جس سے فائلیں واپس حاصل کی جا رہی ہیں۔",
    "Only %s is free there but the copy needs %s. Continue anyway?": "وہاں صرف {0} خالی ہے لیکن کاپی کے لیے {1} چاہیے۔ پھر بھی جاری رکھیں؟",
    "Copying the drive (bad areas last)": "ڈرائیو کی کاپی بن رہی ہے (خراب حصے سب سے آخر میں)",
    "Looking for files": "فائلیں تلاش کی جا رہی ہیں",
    "Recovering files": "فائلیں واپس حاصل کی جا رہی ہیں",
    "Deep scan": "گہرا اسکین",
    "Starting…": "شروع ہو رہا ہے…",
    "Stopping…": "روکا جا رہا ہے…",
    "You can leave this running. Meetchi keeps the computer awake and lets you know when it's done. If you stop it, it carries on from the same place next time.": "آپ اسے چلتا چھوڑ سکتے ہیں۔ Meetchi کمپیوٹر کو جاگتا رکھتا ہے اور کام مکمل ہونے پر بتا دیتا ہے۔ اگر آپ اسے روکیں تو اگلی بار وہیں سے آگے بڑھتا ہے۔",
    "▸  Show details": "◂  تفصیلات دکھائیں",
    "▾  Hide details": "▾  تفصیلات چھپائیں",
    "Stop": "روکیں",
    "Continue": "جاری رکھیں",
    "Try again": "دوبارہ کوشش کریں",
    "%.1f%%    %s of %s    %s/s    about %s left    %s": "{0}%    {2} میں سے {1}    {3}/سیکنڈ    تقریباً {4} باقی    {5}",
    "Found so far:": "اب تک ملا:",
    "Stopped. Press Continue to carry on where it left off.": "رک گیا۔ جہاں چھوڑا تھا وہیں سے آگے بڑھنے کے لیے 'جاری رکھیں' دبائیں۔",
    "This drive is encrypted, so its files can't be read directly.": "یہ ڈرائیو انکرپٹڈ ہے، اس لیے اس کی فائلیں سیدھے نہیں پڑھی جا سکتیں۔",
    "BitLocker: unlock it in Windows (enter the password or recovery key), then choose 'Drive letter' on the first page and enter its letter.": "BitLocker: اسے Windows میں ان لاک کریں (پاس ورڈ یا ریکوری کی درج کریں)، پھر پہلے صفحے پر 'ڈرائیو کا حرف' منتخب کر کے اس کا حرف درج کریں۔",
    "LUKS (Linux): unlock it with cryptsetup, then choose /dev/mapper/NAME.": "LUKS (Linux): اسے cryptsetup سے ان لاک کریں، پھر /dev/mapper/NAME منتخب کریں۔",
    "No readable iPhone or iPad backup was found there.": "وہاں پڑھا جا سکنے والا کوئی iPhone یا iPad بیک اپ نہیں ملا۔",
    "No readable file system was found on this drive.": "اس ڈرائیو پر پڑھا جا سکنے والا کوئی فائل سسٹم نہیں ملا۔",
    "Run a deep scan? It finds photos, videos and documents by their content and names them from the details inside them where it can.": "گہرا اسکین چلائیں؟ یہ تصاویر، ویڈیوز اور دستاویزات ان کے مواد سے ڈھونڈتا ہے اور جہاں ممکن ہو، ان کے اندر کی تفصیلات سے ان کے نام رکھتا ہے۔",
    "Administrator permission is needed to read this drive.": "اس ڈرائیو کو پڑھنے کے لیے ایڈمنسٹریٹر کی اجازت درکار ہے۔",
    "Something went wrong (code %s). Open 'Show details' to see why.": "کچھ غلط ہو گیا (کوڈ {0})۔ وجہ جاننے کے لیے 'تفصیلات دکھائیں' کھولیں۔",
    "Scan finished: %d files found": "اسکین مکمل: {0} فائلیں ملیں",
    "Recovery finished": "ریکوری مکمل ہو گئی",
    "choose files from the scan": "اسکین سے فائلیں منتخب کرنا",
    "carry on": "جاری رکھنا",
    "You have an unfinished recovery from %s:": "{0} کی ایک ادھوری ریکوری موجود ہے:",
    "saving to %s": "یہاں محفوظ ہو رہا ہے: {0}",
    "Do you want to %s?": "کیا آپ {0} چاہتے ہیں؟",
    "Found %d files (%s). Tick the ones you want back.": "{0} فائلیں ملیں ({1})۔ جو واپس چاہیے ان پر نشان لگائیں۔",
    "Search:": "تلاش:",
    "Still there": "ابھی موجود",
    "Deleted": "حذف شدہ",
    "Hide files that may be damaged": "جو فائلیں خراب ہو سکتی ہیں انہیں چھپائیں",
    "Name": "نام",
    "Modified": "تبدیلی کی تاریخ",
    "Condition": "حالت",
    "Folder": "فولڈر",
    "Preview": "پیش منظر",
    "Open": "کھولیں",
    "Loading…": "لوڈ ہو رہا ہے…",
    "Click a file to see its details.": "تفصیلات دیکھنے کے لیے کسی فائل پر کلک کریں۔",
    "Tick all shown": "دکھائی گئی سب پر نشان لگائیں",
    "Untick all": "سب نشان ہٹائیں",
    "Deep scan for more…": "مزید کے لیے گہرا اسکین…",
    "Recover ticked files  ›": "نشان زدہ فائلیں واپس حاصل کریں  ›",
    "All folders (%d)": "تمام فولڈر ({0})",
    "%d ticked (%s)%s": "{0} پر نشان ({1}){2}",
    "(showing first 20,000; use search or folders to narrow)": "(پہلی 20,000 دکھائی جا رہی ہیں؛ کم کرنے کے لیے تلاش یا فولڈر استعمال کریں)",
    "Couldn't load a preview of this file.": "اس فائل کا پیش منظر لوڈ نہیں ہو سکا۔",
    "No preview for this type here. Click Open to view it in its usual app.": "اس قسم کا پیش منظر یہاں نہیں ہے۔ اسے اس کی معمول کی ایپ میں دیکھنے کے لیے 'کھولیں' پر کلک کریں۔",
    "Tick the files you want back first (click the box at the start of each row, or use 'Tick all shown').": "پہلے وہ فائلیں منتخب کریں جو آپ واپس چاہتے ہیں (ہر قطار کے شروع میں خانے پر کلک کریں، یا 'دکھائی گئی سب پر نشان لگائیں' استعمال کریں)۔",
    "Recovering %d files": "{0} فائلیں واپس حاصل کی جا رہی ہیں",
    "A deep scan reads the whole drive looking for photos, videos, music and documents by their content, including ones whose names are gone. It can take hours on a large drive. Start it?": "گہرا اسکین پوری ڈرائیو پڑھ کر تصاویر، ویڈیوز، موسیقی اور دستاویزات ان کے مواد سے ڈھونڈتا ہے، ان کو بھی جن کے نام کھو چکے ہیں۔ بڑی ڈرائیو پر اس میں گھنٹے لگ سکتے ہیں۔ شروع کریں؟",
    "Recovered %d files (%s)": "{0} فائلیں واپس مل گئیں ({1})",
    "Saved in %s": "یہاں محفوظ: {0}",
    "%d file": "{0} فائل",
    "%d files": "{0} فائلیں",
    "%d of these came from the deep scan and are in the Carved folder, named from the details inside them where possible.": "ان میں سے {0} گہرے اسکین سے ملیں اور Carved فولڈر میں ہیں، جہاں ممکن ہوا ان کے اندر کی تفصیلات سے نام رکھے گئے ہیں۔",
    "%d files may be damaged (part of them was unreadable or overwritten).": "{0} فائلیں خراب ہو سکتی ہیں (ان کا کچھ حصہ پڑھا نہیں جا سکا یا اوور رائٹ ہو گیا تھا)۔",
    "Show them": "انہیں دکھائیں",
    "All recovered files look complete.": "واپس ملنے والی تمام فائلیں مکمل لگتی ہیں۔",
    "Open the folder": "فولڈر کھولیں",
    "Recover from another drive": "کسی دوسری ڈرائیو سے واپس حاصل کریں",
    "Files that may be damaged": "جو فائلیں خراب ہو سکتی ہیں",
    "Close": "بند کریں",
    "Checking the drive's health…": "ڈرائیو کی صحت جانچی جا رہی ہے…",
    "Drive health": "ڈرائیو کی صحت",
    "Looks healthy": "ٹھیک لگتی ہے",
    "Some warning signs": "کچھ انتباہی علامات",
    "This drive is failing": "یہ ڈرائیو خراب ہو رہی ہے",
    "Health unknown": "صحت معلوم نہیں",
    "Open the report": "رپورٹ کھولیں",
    "Checking for files that are copies of each other…": "ایک دوسرے کی نقل والی فائلیں جانچی جا رہی ہیں…",
    "No file was recovered twice.": "کوئی فائل دو بار واپس نہیں ملی۔",
    "%d files are exact copies of other recovered files (%s).": "{0} فائلیں واپس ملنے والی دوسری فائلوں کی ہوبہو نقل ہیں ({1})۔",
    "Move the copies aside": "نقلیں الگ رکھیں",
    "Moved %d copies into the '%s' folder.": "{0} نقلیں '{1}' فولڈر میں رکھ دی گئیں۔",
    "Copies of other files": "دوسری فائلوں کی نقلیں",
    "Hide likely copies (%d)": "ممکنہ نقلیں چھپائیں ({0})",
    "Photos as thumbnails…": "تصاویر چھوٹے نمونوں کی صورت میں…",
    "Photos %d to %d of %d, loading…": "تصاویر {0} سے {1}، کل {2}، لوڈ ہو رہی ہیں…",
    "Photos %d to %d of %d (page %d of %d)": "تصاویر {0} سے {1}، کل {2} (صفحہ {3}/{4})",
    "Next page  ›": "اگلا صفحہ  ›",
    "‹  Previous page": "‹  پچھلا صفحہ",
    "Click a photo to tick or untick it.": "نشان لگانے یا ہٹانے کے لیے کسی تصویر پر کلک کریں۔",
    "(no preview)": "(پیش منظر نہیں)",
    "There are no photos in the list as it is filtered now.": "موجودہ چھانٹی میں فہرست میں کوئی تصویر نہیں ہے۔",
    "This drive is locked with BitLocker. Enter its 48-digit recovery key.": "یہ ڈرائیو BitLocker سے لاک ہے۔ اس کی 48 ہندسوں والی ریکوری کی درج کریں۔",
    "You can find it in your Microsoft account (aka.ms/myrecoverykey), on a printout, or in a file saved when BitLocker was turned on. A BitLocker password also works.": "یہ آپ کو اپنے Microsoft اکاؤنٹ (aka.ms/myrecoverykey) میں، کسی پرنٹ آؤٹ پر، یا BitLocker آن کرتے وقت محفوظ کی گئی فائل میں ملے گی۔ BitLocker پاس ورڈ بھی کام کرتا ہے۔",
    "This backup is encrypted. Enter the password that was set for it in iTunes or Finder ('Encrypt local backup'). It is not your iPhone passcode.": "یہ بیک اپ انکرپٹڈ ہے۔ وہ پاس ورڈ درج کریں جو iTunes یا Finder میں ('Encrypt local backup') اس کے لیے رکھا گیا تھا۔ یہ آپ کے iPhone کا پاس کوڈ نہیں ہے۔",
    "That didn't work. Check it and try again.": "یہ کام نہیں کیا۔ جانچ کر دوبارہ کوشش کریں۔",
    "Repair a video…": "ویڈیو ٹھیک کریں…",
    "A video won't play?": "کوئی ویڈیو نہیں چل رہی؟",
    "Choose the video that won't play": "وہ ویڈیو منتخب کریں جو نہیں چل رہی",
    "Choose a video that plays": "کوئی ایسی ویڈیو منتخب کریں جو چلتی ہو",
    "Save the repaired video as": "ٹھیک کی گئی ویڈیو اس نام سے محفوظ کریں",
    "Now choose a video that does play, made by the same phone or camera with the same settings (for example another video from the same day). Meetchi copies its layout to rebuild the broken one.": "اب ایسی ویڈیو منتخب کریں جو چلتی ہو، اسی فون یا کیمرے سے انہی سیٹنگز کے ساتھ بنائی گئی (مثلاً اسی دن کی کوئی دوسری ویڈیو)۔ ٹوٹی ہوئی ویڈیو کو دوبارہ بنانے کے لیے Meetchi اس کی ساخت کی نقل کرتا ہے۔",
    "Choose a new name, so the original videos are kept.": "نیا نام منتخب کریں تاکہ اصل ویڈیوز محفوظ رہیں۔",
    "This video couldn't be repaired:": "یہ ویڈیو ٹھیک نہیں ہو سکی:",
    "Some videos found by the deep scan have lost their index and won't play. They are in Carved/Videos/Need repair. Use 'Repair a video' with a video from the same phone or camera that does play.": "گہرے اسکین سے ملنے والی کچھ ویڈیوز کا انڈیکس کھو گیا ہے اور وہ نہیں چلتیں۔ وہ Carved/Videos/Need repair میں ہیں۔ اسی فون یا کیمرے کی کسی چلنے والی ویڈیو کے ساتھ 'ویڈیو ٹھیک کریں' استعمال کریں۔",
    "Saved as %s": "{0} کے طور پر محفوظ کیا گیا",
    "Recovering a NAS or RAID set? Connect all its drives and select them together (hold Ctrl, or Cmd on a Mac). One missing drive is fine for RAID 1, 5, 6 and 10.": "NAS یا RAID سیٹ سے فائلیں واپس حاصل کر رہے ہیں؟ اس کی تمام ڈرائیوز لگائیں اور انہیں ایک ساتھ منتخب کریں (Ctrl دبائے رکھیں، Mac پر Cmd)۔ RAID 1، 5، 6 اور 10 میں ایک ڈرائیو کم ہو تو بھی چلے گا۔",
    "%d drives together (a NAS or RAID set)": "{0} ڈرائیوز ایک ساتھ (NAS یا RAID سیٹ)",
    "%d disk images together (a NAS or RAID set)": "{0} ڈسک امیجز ایک ساتھ (NAS یا RAID سیٹ)",
    "Choose a disk image file (several for a NAS or RAID set)": "ڈسک امیج فائل منتخب کریں (NAS یا RAID سیٹ کے لیے کئی)",
    "With several drives, Meetchi reads them directly. Copying them first isn't available for drive sets yet.": "کئی ڈرائیوز ہوں تو Meetchi انہیں سیدھے پڑھتا ہے۔ ڈرائیو سیٹ کی پہلے کاپی بنانے کی سہولت ابھی دستیاب نہیں۔",
    "Search the whole drive for deleted partitions and for what was on it before it was reformatted (slow)": "حذف شدہ پارٹیشنز اور فارمیٹ سے پہلے ڈرائیو پر جو تھا، اس کے لیے پوری ڈرائیو تلاش کریں (سست)",
    "Mac and NAS drives (APFS, Btrfs): read every block for more deleted files (slow)": "Mac اور NAS ڈرائیوز (APFS، Btrfs): مزید حذف شدہ فائلوں کے لیے ہر بلاک پڑھیں (سست)",
    "Select a drive in the list first.": "پہلے فہرست میں کوئی ڈرائیو منتخب کریں۔",
    "Copy the drive first. Meetchi has chosen 'It's slow, freezes, makes noises or shows read errors' for you on the next page.": "پہلے ڈرائیو کی کاپی بنائیں۔ Meetchi نے اگلے صفحے پر آپ کے لیے 'یہ سست ہے، اٹکتی ہے…' منتخب کر دیا ہے۔",
    "The drive's own self-check says it is failing.": "ڈرائیو کی اپنی جانچ کہتی ہے کہ یہ خراب ہو رہی ہے۔",
    "%d areas of the disk can't be read and are waiting to be replaced (pending sectors).": "ڈسک کے {0} حصے پڑھے نہیں جا سکتے اور تبدیل ہونے کے منتظر ہیں (pending sectors)۔",
    "%d read errors the drive could not correct.": "پڑھنے کی {0} خرابیاں جنہیں ڈرائیو درست نہیں کر سکی۔",
    "The drive has already replaced %d damaged areas (reallocated sectors).": "ڈرائیو پہلے ہی {0} خراب حصوں کو تبدیل کر چکی ہے (reallocated sectors)۔",
    "%d errors on the connection between the drive and the computer. Try another cable or USB port.": "ڈرائیو اور کمپیوٹر کے درمیان کنکشن پر {0} خرابیاں۔ کوئی دوسری کیبل یا USB پورٹ آزمائیں۔",
    "The SSD reports a critical warning.": "SSD ایک سنگین انتباہ دے رہی ہے۔",
    "The SSD has recorded %d media errors.": "SSD نے {0} میڈیا خرابیاں درج کی ہیں۔",
    "The SSD is worn out (%d%% of its rated life used).": "SSD گھس چکی ہے (اس کی متوقع عمر کا {0}% استعمال ہو چکا ہے)۔",
    "%d%% of the SSD's rated life is used.": "SSD کی متوقع عمر کا {0}% استعمال ہو چکا ہے۔",
    "It is running hot (%d °C). Let it cool, and keep it out of enclosures without airflow.": "یہ گرم چل رہی ہے ({0} °C)۔ اسے ٹھنڈا ہونے دیں، اور بغیر ہوا والے کیس میں نہ رکھیں۔",
    "Temperature %d °C.": "درجہ حرارت {0} °C۔",
    "It has been switched on for %s hours in total (about %.1f years).": "یہ کل {0} گھنٹے چالو رہی ہے (تقریباً {1} سال)۔",
    "No warning signs found.": "کوئی انتباہی علامت نہیں ملی۔",
    "This drive doesn't report its health here. Drives in USB enclosures often hide it. Installing smartmontools (smartctl) can help.": "یہ ڈرائیو یہاں اپنی صحت نہیں بتاتی۔ USB کیس میں لگی ڈرائیوز اکثر اسے چھپا لیتی ہیں۔ smartmontools (smartctl) انسٹال کرنے سے مدد مل سکتی ہے۔",
    "Windows reports the drive's health as '%s'.": "Windows ڈرائیو کی صحت '{0}' بتاتا ہے۔",
}

AR = {
    "This language's letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "قد لا تظهر حروف هذه اللغة بشكل صحيح على Linux (قيد في مجموعة أدوات Tk). تظهر بشكل سليم على Windows وMac.",
    "_name": "العربية",
    "%d  %s": "{0}  {1}",
    "%s…": "{0}…",
    "Drive": "القرص",
    "Options": "الخيارات",
    "Scan": "الفحص",
    "Choose files": "اختيار الملفات",
    "Done": "تم",
    "All": "الكل",
    "Photos": "الصور",
    "Videos": "الفيديوهات",
    "Documents": "المستندات",
    "Music": "الموسيقى",
    "Archives": "الأرشيفات",
    "Email": "البريد الإلكتروني",
    "Other": "أخرى",
    "Language": "اللغة",
    "%s (%d)": "{0} ({1})",
    "good": "سليم",
    "possibly overwritten %d%%": "ربما تمت الكتابة فوقه {0}%",
    "has unreadable sectors": "به قطاعات غير قابلة للقراءة",
    "MFT entry damaged": "سجل MFT تالف",
    "incomplete (cluster chain broken)": "غير مكتمل (سلسلة العناقيد مقطوعة)",
    "size differs from database": "الحجم يختلف عن قاعدة البيانات",
    "Tamil letters may not display correctly on Linux (a limit of the Tk toolkit). Windows and Mac show them properly.": "قد لا تظهر الحروف التاميلية بشكل صحيح على Linux (قيد في مجموعة أدوات Tk). تظهر بشكل سليم على Windows وMac.",
    "Appearance": "المظهر",
    "Automatic": "تلقائي",
    "Light": "فاتح",
    "Dark": "داكن",
    "Recover files from hard drives, SSDs, USB sticks, memory cards and iPhone backups": "استرجع الملفات من الأقراص الصلبة وأقراص SSD وذواكر USB وبطاقات الذاكرة ونسخ iPhone الاحتياطية",
    "‹  Back": "‹  رجوع",
    "Next  ›": "التالي  ›",
    "Which drive are your files on?": "على أي قرص توجد ملفاتك؟",
    "Connect the drive first. If it clicks, grinds or does not spin, stop here and use a professional recovery service. If Windows offers to format the drive, always say no.": "صِل القرص أولاً. إذا كان يُصدر طقطقة أو صوت احتكاك أو لا يدور، فتوقف هنا واستعن بخدمة استرجاع متخصصة. وإذا عرض Windows تهيئة القرص، فارفض دائماً.",
    "Contains": "يحتوي على",
    "Size": "الحجم",
    "Used": "المستخدم",
    "Type": "النوع",
    "Health": "الحالة الصحية",
    "Refresh": "تحديث",
    "Or recover from:": "أو استرجع من:",
    "iPhone/iPad backup…": "نسخة iPhone/iPad احتياطية…",
    "Disk image file…": "ملف صورة قرص…",
    "Drive letter…": "حرف القرص…",
    "Check drive health": "افحص صحة القرص",
    "nothing this computer can read": "لا شيء يستطيع هذا الحاسوب قراءته",
    "[your system drive]": "[قرص النظام لديك]",
    "This is the drive your computer runs from. Recovery from it is slower and less complete while it is in use, and you must save files to a different drive.": "هذا هو القرص الذي يعمل منه حاسوبك. يكون الاسترجاع منه أبطأ وأقل اكتمالاً أثناء استخدامه، ويجب حفظ الملفات على قرص آخر.",
    "SSDs usually erase deleted files within moments (TRIM), so deleted files are rarely recoverable. Files on a damaged or unreadable SSD usually are.": "تمسح أقراص SSD عادةً الملفات المحذوفة خلال لحظات (TRIM)، لذا نادراً ما يمكن استرجاع الملفات المحذوفة. أما ملفات قرص SSD التالف أو غير المقروء فيمكن استرجاعها عادةً.",
    "Windows reports this drive's health as '%s'. Choose 'It's slow, noisy or shows errors' on the next page.": "يُبلغ Windows أن صحة هذا القرص '{0}'. اختر 'القرص بطيء أو يتجمد…' في الصفحة التالية.",
    "Selected: %s": "المحدد: {0}",
    "Backups found on this computer:": "النسخ الاحتياطية الموجودة على هذا الحاسوب:",
    "Choose one of these, or another backup folder. It can also be a backup you recovered from another drive.": "اختر واحدة منها، أو مجلد نسخ احتياطي آخر. يمكن أن تكون أيضاً نسخة احتياطية استرجعتها من قرص آخر.",
    "Choose the iPhone or iPad backup folder, or the Backup folder that holds several. It can also be a backup you recovered from another drive.": "اختر مجلد النسخة الاحتياطية لجهاز iPhone أو iPad، أو مجلد Backup الذي يضم عدة نسخ. يمكن أن تكون أيضاً نسخة احتياطية استرجعتها من قرص آخر.",
    "On a Mac, give Meetchi Full Disk Access in System Settings > Privacy & Security if the folder appears empty.": "على Mac، امنح Meetchi صلاحية Full Disk Access من System Settings > Privacy & Security إذا ظهر المجلد فارغاً.",
    "iPhone or iPad backup folder": "مجلد نسخة iPhone أو iPad الاحتياطية",
    "No iPhone or iPad backup was found there. A backup folder contains a file called Manifest.plist.": "لم يتم العثور على نسخة احتياطية لجهاز iPhone أو iPad هناك. يحتوي مجلد النسخة الاحتياطية على ملف اسمه Manifest.plist.",
    "iPhone/iPad backup in %s": "نسخة iPhone/iPad احتياطية في {0}",
    "Choose a disk image file": "اختر ملف صورة قرص",
    "Disk image %s": "صورة القرص {0}",
    "Drive letter to recover from (for example E).": "حرف القرص المراد الاسترجاع منه (مثلاً E).",
    "Use this for a BitLocker drive after unlocking it in Windows.": "استخدم هذا لقرص BitLocker بعد فتح قفله في Windows.",
    "Drive %s:": "القرص {0}:",
    "Recovering from: %s": "الاسترجاع من: {0}",
    "Where should recovered files be saved?": "أين تُحفظ الملفات المسترجعة؟",
    "Choose folder…": "اختر مجلداً…",
    "What are you looking for?": "عمّ تبحث؟",
    "Everything": "كل شيء",
    "Only files that were deleted": "الملفات المحذوفة فقط",
    "How is the drive behaving?": "كيف يتصرف القرص؟",
    "It works, but files are missing, deleted, or it shows as RAW / asks to be formatted": "يعمل، لكن ملفات مفقودة أو محذوفة، أو يظهر بنوع RAW / يطلب التهيئة",
    "It's slow, freezes, makes noises or shows read errors  (Meetchi copies the whole drive first, then works on the copy)": "القرص بطيء أو يتجمد أو يُصدر أصواتاً أو تظهر أخطاء قراءة  (ينسخ Meetchi القرص كاملاً أولاً، ثم يعمل على النسخة)",
    "Save the drive copy as:": "احفظ نسخة القرص باسم:",
    "Recover everything straight away, without showing the list first": "استرجع كل شيء مباشرة، دون عرض القائمة أولاً",
    "Also run a deep scan for files whose names are lost (slow; finds photos, videos and documents by their content)": "شغّل أيضاً فحصاً عميقاً للملفات التي فُقدت أسماؤها (بطيء؛ يجد الصور والفيديوهات والمستندات من محتواها)",
    "Start scan  ›": "ابدأ الفحص  ›",
    "▾  Advanced": "▾  خيارات متقدمة",
    "▸  Advanced": "◂  خيارات متقدمة",
    "The copy needs %s of free space, on a different healthy drive.": "تحتاج النسخة إلى {0} من المساحة الحرة، على قرص سليم آخر.",
    "as much space as the drive": "مساحة بقدر حجم القرص",
    "Folder to save recovered files": "مجلد حفظ الملفات المسترجعة",
    "Save the drive copy as": "احفظ نسخة القرص باسم",
    "This folder is on the drive you are recovering. Saving there would overwrite the files you want back. Choose a folder on another drive.": "هذا المجلد موجود على القرص الذي تسترجع منه. الحفظ هناك سيكتب فوق الملفات التي تريد استعادتها. اختر مجلداً على قرص آخر.",
    "%s free there": "{0} حرة هناك",
    "Choose a folder to save the recovered files in.": "اختر مجلداً لحفظ الملفات المسترجعة.",
    "Please choose a folder on a different drive from the one you are recovering.": "يُرجى اختيار مجلد على قرص غير القرص الذي تسترجع منه.",
    "Can't use that folder: %s": "لا يمكن استخدام هذا المجلد: {0}",
    "Reading the iPhone backup": "قراءة نسخة iPhone الاحتياطية",
    "Choose where to save the drive copy.": "اختر مكان حفظ نسخة القرص.",
    "The drive copy can't be saved on the drive being recovered.": "لا يمكن حفظ نسخة القرص على القرص الذي يجري الاسترجاع منه.",
    "Only %s is free there but the copy needs %s. Continue anyway?": "المساحة الحرة هناك {0} فقط، لكن النسخة تحتاج إلى {1}. هل تتابع على أي حال؟",
    "Copying the drive (bad areas last)": "نسخ القرص (المناطق التالفة في النهاية)",
    "Looking for files": "البحث عن الملفات",
    "Recovering files": "استرجاع الملفات",
    "Deep scan": "الفحص العميق",
    "Starting…": "جارٍ البدء…",
    "Stopping…": "جارٍ الإيقاف…",
    "You can leave this running. Meetchi keeps the computer awake and lets you know when it's done. If you stop it, it carries on from the same place next time.": "يمكنك ترك هذا يعمل. يُبقي Meetchi الحاسوب مستيقظاً ويُعلمك عند الانتهاء. وإذا أوقفته، فإنه يتابع من النقطة نفسها في المرة القادمة.",
    "▸  Show details": "◂  إظهار التفاصيل",
    "▾  Hide details": "▾  إخفاء التفاصيل",
    "Stop": "إيقاف",
    "Continue": "متابعة",
    "Try again": "حاول مرة أخرى",
    "%.1f%%    %s of %s    %s/s    about %s left    %s": "{0}%    {1} من {2}    {3}/ث    يتبقى نحو {4}    {5}",
    "Found so far:": "ما وُجد حتى الآن:",
    "Stopped. Press Continue to carry on where it left off.": "متوقف. اضغط 'متابعة' للاستمرار من حيث توقف.",
    "This drive is encrypted, so its files can't be read directly.": "هذا القرص مشفّر، لذا لا يمكن قراءة ملفاته مباشرة.",
    "BitLocker: unlock it in Windows (enter the password or recovery key), then choose 'Drive letter' on the first page and enter its letter.": "BitLocker: افتح قفله في Windows (أدخل كلمة المرور أو مفتاح الاسترداد)، ثم اختر 'حرف القرص' في الصفحة الأولى وأدخل حرفه.",
    "LUKS (Linux): unlock it with cryptsetup, then choose /dev/mapper/NAME.": "LUKS (Linux): افتح قفله باستخدام cryptsetup، ثم اختر /dev/mapper/NAME.",
    "No readable iPhone or iPad backup was found there.": "لم يتم العثور على نسخة احتياطية مقروءة لجهاز iPhone أو iPad هناك.",
    "No readable file system was found on this drive.": "لم يتم العثور على نظام ملفات مقروء على هذا القرص.",
    "Run a deep scan? It finds photos, videos and documents by their content and names them from the details inside them where it can.": "هل تشغّل فحصاً عميقاً؟ يجد الصور والفيديوهات والمستندات من محتواها، ويسمّيها من التفاصيل الموجودة داخلها حيثما أمكن.",
    "Administrator permission is needed to read this drive.": "يلزم إذن المسؤول لقراءة هذا القرص.",
    "Something went wrong (code %s). Open 'Show details' to see why.": "حدث خطأ ما (الرمز {0}). افتح 'إظهار التفاصيل' لمعرفة السبب.",
    "Scan finished: %d files found": "انتهى الفحص: تم العثور على {0} ملف",
    "Recovery finished": "انتهى الاسترجاع",
    "choose files from the scan": "اختيار الملفات من الفحص",
    "carry on": "المتابعة",
    "You have an unfinished recovery from %s:": "لديك عملية استرجاع غير مكتملة من {0}:",
    "saving to %s": "يتم الحفظ في {0}",
    "Do you want to %s?": "هل تريد {0}؟",
    "Found %d files (%s). Tick the ones you want back.": "تم العثور على {0} ملف ({1}). ضع علامة على الملفات التي تريد استعادتها.",
    "Search:": "بحث:",
    "Still there": "ما زالت موجودة",
    "Deleted": "محذوفة",
    "Hide files that may be damaged": "إخفاء الملفات التي قد تكون تالفة",
    "Name": "الاسم",
    "Modified": "آخر تعديل",
    "Condition": "الحالة",
    "Folder": "المجلد",
    "Preview": "معاينة",
    "Open": "فتح",
    "Loading…": "جارٍ التحميل…",
    "Click a file to see its details.": "انقر على ملف لرؤية تفاصيله.",
    "Tick all shown": "ضع علامة على كل ما هو معروض",
    "Untick all": "إزالة كل العلامات",
    "Deep scan for more…": "فحص عميق للمزيد…",
    "Recover ticked files  ›": "استرجع الملفات المعلَّمة  ›",
    "All folders (%d)": "كل المجلدات ({0})",
    "%d ticked (%s)%s": "{0} معلَّم ({1}){2}",
    "(showing first 20,000; use search or folders to narrow)": "(يُعرض أول 20,000؛ استخدم البحث أو المجلدات للتضييق)",
    "Couldn't load a preview of this file.": "تعذر تحميل معاينة لهذا الملف.",
    "No preview for this type here. Click Open to view it in its usual app.": "لا توجد معاينة لهذا النوع هنا. انقر 'فتح' لعرضه في تطبيقه المعتاد.",
    "Tick the files you want back first (click the box at the start of each row, or use 'Tick all shown').": "ضع علامة أولاً على الملفات التي تريد استعادتها (انقر المربع في بداية كل صف، أو استخدم 'ضع علامة على كل ما هو معروض').",
    "Recovering %d files": "استرجاع {0} ملف",
    "A deep scan reads the whole drive looking for photos, videos, music and documents by their content, including ones whose names are gone. It can take hours on a large drive. Start it?": "يقرأ الفحص العميق القرص كاملاً بحثاً عن الصور والفيديوهات والموسيقى والمستندات من محتواها، بما فيها التي فُقدت أسماؤها. قد يستغرق ساعات على قرص كبير. هل تبدأ؟",
    "Recovered %d files (%s)": "تم استرجاع {0} ملف ({1})",
    "Saved in %s": "محفوظة في {0}",
    "%d file": "{0} ملف",
    "%d files": "{0} ملفات",
    "%d of these came from the deep scan and are in the Carved folder, named from the details inside them where possible.": "{0} منها جاءت من الفحص العميق وهي في مجلد Carved، وقد سُميت من التفاصيل الموجودة داخلها حيثما أمكن.",
    "%d files may be damaged (part of them was unreadable or overwritten).": "{0} ملف قد يكون تالفاً (تعذرت قراءة جزء منه أو تمت الكتابة فوقه).",
    "Show them": "إظهارها",
    "All recovered files look complete.": "كل الملفات المسترجعة تبدو مكتملة.",
    "Open the folder": "فتح المجلد",
    "Recover from another drive": "الاسترجاع من قرص آخر",
    "Files that may be damaged": "الملفات التي قد تكون تالفة",
    "Close": "إغلاق",
    "Checking the drive's health…": "جارٍ فحص صحة القرص…",
    "Drive health": "صحة القرص",
    "Looks healthy": "يبدو سليماً",
    "Some warning signs": "بعض علامات التحذير",
    "This drive is failing": "هذا القرص يتعطل",
    "Health unknown": "الحالة الصحية غير معروفة",
    "Open the report": "فتح التقرير",
    "Checking for files that are copies of each other…": "جارٍ البحث عن ملفات هي نسخ من بعضها…",
    "No file was recovered twice.": "لم يُسترجع أي ملف مرتين.",
    "%d files are exact copies of other recovered files (%s).": "{0} ملف هي نسخ مطابقة لملفات مسترجعة أخرى ({1}).",
    "Move the copies aside": "ضع النسخ جانباً",
    "Moved %d copies into the '%s' folder.": "تم نقل {0} نسخة إلى المجلد '{1}'.",
    "Copies of other files": "نسخ من ملفات أخرى",
    "Hide likely copies (%d)": "إخفاء النسخ المحتملة ({0})",
    "Photos as thumbnails…": "الصور كصور مصغرة…",
    "Photos %d to %d of %d, loading…": "الصور {0} إلى {1} من {2}، جارٍ التحميل…",
    "Photos %d to %d of %d (page %d of %d)": "الصور {0} إلى {1} من {2} (الصفحة {3} من {4})",
    "Next page  ›": "الصفحة التالية  ›",
    "‹  Previous page": "‹  الصفحة السابقة",
    "Click a photo to tick or untick it.": "انقر على صورة لوضع علامة عليها أو إزالتها.",
    "(no preview)": "(لا توجد معاينة)",
    "There are no photos in the list as it is filtered now.": "لا توجد صور في القائمة بحسب التصفية الحالية.",
    "This drive is locked with BitLocker. Enter its 48-digit recovery key.": "هذا القرص مقفل بواسطة BitLocker. أدخل مفتاح الاسترداد المكون من 48 رقماً.",
    "You can find it in your Microsoft account (aka.ms/myrecoverykey), on a printout, or in a file saved when BitLocker was turned on. A BitLocker password also works.": "تجده في حسابك على Microsoft (aka.ms/myrecoverykey)، أو على ورقة مطبوعة، أو في ملف حُفظ عند تشغيل BitLocker. تعمل كلمة مرور BitLocker أيضاً.",
    "This backup is encrypted. Enter the password that was set for it in iTunes or Finder ('Encrypt local backup'). It is not your iPhone passcode.": "هذه النسخة الاحتياطية مشفّرة. أدخل كلمة المرور التي عُيّنت لها في iTunes أو Finder ('Encrypt local backup'). ليست رمز قفل iPhone.",
    "That didn't work. Check it and try again.": "لم ينجح ذلك. تحقق وحاول مرة أخرى.",
    "Repair a video…": "إصلاح فيديو…",
    "A video won't play?": "فيديو لا يعمل؟",
    "Choose the video that won't play": "اختر الفيديو الذي لا يعمل",
    "Choose a video that plays": "اختر فيديو يعمل",
    "Save the repaired video as": "احفظ الفيديو المُصلَح باسم",
    "Now choose a video that does play, made by the same phone or camera with the same settings (for example another video from the same day). Meetchi copies its layout to rebuild the broken one.": "الآن اختر فيديو يعمل، صُوّر بالهاتف أو الكاميرا نفسها وبالإعدادات نفسها (مثلاً فيديو آخر من اليوم نفسه). ينسخ Meetchi بنيته لإعادة بناء الفيديو التالف.",
    "Choose a new name, so the original videos are kept.": "اختر اسماً جديداً حتى تبقى الفيديوهات الأصلية كما هي.",
    "This video couldn't be repaired:": "تعذر إصلاح هذا الفيديو:",
    "Some videos found by the deep scan have lost their index and won't play. They are in Carved/Videos/Need repair. Use 'Repair a video' with a video from the same phone or camera that does play.": "فقدت بعض الفيديوهات التي وجدها الفحص العميق فهرسها ولا تعمل. وهي في Carved/Videos/Need repair. استخدم 'إصلاح فيديو' مع فيديو يعمل من الهاتف أو الكاميرا نفسها.",
    "Saved as %s": "حُفظ باسم {0}",
    "Recovering a NAS or RAID set? Connect all its drives and select them together (hold Ctrl, or Cmd on a Mac). One missing drive is fine for RAID 1, 5, 6 and 10.": "تسترجع من مجموعة NAS أو RAID؟ صِل كل أقراصها واخترها معاً (اضغط Ctrl مع الاستمرار، أو Cmd على Mac). لا مشكلة في غياب قرص واحد في RAID 1 و5 و6 و10.",
    "%d drives together (a NAS or RAID set)": "{0} أقراص معاً (مجموعة NAS أو RAID)",
    "%d disk images together (a NAS or RAID set)": "{0} صور أقراص معاً (مجموعة NAS أو RAID)",
    "Choose a disk image file (several for a NAS or RAID set)": "اختر ملف صورة قرص (عدة ملفات لمجموعة NAS أو RAID)",
    "With several drives, Meetchi reads them directly. Copying them first isn't available for drive sets yet.": "مع عدة أقراص يقرأها Meetchi مباشرة. نسخ مجموعات الأقراص أولاً غير متاح بعد.",
    "Search the whole drive for deleted partitions and for what was on it before it was reformatted (slow)": "ابحث في القرص كله عن الأقسام المحذوفة وعمّا كان عليه قبل إعادة تهيئته (بطيء)",
    "Mac and NAS drives (APFS, Btrfs): read every block for more deleted files (slow)": "أقراص Mac وNAS (APFS، Btrfs): اقرأ كل كتلة لإيجاد مزيد من الملفات المحذوفة (بطيء)",
    "Select a drive in the list first.": "اختر قرصاً من القائمة أولاً.",
    "Copy the drive first. Meetchi has chosen 'It's slow, freezes, makes noises or shows read errors' for you on the next page.": "انسخ القرص أولاً. اختار Meetchi لك 'القرص بطيء أو يتجمد…' في الصفحة التالية.",
    "The drive's own self-check says it is failing.": "يقول الفحص الذاتي للقرص إنه يتعطل.",
    "%d areas of the disk can't be read and are waiting to be replaced (pending sectors).": "{0} منطقة من القرص لا يمكن قراءتها وتنتظر الاستبدال (pending sectors).",
    "%d read errors the drive could not correct.": "{0} خطأ قراءة لم يستطع القرص تصحيحه.",
    "The drive has already replaced %d damaged areas (reallocated sectors).": "استبدل القرص بالفعل {0} منطقة تالفة (reallocated sectors).",
    "%d errors on the connection between the drive and the computer. Try another cable or USB port.": "{0} خطأ في الاتصال بين القرص والحاسوب. جرّب كابلاً آخر أو منفذ USB آخر.",
    "The SSD reports a critical warning.": "يُبلغ قرص SSD عن تحذير خطير.",
    "The SSD has recorded %d media errors.": "سجّل قرص SSD عدد {0} من أخطاء الوسائط.",
    "The SSD is worn out (%d%% of its rated life used).": "قرص SSD مستهلَك (استُخدم {0}% من عمره المقدّر).",
    "%d%% of the SSD's rated life is used.": "استُخدم {0}% من العمر المقدّر لقرص SSD.",
    "It is running hot (%d °C). Let it cool, and keep it out of enclosures without airflow.": "يعمل وهو ساخن ({0} °C). اتركه يبرد، ولا تضعه في علبة بلا تهوية.",
    "Temperature %d °C.": "درجة الحرارة {0} °C.",
    "It has been switched on for %s hours in total (about %.1f years).": "عمل لمدة {0} ساعة إجمالاً (نحو {1} سنة).",
    "No warning signs found.": "لم يتم العثور على علامات تحذير.",
    "This drive doesn't report its health here. Drives in USB enclosures often hide it. Installing smartmontools (smartctl) can help.": "لا يُبلغ هذا القرص عن صحته هنا. غالباً ما تخفيها الأقراص الموضوعة في علب USB. قد يساعد تثبيت smartmontools (smartctl).",
    "Windows reports the drive's health as '%s'.": "يُبلغ Windows أن صحة القرص '{0}'.",
}

LANG = {"code": "en", "tables": {"ta": TA, "hi": HI, "ur": UR, "ar": AR}}
RTL_LANGS = {"ur", "ar"}
_TPL = {}


def _template_regex(key):
    rx = _TPL.get(key)
    if rx is None:
        parts = re.split(r"(%%|%\.\d+f|%[dsf])", key)
        out = []
        for p in parts:
            if p == "%%":
                out.append("%")
            elif p == "%d":
                out.append(r"(-?[\d,]+)")
            elif p in ("%s",):
                out.append(r"(.*?)")
            elif p and p.startswith("%") and p.endswith("f"):
                out.append(r"(-?[\d.]+)")
            else:
                out.append(re.escape(p))
        rx = _TPL[key] = re.compile("^" + "".join(out) + "$", re.S)
    return rx


def load_languages():
    """Built-in Tamil plus any <settings folder>/languages/<code>.json files."""
    import json
    d = os.path.join(config_dir(), "languages")
    try:
        for n in os.listdir(d):
            if n.endswith(".json"):
                with open(os.path.join(d, n), encoding="utf-8") as f:
                    LANG["tables"][n[:-5]] = json.load(f)
    except OSError:
        pass


_RTL_CHARS = re.compile("[\u0590-\u08FF\uFB1D-\uFDFF\uFE70-\uFEFF]")


def tr(text):
    """Translate UI text into the current language. Text with numbers or names in it matches %d/%s templates.
    Right-to-left results are wrapped in a right-to-left embedding, so a line that mixes Urdu or Arabic with
    English words (SSD, iPhone) reads in the right order on every system."""
    out = _tr(text)
    if LANG["code"] in RTL_LANGS and (IS_WIN or sys.platform == "darwin") and isinstance(out, str) and \
            _RTL_CHARS.search(out) and not out.startswith("\u202b"):
        return "\u202b" + out + "\u202c"
    return out


_TEMPLATE_ORDER = {}


def _templates(table):
    """Templates with numbers or names, most specific first (so 'All folders (%d)' wins over '%s (%d)')."""
    key = id(table), len(table)
    if key not in _TEMPLATE_ORDER:
        items = [(k, v) for k, v in table.items() if "%" in k]
        items.sort(key=lambda kv: -len(re.sub(r"%(?:\.\d+)?[dsf%]", "", kv[0])))
        _TEMPLATE_ORDER[key] = items
    return _TEMPLATE_ORDER[key]


def _tr(text):
    if LANG["code"] == "en" or not isinstance(text, str) or not text.strip():
        return text
    table = LANG["tables"].get(LANG["code"], {})
    m = re.match(r"^(\s*)(.*?)(\s*)$", text, re.S)
    lead, core, trail = m.groups()
    if core in table and table[core]:
        return lead + table[core] + trail
    for key, val in _templates(table):
        if val:
            mm = _template_regex(key).match(core)
            if mm:
                parts = [tr(g) for g in mm.groups()]
                if LANG["code"] in RTL_LANGS and (IS_WIN or sys.platform == "darwin"):
                    # keep "29.0 MB" or a path in its own left-to-right order
                    parts = [p if _RTL_CHARS.search(p) else "\u202a" + p + "\u202c" for p in parts]
                return lead + val.format(*parts) + trail
    if "\n" in core:
        return lead + "\n".join(tr(line) for line in core.split("\n")) + trail
    return text


def cmd_lang_template(a):
    """Write a translation template: every English phrase the window uses, with an empty translation."""
    import json
    data = {"_name": "Language name in that language"}
    data.update({k: "" for k in TA if k != "_name"})
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    print("Wrote %d phrases to %s. Fill in the translations, save it as <language code>.json in %s, "
          "and pick it from the language menu." % (len(data) - 1, a.out, os.path.join(config_dir(), "languages")))


_MIRROR = {"left": "right", "right": "left", "w": "e", "e": "w", "nw": "ne", "ne": "nw", "sw": "se", "se": "sw"}


def install_rtl_packing(tkinter_module):
    """For right-to-left languages, lay the window out as a mirror image: what is packed on the left goes
    on the right. Works for every pack() call, so the layout code itself doesn't change."""
    Pack = tkinter_module.Pack
    if getattr(Pack, "_meetchi_rtl", False):
        return
    orig = Pack.pack_configure

    def pack_configure(self, cnf={}, **kw):
        if LANG["code"] in RTL_LANGS:
            kw = dict(cnf, **kw)
            cnf = {}
            for k in ("side", "anchor"):
                if isinstance(kw.get(k), str) and kw[k] in _MIRROR:
                    kw[k] = _MIRROR[kw[k]]
            pad = kw.get("padx")
            if isinstance(pad, (tuple, list)) and len(pad) == 2:
                kw["padx"] = (pad[1], pad[0])
        return orig(self, cnf, **kw)
    Pack.pack_configure = Pack.pack = pack_configure
    Pack._meetchi_rtl = True


def _translating(cls):
    """A widget class whose 'text' option is translated when set."""
    class W(cls):
        def __init__(self, master=None, **kw):
            if "text" in kw:
                kw["text"] = tr(kw["text"])
            cls.__init__(self, master, **kw)

        def configure(self, cnf=None, **kw):
            if "text" in kw:
                kw["text"] = tr(kw["text"])
            return cls.configure(self, cnf, **kw)
        config = configure

    W.__name__ = cls.__name__
    return W


class _TtkProxy:
    def __init__(self, ttk):
        self._ttk = ttk
        for n in ("Label", "Button", "Checkbutton", "Radiobutton", "LabelFrame"):
            setattr(self, n, _translating(getattr(ttk, n)))

        class Treeview(ttk.Treeview):
            def heading(self, column, option=None, **kw):
                if "text" in kw:
                    kw["text"] = tr(kw["text"])
                return ttk.Treeview.heading(self, column, option, **kw)

            def insert(self, parent, index, iid=None, **kw):
                if "text" in kw:
                    kw["text"] = tr(kw["text"])
                return ttk.Treeview.insert(self, parent, index, iid, **kw)
        self.Treeview = Treeview

    def __getattr__(self, name):
        return getattr(self._ttk, name)


class _DialogProxy:
    """messagebox / filedialog wrapper that translates titles and messages."""

    def __init__(self, mod):
        self._mod = mod

    def __getattr__(self, name):
        fn = getattr(self._mod, name)
        if not callable(fn):
            return fn

        def call(*args, **kw):
            args = [tr(x) if isinstance(x, str) else x for x in args]
            for k in ("title", "message"):
                if k in kw:
                    kw[k] = tr(kw[k])
            return fn(*args, **kw)
        return call


def os_prefers_dark():
    try:
        if IS_WIN:
            import winreg
            k = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                               r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
            return winreg.QueryValueEx(k, "AppsUseLightTheme")[0] == 0
        if sys.platform == "darwin":
            r = subprocess.run(["defaults", "read", "-g", "AppleInterfaceStyle"], capture_output=True, text=True)
            return "Dark" in r.stdout
        r = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "color-scheme"],
                           capture_output=True, text=True, timeout=5)
        return "dark" in r.stdout
    except Exception:
        return False


def load_settings():
    import json
    try:
        with open(os.path.join(config_dir(), "settings.json")) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(s):
    import json
    try:
        with open(os.path.join(config_dir(), "settings.json"), "w") as f:
            json.dump(s, f)
    except OSError:
        pass


PALETTES = {
    "light": {"bg": "#F3F7F6", "surface": "#FFFFFF", "fg": "#132B2A", "muted": "#566866", "accent": "#12707A",
              "accent_hover": "#0E5C64", "on_accent": "#FFFFFF", "border": "#D3DEDC", "select": "#CDE7E4",
              "warn": "#B3261E", "good": "#2E7D32", "heading": "#0A3A42", "step": "#8A9897", "amber": "#C77D0A"},
    "dark": {"bg": "#0E1C1E", "surface": "#152A2D", "fg": "#E4F0EE", "muted": "#93AAA7", "accent": "#2BA3AE",
             "accent_hover": "#3BB7C2", "on_accent": "#06191B", "border": "#28444A", "select": "#1F4D52",
             "warn": "#FF8A80", "good": "#81C995", "heading": "#BFE6E3", "step": "#6F8A88", "amber": "#F5A524"},
}
LANG_FONTS = {
    "hi": ("Nirmala UI", "Mangal", "Kohinoor Devanagari", "Devanagari Sangam MN", "Noto Sans Devanagari",
           "Lohit Devanagari"),
    "ur": ("Segoe UI", "Geeza Pro", "Noto Naskh Arabic", "Noto Sans Arabic", "DejaVu Sans"),
    "ar": ("Segoe UI", "Geeza Pro", "Noto Naskh Arabic", "Noto Sans Arabic", "DejaVu Sans"),
}
TAMIL_FONTS = ("Nirmala UI", "Latha", "Tamil Sangam MN", "Tamil MN", "Noto Sans Tamil", "Noto Sans Tamil UI",
               "Lohit Tamil")


TEAL, TEAL_DARK, AMBER, RED, GREEN, GREY = "#12707A", "#0A3A42", "#F5A524", "#B3261E", "#2E7D32", "#8A8A8A"
STEPS = [("source", "Drive"), ("options", "Options"), ("run", "Scan"), ("results", "Choose files"), ("finish", "Done")]
CATS = [("all", "All"), ("photos", "Photos"), ("videos", "Videos"), ("documents", "Documents"),
        ("music", "Music"), ("archives", "Archives"), ("email", "Email"), ("other", "Other")]


class App:
    def __init__(self, root, tk, ttk, filedialog, messagebox):
        self.root, self.tk = root, tk
        install_rtl_packing(tk)
        self.ttk = _TtkProxy(ttk)
        self.fd, self.mb = _DialogProxy(filedialog), _DialogProxy(messagebox)
        root.title("Meetchi %s" % VERSION)
        try:
            self.icon = tk.PhotoImage(data=ICON_PNG)
            root.iconphoto(True, self.icon)
        except Exception:
            self.icon = None
        self.s = max(1.0, root.winfo_fpixels("1i") / 96.0)
        import tkinter.font as tkfont
        self.tkfont = tkfont
        self.base_family = tkfont.nametofont("TkDefaultFont").actual("family")
        self.settings = load_settings()
        load_languages()
        LANG["code"] = self.settings.get("lang", "en") if self.settings.get("lang", "en") in \
            ["en"] + list(LANG["tables"]) else "en"
        self.dark = {"dark": True, "light": False}.get(self.settings.get("theme"), os_prefers_dark())
        self.style = ttk.Style()
        root.minsize(self.px(820), self.px(600))

        self.job = None
        self.queue = []
        self.awake = Awake()
        self.source, self.source_size, self.source_kind, self.source_desc = None, 0, "disk", ""
        self.also = []
        self.secret = None                  # kept in memory only, never saved
        self.dest = tk.StringVar()
        self.image_path = tk.StringVar()
        self.behaviour = tk.StringVar(value="ok")
        self.deleted_only = tk.BooleanVar(value=False)
        self.deep = tk.BooleanVar(value=False)
        self.thorough = tk.BooleanVar(value=False)
        self.lost = tk.BooleanVar(value=False)
        self.straight = tk.BooleanVar(value=False)
        self.type_vars = {k: tk.BooleanVar(value=(k is None)) for k in
                          (None, "photos", "videos", "documents", "music", "archives", "email")}
        self.drives = []
        self.work = None
        self.step = "source"
        self.phase_text = ""
        self.outer = None
        self.dest.trace_add("write", lambda *a: self.step == "options" and self.check_dest())

        self.build_shell()
        root.update_idletasks()
        w = max(self.px(980), root.winfo_reqwidth())
        h = min(max(self.px(720), root.winfo_reqheight()), root.winfo_screenheight() - self.px(80))
        root.geometry("%dx%d" % (min(w, root.winfo_screenwidth() - 40), h))
        root.after(400, self.offer_resume)

    def px(self, n):
        return int(n * getattr(self, "s", 1.0))

    def fam(self):
        """Font family for the current language (one that has its letters)."""
        fonts = TAMIL_FONTS if LANG["code"] == "ta" else LANG_FONTS.get(LANG["code"], ())
        if fonts:
            avail = set(self.tkfont.families())
            for f in fonts:
                if f in avail:
                    return f
        return self.base_family

    # ---------------------------------------------------------------- look and feel
    def apply_theme(self):
        p = self.pal = PALETTES["dark" if self.dark else "light"]
        st, px, fam = self.style, self.px, self.fam()
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont", "TkCaptionFont"):
            try:
                self.tkfont.nametofont(name).configure(family=fam)
            except Exception:
                pass
        st.theme_use("clam")
        k = 1.3 if sys.platform == "darwin" else 1.0
        fs = lambda n: int(round(n * k))
        base = (fam, fs(10))
        st.configure(".", background=p["bg"], foreground=p["fg"], fieldbackground=p["surface"],
                     bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"], troughcolor=p["border"],
                     focuscolor=p["accent"], selectbackground=p["select"], selectforeground=p["fg"],
                     insertcolor=p["fg"], font=base)
        st.configure("TFrame", background=p["bg"])
        st.configure("TLabel", background=p["bg"], foreground=p["fg"],
                     justify="right" if LANG["code"] in RTL_LANGS else "left")
        st.configure("TButton", background=p["surface"], foreground=p["fg"], bordercolor=p["border"],
                     lightcolor=p["surface"], darkcolor=p["surface"], padding=(px(12), px(5)), relief="solid",
                     borderwidth=1)
        st.map("TButton", background=[("disabled", p["bg"]), ("pressed", p["select"]), ("active", p["select"])],
               foreground=[("disabled", p["step"])], bordercolor=[("focus", p["accent"])])
        for name, pad in (("Accent.TButton", (px(18), px(8))), ("Big.TButton", (px(16), px(7)))):
            accent = name.startswith("Accent")
            st.configure(name, background=p["accent"] if accent else p["surface"],
                         foreground=p["on_accent"] if accent else p["fg"],
                         bordercolor=p["accent"] if accent else p["border"],
                         lightcolor=p["accent"] if accent else p["surface"],
                         darkcolor=p["accent"] if accent else p["surface"],
                         padding=pad, font=(fam, fs(10), "bold"))
            st.map(name, background=[("disabled", p["border"]), ("pressed", p["accent_hover"] if accent else p["select"]),
                                     ("active", p["accent_hover"] if accent else p["select"])],
                   foreground=[("disabled", p["muted"])],
                   lightcolor=[("active", p["accent_hover"] if accent else p["select"])],
                   darkcolor=[("active", p["accent_hover"] if accent else p["select"])])
        for w in ("TCheckbutton", "TRadiobutton"):
            st.configure(w, background=p["bg"], foreground=p["fg"], indicatorbackground=p["surface"],
                         indicatorforeground=p["accent"], indicatormargin=(0, 0, px(6), 0), focuscolor=p["bg"])
            st.map(w, background=[("active", p["bg"])], indicatorbackground=[("selected", p["surface"])],
                   foreground=[("disabled", p["step"])])
        st.configure("TEntry", fieldbackground=p["surface"], foreground=p["fg"], bordercolor=p["border"],
                     lightcolor=p["surface"], darkcolor=p["surface"], insertcolor=p["fg"], padding=px(4))
        st.map("TEntry", bordercolor=[("focus", p["accent"])])
        st.configure("TCombobox", fieldbackground=p["surface"], background=p["surface"], foreground=p["fg"],
                     arrowcolor=p["fg"], bordercolor=p["border"], lightcolor=p["surface"], darkcolor=p["surface"])
        st.map("TCombobox", fieldbackground=[("readonly", p["surface"])], foreground=[("readonly", p["fg"])],
               selectbackground=[("readonly", p["surface"])], selectforeground=[("readonly", p["fg"])])
        self.root.option_add("*TCombobox*Listbox.background", p["surface"])
        self.root.option_add("*TCombobox*Listbox.foreground", p["fg"])
        self.root.option_add("*TCombobox*Listbox.selectBackground", p["select"])
        self.root.option_add("*TCombobox*Listbox.selectForeground", p["fg"])
        st.configure("Treeview", background=p["surface"], fieldbackground=p["surface"], foreground=p["fg"],
                     bordercolor=p["border"], lightcolor=p["surface"], darkcolor=p["surface"], rowheight=px(24))
        st.map("Treeview", background=[("selected", p["select"])], foreground=[("selected", p["fg"])])
        st.configure("Treeview.Heading", background=p["bg"], foreground=p["heading"], relief="flat",
                     bordercolor=p["border"], lightcolor=p["bg"], darkcolor=p["bg"], font=(fam, fs(10), "bold"),
                     padding=(px(4), px(3)))
        st.map("Treeview.Heading", background=[("active", p["select"])])
        for o in ("Vertical", "Horizontal"):
            st.configure("%s.TScrollbar" % o, background=p["surface"], troughcolor=p["bg"], bordercolor=p["bg"],
                         arrowcolor=p["muted"], lightcolor=p["surface"], darkcolor=p["surface"])
            st.map("%s.TScrollbar" % o, background=[("active", p["select"])])
        st.configure("Teal.Horizontal.TProgressbar", background=p["accent"], troughcolor=p["border"],
                     bordercolor=p["border"], lightcolor=p["accent"], darkcolor=p["accent"], thickness=px(14))
        st.configure("TSeparator", background=p["border"])
        st.configure("TPanedwindow", background=p["bg"])
        st.configure("Sash", sashthickness=px(6), gripcount=0, background=p["bg"])
        st.configure("Title.TLabel", font=(fam, fs(18), "bold"), foreground=p["heading"])
        st.configure("H.TLabel", font=(fam, fs(13), "bold"), foreground=p["heading"])
        st.configure("Big.TLabel", font=(fam, fs(21), "bold"), foreground=p["heading"])
        st.configure("Muted.TLabel", foreground=p["muted"])
        st.configure("Warn.TLabel", foreground=p["warn"])
        st.configure("Good.TLabel", foreground=p["good"])
        st.configure("Found.TLabel", foreground=p["amber"], font=(fam, fs(11), "bold"))
        st.configure("Step.TLabel", foreground=p["step"])
        st.configure("StepOn.TLabel", foreground=p["accent"], font=(fam, fs(10), "bold"))
        self.root.configure(bg=p["bg"])
        if IS_WIN:
            try:                                     # dark title bar to match
                import ctypes
                hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
                val = ctypes.c_int(1 if self.dark else 0)
                ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, 20, ctypes.byref(val), ctypes.sizeof(val))
            except Exception:
                pass

    def text_widget(self, parent, **kw):
        p = self.pal
        return self.tk.Text(parent, bg=p["surface"], fg=p["fg"], insertbackground=p["fg"],
                            highlightthickness=1, highlightbackground=p["border"], highlightcolor=p["accent"],
                            relief="flat", **kw)

    def build_shell(self):
        self.apply_theme()
        if self.outer is not None:
            self.outer.destroy()
        ttk = self.ttk
        outer = self.outer = ttk.Frame(self.root, padding=(self.px(18), self.px(12)))
        outer.pack(fill="both", expand=True)
        head = ttk.Frame(outer)
        head.pack(fill="x")
        if self.icon:
            ttk.Label(head, image=self.icon).pack(side="left", padx=(0, self.px(12)))
        ht = ttk.Frame(head)
        ht.pack(side="left")
        ttk.Label(ht, text="Meetchi", style="Title.TLabel").pack(anchor="w")
        ttk.Label(ht, text="Recover files from hard drives, SSDs, USB sticks, memory cards and iPhone backups",
                  style="Muted.TLabel").pack(anchor="w")
        tools = ttk.Frame(head)
        tools.pack(side="right", anchor="n")
        names = [("en", "English")] + [(c, t.get("_name", c)) for c, t in sorted(LANG["tables"].items())]
        self.lang_codes = {n: c for c, n in names}
        self.lang_var = self.tk.StringVar(value=dict(names).get(LANG["code"], "English"))
        cb = ttk.Combobox(tools, textvariable=self.lang_var, values=[n for _, n in names], state="readonly",
                          width=10)
        cb.pack(side="right")
        cb.bind("<<ComboboxSelected>>", self.on_language)
        ttk.Label(tools, text="Language").pack(side="right", padx=(self.px(14), self.px(4)))
        themes = [("auto", tr("Automatic")), ("light", tr("Light")), ("dark", tr("Dark"))]
        self.theme_names = {n: k for k, n in themes}
        self.theme_var = self.tk.StringVar(value=dict(themes)[self.settings.get("theme", "auto")])
        tcb = ttk.Combobox(tools, textvariable=self.theme_var, values=[n for _, n in themes], state="readonly",
                           width=11)
        tcb.pack(side="right")
        tcb.bind("<<ComboboxSelected>>", self.on_theme)
        ttk.Label(tools, text="Appearance").pack(side="right", padx=(0, self.px(4)))
        self.stepbar = ttk.Frame(outer)
        self.stepbar.pack(fill="x", pady=(self.px(12), self.px(6)))
        ttk.Separator(outer).pack(fill="x")
        self.body = ttk.Frame(outer)
        self.body.pack(fill="both", expand=True, pady=(self.px(10), 0))
        ttk.Separator(outer).pack(fill="x", pady=(self.px(8), 0))
        self.nav = ttk.Frame(outer)
        self.nav.pack(fill="x", pady=(self.px(8), 0))
        self.show(self.step)

    def on_theme(self, _e=None):
        choice = self.theme_names.get(self.theme_var.get(), "auto")
        self.settings["theme"] = choice
        save_settings(self.settings)
        self.dark = {"dark": True, "light": False}.get(choice, os_prefers_dark())
        self.build_shell()

    def on_language(self, _e=None):
        LANG["code"] = self.lang_codes.get(self.lang_var.get(), "en")
        self.settings["lang"] = LANG["code"]
        save_settings(self.settings)
        self.build_shell()
        if LANG["code"] == "ta" and not IS_WIN and sys.platform != "darwin":
            self.mb.showinfo("Meetchi", "Tamil letters may not display correctly on Linux (a limit of the Tk "
                             "toolkit). Windows and Mac show them properly.", parent=self.root)
        elif LANG["code"] in ("hi", "ur", "ar") and not IS_WIN and sys.platform != "darwin":
            self.mb.showinfo("Meetchi", "This language's letters may not display correctly on Linux (a limit of "
                             "the Tk toolkit). Windows and Mac show them properly.", parent=self.root)

    # ---------------------------------------------------------------- layout helpers
    def clear(self, frame):
        for w in frame.winfo_children():
            w.destroy()

    def show(self, step):
        self.step = step
        self.clear(self.body)
        self.clear(self.nav)
        self.clear(self.stepbar)
        names = [k for k, _ in STEPS]
        cur = names.index(step)
        for i, (k, label) in enumerate(STEPS):
            if i:
                self.ttk.Label(self.stepbar, text="  \u203a  ", style="Step.TLabel").pack(side="left")
            self.ttk.Label(self.stepbar, text="%d  %s" % (i + 1, label),
                           style="StepOn.TLabel" if i == cur else "Step.TLabel").pack(side="left")
        getattr(self, "build_" + step)()

    def nav_buttons(self, back=None, next_text=None, next_cmd=None, next_state="normal"):
        if back:
            self.ttk.Button(self.nav, text="\u2039  Back", command=back).pack(side="left")
        if next_text:
            self.next_btn = self.ttk.Button(self.nav, text=next_text, style="Accent.TButton", command=next_cmd,
                                            state=next_state)
            self.next_btn.pack(side="right")

    def say(self, text):
        if getattr(self, "log", None) is not None and self.log.winfo_exists():
            self.log.configure(state="normal")
            self.log.insert("end", text if text.endswith("\n") else text + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        self.log_text = getattr(self, "log_text", "") + text + "\n"

    def set_phase(self, text):
        self.phase_text = text
        if getattr(self, "phase", None) is not None and self.phase.winfo_exists():
            self.phase.configure(text=text)

    # ---------------------------------------------------------------- step 1: drive
    def build_source(self):
        ttk = self.ttk
        b = self.body
        ttk.Label(b, text="Which drive are your files on?", style="H.TLabel").pack(anchor="w")
        ttk.Label(b, style="Muted.TLabel", wraplength=self.px(880), text=(
            "Connect the drive first. If it clicks, grinds or does not spin, stop here and use a professional "
            "recovery service. If Windows offers to format the drive, always say no.")).pack(anchor="w",
                                                                                         pady=(2, self.px(8)))
        tf = ttk.Frame(b)
        tf.pack(fill="both", expand=True)
        cols = ("drive", "volumes", "size", "used", "kind", "health")
        self.dtree = ttk.Treeview(tf, columns=cols, show="headings", selectmode="extended", height=7)
        for c, t, w, st in (("drive", "Drive", 250, True), ("volumes", "Contains", 280, True),
                            ("size", "Size", 80, False), ("used", "Used", 80, False),
                            ("kind", "Type", 110, False), ("health", "Health", 90, False)):
            self.dtree.heading(c, text=t, anchor="w")
            self.dtree.column(c, width=self.px(w), stretch=st, anchor="w")
        self.dtree.tag_configure("system", foreground=self.pal["muted"])
        self.dtree.tag_configure("bad", foreground=self.pal["warn"])
        sb = ttk.Scrollbar(tf, command=self.dtree.yview)
        self.dtree.configure(yscrollcommand=sb.set)
        self.dtree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.dtree.bind("<<TreeviewSelect>>", self.on_drive)
        self.dtree.bind("<Double-1>", lambda e: self.source and self.show("options"))
        row = ttk.Frame(b)
        row.pack(fill="x", pady=self.px(8))
        ttk.Button(row, text="Refresh", command=self.refresh_drives).pack(side="left")
        ttk.Label(row, text="   Or recover from:").pack(side="left")
        ttk.Button(row, text="iPhone/iPad backup\u2026", command=self.pick_ios).pack(side="left", padx=self.px(4))
        ttk.Button(row, text="Disk image file\u2026", command=self.pick_image_source).pack(side="left")
        if IS_WIN:
            ttk.Button(row, text="Drive letter\u2026", command=self.pick_letter).pack(side="left",
                                                                                   padx=self.px(4))
        self.health_btn = ttk.Button(row, text="Check drive health", command=self.check_health,
                                     state="normal" if self.source_kind == "disk" and self.source and
                                     is_device(self.source) else "disabled")
        self.health_btn.pack(side="right")
        self.src_info = ttk.Label(b, text="", wraplength=self.px(880))
        self.src_info.pack(anchor="w", pady=(self.px(4), 0))
        self.nav_buttons(next_text="Next  \u203a", next_cmd=lambda: self.show("options"),
                         next_state="normal" if self.source else "disabled")
        self.refresh_drives()
        ttk.Label(b, style="Muted.TLabel", wraplength=self.px(880), text=(
            "Recovering a NAS or RAID set? Connect all its drives and select them together (hold Ctrl, or Cmd on a "
            "Mac). One missing drive is fine for RAID 1, 5, 6 and 10.")).pack(anchor="w", pady=(self.px(2), 0))
        vrow = ttk.Frame(b)
        vrow.pack(anchor="w", pady=(self.px(6), 0))
        ttk.Label(vrow, text="A video won't play?", style="Muted.TLabel").pack(side="left")
        ttk.Button(vrow, text="Repair a video\u2026", command=self.repair_video_ui).pack(side="left", padx=self.px(8))
        if self.source:
            self.src_info.configure(text="Selected: %s" % self.source_desc)

    def refresh_drives(self):
        self.dtree.delete(*self.dtree.get_children())
        self.root.configure(cursor="watch")
        self.root.update_idletasks()
        self.drives = describe_drives()
        self.root.configure(cursor="")
        for i, d in enumerate(self.drives):
            vols = ", ".join(" ".join(x for x in ((v["letter"] + ":") if len(v["letter"]) == 1 else v["letter"],
                                                  v["label"] or v["fs"]) if x) for v in d["volumes"][:4])
            if not vols:
                vols = tr("nothing this computer can read")
            name = d["name"] + (("   " + tr("[your system drive]")) if d["system"] else "")
            health = d["health"] or "\u2014"
            dot = "\u25cf " if d["health"] else ""
            tags = ("system",) if d["system"] else ()
            if d["health"] and d["health"].lower() not in ("healthy", "verified", "ok"):
                tags = ("bad",)
            self.dtree.insert("", "end", iid=str(i), values=(
                name, vols, human(d["size"]) if d["size"] else "", human(d["used"]) if d["used"] else "",
                d["kind"], dot + health), tags=tags)
            if self.source == d["path"] or d["path"] in self.also:
                self.dtree.selection_add(str(i))

    def set_source(self, path, kind, desc, size=0, also=()):
        if path != self.source:
            self.secret = None
        self.source, self.source_kind, self.source_desc, self.source_size = path, kind, desc, size
        self.also = list(also)
        self.src_info.configure(text="Selected: %s" % desc)
        self.next_btn.configure(state="normal")
        if getattr(self, "health_btn", None) is not None:
            self.health_btn.configure(state="normal" if kind == "disk" and is_device(path) else "disabled")

    def on_drive(self, _e=None):
        sel = self.dtree.selection()
        if not sel:
            return
        d = self.drives[int(sel[0])]
        desc = "%s (%s)" % (d["name"], human(d["size"])) if d["size"] else d["name"]
        if len(sel) > 1:
            others = [self.drives[int(x)] for x in sel[1:]]
            desc = tr("%d drives together (a NAS or RAID set)" % len(sel)) + ": " + ", ".join(
                [d["name"]] + [o["name"] for o in others])
            self.set_source(d["path"], "disk", desc, sum(x["size"] or 0 for x in [d] + others),
                            [o["path"] for o in others])
            self.src_info.configure(text="Selected: %s" % desc)
            return
        self.set_source(d["path"], "disk", desc, d["size"])
        notes = []
        if d["system"]:
            notes.append("This is the drive your computer runs from. Recovery from it is slower and less "
                         "complete while it is in use, and you must save files to a different drive.")
        if "SSD" in d["kind"] or "NVMe" in d["kind"]:
            notes.append("SSDs usually erase deleted files within moments (TRIM), so deleted files are rarely "
                         "recoverable. Files on a damaged or unreadable SSD usually are.")
        if d["health"] and d["health"].lower() not in ("healthy", "verified", "ok"):
            notes.append("Windows reports this drive's health as '%s'. Choose 'It's slow, noisy or shows errors' "
                         "on the next page." % d["health"])
        self.src_info.configure(text="\n".join(["Selected: %s" % desc] + notes))

    def check_health(self):
        if not self.source or not is_device(self.source):
            self.mb.showinfo("Meetchi", "Select a drive in the list first.", parent=self.root)
            return
        p = self.pal
        w = self.health_win = self.tk.Toplevel(self.root, bg=p["bg"])
        w.title(tr("Drive health"))
        w.transient(self.root)
        f = self.ttk.Frame(w, padding=self.px(16))
        f.pack(fill="both", expand=True)
        self.ttk.Label(f, text="Checking the drive's health\u2026", style="H.TLabel").pack(anchor="w")
        bar = self.ttk.Progressbar(f, mode="indeterminate", style="Teal.Horizontal.TProgressbar", length=self.px(360))
        bar.pack(fill="x", pady=self.px(10))
        bar.start(12)
        self.health_job = Job(["health", self.source], True,
                              lambda code: self.root.after(0, self.health_done, code))

    def health_done(self, code):
        job, w = self.health_job, self.health_win
        st = (job.read_status() or {}).get("health") if job else None
        for c in w.winfo_children():
            c.destroy()
        p = self.pal
        f = self.ttk.Frame(w, padding=self.px(18))
        f.pack(fill="both", expand=True)
        if not st:
            v, items, model = "unknown", [("info", "Administrator permission is needed to read this drive.")], ""
        else:
            v, items, model = st["verdict"], st["items"], st.get("model", "")
        title = {"good": "Looks healthy", "warning": "Some warning signs", "failing": "This drive is failing"}.get(
            v, "Health unknown")
        colour = {"good": p["good"], "warning": p["amber"], "failing": p["warn"]}.get(v, p["muted"])
        row = self.ttk.Frame(f)
        row.pack(anchor="w")
        dot = self.tk.Canvas(row, width=self.px(18), height=self.px(18), bg=p["bg"], highlightthickness=0)
        dot.create_oval(2, 2, self.px(16), self.px(16), fill=colour, outline=colour)
        dot.pack(side="left", padx=(0, self.px(8)))
        self.ttk.Label(row, text=title, style="H.TLabel").pack(side="left")
        if model:
            self.ttk.Label(f, text=model, style="Muted.TLabel").pack(anchor="w", pady=(self.px(2), 0))
        for kind, text in items:
            st_name = {"failing": "Warn.TLabel", "warning": "TLabel", "good": "Good.TLabel"}.get(kind, "Muted.TLabel")
            self.ttk.Label(f, text="\u2022  " + tr(text), style=st_name, wraplength=self.px(460)).pack(
                anchor="w", pady=(self.px(6), 0))
        if v == "failing":
            self.behaviour.set("failing")
            self.ttk.Label(f, text="Copy the drive first. Meetchi has chosen 'It's slow, freezes, makes noises or "
                           "shows read errors' for you on the next page.", style="Warn.TLabel",
                           wraplength=self.px(460)).pack(anchor="w", pady=(self.px(12), 0))
        self.ttk.Button(f, text="Close", command=w.destroy, style="Accent.TButton").pack(anchor="e",
                                                                                     pady=(self.px(14), 0))

    def pick_ios(self):
        roots = ios_backup_roots()
        found = find_ios_backups()
        if found:
            msg = tr("Backups found on this computer:") + "\n" + "\n".join(found[:5]) + "\n\n" + tr(
                "Choose one of these, or another backup folder. It can also be a backup you recovered from "
                "another drive.")
        else:
            msg = tr("Choose the iPhone or iPad backup folder, or the Backup folder that holds several. It can also "
                     "be a backup you recovered from another drive.")
        if sys.platform == "darwin":
            msg += "\n\n" + tr("On a Mac, give Meetchi Full Disk Access in System Settings > Privacy & Security if "
                                "the folder appears empty.")
        self.mb.showinfo("Meetchi", msg, parent=self.root)
        p = self.fd.askdirectory(title="iPhone or iPad backup folder", initialdir=roots[0] if roots else None)
        if not p:
            return
        if not find_ios_backups(p):
            self.mb.showwarning("Meetchi", "No iPhone or iPad backup was found there. A backup folder contains a "
                                "file called Manifest.plist.", parent=self.root)
            return
        self.dtree.selection_remove(*self.dtree.selection())
        self.set_source(p, "ios", "iPhone/iPad backup in %s" % p)

    def pick_image_source(self):
        ps = self.fd.askopenfilenames(title="Choose a disk image file (several for a NAS or RAID set)")
        ps = list(ps or [])
        if ps:
            self.dtree.selection_remove(*self.dtree.selection())
            if len(ps) == 1:
                self.set_source(ps[0], "image", "Disk image %s" % ps[0], os.path.getsize(ps[0]))
            else:
                self.set_source(ps[0], "image", tr("%d disk images together (a NAS or RAID set)" % len(ps)),
                                sum(os.path.getsize(x) for x in ps), ps[1:])

    def pick_letter(self):
        from tkinter import simpledialog
        letter = simpledialog.askstring(
            "Meetchi", tr("Drive letter to recover from (for example E).") + "\n\n" +
            tr("Use this for a BitLocker drive after unlocking it in Windows."), parent=self.root)
        if letter and letter.strip()[:1].isalpha():
            self.dtree.selection_remove(*self.dtree.selection())
            L = letter.strip()[0].upper()
            self.set_source("\\\\.\\%s:" % L, "disk", "Drive %s:" % L)

    # ---------------------------------------------------------------- step 2: options
    def build_options(self):
        ttk = self.ttk
        b = self.body
        ttk.Label(b, text="Recovering from: %s" % self.source_desc, style="Muted.TLabel").pack(anchor="w")
        ttk.Label(b, text="Where should recovered files be saved?", style="H.TLabel").pack(anchor="w",
                                                                                          pady=(self.px(8), 2))
        r = ttk.Frame(b)
        r.pack(fill="x")
        ttk.Entry(r, textvariable=self.dest).pack(side="left", fill="x", expand=True)
        ttk.Button(r, text="Choose folder\u2026", command=self.pick_dest).pack(side="left", padx=self.px(6))
        self.dest_info = ttk.Label(b, text="")
        self.dest_info.pack(anchor="w")
        if not self.dest.get():
            self.dest.set(os.path.join(os.path.expanduser("~"), "Meetchi recovered"))

        ttk.Label(b, text="What are you looking for?", style="H.TLabel").pack(anchor="w", pady=(self.px(12), 2))
        tf = ttk.Frame(b)
        tf.pack(fill="x")
        for text, key in (("Everything", None), ("Photos", "photos"), ("Videos", "videos"),
                          ("Documents", "documents"), ("Music", "music"), ("Archives", "archives"),
                          ("Email", "email")):
            ttk.Checkbutton(tf, text=text, variable=self.type_vars[key],
                            command=lambda k=key: self.on_type(k)).pack(side="left", padx=(0, self.px(10)))
        if self.source_kind != "ios":
            ttk.Checkbutton(b, text="Only files that were deleted", variable=self.deleted_only).pack(
                anchor="w", pady=(self.px(4), 0))

        if self.source_kind == "disk":
            ttk.Label(b, text="How is the drive behaving?", style="H.TLabel").pack(anchor="w",
                                                                                   pady=(self.px(12), 2))
            ttk.Radiobutton(b, text="It works, but files are missing, deleted, or it shows as RAW / asks to be "
                            "formatted", value="ok", variable=self.behaviour, command=self.on_behaviour).pack(anchor="w")
            self.rb_fail = ttk.Radiobutton(b, text="It's slow, freezes, makes noises or shows read errors  "
                                           "(Meetchi copies the whole drive first, then works on the copy)",
                                           value="failing", variable=self.behaviour, command=self.on_behaviour)
            self.rb_fail.pack(anchor="w")
            self.img_row = ttk.Frame(b)
            ttk.Label(self.img_row, text="Save the drive copy as:").pack(side="left", padx=(self.px(22), 4))
            ttk.Entry(self.img_row, textvariable=self.image_path).pack(side="left", fill="x", expand=True)
            ttk.Button(self.img_row, text="Choose\u2026", command=self.pick_image_dest).pack(side="left",
                                                                                        padx=self.px(6))
            self.img_note = ttk.Label(b, text="", style="Muted.TLabel")
            self.on_behaviour()

        self.adv_open = getattr(self, "adv_open", False)
        self.adv_btn = ttk.Button(b, text="", command=self.toggle_adv)
        self.adv_btn.pack(anchor="w", pady=(self.px(12), 0))
        self.adv = ttk.Frame(b)
        ttk.Checkbutton(self.adv, text="Recover everything straight away, without showing the list first",
                        variable=self.straight).pack(anchor="w")
        if self.source_kind != "ios":
            ttk.Checkbutton(self.adv, text="Also run a deep scan for files whose names are lost (slow; finds "
                            "photos, videos and documents by their content)", variable=self.deep).pack(anchor="w")
            ttk.Checkbutton(self.adv, text="Mac and NAS drives (APFS, Btrfs): read every block for more deleted files (slow)",
                            variable=self.thorough).pack(anchor="w")
            ttk.Checkbutton(self.adv, text="Search the whole drive for deleted partitions and for what was on it before "
                            "it was reformatted (slow)", variable=self.lost).pack(anchor="w")
        self.toggle_adv(initial=True)
        self.check_dest()
        self.nav_buttons(back=lambda: self.show("source"), next_text="Start scan  \u203a", next_cmd=self.start)

    def toggle_adv(self, initial=False):
        if not initial:
            self.adv_open = not self.adv_open
        self.adv_btn.configure(text=("\u25be  Advanced" if self.adv_open else "\u25b8  Advanced"))
        if self.adv_open:
            self.adv.pack(anchor="w", fill="x", padx=self.px(18), after=self.adv_btn)
        else:
            self.adv.pack_forget()

    def on_behaviour(self):
        if self.behaviour.get() == "failing":
            if not self.image_path.get():
                self.image_path.set(os.path.join(self.dest.get() or os.path.expanduser("~"), "drive copy.img"))
            self.img_row.pack(fill="x", pady=(self.px(4), 0), after=self.rb_fail)
            need = self.source_size
            self.img_note.configure(text="The copy needs %s of free space, on a different healthy drive."
                                    % (human(need) if need else "as much space as the drive"))
            self.img_note.pack(anchor="w", padx=self.px(22), after=self.img_row)
        else:
            self.img_row.pack_forget()
            self.img_note.pack_forget()

    def pick_dest(self):
        p = self.fd.askdirectory(title="Folder to save recovered files")
        if p:
            self.dest.set(p)

    def pick_image_dest(self):
        p = self.fd.asksaveasfilename(title="Save the drive copy as", defaultextension=".img",
                                      initialfile="drive copy.img")
        if p:
            self.image_path.set(p)

    def check_dest(self):
        dest = self.dest.get().strip()
        if not dest:
            self.dest_info.configure(text="", style="TLabel")
            return True
        if self.source_kind == "disk" and any(same_disk(x, dest) for x in [self.source] + self.also):
            self.dest_info.configure(text="This folder is on the drive you are recovering. Saving there would "
                                     "overwrite the files you want back. Choose a folder on another drive.",
                                     style="Warn.TLabel")
            return False
        f = free_space(dest)
        self.dest_info.configure(text=("%s free there" % human(f)) if f is not None else "", style="Muted.TLabel")
        return True

    def on_type(self, key):
        if key is None and self.type_vars[None].get():
            for k, v in self.type_vars.items():
                if k is not None:
                    v.set(False)
        elif key is not None and self.type_vars[key].get():
            self.type_vars[None].set(False)
        if not any(v.get() for v in self.type_vars.values()):
            self.type_vars[None].set(True)

    def filters(self):
        groups = [k for k, v in self.type_vars.items() if k is not None and v.get()]
        args = ["--ext", ",".join(groups)] if groups else []
        if self.deleted_only.get() and self.source_kind != "ios":
            args.append("--deleted-only")
        return args + self.layer_args()

    def layer_args(self):
        """Arguments every recover run of this job needs, so volume numbers stay the same."""
        args = []
        if self.source_kind != "ios":
            for x in self.also:
                args += ["--also", x]
            if self.thorough.get():
                args.append("--thorough")
            if self.lost.get():
                args.append("--search-lost")
        return args

    # ---------------------------------------------------------------- running
    def start(self):
        dest = self.dest.get().strip()
        if not dest:
            self.mb.showwarning("Meetchi", "Choose a folder to save the recovered files in.", parent=self.root)
            return
        if not self.check_dest():
            self.mb.showerror("Meetchi", "Please choose a folder on a different drive from the one you are "
                              "recovering.", parent=self.root)
            return
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            self.mb.showerror("Meetchi", "Can't use that folder: %s" % e, parent=self.root)
            return
        src = self.source
        steps = []
        work = src
        list_only = not self.straight.get()
        if self.source_kind == "ios":
            steps.append(("Reading the iPhone backup", ["ios-backup", src, dest] + self.filters() +
                          (["--list-only"] if list_only else ["--resume"]), False))
        else:
            if self.source_kind == "disk" and self.behaviour.get() == "failing" and self.also:
                self.mb.showinfo("Meetchi", "With several drives, Meetchi reads them directly. Copying them "
                                 "first isn't available for drive sets yet.", parent=self.root)
            if self.source_kind == "disk" and self.behaviour.get() == "failing" and not self.also:
                img = self.image_path.get().strip()
                if not img:
                    self.mb.showwarning("Meetchi", "Choose where to save the drive copy.", parent=self.root)
                    return
                if same_disk(src, os.path.dirname(os.path.abspath(img))):
                    self.mb.showerror("Meetchi", "The drive copy can't be saved on the drive being recovered.",
                                      parent=self.root)
                    return
                f = free_space(img)
                if f is not None and self.source_size and f < self.source_size and not self.mb.askyesno(
                        "Meetchi", "Only %s is free there but the copy needs %s. Continue anyway?" % (
                            human(f), human(self.source_size)), parent=self.root):
                    return
                steps.append(("Copying the drive (bad areas last)", ["image", src, img], True))
                work = img
            steps.append(("Looking for files" if list_only else "Recovering files",
                          ["recover", work, dest] + self.filters() + (["--list-only"] if list_only else ["--resume"]),
                          is_device(work) or any(is_device(x) for x in self.also)))
            if self.deep.get() and not list_only and not self.also:
                steps.append(("Deep scan", ["carve", work, os.path.join(dest, "Carved"), "--unallocated-only"],
                              is_device(work)))
        self.work = work
        self.queue = steps
        self.save_session()
        self.show("run")
        self.next_step()

    def build_run(self):
        ttk = self.ttk
        b = self.body
        self.phase = ttk.Label(b, text=self.phase_text or "Starting\u2026", style="H.TLabel")
        self.phase.pack(anchor="w")
        self.bar = ttk.Progressbar(b, maximum=100, style="Teal.Horizontal.TProgressbar")
        self.bar.pack(fill="x", pady=self.px(8))
        self.detail = ttk.Label(b, text="")
        self.detail.pack(anchor="w")
        self.found_lbl = ttk.Label(b, text="", style="Found.TLabel")
        self.found_lbl.pack(anchor="w", pady=(self.px(6), 0))
        ttk.Label(b, style="Muted.TLabel", wraplength=self.px(880), text=(
            "You can leave this running. Meetchi keeps the computer awake and lets you know when it's done. "
            "If you stop it, it carries on from the same place next time.")).pack(anchor="w", pady=(self.px(6), 0))
        self.log_btn = ttk.Button(b, text="\u25b8  Show details", command=self.toggle_log)
        self.log_btn.pack(anchor="w", pady=(self.px(10), 0))
        self.log_frame = ttk.Frame(b)
        self.log = self.text_widget(self.log_frame, height=10, wrap="word", state="disabled", font=("TkFixedFont", 9))
        sb = ttk.Scrollbar(self.log_frame, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        if getattr(self, "log_text", ""):
            self.log.configure(state="normal")
            self.log.insert("end", self.log_text)
            self.log.configure(state="disabled")
        self.log_open = False
        self.stop_btn = ttk.Button(self.nav, text="Stop", style="Big.TButton", command=self.stop)
        self.stop_btn.pack(side="right")

    def toggle_log(self):
        self.log_open = not self.log_open
        self.log_btn.configure(text="\u25be  Hide details" if self.log_open else "\u25b8  Show details")
        if self.log_open:
            self.log_frame.pack(fill="both", expand=True, pady=(self.px(4), 0))
            self.log.see("end")
        else:
            self.log_frame.pack_forget()

    def next_step(self):
        if not self.queue:
            return
        title, args, admin = self.queue.pop(0)
        self.current = (title, args, admin)
        if self.step != "run":
            self.show("run")
        self.set_phase(title + "\u2026")
        self.bar.configure(value=0)
        self.detail.configure(text="")
        self.say("\n== %s ==" % title)
        self.awake.start()
        self.job = Job(args, admin, lambda code: self.root.after(0, self.job_done, code), self.secret)
        self.root.after(300, self.poll)

    def poll(self):
        job = self.job
        if not job:
            return
        text = job.new_log()
        if text:
            self.say(text.rstrip("\n"))
        st = job.read_status()
        if st and "pct" in st and self.step == "run":
            self.bar.configure(value=st["pct"])
            eta = time.strftime("%H:%M:%S", time.gmtime(min(st["eta"], 359999)))
            self.detail.configure(text="%.1f%%    %s of %s    %s/s    about %s left    %s" % (
                st["pct"], human(st["done"]), human(st["total"]), human(st["rate"]), eta,
                st.get("extra", "")[:60]))
        if st and st.get("found") and self.step == "run":
            names = dict(CATS)
            parts = ["%s %s" % ("{:,}".format(n), tr(names.get(c, c.title())).lower())
                     for c, n in sorted(st["found"].items(), key=lambda kv: -kv[1]) if n]
            self.found_lbl.configure(text=tr("Found so far:") + "  " + "   \u00b7   ".join(parts))
        self.root.after(400, self.poll)

    def job_done(self, code):
        job, self.job = self.job, None
        self.awake.stop()
        text = job.new_log() if job else ""
        if text:
            self.say(text.rstrip("\n"))
        title, args, admin = self.current
        dest = self.dest.get().strip()
        if code == 0 and self.queue:
            self.save_session()
            self.next_step()
            return
        if code == 5:                       # needs a password or recovery key, or the one given was wrong
            if self.ask_secret(wrong=bool(self.secret)):
                self.resume_current()
            else:
                self.clear_session()
                self.show("source")
            return
        if code == 2:
            self.set_phase("Stopped. Press Continue to carry on where it left off.")
            self.stop_btn.configure(text="Continue", command=self.resume_current)
            return
        if code == 3 and any(k in self.log_text[-4000:] for k in ("BitLocker encrypted", "LUKS encrypted")):
            self.clear_session()
            self.mb.showinfo("Meetchi", "This drive is encrypted, so its files can't be read directly.\n\n"
                             "BitLocker: unlock it in Windows (enter the password or recovery key), then choose "
                             "'Drive letter' on the first page and enter its letter.\n\nLUKS (Linux): unlock it "
                             "with cryptsetup, then choose /dev/mapper/NAME.", parent=self.root)
            self.show("source")
            return
        if code == 3:
            if self.source_kind == "ios":
                self.clear_session()
                self.mb.showwarning("Meetchi", "No readable iPhone or iPad backup was found there.",
                                    parent=self.root)
                self.show("source")
                return
            if self.mb.askyesno("Meetchi", "No readable file system was found on this drive.\n\nRun a deep "
                                "scan? It finds photos, videos and documents by their content and names them "
                                "from the details inside them where it can.", parent=self.root):
                self.queue = [("Deep scan", ["carve", self.work, os.path.join(dest, "Carved")],
                               is_device(self.work))]
                self.next_step()
            else:
                self.show("options")
            return
        if code in (4, 126, 127):
            self.set_phase("Administrator permission is needed to read this drive.")
            self.stop_btn.configure(text="Try again", command=self.resume_current)
            return
        if code:
            self.set_phase("Something went wrong (code %s). Open 'Show details' to see why." % code)
            self.stop_btn.configure(text="Try again", command=self.resume_current)
            return
        self.bar.configure(value=100)
        if "--list-only" in args:
            self.rows = read_reports(dest)
            notify(self.root, "Meetchi", tr("Scan finished: %d files found" % len(self.rows)))
            self.save_session(stage="results")
            self.show("results")
        else:
            self.clear_session()
            notify(self.root, "Meetchi", tr("Recovery finished"))
            self.show("finish")

    def ask_secret(self, wrong=False):
        from tkinter import simpledialog
        bitlocker = self.source_kind != "ios"
        if bitlocker:
            msg = tr("This drive is locked with BitLocker. Enter its 48-digit recovery key.") + "\n\n" + tr(
                "You can find it in your Microsoft account (aka.ms/myrecoverykey), on a printout, or in a file "
                "saved when BitLocker was turned on. A BitLocker password also works.")
        else:
            msg = tr("This backup is encrypted. Enter the password that was set for it in iTunes or Finder "
                     "('Encrypt local backup'). It is not your iPhone passcode.")
        if wrong:
            msg = tr("That didn't work. Check it and try again.") + "\n\n" + msg
        v = simpledialog.askstring("Meetchi", msg, show="*", parent=self.root)
        if not v:
            return False
        self.secret = v.strip() if bitlocker else v
        return True

    def resume_current(self):
        title, args, admin = self.current
        if args[0] == "recover" and "--list-only" not in args and "--resume" not in args:
            args = args + ["--resume"]
        self.queue.insert(0, (title, args, admin))
        self.stop_btn.configure(text="Stop", command=self.stop)
        self.next_step()

    def stop(self):
        if self.job:
            self.job.stop()
            self.set_phase("Stopping\u2026")

    # ---------------------------------------------------------------- remembering an unfinished job
    def session_file(self):
        return os.path.join(config_dir(), "session.json")

    def save_session(self, stage="run"):
        import json
        data = {"source": self.source, "kind": self.source_kind, "desc": self.source_desc, "also": self.also,
                "size": self.source_size, "dest": self.dest.get().strip(), "work": self.work,
                "queue": ([list(self.current)] if stage == "run" and getattr(self, "current", None) and
                          self.job is not None else []) + [list(q) for q in self.queue],
                "stage": stage, "time": time.strftime("%d %b %Y %H:%M")}
        if stage == "run" and not self.job:
            data["queue"] = [list(q) for q in self.queue]
        try:
            with open(self.session_file(), "w") as f:
                json.dump(data, f)
        except OSError:
            pass

    def clear_session(self):
        try:
            os.remove(self.session_file())
        except OSError:
            pass

    def offer_resume(self):
        import json
        try:
            with open(self.session_file()) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        if not data.get("dest"):
            return
        what = "choose files from the scan" if data.get("stage") == "results" else "carry on"
        msg = "\n".join([tr("You have an unfinished recovery from %s:" % data.get("time", "earlier")), "",
                         tr(data.get("desc", "")), tr("saving to %s" % data["dest"]), "",
                         tr("Do you want to %s?" % tr(what))])
        if not self.mb.askyesno("Meetchi", msg, parent=self.root):
            self.clear_session()
            return
        self.source, self.source_kind = data["source"], data.get("kind", "disk")
        self.source_desc, self.source_size = data.get("desc", ""), data.get("size", 0)
        self.also = data.get("also", [])
        self.dest.set(data["dest"])
        self.work = data.get("work") or self.source
        if data.get("stage") == "results":
            self.rows = read_reports(data["dest"])
            self.show("results")
            return
        q = []
        for title, args, admin in data.get("queue", []):
            if args[0] in ("recover", "ios-backup") and "--list-only" not in args and "--resume" not in args:
                args = args + ["--resume"]
            q.append((title, args, admin))
        if not q:
            self.clear_session()
            return
        self.queue = q
        self.show("run")
        self.next_step()

    # ---------------------------------------------------------------- step 4: choose files
    def build_results(self):
        ttk, tk = self.ttk, self.tk
        b = self.body
        rows = [r for r in getattr(self, "rows", []) if r[5]]
        self.items = []
        for key, path, size, mod, cond, ok in rows:
            parts = path.split("/")
            self.items.append({"key": key, "path": path, "name": parts[-1], "folder": "/".join(parts[:-1]),
                               "size": size, "mod": mod, "cond": cond, "cat": category_of(parts[-1]),
                               "deleted": path.startswith("Deleted/")})
        self.checked = set()
        self.sort_col, self.sort_rev = "folder", False
        self.folder_filter = ""
        total = sum(i["size"] for i in self.items)
        top = ttk.Frame(b)
        top.pack(fill="x")
        ttk.Label(top, text="Found %d files (%s). Tick the ones you want back." % (len(self.items), human(total)),
                  style="H.TLabel").pack(side="left")
        cats = ttk.Frame(b)
        cats.pack(fill="x", pady=(self.px(6), 0))
        self.cat = tk.StringVar(value="all")
        counts = {}
        for i in self.items:
            counts[i["cat"]] = counts.get(i["cat"], 0) + 1
        for key, label in CATS:
            n = len(self.items) if key == "all" else counts.get(key, 0)
            if key != "all" and not n:
                continue
            ttk.Radiobutton(cats, text="%s (%d)" % (label, n), value=key, variable=self.cat,
                            command=self.fill).pack(side="left", padx=(0, self.px(10)))
        flt = ttk.Frame(b)
        flt.pack(fill="x", pady=self.px(4))
        ttk.Label(flt, text="Search:").pack(side="left")
        self.q = tk.StringVar()
        ttk.Entry(flt, textvariable=self.q, width=28).pack(side="left", padx=self.px(4))
        self.q.trace_add("write", lambda *a: self.fill())
        self.state_f = tk.StringVar(value="all")
        if any(i["deleted"] for i in self.items):
            for v, t in (("all", "All"), ("existing", "Still there"), ("deleted", "Deleted")):
                ttk.Radiobutton(flt, text=t, value=v, variable=self.state_f, command=self.fill).pack(
                    side="left", padx=self.px(4))
        self.good_only = tk.BooleanVar(value=False)
        ttk.Checkbutton(flt, text="Hide files that may be damaged", variable=self.good_only,
                        command=self.fill).pack(side="left", padx=self.px(10))
        self.likely_copies = set()
        best = {}
        for i in self.items:
            if not i["size"]:
                continue
            k = (i["name"].lower(), i["size"])
            rank = (i["deleted"], i["cond"] != "good", len(i["path"]))
            if k not in best or rank < best[k][0]:
                if k in best:
                    self.likely_copies.add(best[k][1]["key"])
                best[k] = (rank, i)
            else:
                self.likely_copies.add(i["key"])
        self.hide_copies = tk.BooleanVar(value=False)
        if self.likely_copies:
            ttk.Checkbutton(flt, text="Hide likely copies (%d)" % len(self.likely_copies), variable=self.hide_copies,
                            command=self.fill).pack(side="left")

        pane = ttk.PanedWindow(b, orient="horizontal")
        pane.pack(fill="both", expand=True, pady=(self.px(4), 0))
        # folder tree
        lf = ttk.Frame(pane)
        self.ftree = ttk.Treeview(lf, show="tree", selectmode="browse")
        fsb = ttk.Scrollbar(lf, command=self.ftree.yview)
        self.ftree.configure(yscrollcommand=fsb.set)
        self.ftree.pack(side="left", fill="both", expand=True)
        fsb.pack(side="right", fill="y")
        self.ftree.bind("<<TreeviewSelect>>", self.on_folder)
        panes = [(lf, 1)]
        # file list
        mf = ttk.Frame(pane)
        cols = ("chk", "name", "size", "mod", "cond", "folder")
        self.flist = ttk.Treeview(mf, columns=cols, show="headings", selectmode="extended")
        for c, t, w, st in (("chk", "\u2713", 30, False), ("name", "Name", 200, True), ("size", "Size", 75, False),
                            ("mod", "Modified", 132, False), ("cond", "Condition", 110, False),
                            ("folder", "Folder", 160, True)):
            self.flist.heading(c, text=t, anchor="w", command=lambda c=c: self.sort_by(c))
            self.flist.column(c, width=self.px(w), stretch=st, anchor="e" if c == "size" else "w")
        self.flist.tag_configure("bad", foreground=self.pal["warn"])
        msb = ttk.Scrollbar(mf, command=self.flist.yview)
        self.flist.configure(yscrollcommand=msb.set)
        self.flist.pack(side="left", fill="both", expand=True)
        msb.pack(side="right", fill="y")
        self.flist.bind("<Button-1>", self.on_list_click)
        self.flist.bind("<space>", self.on_space)
        self.flist.bind("<<TreeviewSelect>>", self.on_file)
        panes.append((mf, 4))
        # preview
        pf = ttk.Frame(pane, padding=(self.px(8), 0))
        ttk.Label(pf, text="Preview", style="H.TLabel").pack(anchor="w")
        self.pv_name = ttk.Label(pf, text="Click a file to see its details.", wraplength=self.px(210))
        self.pv_name.pack(anchor="w", pady=(self.px(4), 0))
        self.pv_img = ttk.Label(pf)
        self.pv_img.pack(anchor="w", pady=self.px(6))
        self.pv_text = self.text_widget(pf, height=8, width=28, wrap="word", font=("TkFixedFont", 8), state="disabled")
        pb = ttk.Frame(pf)
        pb.pack(side="bottom", fill="x")
        self.pv_btn = ttk.Button(pb, text="Preview", command=self.preview, state="disabled")
        self.pv_btn.pack(side="left")
        self.open_btn = ttk.Button(pb, text="Open", command=self.open_preview, state="disabled")
        self.open_btn.pack(side="left", padx=self.px(4))
        panes.append((pf, 1))
        for w_, wt in (reversed(panes) if LANG["code"] in RTL_LANGS else panes):
            pane.add(w_, weight=wt)

        bot = ttk.Frame(b)
        bot.pack(fill="x", pady=(self.px(6), 0))
        ttk.Button(bot, text="Tick all shown", command=self.check_all).pack(side="left")
        ttk.Button(bot, text="Untick all", command=self.uncheck_all).pack(side="left", padx=self.px(4))
        self.sel_label = ttk.Label(bot, text="")
        self.sel_label.pack(side="left", padx=self.px(10))
        if self.source_kind != "ios":
            ttk.Button(bot, text="Deep scan for more\u2026", command=self.deep_from_results).pack(side="right")
        if pil_available() and any(i["cat"] == "photos" for i in self.items):
            ttk.Button(bot, text="Photos as thumbnails\u2026", command=self.show_thumbs).pack(side="right",
                                                                                         padx=self.px(4))
        self.build_folders()
        self.fill()
        self.nav_buttons(back=lambda: self.show("options"), next_text="Recover ticked files  \u203a",
                         next_cmd=self.recover_checked)

    def build_folders(self):
        self.ftree.delete(*self.ftree.get_children())
        counts = {}
        self.folder_iid = {}
        for i in self.items:
            parts = i["folder"].split("/") if i["folder"] else []
            for n in range(0, len(parts) + 1):
                k = "/".join(parts[:n])
                counts[k] = counts.get(k, 0) + 1
        self.ftree.insert("", "end", iid="all", text=tr("All folders (%d)" % len(self.items)), open=True)
        self.folder_of = {"all": ""}
        for n, k in enumerate(sorted(x for x in counts if x)[:20000]):
            parent = self.folder_iid.get(k.rsplit("/", 1)[0], "all") if "/" in k else "all"
            iid = "f%d" % n
            self.folder_iid[k] = iid
            self.folder_of[iid] = k
            self.ftree.insert(parent, "end", iid=iid, text="%s (%d)" % (k.rsplit("/", 1)[-1], counts[k]),
                              open=k.count("/") < 1)

    def on_folder(self, _e=None):
        sel = self.ftree.selection()
        self.folder_filter = self.folder_of.get(sel[0], "") if sel else ""
        self.fill()

    def shown_items(self):
        q = self.q.get().lower().strip()
        cat, state, good = self.cat.get(), self.state_f.get(), self.good_only.get()
        ff = self.folder_filter
        for i in self.items:
            if cat != "all" and i["cat"] != cat:
                continue
            if state == "existing" and i["deleted"] or state == "deleted" and not i["deleted"]:
                continue
            if good and i["cond"] != "good":
                continue
            if ff and not (i["folder"] == ff or i["folder"].startswith(ff + "/")):
                continue
            if q and q not in i["path"].lower():
                continue
            if self.hide_copies.get() and i["key"] in self.likely_copies:
                continue
            yield i

    def fill(self):
        self.flist.delete(*self.flist.get_children())
        items = list(self.shown_items())
        keyf = {"chk": lambda i: i["key"] in self.checked, "name": lambda i: i["name"].lower(),
                "size": lambda i: i["size"], "mod": lambda i: i["mod"], "cond": lambda i: i["cond"],
                "folder": lambda i: (i["folder"].lower(), i["name"].lower())}[self.sort_col]
        items.sort(key=keyf, reverse=self.sort_rev)
        self.shown = items[:20000]
        self.row_item = {}
        for n, i in enumerate(self.shown):
            iid = str(n)
            self.flist.insert("", "end", iid=iid, values=(
                "\u2611" if i["key"] in self.checked else "\u2610", i["name"], human(i["size"]), i["mod"],
                tr(i["cond"]), i["folder"]), tags=() if i["cond"] == "good" else ("bad",))
            self.row_item[iid] = i
        more = len(items) - len(self.shown)
        self.count(" " + tr("(showing first 20,000; use search or folders to narrow)") if more > 0 else "")

    def sort_by(self, col):
        self.sort_rev = (not self.sort_rev) if self.sort_col == col else False
        self.sort_col = col
        self.fill()

    def count(self, extra=""):
        size = sum(i["size"] for i in self.items if i["key"] in self.checked)
        self.sel_label.configure(text="%d ticked (%s)%s" % (len(self.checked), human(size), extra))

    def toggle(self, iids):
        for iid in iids:
            i = self.row_item.get(iid)
            if not i:
                continue
            if i["key"] in self.checked:
                self.checked.discard(i["key"])
            else:
                self.checked.add(i["key"])
            self.flist.set(iid, "chk", "\u2611" if i["key"] in self.checked else "\u2610")
        self.count()

    def on_list_click(self, e):
        if self.flist.identify_region(e.x, e.y) == "cell" and self.flist.identify_column(e.x) == "#1":
            iid = self.flist.identify_row(e.y)
            if iid:
                self.toggle([iid])
                return "break"

    def on_space(self, _e):
        self.toggle(self.flist.selection())
        return "break"

    def check_all(self):
        for i in self.shown:
            self.checked.add(i["key"])
        for iid in self.flist.get_children():
            self.flist.set(iid, "chk", "\u2611")
        self.count()

    def uncheck_all(self):
        self.checked.clear()
        for iid in self.flist.get_children():
            self.flist.set(iid, "chk", "\u2610")
        self.count()

    def on_file(self, _e=None):
        sel = self.flist.selection()
        if not sel:
            return
        i = self.row_item.get(sel[0])
        if not i:
            return
        self.pv_item = i
        self.pv_file = None
        self.pv_name.configure(text="%s\n%s\n%s\n%s" % (i["name"], human(i["size"]), i["mod"] or "", tr(i["cond"])))
        self.pv_img.configure(image="")
        self.pv_text.pack_forget()
        self.pv_btn.configure(state="normal" if not self.job else "disabled")
        self.open_btn.configure(state="disabled")

    def preview(self):
        i = getattr(self, "pv_item", None)
        if not i or self.job:
            return
        import tempfile
        tmp = tempfile.mkdtemp(prefix="meetchi_preview_")
        sel = os.path.join(tmp, "select.txt")
        with open(sel, "w", encoding="utf-8") as f:
            f.write(i["key"] + "\n")
        out = os.path.join(tmp, "out")
        cmd = "ios-backup" if self.source_kind == "ios" else "recover"
        self.pv_btn.configure(state="disabled", text="Loading\u2026")
        self.pv_job = Job([cmd, self.work, out, "--select", sel] + (self.layer_args() if cmd == "recover" else []),
                          is_device(self.work) or any(is_device(x) for x in self.also),
                          lambda code: self.root.after(0, self.preview_done, code, out, i), self.secret)

    def preview_done(self, code, out, item):
        self.pv_btn.configure(state="normal", text="Preview")
        found = None
        for r, _, fs in os.walk(out):
            for n in fs:
                if not n.endswith(".csv"):
                    found = os.path.join(r, n)
        if code or not found:
            self.pv_name.configure(text=item["name"] + "\n\n" + tr("Couldn't load a preview of this file."))
            return
        self.pv_file = found
        self.open_btn.configure(state="normal")
        ext = os.path.splitext(found)[1].lower()
        shown = False
        try:
            from PIL import Image, ImageTk
            im = Image.open(found)
            im.thumbnail((self.px(220), self.px(220)))
            self.pv_photo = ImageTk.PhotoImage(im)
            self.pv_img.configure(image=self.pv_photo)
            shown = True
        except Exception:
            if ext in (".png", ".gif"):
                try:
                    ph = self.tk.PhotoImage(file=found)
                    f = max(1, ph.width() // self.px(220) + 1)
                    self.pv_photo = ph.subsample(f, f)
                    self.pv_img.configure(image=self.pv_photo)
                    shown = True
                except Exception:
                    pass
        if not shown and ext in (".txt", ".csv", ".md", ".json", ".xml", ".html", ".htm", ".log", ".ini", ".py"):
            with open(found, "rb") as f:
                txt = f.read(3000).decode("utf-8", "replace")
            self.pv_text.configure(state="normal")
            self.pv_text.delete("1.0", "end")
            self.pv_text.insert("end", txt)
            self.pv_text.configure(state="disabled")
            self.pv_text.pack(anchor="w", fill="both", expand=True)
            shown = True
        if not shown:
            self.pv_name.configure(text=self.pv_name.cget("text") + "\n\n" +
                                   tr("No preview for this type here. Click Open to view it in its usual app."))

    THUMB_PAGE = 30

    def show_thumbs(self):
        photos = [i for i in self.shown if i["cat"] == "photos"]
        if not photos:
            self.mb.showinfo("Meetchi", "There are no photos in the list as it is filtered now.", parent=self.root)
            return
        tk, ttk = self.tk, self.ttk
        w = self.th_win = tk.Toplevel(self.root, bg=self.pal["bg"])
        w.title(tr("Photos"))
        w.geometry("%dx%d" % (self.px(980), self.px(700)))
        self.th_photos, self.th_page, self.th_imgs = photos, 0, []
        top = ttk.Frame(w, padding=self.px(10))
        top.pack(fill="x")
        self.th_lbl = ttk.Label(top, text="", style="H.TLabel")
        self.th_lbl.pack(side="left")
        ttk.Button(top, text="Next page  \u203a", command=lambda: self.th_go(1)).pack(side="right")
        ttk.Button(top, text="\u2039  Previous page", command=lambda: self.th_go(-1)).pack(side="right",
                                                                                       padx=self.px(4))
        ttk.Label(w, text="Click a photo to tick or untick it.", style="Muted.TLabel").pack(anchor="w",
                                                                                          padx=self.px(10))
        self.th_canvas = tk.Canvas(w, bg=self.pal["bg"], highlightthickness=0)
        sb = ttk.Scrollbar(w, command=self.th_canvas.yview)
        self.th_canvas.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.th_canvas.pack(fill="both", expand=True, padx=self.px(10), pady=self.px(6))
        self.th_grid = ttk.Frame(self.th_canvas)
        self.th_canvas.create_window((0, 0), window=self.th_grid, anchor="nw")
        self.th_grid.bind("<Configure>", lambda e: self.th_canvas.configure(scrollregion=self.th_canvas.bbox("all")))
        w.protocol("WM_DELETE_WINDOW", self.th_close)
        self.th_load()

    def th_close(self):
        self.th_win.destroy()
        self.fill()

    def th_go(self, d):
        pages = (len(self.th_photos) - 1) // self.THUMB_PAGE + 1
        np_ = self.th_page + d
        if 0 <= np_ < pages and not getattr(self, "th_job_running", False):
            self.th_page = np_
            self.th_load()

    def th_load(self):
        import tempfile
        page = self.th_photos[self.th_page * self.THUMB_PAGE:(self.th_page + 1) * self.THUMB_PAGE]
        pages = (len(self.th_photos) - 1) // self.THUMB_PAGE + 1
        self.th_lbl.configure(text=tr("Photos %d to %d of %d, loading\u2026" % (
            self.th_page * self.THUMB_PAGE + 1, self.th_page * self.THUMB_PAGE + len(page), len(self.th_photos))))
        for c in self.th_grid.winfo_children():
            c.destroy()
        tmp = tempfile.mkdtemp(prefix="meetchi_thumbs_")
        sel = os.path.join(tmp, "select.txt")
        with open(sel, "w", encoding="utf-8") as f:
            f.write("\n".join(i["key"] for i in page) + "\n")
        out = os.path.join(tmp, "out")
        cmd = "ios-backup" if self.source_kind == "ios" else "recover"
        self.th_job_running = True
        Job([cmd, self.work, out, "--select", sel] + (self.layer_args() if cmd == "recover" else []),
            is_device(self.work) or any(is_device(x) for x in self.also),
            lambda code: self.root.after(0, self.th_done, out, page, pages), self.secret)

    def th_done(self, out, page, pages):
        from PIL import Image, ImageTk
        self.th_job_running = False
        if not self.th_win.winfo_exists():
            return
        files = {}
        for r, _d, fs in os.walk(out):
            for n in fs:
                if n.endswith(".csv"):
                    continue
                rel = os.path.relpath(os.path.join(r, n), out).replace(os.sep, "/")
                files[rel.split("/", 1)[1] if "/" in rel else rel] = os.path.join(r, n)
        self.th_lbl.configure(text=tr("Photos %d to %d of %d (page %d of %d)" % (
            self.th_page * self.THUMB_PAGE + 1, self.th_page * self.THUMB_PAGE + len(page), len(self.th_photos),
            self.th_page + 1, pages)))
        self.th_imgs = []
        cols = 5
        size = self.px(150)
        for n, item in enumerate(page):
            cell = self.ttk.Frame(self.th_grid, padding=self.px(4))
            cell.grid(row=n // cols, column=n % cols, sticky="n")
            p = files.get(item["key"])
            img = None
            if p:
                try:
                    im = Image.open(p)
                    im.draft("RGB", (size * 2, size * 2))
                    im.thumbnail((size, size))
                    img = ImageTk.PhotoImage(im)
                    self.th_imgs.append(img)
                except Exception:
                    img = None
            lab = self.ttk.Label(cell, image=img, text="" if img else tr("(no preview)"), compound="top", width=18)
            lab.pack()
            mark = self.ttk.Label(cell, text="", wraplength=size)
            mark.pack()

            def refresh(mark=mark, item=item):
                mark.configure(text=("\u2611 " if item["key"] in self.checked else "\u2610 ") + item["name"][:28])

            def click(_e, item=item, refresh=refresh):
                if item["key"] in self.checked:
                    self.checked.discard(item["key"])
                else:
                    self.checked.add(item["key"])
                refresh()
                self.count()
            refresh()
            for wdg in (lab, mark, cell):
                wdg.bind("<Button-1>", click)

    def open_preview(self):
        if getattr(self, "pv_file", None):
            open_in_file_manager(self.pv_file)

    def recover_checked(self):
        if not self.checked:
            self.mb.showinfo("Meetchi", "Tick the files you want back first (click the box at the start of "
                             "each row, or use 'Tick all shown').", parent=self.root)
            return
        dest = self.dest.get().strip()
        sel_file = os.path.join(dest, ".meetchi_selection.txt")
        with open(sel_file, "w", encoding="utf-8") as f:
            f.write("\n".join(sorted(self.checked)) + "\n")
        cmd = "ios-backup" if self.source_kind == "ios" else "recover"
        self.queue = [("Recovering %d files" % len(self.checked),
                       [cmd, self.work, dest, "--select", sel_file, "--resume"] +
                       (self.layer_args() if cmd == "recover" else []),
                       is_device(self.work) or any(is_device(x) for x in self.also))]
        self.save_session()
        self.show("run")
        self.next_step()

    def deep_from_results(self):
        if not self.mb.askyesno("Meetchi", "A deep scan reads the whole drive looking for photos, videos, music "
                                "and documents by their content, including ones whose names are gone. It can take "
                                "hours on a large drive. Start it?", parent=self.root):
            return
        dest = self.dest.get().strip()
        self.queue = [("Deep scan", ["carve", self.work, os.path.join(dest, "Carved"), "--unallocated-only"],
                       is_device(self.work))]
        self.save_session()
        self.show("run")
        self.next_step()

    # ---------------------------------------------------------------- step 5: done
    def build_finish(self):
        ttk = self.ttk
        b = self.body
        dest = self.dest.get().strip()
        s = summarise(dest)
        ttk.Label(b, text="Recovered %d files (%s)" % (s["files"], human(s["bytes"])), style="Big.TLabel").pack(
            anchor="w")
        ttk.Label(b, text="Saved in %s" % dest, style="Muted.TLabel").pack(anchor="w", pady=(2, self.px(10)))
        grid = ttk.Frame(b)
        grid.pack(anchor="w")
        names = dict(CATS)
        for r, (cat, (n, size)) in enumerate(sorted(s["cats"].items(), key=lambda kv: -kv[1][0])):
            ttk.Label(grid, text=names.get(cat, cat.title())).grid(row=r, column=0, sticky="w", padx=(0, self.px(20)))
            ttk.Label(grid, text="%d file%s" % (n, "" if n == 1 else "s")).grid(row=r, column=1, sticky="e", padx=(0, self.px(20)))
            ttk.Label(grid, text=human(size), style="Muted.TLabel").grid(row=r, column=2, sticky="e")
        if s["carved"]:
            ttk.Label(b, text="%d of these came from the deep scan and are in the Carved folder, named from the "
                      "details inside them where possible." % s["carved"], style="Muted.TLabel").pack(
                anchor="w", pady=(self.px(8), 0))
        if s["damaged"]:
            row = ttk.Frame(b)
            row.pack(anchor="w", pady=(self.px(12), 0))
            ttk.Label(row, text="%d files may be damaged (part of them was unreadable or overwritten)."
                      % len(s["damaged"]), style="Warn.TLabel").pack(side="left")
            ttk.Button(row, text="Show them", command=lambda: self.show_damaged(s["damaged"])).pack(
                side="left", padx=self.px(8))
        else:
            ttk.Label(b, text="All recovered files look complete.", style="Good.TLabel").pack(
                anchor="w", pady=(self.px(12), 0))
        btns = ttk.Frame(b)
        btns.pack(anchor="w", pady=(self.px(20), 0))
        ttk.Button(btns, text="Open the folder", style="Accent.TButton",
                   command=lambda: open_in_file_manager(dest)).pack(side="left")
        ttk.Button(btns, text="Recover from another drive", command=self.restart).pack(side="left",
                                                                                      padx=self.px(8))
        ttk.Button(btns, text="Repair a video\u2026", command=self.repair_video_ui).pack(side="left")
        try:
            self.report_path = write_html_report(dest)
            ttk.Button(btns, text="Open the report", command=lambda: open_in_file_manager(self.report_path)).pack(
                side="left", padx=self.px(8))
        except Exception:
            self.report_path = None
        self.dup_row = ttk.Frame(b)
        self.dup_row.pack(anchor="w", pady=(self.px(12), 0))
        self.dup_lbl = ttk.Label(self.dup_row, text="Checking for files that are copies of each other\u2026",
                                 style="Muted.TLabel")
        self.dup_lbl.pack(side="left")
        self.start_dup_check(dest)
        need = os.path.join(dest, "Carved", "Videos", "Need repair")
        if os.path.isdir(need):
            ttk.Label(b, style="Muted.TLabel", wraplength=self.px(880), text=(
                "Some videos found by the deep scan have lost their index and won't play. They are in "
                "Carved/Videos/Need repair. Use 'Repair a video' with a video from the same phone or camera that "
                "does play.")).pack(anchor="w", pady=(self.px(10), 0))

    def start_dup_check(self, dest):
        import threading
        res = {}

        def work():
            try:
                res["d"] = find_duplicates(dest)
            except Exception as e:
                res["e"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()

        def wait():
            if self.step != "finish" or not self.dup_lbl.winfo_exists():
                return
            if t.is_alive():
                self.root.after(400, wait)
                return
            dups = res.get("d") or []
            n = sum(len(c) for _k, c in dups)
            if not n:
                self.dup_lbl.configure(text="No file was recovered twice.")
                return
            size = sum(os.path.getsize(c) for _k, cs in dups for c in cs if os.path.exists(c))
            self.dup_lbl.configure(text="%d files are exact copies of other recovered files (%s)." % (n, human(size)),
                                   style="TLabel")

            def move():
                moved = move_copies(dest, dups)
                try:
                    write_html_report(dest)
                except Exception:
                    pass
                self.dup_lbl.configure(text="Moved %d copies into the '%s' folder." % (moved, tr(COPIES_DIR)))
                mv.destroy()
            mv = self.ttk.Button(self.dup_row, text="Move the copies aside", command=move)
            mv.pack(side="left", padx=self.px(8))
        self.root.after(400, wait)

    def repair_video_ui(self):
        import threading
        vids = [("Videos", "*.mp4 *.MP4 *.mov *.MOV *.m4v *.3gp"), ("All files", "*")]
        broken = self.fd.askopenfilename(title=tr("Choose the video that won't play"), filetypes=vids,
                                         parent=self.root)
        if not broken:
            return
        self.mb.showinfo("Meetchi", "Now choose a video that does play, made by the same phone or camera with the "
                         "same settings (for example another video from the same day). Meetchi copies its "
                         "layout to rebuild the broken one.", parent=self.root)
        ref = self.fd.askopenfilename(title=tr("Choose a video that plays"), filetypes=vids, parent=self.root,
                                      initialdir=os.path.dirname(broken))
        if not ref:
            return
        stem, ext = os.path.splitext(os.path.basename(broken))
        out = self.fd.asksaveasfilename(title=tr("Save the repaired video as"), parent=self.root,
                                        initialdir=os.path.dirname(broken), initialfile=stem + " (repaired)" + (ext or ".mp4"),
                                        defaultextension=ext or ".mp4")
        if not out:
            return
        if os.path.abspath(out) in (os.path.abspath(broken), os.path.abspath(ref)):
            self.mb.showerror("Meetchi", "Choose a new name, so the original videos are kept.", parent=self.root)
            return
        result = {}

        def work():
            lines = []
            try:
                repair_video(broken, ref, out, log=lines.append)
                result["ok"] = " ".join(lines)
            except Exception as e:
                result["err"] = str(e)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        self.root.configure(cursor="watch")

        def wait():
            if t.is_alive():
                self.root.after(300, wait)
                return
            self.root.configure(cursor="")
            if "err" in result:
                self.mb.showerror("Meetchi", tr("This video couldn't be repaired:") + "\n\n" + tr(result["err"]),
                                  parent=self.root)
            else:
                self.mb.showinfo("Meetchi", tr(result["ok"]) + "\n\n" + tr("Saved as %s" % out), parent=self.root)
        self.root.after(300, wait)

    def show_damaged(self, damaged):
        w = self.tk.Toplevel(self.root, bg=self.pal["bg"])
        w.title(tr("Files that may be damaged"))
        t = self.text_widget(w, width=100, height=25, wrap="none")
        t.pack(fill="both", expand=True)
        for path, cond in damaged:
            t.insert("end", "%s    (%s)\n" % (path, cond))
        t.configure(state="disabled")

    def restart(self):
        self.source, self.source_kind, self.source_desc, self.source_size = None, "disk", "", 0
        self.rows, self.log_text = [], ""
        self.show("source")


def parse_vss_output(text):
    """Parse JSON or tab-separated Win32_ShadowCopy output into a list of shadow copy dicts."""
    import json
    text = (text or "").strip()
    if not text:
        return []
    try:
        data = json.loads(text)
        if isinstance(data, dict):
            data = [data]
        out = []
        for item in data:
            if isinstance(item, dict) and item.get("DeviceObject"):
                out.append({
                    "id": item.get("ID", ""),
                    "volume": item.get("VolumeName", ""),
                    "device_object": item.get("DeviceObject", ""),
                    "created": item.get("InstallDate", ""),
                })
        return out
    except ValueError:
        return []


def list_vss_shadows(drive_letter=None):
    """List Windows Volume Shadow Copies (best-effort; returns [] on non-Windows or if none)."""
    if not IS_WIN:
        return []
    ps_cmd = (
        "Get-CimInstance Win32_ShadowCopy | "
        "Select-Object ID,VolumeName,DeviceObject,@{N='InstallDate';E={$_.InstallDate.ToString('s')}} | "
        "ConvertTo-Json -Compress"
    )
    out = _ps(ps_cmd, timeout=20)
    shadows = parse_vss_output(out)
    if drive_letter:
        dl = drive_letter.rstrip(":\\/").upper() + ":"
        vol_guid = _ps(f"(Get-Volume -DriveLetter {dl[0]} -ErrorAction SilentlyContinue).Path", timeout=10).strip()
        if vol_guid:
            shadows = [s for s in shadows if s.get("volume", "").lower() == vol_guid.lower()]
    return shadows


def cmd_vss(a):
    if not IS_WIN:
        print("Volume Shadow Copies (VSS) are only available on Windows.")
        return
    shadows = list_vss_shadows(getattr(a, "drive", None))
    if not shadows:
        print("No Volume Shadow Copies found.")
        return
    print("Available Volume Shadow Copies (%d):" % len(shadows))
    for s in shadows:
        print("  %s  created=%s  device=%s" % (s["id"], s["created"], s["device_object"]))


def cmd_disks(a):
    if IS_WIN:
        cmd = ["powershell", "-NoProfile", "-Command",
               "Get-PhysicalDisk | Sort-Object DeviceId | Format-Table DeviceId,FriendlyName,BusType,"
               "MediaType,HealthStatus,@{n='Size';e={'{0:N0} GB' -f ($_.Size/1GB)}} -AutoSize"]
        hint = "Use \\\\.\\PhysicalDriveN where N is the DeviceId, e.g. \\\\.\\PhysicalDrive2"
    elif sys.platform == "darwin":
        cmd = ["diskutil", "list"]
        hint = "Use /dev/rdiskN (unmount first: diskutil unmountDisk /dev/diskN)"
    else:
        cmd = ["lsblk", "-o", "NAME,SIZE,TYPE,TRAN,MODEL,SERIAL,MOUNTPOINT"]
        hint = "Use the whole disk, e.g. /dev/sdb (not /dev/sdb1)"
    try:
        subprocess.call(cmd)
    except OSError as e:
        print("Could not list disks: %s" % e)
    print("\n" + hint)


# --------------------------------------------------------------------------

def _take_worker_options(argv):
    """Options used when the graphical interface runs this program as its worker."""
    out, i = [], 0
    while i < len(argv):
        k = argv[i]
        if k in ("--status", "--stop-file", "--log", "--owner", "--secret-file") and i + 1 < len(argv):
            v = argv[i + 1]
            if k == "--secret-file":
                RUN["secret_file"] = v
            elif k == "--status":
                RUN["status"] = v
            elif k == "--stop-file":
                RUN["stop"] = v
            elif k == "--owner":
                uid, gid = v.split(":")
                RUN["owner"] = (int(uid), int(gid))
            else:
                f = open(v, "a", encoding="utf-8", buffering=1)
                sys.stdout = sys.stderr = f
            i += 2
            continue
        if not k.startswith("-psn_"):          # macOS Finder adds this to app launches
            out.append(k)
        i += 1
    return out


def main():
    argv = _take_worker_options(sys.argv[1:])
    if sys.stdout is None:                      # windowed builds have no console
        sys.stdout = sys.stderr = open(os.devnull, "w")
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(errors="replace")
        except Exception:
            pass
    if not argv:
        if gui_available() and not (sys.stdin and sys.stdin.isatty() and os.environ.get("MEETCHI_TEXT")):
            run_gui()
            return
    ap = argparse.ArgumentParser(description="Meetchi: data recovery. Run with no command to open the window.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    sp = ap.add_subparsers(dest="cmd")

    p = sp.add_parser("wizard", help="guided recovery, asks simple questions (default when run with no command)")
    p.set_defaults(fn=cmd_wizard)

    p = sp.add_parser("disks", help="list physical disks")
    p.set_defaults(fn=cmd_disks)

    p = sp.add_parser("vss", help="list Windows Volume Shadow Copies (previous volume snapshots)")
    p.add_argument("drive", nargs="?", help="optional drive letter, e.g. C:")
    p.set_defaults(fn=cmd_vss)

    p = sp.add_parser("image", help="clone a failing drive to an image file (resumable)")
    p.add_argument("source", help="drive, e.g. \\\\.\\PhysicalDrive2 or /dev/sdb")
    p.add_argument("dest", help="image file to write (on a different, healthy drive)")
    p.add_argument("--map", help="map file (default: DEST.map)")
    p.add_argument("--retries", type=int, default=2, help="extra attempts on bad sectors (default 2)")
    p.add_argument("--sector", type=int, default=0, help="sector size (default: detect, else 512)")
    p.add_argument("--block-kib", type=int, default=1024, help="read size in KiB for the first pass (default 1024)")
    p.add_argument("--slow", type=float, default=5, metavar="SECONDS",
                   help="in the first pass, skip ahead when a read takes longer than this and come back to the area "
                        "at the end (default 5; 0 turns it off)")
    p.add_argument("--sparse", action="store_true",
                   help="don't write blocks that are all zeros, so the image only uses the space the data needs "
                        "(the image must be on a drive or NAS that supports sparse files)")
    p.add_argument("--allow-same-disk", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_image)

    p = sp.add_parser("rescue", help="targeted rescue of a failing drive: read only the old file records, folders "
                                     "and files you need, each part once, into an image (ext4, My Cloud Home)")
    p.add_argument("drive", help="the failing drive, e.g. \\\\.\\PhysicalDrive2, or 'none' to work only "
                                 "from what is already in the image")
    p.add_argument("image", help="image file that keeps everything read (can be the one 'image' started)")
    p.add_argument("--map", help="map file (default: IMAGE.map)")
    p.add_argument("--step", choices=("records", "folders", "files"), required=True,
                   help="records: read the old file tables; folders: rebuild folders and read the My Cloud Home "
                        "index; files: copy files out, photos first, then videos, then documents")
    p.add_argument("--out", help="folder to save files to (files step)")
    p.add_argument("--types", help="only these file types, e.g. jpg,heic,mp4")
    p.add_argument("--list-only", action="store_true", help="files step: only write the report, copy nothing")
    p.add_argument("--offset", type=int, help="data volume start in bytes (default: the biggest ext4 partition)")
    p.add_argument("--allow-same-disk", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_rescue)

    p = sp.add_parser("health", help="check a drive's health (SMART) and explain it")
    p.add_argument("device")
    p.set_defaults(fn=cmd_health)

    p = sp.add_parser("scan", help="show partitions and file systems")
    p.add_argument("image")
    p.add_argument("--map")
    p.add_argument("--deep", action="store_true", help="search the whole drive for lost partitions")
    p.add_argument("--also", action="append", metavar="DISK", help="another disk of the same NAS or RAID set")
    p.set_defaults(fn=cmd_scan)

    p = sp.add_parser("recover", help="rebuild files with names: NTFS, FAT, exFAT, ext4, APFS, HFS+, Btrfs, XFS, ZFS, "
                                      "RAID and LVM sets, WD My Cloud Home")
    p.add_argument("image")
    p.add_argument("outdir")
    p.add_argument("--map")
    p.add_argument("--offset", type=int, help="volume start in bytes (from 'scan --deep')")
    p.add_argument("--boot-at", type=int, help="use the boot sector at this byte offset")
    p.add_argument("--deleted-only", action="store_true")
    p.add_argument("--existing-only", action="store_true")
    p.add_argument("--ext", help="only these types, e.g. jpg,docx or groups: photos,videos,music,documents,archives,email")
    p.add_argument("--contains", help="only paths containing this text, e.g. Users/Imran/Pictures")
    p.add_argument("--exclude", help="skip files and folders matching comma-separated patterns, e.g. *.tmp,node_modules")
    p.add_argument("--min-size", type=int, default=0, help="skip files smaller than this many bytes")
    p.add_argument("--max-size", type=int, default=0, help="skip files larger than this many bytes")
    p.add_argument("--after", help="only files modified on/after this date (YYYY-MM-DD or 'YYYY-MM-DD HH:MM')")
    p.add_argument("--before", help="only files modified on/before this date (YYYY-MM-DD or 'YYYY-MM-DD HH:MM')")
    p.add_argument("--include-system", action="store_true", help="also recover $Extend and System Volume Information")
    p.add_argument("--list-only", action="store_true", help="only write the report, copy nothing")
    p.add_argument("--resume", action="store_true",
                   help="skip files already recovered by an earlier run (same name and size)")
    p.add_argument("--select", help="text file listing report paths to recover (one per line)")
    p.add_argument("--also", action="append", metavar="DISK",
                   help="another disk (or image) of the same NAS or RAID set; repeat for each")
    p.add_argument("--recovery-key", help="BitLocker recovery key (48 digits) or password; leave it out to be asked")
    p.add_argument("--search-lost", action="store_true",
                   help="also search the whole drive for deleted or overwritten partitions and the old file "
                        "system of a reformatted drive (reads the whole drive)")
    p.add_argument("--thorough", action="store_true",
                   help="APFS and Btrfs: also read every block for older folder records (finds more deleted "
                        "files and rebuilds badly damaged drives; slow)")
    p.add_argument("--json", action="store_true", help="write manifest.json alongside the CSV report")
    p.add_argument("--sha256", action="store_true", help="compute SHA-256 checksums and write SHA256SUMS.txt + manifest.json")
    p.add_argument("--verify", action="store_true", help="structurally verify recovered files after copying")
    p.add_argument("--allow-same-disk", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_recover)

    p = sp.add_parser("ios-backup", help="get photos, WhatsApp media and files out of an iPhone/iPad backup")
    p.add_argument("backup", nargs="?", help="backup folder (default: look in the usual iTunes/Finder places)")
    p.add_argument("outdir")
    p.add_argument("--ext", help="only these types, e.g. photos,videos or jpg,heic")
    p.add_argument("--contains", help="only paths containing this text, e.g. WhatsApp")
    p.add_argument("--include-system", action="store_true", help="also copy system and cache files")
    p.add_argument("--list-only", action="store_true")
    p.add_argument("--resume", action="store_true")
    p.add_argument("--select")
    p.add_argument("--password", help="password of an encrypted backup (leave it out to be asked, so it isn't "
                                      "shown in the process list)")
    p.set_defaults(fn=cmd_ios_backup)

    p = sp.add_parser("carve", help="find files by signature in raw sectors")
    p.add_argument("image")
    p.add_argument("outdir")
    p.add_argument("--map")
    p.add_argument("--types", help="comma list, e.g. jpg,mp4,docx,pdf (default: all)")
    p.add_argument("--unallocated-only", action="store_true",
                   help="skip space used by existing NTFS files (avoids duplicating 'recover' results)")
    p.add_argument("--align", type=int, default=512, help="only look for files starting on this boundary")
    p.add_argument("--plain-names", action="store_true",
                   help="name files by type and position only, without reading dates, titles or tags")
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--end", type=int, default=0)
    p.add_argument("--resume", action="store_true", help="resume an interrupted carve from .carve-state.json")
    p.add_argument("--workers", type=int, default=0, help="parallel worker threads for signature scanning (0 = auto)")
    p.add_argument("--json", action="store_true", help="write manifest.json alongside carve_report.csv")
    p.add_argument("--sha256", action="store_true", help="compute SHA-256 checksums and write SHA256SUMS.txt + manifest.json")
    p.add_argument("--verify", action="store_true", help="structurally verify carved files after carving")
    p.add_argument("--allow-same-disk", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(fn=cmd_carve)

    p = sp.add_parser("lang-template", help="write a translation template for adding a new language")
    p.add_argument("out", help="JSON file to write, e.g. es.json")
    p.set_defaults(fn=cmd_lang_template)
    p = sp.add_parser("repair-video", help="rebuild a video that won't play because its index is missing "
                                           "(a recording cut off, or a carved video), using a good video from "
                                           "the same camera")
    p.add_argument("broken")
    p.add_argument("reference", help="a video that plays, made by the same camera or phone with the same settings")
    p.add_argument("out")
    p.set_defaults(fn=cmd_repair_video)
    p = sp.add_parser("report", help="write an HTML page summarising a recovery folder")
    p.add_argument("outdir")
    p.add_argument("--json", action="store_true", help="also write manifest.json")
    p.add_argument("--sha256", action="store_true", help="compute SHA-256 checksums and write SHA256SUMS.txt + manifest.json")
    p.set_defaults(fn=cmd_report)
    p = sp.add_parser("duplicates", help="find recovered files that are exact copies of each other")
    p.add_argument("outdir")
    p.add_argument("--move", action="store_true", help="move the copies into a 'Copies of other files' folder")
    p.add_argument("--workers", type=int, default=0, help="parallel worker threads for hashing (0 = auto)")
    p.set_defaults(fn=cmd_duplicates)

    p = sp.add_parser("verify", help="structurally verify recovered/carved files (JPEG, PNG, GIF, PDF, ZIP/Office, SQLite, MP4, RIFF, MP3)")
    p.add_argument("outdir")
    p.add_argument("--move-corrupt", action="store_true", help="move corrupt or truncated files into '_Corrupt or incomplete'")
    p.add_argument("--json", action="store_true", help="also write verify_manifest.json")
    p.add_argument("--workers", type=int, default=0, help="parallel worker threads (0 = auto)")
    p.set_defaults(fn=cmd_verify)
    p = sp.add_parser("version", help="show the version and which optional parts are available")
    p.set_defaults(fn=cmd_version)

    p = sp.add_parser("gui", help="open the graphical interface")
    p.set_defaults(fn=lambda a: run_gui())

    a = ap.parse_args(argv)
    if not a.cmd:
        if sys.stdin.isatty():
            a.fn = cmd_wizard
        else:
            ap.print_help()
            return
    wizard = a.fn is cmd_wizard
    code = 0
    try:
        a.fn(a)
    except PermissionError as e:
        print("Permission denied: %s\nRun as Administrator (Windows) or with sudo (Linux/macOS)." % e)
        code = 4
    except KeyboardInterrupt:
        RUN["stopped"] = True
        print("\nStopped.")
    except SystemExit as e:
        code = e.code if isinstance(e.code, int) else 1
        if not isinstance(e.code, int) and e.code:
            print(e.code)
    except Exception as e:
        import traceback
        traceback.print_exc()
        print("Error: %s" % e)
        code = 1
    finally:
        for out in RUN["outputs"]:
            give_back(out)
        if wizard and IS_WIN:          # keep a double-clicked window open
            try:
                input("\nPress Enter to close this window.")
            except EOFError:
                pass
    if RUN["stopped"]:
        code = 2
    write_status(finished=True, code=code, found=RUN["found"], **RUN["result"])
    sys.exit(code)


if __name__ == "__main__":
    main()
