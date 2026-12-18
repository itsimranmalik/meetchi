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
import csv
import os
import re
import subprocess
import sys
import time
from collections import OrderedDict

VERSION = "1.5"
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
RUN = {"status": None, "stop": None, "owner": None, "outputs": [], "stopped": False, "select": None}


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

    def show(self, done, extra="", force=False):
        now = time.time()
        if not force and now - self.last < 0.5:
            return
        self.last = now
        check_stop()
        pct = 100.0 * done / self.total
        el = now - self.t0
        rate = done / el if el > 0 else 0
        eta = (self.total - done) / rate if rate > 0 else 0
        if RUN["status"]:
            write_status(label=self.label.strip(), pct=pct, done=done, total=self.total, rate=rate,
                         eta=eta, extra=extra)
            return
        line = "\r%s %5.1f%%  %s/%s  %s/s  ETA %s  %s" % (
            self.label, pct, human(done), human(self.total), human(rate),
            time.strftime("%H:%M:%S", time.gmtime(min(eta, 359999))), extra)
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

    def raw_read(self, off, n):
        if hasattr(os, "pread"):
            return os.pread(self.fd, n, off)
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

def cmd_image(a):
    src = Source(a.source, a.sector or None)
    size = src.size
    if size <= 0:
        sys.exit("Could not determine the size of %s" % a.source)
    if os.path.abspath(a.source) == os.path.abspath(a.dest):
        sys.exit("Source and destination are the same.")
    map_path = a.map or (a.dest + ".map")
    RUN["outputs"] += [a.dest, map_path]
    rmap = RescueMap.load(map_path, size) if os.path.exists(map_path) else RescueMap(size)
    if os.path.exists(map_path):
        print("Resuming from %s (%s already rescued)" % (map_path, human(rmap.total("+"))))
    out = os.open(a.dest, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o644)
    sec = src.sector
    block = max(sec, (a.block_kib * 1024) // sec * sec)
    print("Source: %s  (%s)" % (a.source, human(size)))
    print("Image : %s\nMap   : %s\nPress Ctrl+C at any time; run the same command again to resume.\n" % (a.dest, map_path))

    def write(off, data):
        if hasattr(os, "pwrite"):
            os.pwrite(out, data, off)
        else:
            os.lseek(out, off, os.SEEK_SET)
            os.write(out, data)

    state = {"saved": time.time()}

    def checkpoint(force=False):
        if force or time.time() - state["saved"] > 30:
            rmap.save(map_path)
            state["saved"] = time.time()

    def stats():
        return "ok %s  bad %s  pending %s" % (
            human(rmap.total("+")), human(rmap.total("-")),
            human(rmap.total("?") + rmap.total("*")))

    def try_read(pos, n):
        try:
            data = src._read_exact(pos, n)
            return data
        except OSError:
            return None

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
                data = try_read(p0, n)
                if data is not None:
                    write(p0, data)
                    rmap.set(p0, p0 + n, "+")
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
                    write(p, data)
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
    "BitLocker": "BitLocker encrypted. Unlock it in Windows (it gets a drive letter), then recover from the "
                 "drive letter, e.g. \\\\.\\E: (in the window: 'Use a drive letter').",
    "LUKS": "Linux LUKS encrypted. Unlock it on Linux (cryptsetup open), then recover from /dev/mapper/NAME.",
    "APFS": "Mac APFS. Names and folders can't be rebuilt; use the deep scan. If it is FileVault "
            "encrypted, even the deep scan will find nothing.",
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
    if src.read(off + 32, 4) == b"NXSB":
        return "APFS", off
    hb = src.read(off + 1024, 2)
    if hb in (b"H+", b"HX"):
        return "HFS+", off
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
    print("Size: %s (%d bytes)\n" % (human(src.size), src.size))
    parts = find_partitions(src)
    if not parts:
        print("No partition table found.")
    for n, p in enumerate(parts, 1):
        print("Partition %d: start %d  size %s  %s  file system: %s" % (
            n, p["start"], human(p["size"]), p["type"], p["fs"]))
        if p["boot"] != p["start"]:
            print("    primary boot sector damaged, backup found at offset %d" % p["boot"])
        if p["fs"] in ENCRYPTED_HELP:
            print("    " + ENCRYPTED_HELP[p["fs"]])
        if p["fs"].startswith("ext"):
            try:
                if is_mch(Ext4(src, p["start"])):
                    print("    WD My Cloud Home / SanDisk ibi data partition (names will be rebuilt)")
            except ValueError:
                pass
    if a.deep:
        print()
        vols = deep_find_ntfs(src)
        for v in vols:
            print("NTFS volume at offset %d  size %s  (found via %s boot sector at %d)" % (
                v["start"], human(v["size"]), v["kind"], v["boot"]))
            print("    python meetchi.py recover \"%s\" OUTDIR --offset %d --boot-at %d" % (
                a.image, v["start"], v["boot"]))
        if not vols:
            print("No NTFS volumes found. Use 'carve' to pull files out by signature.")
    elif not any(p["fs"].startswith(("NTFS", "ext", "FAT", "exFAT")) for p in parts):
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
    def __init__(self, src, start):
        self.src, self.start = src, start
        sb = src.read(start + 1024, 1024)
        if len(sb) < 1024 or u16(sb, 56) != 0xEF53:
            raise ValueError("No ext2/3/4 superblock at offset %d" % start)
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
        gdt = src.read(start + (u32(sb, 20) + 1) * self.bs, ngroups * self.dsz)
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
        d = os.path.join(self.outdir, *comps[:-1])
        name = comps[-1]
        out = os.path.join(d, name)
        k = 1
        while out.lower() in self.used:
            stem, ext = os.path.splitext(name)
            out = os.path.join(d, "%s (recovered %d)%s" % (stem, k, ext))
            k += 1
        self.used.add(out.lower())
        return d, out

    def save(self, comps, size, mtime, cond, src_id, writer):
        d, out = self.target(comps)
        saved = ""
        if not self.list_only and self.resume and os.path.isfile(long_path(out)) \
                and os.path.getsize(long_path(out)) == size:
            self.skipped += 1
            self.w.writerow(["/".join(comps), size, "", cond, os.path.relpath(out, self.outdir) + " (from earlier run)",
                             src_id])
            return
        if not self.list_only:
            try:
                os.makedirs(long_path(d), exist_ok=True)
                errs = self.src.read_errors if self.src else 0
                with open(long_path(out), "wb") as f:
                    writer(f)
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
                saved = "FAILED: %s" % e
                self.failed += 1
        self.w.writerow(["/".join(comps), size,
                         time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime)) if mtime else "",
                         cond, saved, src_id])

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
    inodes = {}
    total = 0
    for comps, no, r, cid in todo:
        inodes[no] = fs.inode(no)
        total += inodes[no].size if inodes[no] else 0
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
        mt = None
        if r and r.get("mtime"):
            v = r["mtime"]
            mt = v / 1000.0 if v > 1e11 else float(v)
        mt = mt or ino.mtime or None
        cond = "has unreadable sectors" if fs.damaged(ino) else "good"
        if r and r.get("size") not in (None, ino.size):
            cond += "; size differs from database"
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
    for comps, no in fs.walk():
        comps = [safe_name(c) for c in comps]
        if exts is not None and os.path.splitext(comps[-1])[1].lower().lstrip(".") not in exts:
            continue
        if a.contains and a.contains.lower() not in "/".join(comps).lower():
            continue
        if not selected("/".join(comps)):
            continue
        ino = fs.inode(no)
        if ino is not None and ino.is_file:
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
        if a.min_size and ff.size < a.min_size:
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


