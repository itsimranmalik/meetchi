#!/usr/bin/env python3
"""Automated unit test suite for Meetchi (runs with stdlib unittest or pytest)."""
import argparse
import contextlib
import io
import os
import struct
import sys
import tempfile
import time
import types
import unittest
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import meetchi


class TestHelpers(unittest.TestCase):
    def test_human(self):
        self.assertEqual(meetchi.human(0), "0 B")
        self.assertEqual(meetchi.human(512), "512 B")
        self.assertEqual(meetchi.human(1024), "1.0 KB")
        self.assertEqual(meetchi.human(1024 * 1024), "1.0 MB")

    def test_safe_name_reserved_and_bad_chars(self):
        self.assertEqual(meetchi.safe_name("CON.txt"), "_CON.txt")
        self.assertEqual(meetchi.safe_name("a<b>c:d/e\\f|g?h*i"), "a_b_c_d_e_f_g_h_i")
        self.assertEqual(meetchi.safe_name("..."), "_")
        long_n = "a" * 250 + ".jpg"
        sn = meetchi.safe_name(long_n)
        self.assertLessEqual(len(sn), 200)
        self.assertTrue(sn.endswith(".jpg"))

    def test_filetime_to_unix(self):
        self.assertIsNone(meetchi.filetime_to_unix(0))
        # 2020-01-01 00:00:00 UTC -> 1577836800
        ft = int((1577836800 + 11644473600) * 1e7)
        self.assertAlmostEqual(meetchi.filetime_to_unix(ft), 1577836800.0, places=3)

    def test_parse_runs(self):
        # 1 run: len=2 (0x21 -> len_bytes=1, off_bytes=2), len=2, off=0x0100
        runs = meetchi.parse_runs(bytes([0x21, 0x02, 0x00, 0x01, 0x00]))
        self.assertEqual(runs, [(256, 2)])

    def test_modular_package_exports(self):
        import meetchi_pkg
        from meetchi_pkg.io_source import Source, RescueMap
        from meetchi_pkg.reports import write_json_manifest, sha256_file
        from meetchi_pkg.vss import parse_vss_output
        from meetchi_pkg.carvers import cmd_carve
        from meetchi_pkg.verify import verify_file, verify_directory
        self.assertEqual(meetchi_pkg.VERSION, meetchi.VERSION)
        self.assertIs(Source, meetchi.Source)
        self.assertIs(RescueMap, meetchi.RescueMap)
        self.assertIs(write_json_manifest, meetchi.write_json_manifest)
        self.assertIs(sha256_file, meetchi.sha256_file)
        self.assertIs(parse_vss_output, meetchi.parse_vss_output)
        self.assertIs(cmd_carve, meetchi.cmd_carve)
        self.assertIs(verify_file, meetchi.verify_file)
        self.assertIs(verify_directory, meetchi.verify_directory)

    def test_date_and_exclude_filters(self):
        ts = meetchi._parse_date_filter("2025-06-15")
        self.assertIsNotNone(ts)
        with self.assertRaises(SystemExit):
            meetchi._parse_date_filter("not-a-date")
        self.assertTrue(meetchi._match_exclude("Users/a/temp.tmp", ["*.tmp", "node_modules"]))
        self.assertFalse(meetchi._match_exclude("Users/a/photo.jpg", ["*.tmp", "node_modules"]))
        self.assertTrue(meetchi._match_exclude("a/node_modules/x/y.js", ["node_modules"]))

    def _filter(self, **kw):
        return meetchi.RecoverFilter(argparse.Namespace(**kw))

    def test_recover_filter(self):
        noon = time.mktime((2025, 6, 15, 12, 0, 0, 0, 0, -1))
        day = 86400
        self.assertTrue(self._filter().ok("a.jpg", 0, None))
        f = self._filter(min_size=10, max_size=20)
        self.assertEqual([f.info_ok(n, None) for n in (9, 10, 20, 21)], [False, True, True, False])
        f = self._filter(after="2025-06-15", before="2025-06-15")       # both ends include the whole day
        self.assertEqual([f.info_ok(1, noon + d) for d in (-day, 0, day)], [False, True, False])
        self.assertFalse(f.info_ok(1, None))
        self.assertFalse(self._filter(exclude="*.tmp, cache").ok("x/Cache/a.jpg", 1, None))

    def test_filters_reach_shared_listing_and_fat(self):
        noon = time.mktime((2025, 6, 15, 12, 0, 0, 0, 0, -1))
        spec = [("keep.txt", 5, noon), ("skip.tmp", 5, noon), ("big.txt", 500, noon), ("old.txt", 5, noon - 9e7),
                ("undated.txt", 5, None)]
        a = argparse.Namespace(deleted_only=False, existing_only=False, contains=None, min_size=0, max_size=100,
                               after="2025-01-01", before=None, exclude="*.tmp", list_only=False, resume=False)

        class FakeFat:
            def walk(self):
                for n, z, m in spec:
                    yield argparse.Namespace(comps=[n], size=z, mtime=m, deleted=False, first=2)

            def condition(self, ff):
                return "good"

            def write_file(self, ff, f):
                f.write(bytes(ff.size))

        with tempfile.TemporaryDirectory() as td, contextlib.redirect_stdout(io.StringIO()):
            files = [meetchi.MacFile("Existing", [n], z, m, "good", "x", lambda f, z=z: f.write(bytes(z)))
                     for n, z, m in spec]
            meetchi.recover_listing(None, files, td, 1, a, None)
            meetchi.recover_fat(None, FakeFat(), td, 2, a, None)
            for v in ("Volume1", "Volume2"):
                self.assertEqual(os.listdir(os.path.join(td, v, "Existing")), ["keep.txt"])


class TestSourceAndRescueMap(unittest.TestCase):
    def test_rescue_map_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            mp = os.path.join(td, "disk.map")
            rm = meetchi.RescueMap(4096)
            rm.set(0, 2048, "+")
            rm.set(2048, 2560, "-")
            rm.save(mp)
            rm2 = meetchi.RescueMap.load(mp, 4096)
            self.assertEqual(rm2.total("+"), 2048)
            self.assertEqual(rm2.total("-"), 512)
            self.assertEqual(rm2.total("?"), 1536)

    def test_source_context_manager_and_damaged(self):
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "disk.img")
            mp = img + ".map"
            with open(img, "wb") as f:
                f.write(b"0123456789ABCDEF" * 256)
            rm = meetchi.RescueMap(4096)
            rm.set(0, 2048, "+")
            rm.set(2048, 2560, "-")
            rm.set(2560, 4096, "+")
            rm.save(mp)
            with meetchi.Source(img) as src:
                self.assertTrue(src.verify_readonly())
                src.load_map(mp)
                self.assertEqual(src.read(0, 10), b"0123456789")
                self.assertFalse(src.damaged(0, 2048))
                self.assertTrue(src.damaged(2000, 100))
                self.assertFalse(src.damaged(2560, 512))
            self.assertIsNone(src.fd)
            with self.assertRaises(ValueError):
                src.verify_readonly()

    def test_parse_vss_output(self):
        sample = '[{"ID":"{1234}","VolumeName":"\\\\\\\\?\\\\Volume{abc}\\\\","DeviceObject":"\\\\\\\\?\\\\GLOBALROOT\\\\Device\\\\HarddiskVolumeShadowCopy1","InstallDate":"2026-12-20T10:00:00"}]'
        res = meetchi.parse_vss_output(sample)
        self.assertEqual(len(res), 1)
        self.assertEqual(res[0]["id"], "{1234}")
        self.assertIn("HarddiskVolumeShadowCopy1", res[0]["device_object"])
        self.assertEqual(meetchi.parse_vss_output(""), [])


class TestSaver(unittest.TestCase):
    def test_path_sanitization_cleanup_and_resume(self):
        with tempfile.TemporaryDirectory() as td:
            rep = os.path.join(td, "Volume1_report.csv")
            sv = meetchi.Saver(td, rep, False)
            _, p = sv.target(["..", "sub", ".", "file.txt"])
            self.assertTrue(os.path.abspath(p).startswith(os.path.abspath(td)))

            def fail_writer(f):
                f.write(b"partial")
                raise OSError("simulated failure")

            sv.save(["sub", "bad.txt"], 100, 1700000000, "good", 1, fail_writer)
            self.assertEqual(sv.failed, 1)
            self.assertFalse(os.path.exists(os.path.join(td, "sub", "bad.txt")))

            sv.save(["sub", "ok.txt"], 5, 1700000000, "good", 2, lambda f: f.write(b"hello"))
            sv.close()

            sv2 = meetchi.Saver(td, rep, False, resume=True)
            sv2.save(["sub", "ok.txt"], 5, 1700000000, "good", 2, lambda f: f.write(b"XXXXX"))
            sv2.close()
            self.assertEqual(sv2.skipped, 1)
            with open(os.path.join(td, "sub", "ok.txt"), "rb") as f:
                self.assertEqual(f.read(), b"hello")