def cmd_recover(a):
    src = open_source(a.image, a.map)
    os.makedirs(long_path(a.outdir), exist_ok=True)
    RUN["outputs"].append(a.outdir)
    if getattr(a, "select", None):
        with open(a.select, encoding="utf-8") as f:
            RUN["select"] = {line.rstrip("\n") for line in f if line.strip()}
    if a.offset is not None:
        bs = src.read(a.boot_at if a.boot_at is not None else a.offset, 512)
        kind = ("NTFS" if ntfs_boot_ok(bs) else "exFAT" if bs[3:11] == b"EXFAT   "
                else detect_fs(src, a.offset, 0)[0] if detect_fs(src, a.offset, 0)[0].startswith("FAT") else "ext4")
        vols = [{"start": a.offset, "boot": a.boot_at if a.boot_at is not None else a.offset, "fs": kind}]
    else:
        parts = find_partitions(src)
        vols = []
        ext_parts = []
        for p in parts:
            if p["fs"].startswith("NTFS"):
                vols.append(p)
            elif p["fs"].startswith("ext"):
                ext_parts.append(p)
            elif p["fs"].startswith(("FAT", "exFAT")):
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
                if is_mch(Ext4(src, p["start"])):
                    mch.append(p)
            except ValueError:
                pass
        if mch:
            print("WD My Cloud Home / SanDisk ibi disk detected (%d system partitions skipped)." % (len(ext_parts) - len(mch)))
            ext_parts = mch
        vols += ext_parts
        if not vols:
            print("No readable partition found. Searching the whole drive for lost NTFS volumes...")
            for v in deep_find_ntfs(src):
                v["fs"] = "NTFS"
                vols.append(v)
                print("  found NTFS volume at offset %d (%s)" % (v["start"], human(v["size"])))
        if not vols:
            print("No readable NTFS, FAT, exFAT or ext4 volume found. Use 'carve' (deep scan) to find files by content.")
            sys.exit(3)
    exts = parse_exts(a.ext)
    grand = {"files": 0, "bytes": 0, "failed": 0}
    for vi, v in enumerate(vols, 1):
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
            if a.min_size and r.size < a.min_size:
                continue
            if r.size > fs.vol_size:
                continue
            full = "/".join(comps + [name])
            if a.contains and a.contains.lower() not in full.lower():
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
                top = "Deleted" if deleted else "Existing"
                d = os.path.join(root, top, *comps)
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
                mt = r.mtime or (r.best_name()[4])
                saved = ""
                if not a.list_only:
                    if a.resume and os.path.isfile(long_path(out)) and os.path.getsize(long_path(out)) == r.size:
                        w.writerow([top, "/".join(comps + [name]), r.size, "", cond, "(from earlier run)", r.recno])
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
                            except OSError:
                                pass
                        saved = os.path.relpath(out, a.outdir)
                        grand["files"] += 1
                        grand["bytes"] += r.size
                    except Exception as e:
                        saved = "FAILED: %s" % e
                        grand["failed"] += 1
                w.writerow([top, "/".join(comps + [name]), r.size,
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
    return (j, ext) if b"moov" in seen and b"mdat" in seen else None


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
]
TYPE_GROUPS = {"jpg": ["jpg"], "png": ["png"], "gif": ["gif"], "bmp": ["bmp"],
               "wav": ["riff"], "avi": ["riff"], "webp": ["riff"],
               "mp4": ["mp4"], "mov": ["mp4"], "heic": ["mp4"], "m4a": ["mp4"], "3gp": ["mp4"],
               "pdf": ["pdf"], "zip": ["zip"], "docx": ["zip"], "xlsx": ["zip"], "pptx": ["zip"],
               "doc": ["ole"], "xls": ["ole"], "ppt": ["ole"], "sqlite": ["sqlite"], "7z": ["7z"],
               "mp3": ["mp3"]}


# --------------------------------------------------------------------------
# naming deep scan results from the details stored inside each file
# --------------------------------------------------------------------------

CATEGORY = {}
for _c, _exts in (("Photos", "jpg png gif bmp heic avif webp tif cr3"), ("Videos", "mp4 mov avi 3gp m4v"),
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
    if i >= 0:
        t = data[i + 6:i + 6 + 131072]
    else:
        i = data.find(b"eXIf")                 # PNG
        if i >= 0:
            t = data[i + 4:i + 4 + 131072]
    if not t:
        return {}
    tags = _parse_tiff(t)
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
        if ext in ("jpg", "heic", "avif", "png", "tif", "webp", "cr3"):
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


def cmd_carve(a):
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
    report = open(long_path(os.path.join(a.outdir, "carve_report.csv")), "w", newline="", encoding="utf-8")
    w = csv.writer(report)
    w.writerow(["File", "Type", "Offset", "Size", "Condition", "Named from"])
    used = set()
    named = 0
    counts = {}
    next_free = start
    prog = Progress("Carving      ", end - start)
    pos = start
    try:
        while pos < end:
            buf = src.read(pos, blk + 64)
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
                size, ext = res
                if size < 64 or size > mx or st + size > src.size:
                    continue
                if a.plain_names:
                    folders, name, why = [ext], "%s_%012X.%s" % (ext, st, ext), ""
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
                with open(long_path(os.path.join(d, name)), "wb") as f:
                    done = 0
                    while done < size:
                        k = min(8 * MiB, size - done)
                        f.write(src.read(st + done, k))
                        done += k
                cond = "has unreadable sectors" if src.damaged(st, size) else "good"
                w.writerow([os.path.join(*(folders + [name])), ext, st, size, cond, why or "no details inside"])
                counts[ext] = counts.get(ext, 0) + 1
                if kind != "riff" or ext != "avi":
                    next_free = st + -(-size // align) * align
            pos += blk
            prog.show(min(pos, end) - start, "%d files" % sum(counts.values()))
    except KeyboardInterrupt:
        RUN["stopped"] = True
        print("\nStopped at offset %d. Resume with --start %d" % (pos, pos))
    finally:
        report.close()
    prog.done()
    print("Carved: " + (", ".join("%s %d" % kv for kv in sorted(counts.items())) or "nothing"))
    total = sum(counts.values())
    if total and not a.plain_names:
        print("Named %d of %d files from the details stored inside them (date taken, camera, title, artist); "
              "the rest keep a numbered name." % (named, total))
    print("Fragmented files (common for large videos) may be incomplete. Report: %s"
          % os.path.join(a.outdir, "carve_report.csv"))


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
        if info.get("IsEncrypted"):
            print("  This backup is encrypted with a password, so its files can't be read. In iTunes or Finder, "
                  "untick 'Encrypt local backup' (needs the password) and back up again, then run this.")
            continue
        db = os.path.join(bdir, "Manifest.db")
        if not os.path.isfile(db):
            print("  No Manifest.db: this is a very old backup format (before iOS 10), which isn't supported.")
            continue
        try:
            con = sqlite3.connect("file:%s?mode=ro" % db.replace("?", "%3f"), uri=True)
            rows = con.execute("SELECT fileID, domain, relativePath, flags, file FROM Files WHERE flags = 1").fetchall()
            con.close()
        except sqlite3.DatabaseError as e:
            print("  Can't read Manifest.db (%s). The backup may be encrypted or damaged." % e)
            continue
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
            size, mtime = _ios_file_info(blob)
            todo.append((comps, srcp, size, mtime, fid))
        total = sum((os.path.getsize(s) if s else 0) for _, s, _, _, _ in todo)
        print("  %d files selected (%s)" % (len(todo), human(total)))
        prog = Progress("Copying      ", total or 1)
        done = 0
        for comps, srcp, size, mtime, fid in todo:
            if srcp is None:
                saver.w.writerow(["/".join(comps), size or "", "", "missing from the backup folder", "", fid])
                continue
            sz = os.path.getsize(srcp)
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

    def __init__(self, args, needs_admin, on_exit):
        import tempfile
        import threading
        self.dir = tempfile.mkdtemp(prefix="meetchi_")
        self.status = os.path.join(self.dir, "status.json")
        self.stopf = os.path.join(self.dir, "stop")
        self.log = os.path.join(self.dir, "log.txt")
        open(self.log, "w").close()
        extra = ["--status", self.status, "--stop-file", self.stopf, "--log", self.log]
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


def run_gui():
    import tkinter as tk
    from tkinter import ttk, filedialog, messagebox

    if IS_WIN and not is_admin():
        import ctypes
        args = worker_command(["gui"])
        params = subprocess.list2cmdline(args[1:])
        if ctypes.windll.shell32.ShellExecuteW(None, "runas", args[0], params, None, 1) > 32:
            return          # the elevated copy takes over
    root = tk.Tk()
    App(root, tk, ttk, filedialog, messagebox)
    root.mainloop()


class App:
    TYPES = [("All files", None), ("Photos", "photos"), ("Videos", "videos"), ("Documents", "documents"),
             ("Music", "music"), ("Archives", "archives"), ("Email", "email")]

    def __init__(self, root, tk, ttk, filedialog, messagebox):
        self.root, self.tk, self.ttk = root, tk, ttk
        self.fd, self.mb = filedialog, messagebox
        root.title("Meetchi %s" % VERSION)
        try:
            self.icon = tk.PhotoImage(data=ICON_PNG)
            root.iconphoto(True, self.icon)
        except Exception:
            pass
        root.minsize(780, 560)
        style = ttk.Style()
        if not IS_WIN and sys.platform != "darwin" and "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure("Title.TLabel", font=("TkDefaultFont", 18, "bold"), foreground="#0A3A42")
        style.configure("Big.TButton", padding=(14, 6))
        style.configure("Green.Horizontal.TProgressbar", background="#12707A", troughcolor="#e6e6e6")
        self.job = None
        self.queue = []
        self.mode = tk.StringVar(value="recover")
        self.dest = tk.StringVar()
        self.image_path = tk.StringVar()
        self.deleted_only = tk.BooleanVar(value=False)
        self.deep = tk.BooleanVar(value=False)
        self.type_vars = {k: tk.BooleanVar(value=(k is None)) for _, k in self.TYPES}
        self.source = None
        self.source_size = 0
        self.source_kind = "disk"
        self.disk_rows = {}

        m = ttk.Frame(root, padding=14)
        m.pack(fill="both", expand=True)
        head = ttk.Frame(m)
        head.pack(anchor="w", fill="x")
        try:
            self.head_icon = tk.PhotoImage(data=ICON_PNG)
            ttk.Label(head, image=self.head_icon).pack(side="left", padx=(0, 10))
        except Exception:
            pass
        ht = ttk.Frame(head)
        ht.pack(side="left")
        ttk.Label(ht, text="Meetchi", style="Title.TLabel").pack(anchor="w")
        ttk.Label(ht, text="Recover files from hard drives, SSDs, USB sticks and memory cards").pack(anchor="w")
        ttk.Label(m, wraplength=860, foreground="#a33", text=(
            "If the drive clicks, grinds or does not spin, stop and use a professional recovery service. "
            "Never format or initialise the drive. Save recovered files to a different drive. "
            "This program only reads the drive you recover from.")).pack(anchor="w", pady=(2, 8))

        f1 = ttk.LabelFrame(m, text=" 1. Drive to recover from ", padding=8)
        f1.pack(fill="x")
        self.disks = ttk.Treeview(f1, columns=("size", "desc", "path"), show="headings", height=4,
                                  selectmode="browse")
        for col, text, w in (("size", "Size", 90), ("desc", "Drive", 440), ("path", "Device", 220)):
            self.disks.heading(col, text=text)
            self.disks.column(col, width=w, stretch=(col == "desc"))
        self.disks.pack(fill="x")
        self.disks.bind("<<TreeviewSelect>>", self.on_disk)
        b1 = ttk.Frame(f1)
        b1.pack(fill="x", pady=(6, 0))
        ttk.Button(b1, text="Refresh list", command=self.refresh_disks).pack(side="left")
        ttk.Button(b1, text="Use an image file instead...", command=self.pick_image_source).pack(side="left", padx=6)
        if IS_WIN:
            ttk.Button(b1, text="Use a drive letter...", command=self.pick_letter).pack(side="left")
        ttk.Button(b1, text="iPhone/iPad backup...", command=self.pick_ios).pack(side="left", padx=6)
        self.source_label = ttk.Label(b1, text="No drive selected")
        self.source_label.pack(side="left", padx=10)

        f2 = ttk.LabelFrame(m, text=" 2. Where to save recovered files ", padding=8)
        f2.pack(fill="x", pady=8)
        e = ttk.Entry(f2, textvariable=self.dest)
        e.pack(side="left", fill="x", expand=True)
        ttk.Button(f2, text="Choose folder...", command=self.pick_dest).pack(side="left", padx=6)
        self.free_label = ttk.Label(f2, text="")
        self.free_label.pack(side="left")
        self.dest.trace_add("write", lambda *a: self.update_free())

        f3 = ttk.LabelFrame(m, text=" 3. What to do ", padding=8)
        f3.pack(fill="x")
        for val, text in (("preview", "Show me what can be recovered first (copies nothing, then pick files)"),
                          ("recover", "Recover files now  (drive works, files are missing or deleted, or shows as RAW)"),
                          ("image", "Clone the drive to an image first  (drive is slow, freezes or has read errors)")):
            ttk.Radiobutton(f3, text=text, value=val, variable=self.mode,
                            command=self.on_mode).pack(anchor="w")
        self.img_row = ttk.Frame(f3)
        ttk.Label(self.img_row, text="Image file:").pack(side="left", padx=(22, 4))
        ttk.Entry(self.img_row, textvariable=self.image_path).pack(side="left", fill="x", expand=True)
        ttk.Button(self.img_row, text="Save as...", command=self.pick_image_dest).pack(side="left", padx=6)
        tf = ttk.Frame(f3)
        tf.pack(fill="x", pady=(8, 0))
        ttk.Label(tf, text="Files:").pack(side="left")
        for text, key in self.TYPES:
            ttk.Checkbutton(tf, text=text, variable=self.type_vars[key],
                            command=lambda k=key: self.on_type(k)).pack(side="left", padx=4)
        of = ttk.Frame(f3)
        of.pack(fill="x", pady=(4, 0))
        ttk.Checkbutton(of, text="Deleted files only", variable=self.deleted_only).pack(side="left")
        ttk.Checkbutton(of, text="Also deep scan for files without names (slower)",
                        variable=self.deep).pack(side="left", padx=16)

        bf = ttk.Frame(m)
        bf.pack(fill="x", pady=10)
        self.start_btn = ttk.Button(bf, text="Start", style="Big.TButton", command=self.start)
        self.start_btn.pack(side="left")
        self.stop_btn = ttk.Button(bf, text="Stop", style="Big.TButton", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=6)
        self.open_btn = ttk.Button(bf, text="Open results folder", command=self.open_results, state="disabled")
        self.open_btn.pack(side="left")
        if not is_admin() and not IS_WIN:
            ttk.Label(bf, text="You will be asked for your password to read the drive.").pack(side="right")

        pf = ttk.LabelFrame(m, text=" Progress ", padding=8)
        pf.pack(fill="both", expand=True)
        self.phase = ttk.Label(pf, text="Ready.")
        self.phase.pack(anchor="w")
        self.bar = ttk.Progressbar(pf, maximum=100, style="Green.Horizontal.TProgressbar")
        self.bar.pack(fill="x", pady=4)
        self.detail = ttk.Label(pf, text="")
        self.detail.pack(anchor="w")
        lf = ttk.Frame(pf)
        lf.pack(fill="both", expand=True, pady=(6, 0))
        self.log = tk.Text(lf, height=7, wrap="word", state="disabled", font=("TkFixedFont", 9))
        sb = ttk.Scrollbar(lf, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.on_mode()
        self.refresh_disks()
        root.update_idletasks()             # size the window to its contents, within the screen
        h = min(root.winfo_reqheight() + 20, root.winfo_screenheight() - 80)
        root.geometry("%dx%d" % (max(920, root.winfo_reqwidth()), h))

    # ---- inputs
    def refresh_disks(self):
        self.disks.delete(*self.disks.get_children())
        self.disk_rows = {}
        for path, desc, size in list_disks():
            iid = self.disks.insert("", "end", values=(human(size) if size else "", desc, path))
            self.disk_rows[iid] = (path, size)
        if not self.disk_rows:
            self.say("No drives could be listed. Use 'Use an image file instead', or check permissions.")

    def on_disk(self, _evt=None):
        sel = self.disks.selection()
        if sel:
            self.source, self.source_size = self.disk_rows[sel[0]]
            self.source_kind = "disk"
            self.source_label.configure(text="Selected: %s" % self.source)
            desc = self.disks.item(sel[0], "values")[1]
            if "system drive" in desc:
                self.say("Note: this is the drive Windows runs from. Save recovered files somewhere else, and "
                         "expect it to be slower and less complete while Windows is using it.")
            if any(k in desc for k in ("SSD", "NVMe")):
                self.say("Note: this is an SSD. SSDs usually wipe deleted files within moments (TRIM), so "
                         "deleted files are rarely recoverable. Existing files and damaged drives can be.")

    def pick_ios(self):
        roots = ios_backup_roots()
        found = find_ios_backups()
        msg = ""
        if found:
            msg = "Backups found on this computer:\n" + "\n".join(found[:5]) + "\n\n"
        self.mb.showinfo("Meetchi", msg + "Choose the backup folder (or the Backup folder that holds several). "
                         "It can also be a folder you recovered from another drive."
                         + ("\n\nOn a Mac, give Meetchi Full Disk Access in System Settings > Privacy & "
                            "Security if the folder appears empty." if sys.platform == "darwin" else ""),
                         parent=self.root)
        p = self.fd.askdirectory(title="iPhone or iPad backup folder", initialdir=roots[0] if roots else None)
        if not p:
            return
        if not find_ios_backups(p):
            self.mb.showwarning("Meetchi", "No iPhone or iPad backup was found in that folder. A backup folder "
                                "contains a file called Manifest.plist.", parent=self.root)
            return
        self.disks.selection_remove(*self.disks.selection())
        self.source, self.source_size, self.source_kind = p, 0, "ios"
        self.source_label.configure(text="iPhone backup: %s" % p)

    def pick_letter(self):
        from tkinter import simpledialog
        letter = simpledialog.askstring(
            "Meetchi", "Drive letter to recover from (for example E).\n\n"
                       "Use this for a BitLocker drive after unlocking it in Windows.", parent=self.root)
        if letter and letter.strip()[:1].isalpha():
            self.disks.selection_remove(*self.disks.selection())
            self.source = "\\\\.\\%s:" % letter.strip()[0].upper()
            self.source_size = 0
            self.source_kind = "disk"
            self.source_label.configure(text="Drive letter: %s" % self.source)

    def pick_image_source(self):
        p = self.fd.askopenfilename(title="Choose a disk image file")
        if p:
            self.disks.selection_remove(*self.disks.selection())
            self.source = p
            self.source_size = os.path.getsize(p)
            self.source_kind = "image"
            self.source_label.configure(text="Image: %s" % p)

    def pick_dest(self):
        p = self.fd.askdirectory(title="Folder to save recovered files")
        if p:
            self.dest.set(p)

    def pick_image_dest(self):
        p = self.fd.asksaveasfilename(title="Save the drive image as", defaultextension=".img",
                                      initialfile="drive.img")
        if p:
            self.image_path.set(p)

    def update_free(self):
        f = free_space(self.dest.get()) if self.dest.get().strip() else None
        self.free_label.configure(text=("%s free" % human(f)) if f is not None else "")

    def on_mode(self):
        if self.mode.get() == "image":
            self.img_row.pack(fill="x", pady=(4, 0), after=self.img_row.master.winfo_children()[2])
        else:
            self.img_row.pack_forget()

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
        args = []
        if groups:
            args += ["--ext", ",".join(groups)]
        if self.deleted_only.get():
            args.append("--deleted-only")
        return args

    # ---- running
    def say(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text if text.endswith("\n") else text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def start(self):
        if self.job:
            return
        src, dest = self.source, self.dest.get().strip()
        if not src:
            self.mb.showwarning("Meetchi", "Choose the drive (or image file) to recover from.")
            return
        if not dest:
            self.mb.showwarning("Meetchi", "Choose a folder to save the recovered files in.")
            return
        os.makedirs(dest, exist_ok=True)
        steps = []
        work = src
        if self.source_kind == "ios":
            groups = [k for k, v in self.type_vars.items() if k is not None and v.get()]
            list_only = self.mode.get() == "preview"
            args = ["ios-backup", src, dest] + (["--ext", ",".join(groups)] if groups else []) + \
                (["--list-only"] if list_only else ["--resume"])
            self.work, self.list_only = src, list_only
            self.queue = [("Reading the iPhone backup" if list_only else "Copying from the iPhone backup",
                           args, False)]
            self.open_btn.configure(state="disabled")
            self.next_step()
            return
        if self.mode.get() == "image":
            img = self.image_path.get().strip()
            if not img:
                self.mb.showwarning("Meetchi", "Choose where to save the drive image.")
                return
            f = free_space(img)
            if f is not None and self.source_size and f < self.source_size and not self.mb.askyesno(
                    "Meetchi", "Only %s is free there but the image needs %s. Continue anyway?" % (
                        human(f), human(self.source_size))):
                return
            steps.append(("Cloning the drive", ["image", src, img], True))
            work = img
        list_only = self.mode.get() == "preview"
        rec = ["recover", work, dest] + self.filters() + (["--list-only"] if list_only else ["--resume"])
        steps.append(("Looking for files" if list_only else "Recovering files", rec, is_device(work)))
        if self.deep.get() and not list_only:
            steps.append(("Deep scan", ["carve", work, os.path.join(dest, "Carved"), "--unallocated-only"],
                          is_device(work)))
        self.work, self.list_only = work, list_only
        self.queue = steps
        self.open_btn.configure(state="disabled")
        self.next_step()

    def run_selected(self, keys):
        sel_file = os.path.join(self.dest.get().strip(), ".selection.txt")
        with open(sel_file, "w", encoding="utf-8") as f:
            f.write("\n".join(keys) + "\n")
        self.list_only = False
        cmd = "ios-backup" if self.source_kind == "ios" else "recover"
        self.queue = [("Recovering selected files", [cmd, self.work, self.dest.get().strip(),
                                                     "--select", sel_file, "--resume"], is_device(self.work))]
        self.next_step()

    def next_step(self):
        if not self.queue:
            return
        title, args, admin = self.queue.pop(0)
        self.phase.configure(text=title + "...")
        self.bar.configure(value=0)
        self.detail.configure(text="")
        self.say("\n== %s ==" % title)
        self.start_btn.configure(state="disabled")
        self.stop_btn.configure(state="normal")
        self.current = (title, args)
        self.job = Job(args, admin, lambda code: self.root.after(0, self.job_done, code))
        self.root.after(300, self.poll)

    def poll(self):
        job = self.job
        if not job:
            return
        text = job.new_log()
        if text:
            self.say(text.rstrip("\n"))
        st = job.read_status()
        if st and "pct" in st:
            self.bar.configure(value=st["pct"])
            eta = time.strftime("%H:%M:%S", time.gmtime(min(st["eta"], 359999)))
            self.detail.configure(text="%s   %.1f%%   %s of %s   %s/s   time left %s   %s" % (
                st["label"], st["pct"], human(st["done"]), human(st["total"]), human(st["rate"]), eta,
                st.get("extra", "")[:50]))
        self.root.after(400, self.poll)

    def job_done(self, code):
        job, self.job = self.job, None
        text = job.new_log() if job else ""
        if text:
            self.say(text.rstrip("\n"))
        self.stop_btn.configure(state="normal" if self.queue and code == 0 else "disabled")
        title, args = self.current
        if code == 0 and self.queue:
            self.next_step()
            return
        self.start_btn.configure(state="normal")
        self.stop_btn.configure(state="disabled")
        dest = self.dest.get().strip()
        if code == 2:
            self.phase.configure(text="Stopped. Press Start again to carry on where it left off.")
        elif code == 3 and any(k in self.log.get("1.0", "end") for k in ("BitLocker encrypted", "LUKS encrypted")):
            self.phase.configure(text="This drive is encrypted. Unlock it first, then recover from the unlocked drive.")
            self.mb.showinfo("Meetchi", "This drive is encrypted, so its files can't be read directly.\n\n"
                             "BitLocker: unlock it in Windows (enter the password or recovery key), then press "
                             "'Use a drive letter' and enter its letter.\n\nLUKS (Linux): unlock it with "
                             "cryptsetup, then choose /dev/mapper/NAME as an image file.")
        elif code == 3:
            self.phase.configure(text="No readable file system found.")
            if self.source_kind != "ios" and self.mb.askyesno("Meetchi", "No readable file system was found on this drive.\n\n"
                                "Run a deep scan? It finds photos, videos and documents by their content, "
                                "but without their original names."):
                self.queue = [("Deep scan", ["carve", self.work, os.path.join(dest, "Carved")],
                               is_device(self.work))]
                self.next_step()
        elif code in (4, 126, 127):
            self.phase.configure(text="Administrator permission is needed to read this drive.")
            if IS_WIN:
                self.say("Close this program, right click it and choose 'Run as administrator'.")
        elif code:
            self.phase.configure(text="Something went wrong (code %s). See the messages below." % code)
        elif "--list-only" in args:
            self.bar.configure(value=100)
            self.phase.configure(text="Scan finished. Choose the files to recover.")
            Results(self, read_reports(dest))
        else:
            self.bar.configure(value=100)
            self.phase.configure(text="Finished. Your files are in %s" % dest)
            self.open_btn.configure(state="normal")
            self.say("Finished. Check the report CSV files in the results folder for each file's condition.")

    def stop(self):
        if self.job:
            self.queue = []
            self.job.stop()
            self.phase.configure(text="Stopping...")

    def open_results(self):
        open_in_file_manager(self.dest.get().strip())


class Results:
    """Window listing everything the scan found, to pick what to recover."""
    MAX_SHOWN = 20000

    def __init__(self, app, rows):
        tk, ttk = app.tk, app.ttk
        self.app, self.rows = app, rows
        w = self.win = tk.Toplevel(app.root)
        w.title("Files found: %d" % len(rows))
        w.geometry("980x620")
        top = ttk.Frame(w, padding=8)
        top.pack(fill="x")
        ttk.Label(top, text="Search:").pack(side="left")
        self.q = tk.StringVar()
        ent = ttk.Entry(top, textvariable=self.q, width=30)
        ent.pack(side="left", padx=4)
        self.show = tk.StringVar(value="all")
        for val, text in (("all", "All"), ("existing", "Existing"), ("deleted", "Deleted"), ("good", "Good only")):
            ttk.Radiobutton(top, text=text, value=val, variable=self.show, command=self.fill).pack(side="left", padx=3)
        self.q.trace_add("write", lambda *a: self.fill())
        frame = ttk.Frame(w, padding=(8, 0))
        frame.pack(fill="both", expand=True)
        self.tree = ttk.Treeview(frame, columns=("size", "modified", "cond"), selectmode="extended")
        self.tree.heading("#0", text="File")
        self.tree.heading("size", text="Size")
        self.tree.heading("modified", text="Modified")
        self.tree.heading("cond", text="Condition")
        self.tree.column("#0", width=520)
        self.tree.column("size", width=90, anchor="e", stretch=False)
        self.tree.column("modified", width=130, stretch=False)
        self.tree.column("cond", width=210)
        self.tree.tag_configure("bad", foreground="#a33")
        sb = ttk.Scrollbar(frame, command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.count())
        bot = ttk.Frame(w, padding=8)
        bot.pack(fill="x")
        ttk.Button(bot, text="Select all shown", command=self.select_all).pack(side="left")
        ttk.Button(bot, text="Clear selection",
                   command=lambda: self.tree.selection_remove(*self.tree.selection())).pack(side="left", padx=6)
        self.sel_label = ttk.Label(bot, text="")
        self.sel_label.pack(side="left", padx=10)
        ttk.Button(bot, text="Recover selected", style="Big.TButton", command=self.recover).pack(side="right")
        self.fill()

    def fill(self):
        self.tree.delete(*self.tree.get_children())
        q = self.q.get().lower().strip()
        mode = self.show.get()
        self.items = {}
        shown = 0
        for i, (key, path, size, mod, cond, ok) in enumerate(self.rows):
            if not ok:
                continue
            if q and q not in path.lower():
                continue
            deleted = path.startswith("Deleted/")
            if (mode == "existing" and deleted) or (mode == "deleted" and not deleted) or \
                    (mode == "good" and cond != "good"):
                continue
            iid = self.tree.insert("", "end", text=path, values=(human(size), mod, cond),
                                   tags=() if cond == "good" else ("bad",))
            self.items[iid] = i
            shown += 1
            if shown >= self.MAX_SHOWN:
                break
        self.win.title("Files found: %d   (showing %d%s)" % (
            len(self.rows), shown, ", narrow with the search box" if shown >= self.MAX_SHOWN else ""))
        self.count()

    def select_all(self):
        self.tree.selection_set(self.tree.get_children())
        self.count()

    def count(self):
        sel = self.tree.selection()
        size = sum(self.rows[self.items[i]][2] for i in sel)
        self.sel_label.configure(text="%d files selected (%s)" % (len(sel), human(size)))

    def recover(self):
        sel = self.tree.selection()
        if not sel:
            self.app.mb.showinfo("Meetchi", "Select the files to recover first.", parent=self.win)
            return
        keys = [self.rows[self.items[i]][0] for i in sel]
        self.win.destroy()
        self.app.run_selected(keys)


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
        if k in ("--status", "--stop-file", "--log", "--owner") and i + 1 < len(argv):
            v = argv[i + 1]
            if k == "--status":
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

    p = sp.add_parser("image", help="clone a failing drive to an image file (resumable)")
    p.add_argument("source", help="drive, e.g. \\\\.\\PhysicalDrive2 or /dev/sdb")
    p.add_argument("dest", help="image file to write (on a different, healthy drive)")
    p.add_argument("--map", help="map file (default: DEST.map)")
    p.add_argument("--retries", type=int, default=2, help="extra attempts on bad sectors (default 2)")
    p.add_argument("--sector", type=int, default=0, help="sector size (default: detect, else 512)")
    p.add_argument("--block-kib", type=int, default=1024, help="read size in KiB for the first pass (default 1024)")
    p.set_defaults(fn=cmd_image)

    p = sp.add_parser("scan", help="show partitions and file systems")
    p.add_argument("image")
    p.add_argument("--map")
    p.add_argument("--deep", action="store_true", help="search the whole image for lost NTFS volumes")
    p.set_defaults(fn=cmd_scan)

    p = sp.add_parser("recover", help="rebuild files with names: NTFS (incl. deleted), ext4, WD My Cloud Home")
    p.add_argument("image")
    p.add_argument("outdir")
    p.add_argument("--map")
    p.add_argument("--offset", type=int, help="volume start in bytes (from 'scan --deep')")
    p.add_argument("--boot-at", type=int, help="use the boot sector at this byte offset")
    p.add_argument("--deleted-only", action="store_true")
    p.add_argument("--existing-only", action="store_true")
    p.add_argument("--ext", help="only these types, e.g. jpg,docx or groups: photos,videos,music,documents,archives,email")
    p.add_argument("--contains", help="only paths containing this text, e.g. Users/Imran/Pictures")
    p.add_argument("--min-size", type=int, default=0, help="skip files smaller than this many bytes")
    p.add_argument("--include-system", action="store_true", help="also recover $Extend and System Volume Information")
    p.add_argument("--list-only", action="store_true", help="only write the report, copy nothing")
    p.add_argument("--resume", action="store_true",
                   help="skip files already recovered by an earlier run (same name and size)")
    p.add_argument("--select", help="text file listing report paths to recover (one per line)")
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
    p.set_defaults(fn=cmd_carve)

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
    write_status(finished=True, code=code)
    sys.exit(code)


if __name__ == "__main__":
    main()