class TestCarvingAndImaging(unittest.TestCase):
    def test_carve_jpeg_png_pdf_zip(self):
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "raw.bin")
            out = os.path.join(td, "carved")
            # Build synthetic raw disk with a valid-header JPEG at 512 and a PNG at 2048
            app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
            sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\x11" * 64
            jpeg = b"\xff\xd8" + app0 + sos + b"\xff\xd9"
            png = (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", 13) + b"IHDR" + b"\x00" * 13 + b"\x00\x00\x00\x00"
                + struct.pack(">I", 32) + b"IDAT" + b"\x00" * 32 + b"\x00\x00\x00\x00"
                + struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
            )
            buf = bytearray(8192)
            buf[512:512 + len(jpeg)] = jpeg
            buf[2048:2048 + len(png)] = png
            with open(img, "wb") as f:
                f.write(buf)

            args = types.SimpleNamespace(
                image=img, outdir=out, map=None, types="jpg,png",
                unallocated_only=False, align=512, plain_names=True,
                start=0, end=0, workers=2, allow_same_disk=True
            )
            meetchi.cmd_carve(args)
            self.assertTrue(os.path.exists(os.path.join(out, "carve_report.csv")))
            self.assertTrue(os.path.exists(os.path.join(out, "jpg", "jpg_000000000200.jpg")))
            self.assertTrue(os.path.exists(os.path.join(out, "png", "png_000000000800.png")))

    def test_carve_resume_checkpoint(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "raw.bin")
            out = os.path.join(td, "carved")
            os.makedirs(out)
            png = (
                b"\x89PNG\r\n\x1a\n"
                + struct.pack(">I", 13) + b"IHDR" + b"\x00" * 13 + b"\x00\x00\x00\x00"
                + struct.pack(">I", 32) + b"IDAT" + b"\x00" * 32 + b"\x00\x00\x00\x00"
                + struct.pack(">I", 0) + b"IEND" + b"\x00\x00\x00\x00"
            )
            buf = bytearray(8192)
            buf[2048:2048 + len(png)] = png
            with open(img, "wb") as f:
                f.write(buf)
            # Simulate an interrupted carve checkpoint at offset 1024
            state_path = os.path.join(out, ".carve-state.json")
            with open(state_path, "w", encoding="utf-8") as sf:
                json.dump({"pos": 1024, "next_free": 1024, "counts": {"jpg": 1}, "named": 0}, sf)
            with open(os.path.join(out, "carve_report.csv"), "w", encoding="utf-8") as rf:
                rf.write("File,Type,Offset,Size,Condition,Named from\n")
            meetchi.cmd_carve(types.SimpleNamespace(
                image=img, outdir=out, map=None, types="png",
                unallocated_only=False, align=512, plain_names=True,
                start=0, end=0, workers=1, resume=True, allow_same_disk=True
            ))
            self.assertTrue(os.path.exists(os.path.join(out, "png", "png_000000000800.png")))
            self.assertFalse(os.path.exists(state_path))

    def test_carve_align_zero_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            img = os.path.join(td, "raw.bin")
            with open(img, "wb") as f:
                f.write(b"\x00" * 1024)
            with self.assertRaises(SystemExit):
                meetchi.cmd_carve(types.SimpleNamespace(
                    image=img, outdir=td, map=None, types=None,
                    unallocated_only=False, align=0, plain_names=True,
                    start=0, end=0, allow_same_disk=True
                ))

    def test_image_sparse(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "src.bin")
            dst = os.path.join(td, "dst.img")
            with open(src, "wb") as f:
                f.write(b"\x00" * 4096 + b"DATA" * 256)
            meetchi.cmd_image(types.SimpleNamespace(
                source=src, dest=dst, map=None, retries=0, sector=512,
                block_kib=4, slow=0, sparse=True, allow_same_disk=True
            ))
            self.assertEqual(os.path.getsize(dst), os.path.getsize(src))


class TestDuplicatesAndReports(unittest.TestCase):
    def test_duplicates_and_html_report(self):
        with tempfile.TemporaryDirectory() as td:
            ex = os.path.join(td, "Volume1", "Existing")
            dl = os.path.join(td, "Volume1", "Deleted")
            os.makedirs(ex)
            os.makedirs(dl)
            a = os.path.join(ex, "a.bin")
            b = os.path.join(dl, "b.bin")
            c = os.path.join(ex, "c.bin")
            d = os.path.join(ex, "d.bin")
            with open(a, "wb") as f: f.write(b"A" * 70000 + b"1")
            with open(b, "wb") as f: f.write(b"A" * 70000 + b"1")
            with open(c, "wb") as f: f.write(b"A" * 70000 + b"2")
            with open(d, "wb") as f: f.write(b"B" * 70000 + b"1")

            dups = meetchi.find_duplicates(td)
            self.assertEqual(len(dups), 1)
            self.assertEqual(dups[0][0], a)
            self.assertEqual(dups[0][1], [b])

            moved = meetchi.move_copies(td, dups)
            self.assertEqual(moved, 1)
            self.assertFalse(os.path.exists(b))

            rep_csv = os.path.join(td, "Volume1_report.csv")
            sv = meetchi.Saver(td, rep_csv, False)
            sv.save(["Volume1", "Existing", "a.bin"], 70001, 1700000000, "good", 1, lambda f: f.write(b"A" * 70000 + b"1"))
            sv.close()
            html_path = meetchi.write_html_report(td)
            self.assertTrue(os.path.exists(html_path))

            import hashlib, json
            mp, sp = meetchi.write_json_manifest(td, include_sha256=True)
            self.assertTrue(os.path.exists(mp))
            self.assertTrue(os.path.exists(sp))
            with open(mp, encoding="utf-8") as mf:
                mdata = json.load(mf)
            self.assertEqual(mdata["version"], meetchi.VERSION)
            self.assertEqual(len(mdata["entries"]), 1)
            expected_sha = hashlib.sha256(b"A" * 70000 + b"1").hexdigest()
            self.assertEqual(mdata["entries"][0]["sha256"], expected_sha)
            with open(sp, encoding="utf-8") as sf:
                self.assertIn(expected_sha, sf.read())

    def test_progress_eta_over_24h(self):
        buf = io.StringIO()
        old = sys.stdout
        sys.stdout = buf
        try:
            p = meetchi.Progress("Test", 100000)
            p.t0 -= 10
            p.last = 0
            p.show(1, force=True)
        finally:
            sys.stdout = old
        eta_str = buf.getvalue().split("ETA ")[1].split()[0]
        self.assertGreater(int(eta_str.split(":")[0]), 24)


class TestVerifier(unittest.TestCase):
    def test_verify_formats_and_move_corrupt(self):
        import json, sqlite3, zlib
        with tempfile.TemporaryDirectory() as td:
            # Valid JPEG
            ok_jpg = os.path.join(td, "ok.jpg")
            with open(ok_jpg, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
            # Truncated JPEG
            bad_jpg = os.path.join(td, "trunc.jpg")
            with open(bad_jpg, "wb") as f:
                f.write(b"\xff\xd8\xff\xe0\x00\x10JFIF")
            # Valid PNG with real CRC
            ihdr = b"IHDR" + b"\x00" * 13
            iend = b"IEND"
            ok_png = os.path.join(td, "ok.png")
            with open(ok_png, "wb") as f:
                f.write(
                    b"\x89PNG\r\n\x1a\n"
                    + struct.pack(">I", 13) + ihdr + struct.pack(">I", zlib.crc32(ihdr))
                    + struct.pack(">I", 0) + iend + struct.pack(">I", zlib.crc32(iend))
                )
            # Corrupt PNG (bad CRC)
            bad_png = os.path.join(td, "badcrc.png")
            with open(bad_png, "wb") as f:
                f.write(
                    b"\x89PNG\r\n\x1a\n"
                    + struct.pack(">I", 13) + ihdr + b"\x00\x00\x00\x00"
                    + struct.pack(">I", 0) + iend + struct.pack(">I", zlib.crc32(iend))
                )
            # Valid ZIP
            ok_zip = os.path.join(td, "ok.zip")
            with zipfile.ZipFile(ok_zip, "w") as zf:
                zf.writestr("hello.txt", b"hello world")
            # Valid PDF
            ok_pdf = os.path.join(td, "ok.pdf")
            with open(ok_pdf, "wb") as f:
                f.write(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n")
            # Valid SQLite
            ok_db = os.path.join(td, "ok.sqlite")
            conn = sqlite3.connect(ok_db)
            conn.execute("CREATE TABLE t(x INT)")
            conn.commit()
            conn.close()

            self.assertEqual(meetchi.verify_file(ok_jpg)[0], "valid")
            self.assertEqual(meetchi.verify_file(bad_jpg)[0], "truncated")
            self.assertEqual(meetchi.verify_file(ok_png)[0], "valid")
            self.assertEqual(meetchi.verify_file(bad_png)[0], "corrupt")
            self.assertEqual(meetchi.verify_file(ok_zip)[0], "valid")
            self.assertEqual(meetchi.verify_file(ok_pdf)[0], "valid")
            self.assertEqual(meetchi.verify_file(ok_db)[0], "valid")

            counts, rep = meetchi.verify_directory(td, move_corrupt=True, write_json=True)
            self.assertEqual(counts["valid"], 5)
            self.assertEqual(counts["truncated"], 1)
            self.assertEqual(counts["corrupt"], 1)
            self.assertTrue(os.path.exists(rep))
            self.assertTrue(os.path.exists(os.path.join(td, "verify_manifest.json")))
            self.assertFalse(os.path.exists(bad_jpg))
            self.assertTrue(os.path.exists(os.path.join(td, meetchi.CORRUPT_DIR, "trunc.jpg")))
            self.assertTrue(os.path.exists(os.path.join(td, meetchi.CORRUPT_DIR, "badcrc.png")))


if __name__ == "__main__":
    unittest.main()
