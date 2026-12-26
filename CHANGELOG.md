# Changelog

## 3.1.1

* **Windows download without a zip:** each release now includes `Meetchi.exe` as its own file. The zip is still there.
* **Fixed the `recover` filters:**
  * `--after`, `--before`, `--max-size` and `--exclude` now work on every type of drive. Before, they were ignored on anything except NTFS.
  * `--min-size` now also works on ext4 and My Cloud Home drives.
  * `--exclude` now matches folder names, so `--exclude node_modules` skips everything in that folder.
  * `--before 2025-06-15` now includes files from that day.
  * When a date filter is used, files with no known date are left out.
* **README:** direct download links for Windows, macOS and Linux.

## 3.1

* **Install with pip:** each release now includes a Python package (wheel and source), which adds a `meetchi` command. Install it with the `full` option to include fast encryption, Zstandard, LZ4 and picture previews.
* **Docker image** for using Meetchi from a terminal. A GitHub workflow builds it for each release.

## 3.0

* **Check recovered files:** `meetchi verify OUTDIR` opens each file and reports whether it is valid, cut short or corrupt.
  * It checks JPEG, PNG, GIF, PDF, ZIP, Word, Excel, PowerPoint, OpenDocument, SQLite, WAV, AVI, WEBP, MP4, MOV and MP3 files. Other types are listed as unverified.
  * For JPEG, GIF, PDF and MP3 files it only looks at the start or end of the file, so damage in the middle can be missed.
  * The results go to `verify_report.csv`. Add `--json` for a JSON copy.
  * `--move-corrupt` moves broken files into a "_Corrupt or incomplete" folder. Nothing is deleted.
  * Add `--verify` to `recover` or `carve` to run the check at the end.
* **More filters for `recover`** on Windows (NTFS) drives: `--after` and `--before` for dates, `--max-size`, and `--exclude` for patterns such as `*.tmp`. Other file systems ignore these four options until 3.1.1.

## 2.7

* **For developers:** a `meetchi_pkg` package gives Python scripts access to Meetchi's functions. `meetchi.py` still works by itself.

## 2.6

* **Windows shadow copies:** `meetchi vss` lists the Volume Shadow Copies on the computer, or on one drive with `meetchi vss C:`.
* **Read only check:** on macOS and Linux, Meetchi now confirms that the drive was opened read only before it reads anything.

## 2.5

* **File list and checksums:** add `--json` to `recover`, `carve` or `report` to write `manifest.json`, which lists every recovered file with its size, date and condition. `--sha256` adds a SHA-256 checksum for each file and writes `SHA256SUMS.txt`.

## 2.4

* **Resume a deep scan:** `carve` saves its place every 30 seconds and when you press Ctrl+C. Run it again with `--resume` to carry on.

## 2.3

* **Parallel work:** the deep scan and the search for identical files now use several processor threads. `--workers` sets how many.

## 2.2

* **For developers:** added unit tests in `tests/unit_test.py`. Nothing changes in the app.

## 2.1

* **Rescue a failing My Cloud Home or ext4 drive:** `meetchi rescue` reads only the old file records, folders and files you need.
  * Everything it reads is kept in an image, so no part of the drive is read twice. You can stop and carry on later.
  * It copies photos first, then videos, then documents.
  * If the My Cloud Home index is lost, files keep their names where the old folders still give them. The rest are sorted by type and date.
* **Imaging:**
  * The first pass skips areas that read slowly and comes back to them at the end. `--slow` sets the limit in seconds.
  * `--sparse` leaves out blocks that are all zeros, so the image takes less space.
* **ext4 drives with a wiped main record** are now found from a backup copy of it.
* **Same drive guard:** the `image`, `recover`, `carve` and `rescue` commands refuse to save onto the drive being recovered.
* **Fixes:**
  * Recovering a drive with more than one volume no longer goes wrong after the first NTFS volume.
  * A file that fails partway through copying is removed, so no half written file is left behind.
  * Time left is shown correctly when it is over 24 hours.
  * Reports keep each file's date when a recovery is resumed.
* **Faster** reports and searches for identical files.

## 2.0

* **ZFS pools (TrueNAS, FreeNAS, Proxmox, Ubuntu on ZFS):** select all of the pool's drives together and Meetchi reads the pool itself, without the NAS.
  * Single disks, mirrors, RAID-Z1, RAID-Z2 and RAID-Z3, and pools striped over several groups. A mirror works from one disk; RAID-Z works with one disk missing, rebuilt from parity.
  * Every file system in the pool, in the same folders as on the NAS, with names, dates and every ZFS compression type (LZ4, Zstandard, gzip, LZJB, ZLE).
  * Files that are only in a snapshot go to the Snapshots folder.
  * Deleted files: ZFS never overwrites in place, so the pool's recent transactions still describe files deleted shortly before. Meetchi checks each one against ZFS's own checksums and reports whether it has been overwritten since.
  * The TrueNAS boot pool is skipped.
* **LVM thin volumes:** thin pools and the thin volumes and thin snapshots in them now open like any other volume (Proxmox and many Linux servers use them).
* **LZFSE compressed Mac files** are now decoded, so every Apple-compressed file comes back whole. Checked on real compressed files made by macOS.
* **Panasonic RW2 photos** are now found by the deep scan, named from their date and camera.
* **Repair a video:** ProRes (from iPhones, Blackmagic and other pro cameras) and AV1 videos can now be repaired, as well as H.264 and H.265.
* The apps include the `lz4` package, so ZFS pools read faster.

## 1.14

* **Hindi (हिन्दी), Urdu (اردو) and Arabic (العربية)**, alongside English and Tamil. Pick one from the Language menu. Every phrase in the window is translated.
* **Right to left:** in Urdu and Arabic the window is a mirror image. The logo and headings are on the right, the steps run right to left, "Next" is at the bottom left, and the folder list sits on the right of the file list.
  * Lines that mix in English words, sizes or paths (iPhone, SSD, 29.0 MB) still read in the right order.
* **Fonts:** Meetchi picks a font with each language's letters: Nirmala UI or Kohinoor Devanagari for Hindi, Segoe UI or Geeza Pro for Urdu and Arabic.
  * Checked with screenshots on GitHub's Windows and macOS machines.
  * On Linux, the Tk toolkit draws these scripts poorly, as it does Tamil, and Meetchi says so when one is chosen.
* **More precise translation matching:** a specific phrase such as "All folders (30)" now wins over a general pattern such as "Photos (30)".
* The translations were made without native speakers. Corrections are welcome: `meetchi lang-template` writes every phrase to translate.

## 1.13

* **Photos as thumbnails:** on the "Choose files" step, "Photos as thumbnails…" shows the photos in the list as pictures, 30 at a time. Click one to tick or untick it. It follows the current filters and search.
* **Copies:**
  * On the "Choose files" step, "Hide likely copies" hides files with the same name and size as one shown elsewhere. Meetchi keeps the best one: an existing file rather than a deleted one, and an undamaged one first.
  * After recovering, Meetchi checks for files that are exact copies of each other, by their content. It offers to move the copies into a "Copies of other files" folder, keeping the copy outside the Deleted, Carved and Snapshots folders. Nothing is deleted.
  * From a terminal: `meetchi duplicates OUTDIR [--move]`.
* **Report:** every recovery now ends with "Meetchi report.html" in the results folder, opened from the finish screen. It shows the totals by kind and lists every file with its size, date and condition, linked to the file. You can search it, sort it, and show only the files that may be damaged.
  * From a terminal: `meetchi report OUTDIR`.
* **`meetchi version`** shows the version and which optional parts are included. The app builds print it, so every release confirms that it includes fast encryption, Zstandard and picture previews on Windows, macOS and Linux.

## 1.12

* **Encrypted iPhone and iPad backups:** Meetchi now opens backups protected with a password ("Encrypt local backup" in iTunes or Finder). The window asks for the password, and you can try again if it's wrong. From a terminal, Meetchi asks, or use `--password`.
  * It's the backup password, not the phone's passcode. Checking it takes a few seconds, because Apple makes guessing slow on purpose.
  * Works with backups from iOS 10.2 onwards.
* **BitLocker:** Meetchi now unlocks BitLocker drives itself, with the 48-digit recovery key or the BitLocker password, then recovers from them as usual, deleted files included.
  * The window asks for the key. From a terminal, Meetchi asks, or use `--recovery-key`.
  * A drive with BitLocker suspended opens without any key.
  * Works with drives encrypted by Windows 7 to 11: XTS-AES 128/256 and AES-CBC 128/256, plus the AES-CBC "diffuser" mode of Windows Vista and 7.
* **Passwords and keys stay private:** they are kept in memory only, never saved. When the window hands one to its background worker, it goes through a private one-time file that the worker deletes immediately.
* **Faster encryption in the apps:** they now include the `cryptography` package for fast AES. The script works without it using its own (slower) AES, and says so.
* **Tests:**
  * BitLocker disks in all four Windows 10/11 modes are made on GitHub's Windows machines (`BitLocker test disks` workflow). All 61 files come back exact from each, with both the recovery key and the password.
  * An encrypted iPhone backup made with an independent AES library also checks out with the separate `iphone_backup_decrypt` tool.
  * The pure Python AES matches the reference library in 320 checks.

## 1.11

* **Video repair:** fixes MP4 and MOV videos that won't play because their index is missing. This happens when a recording is cut off by a flat battery or a full card, or when the deep scan finds a video whose index was elsewhere on the drive.
  * Click "Repair a video…" and choose the broken video, then a video that plays from the same phone or camera. Meetchi copies the good video's layout and rebuilds the index from the frames it finds. The original is left untouched.
  * Works with H.264 and H.265 video, AAC sound (stereo or mono, learned from the reference video) and PCM sound. Large files are read in place rather than loaded into memory.
  * From a terminal: `meetchi repair-video BROKEN REFERENCE OUT`.
* **The deep scan keeps videos without an index**, in `Carved/Videos/Need repair`, instead of skipping them. It also keeps searching inside them, so it doesn't jump over the files after them.
* **Camera RAW photos in the deep scan:** Canon CR2, Nikon NEF, Sony ARW, Adobe DNG, Olympus ORF, Pentax PEF, Samsung SRW, Fujifilm RAF and plain TIFF. Each file's length comes from its own layout. Like CR3 photos (whose dates are also new here), they're named by date taken and camera.
* **Tests:**
  * `tests/video_repair_test.sh` cuts H.264, H.265, B-frame, mono and PCM videos off mid-recording and repairs them. Every rebuilt frame was where the original had it.
  * Real sample photos from Canon, Nikon, Fujifilm and Adobe DNG were found and named correctly.

## 1.10

* **Lost partition search:** reads the whole drive looking for any file system that no partition table points to any more. It finds partitions that were deleted, a partition table that was wiped, and the old file system of a drive that was quick-formatted. It knows every type Meetchi reads: NTFS, FAT, exFAT, ext2/3/4, APFS, HFS+, Btrfs, XFS, and RAID and LVM members.
  * It works out where each file system starts from whatever copy of its header survives. That includes NTFS and FAT backup boot sectors, ext4's spare superblocks, Btrfs's mirror superblocks, XFS's per-group headers, and APFS's checkpoint copies.
  * In the window: Options → More options → "Search the whole drive for deleted partitions and for what was on it before it was reformatted". From a terminal: `recover --search-lost`, or `scan --deep` to only list them.
  * It runs on its own when a drive has no readable partition at all. Before, that only looked for NTFS.
* **ext4 with a damaged or overwritten superblock** is read from a backup copy.
* **Tests:**
  * A drive with no partition table holding eight file systems (NTFS, FAT32, exFAT, ext4, Btrfs, XFS, HFS+ and APFS) at odd offsets: all 2,211 files were recovered exactly.
  * An ext4 drive quick-formatted as NTFS: all 434 original files came back.

## 1.9

* **NAS drives:** Synology, UGREEN, QNAP, Netgear ReadyNAS and Linux servers.
  * **Several disks at once:** select all of a NAS's drives together in the window (hold Ctrl or Cmd), or choose several disk images. From a terminal, add each extra disk with `--also`.
  * **RAID:** Meetchi rebuilds Linux software RAID arrays itself: RAID 0, 1, 5, 6, 10 and linear, with metadata 0.90, 1.0, 1.1 or 1.2. One missing disk is fine for RAID 1, 5, 6 and 10. For RAID 5 and 6, the missing disk's data is rebuilt from parity. A single disk from a RAID 1 or a one-disk NAS works on its own.
  * **LVM:** linear and striped volumes, including Synology Hybrid RAID (SHR), which combines RAID and LVM. The small RAID 1 holding the NAS's own operating system is skipped.
* **Btrfs** (Synology and UGREEN's default): names, folders and dates.
  * Each shared folder (subvolume) is recovered in its own place. Files that exist only in snapshots go into a `Snapshots` folder.
  * Deleted files are found in the older copies of the index that Btrfs keeps, with a warning when their space has been reused. The "read every block" option finds more.
  * zlib, LZO and Zstandard compressed files are decompressed. Btrfs's own RAID 1 works from one disk.
* **XFS:** names, folders and dates, for both the current format and the older one. XFS keeps no record of deleted files, so those need the deep scan.
* **Tests:** a GitHub workflow builds NAS disks with the real Linux tools (mdadm, LVM, Btrfs, XFS) and checks every file byte for byte. The disks include:
  * a three-disk Synology-style SHR with shared folders, a snapshot, compression and deleted files, recovered both whole and with a disk missing
  * RAID 1 from one disk, RAID 0 with XFS and 2,600 files, RAID 10 and RAID 6 each with a disk missing, striped LVM, Btrfs RAID 1 from one disk, and md linear

## 1.8

* **Mac drives (APFS):** existing files come back with their names, folders and dates. This covers macOS 10.13 and later, external Mac drives and Time Machine disks from macOS 11 on.
  * **Deleted files** are found in the older copies of the drive's index that APFS keeps, and in snapshots, which go into a `Snapshots` folder.
  * **Damaged drives:** if the drive's index is damaged, Meetchi rebuilds names and folders from whatever pieces of it are left. The new option "read every block" (`recover --thorough`) also searches the whole drive this way for more deleted files.
  * **FileVault** encrypted volumes are recognised and explained. Meetchi can't open them.
* **Mac drives (HFS+):** existing files, plus deleted files found in the volume's journal, with a warning when a deleted file's space has been reused. This covers Macs before 2017, older Time Machine disks (including their shared folders) and old external drives. Hard links and files in many pieces are handled. If the main volume header is damaged, Meetchi uses the backup copy.
* **Apple file compression** (zlib and LZVN) is decompressed on both. LZFSE compressed files are listed but not yet decoded. Apple mostly uses that for system files.
* **Tests:** real APFS and HFS+ test disks are made on GitHub's Mac machines with 3,000 files, a file split into 52 pieces, hard links, compressed files, deleted files and an encrypted volume. Every surviving file is checked byte for byte, including after the APFS index was wiped.

## 1.7

* **Live progress:** the scan screen shows what has been found so far, for example "3,204 photos · 812 documents · 512 videos". Time remaining is now based on recent speed, so it reacts to slow patches and bad areas instead of averaging over the whole job.
* **New look, with dark mode:**
  * a Meetchi-themed design in the brand teal, the same on Windows, macOS and Linux
  * an Appearance menu: Automatic (follows the system setting), Light or Dark
  * on Windows the title bar turns dark too
* **Tamil (தமிழ்):** the window is fully translated, with a Language menu.
  * Checked on Windows and macOS with screenshots taken on GitHub's machines.
  * On Linux, the Tk toolkit draws some Tamil vowel signs in the wrong order. Meetchi warns about this when Tamil is chosen there.
* **More languages:** `meetchi lang-template es.json` writes every phrase to translate. Save the finished file as `<code>.json` in Meetchi's `languages` settings folder and it appears in the menu.
* **Drive health check:** "Check drive health" reads the drive's built-in diagnostics (SMART, through smartctl, or Windows' own reliability counters) and explains them in plain words: pending or uncorrectable sectors, reallocated sectors, cable errors, SSD wear, temperature and hours in use. If the drive is failing, Meetchi switches to "copy the drive first" automatically. From a terminal: `meetchi health DEVICE`.
* **Fixes:** hidden partitions with no drive letter no longer show stray ":" entries in the Windows drive list, and text on macOS is a comfortable size.

## 1.6

A new window that takes you through recovery one step at a time.

* **Steps:** Drive → Options → Scan → Choose files → Done, with Back and Next buttons and plain-language explanations. Rarely needed options are under "Advanced".
* **Drive list:** drives show their name, the volumes on them (for example `E: My Passport (exFAT)`), size, used space, type (USB HDD, NVMe SSD) and health. Your system drive is marked. Drives the computer can't read, such as NAS, Mac or Linux drives, say so.
* **Saving to the wrong drive is blocked:** Meetchi refuses a save folder, or a drive copy, on the drive being recovered.
* **Results browser:**
  * a folder tree
  * tabs for Photos, Videos, Documents, Music and more, each with counts
  * search, and filters for "still there", "deleted" and "hide damaged"
  * sortable columns and tick boxes
  * a preview pane: photos are shown, text files show their first lines, and any file can be opened in its usual app before you recover it
* **Finish screen:** totals, a breakdown by type, and a list of files that may be damaged, with buttons to open the folder or start again.
* **Long jobs:**
  * the computer is kept awake during recovery
  * a notification appears when the job finishes
  * an unfinished job is offered again next time Meetchi opens
  * Stop can be followed by Continue
* **Sharp text on high-resolution Windows screens.**
* The apps now include Pillow, so JPEG and other photo previews work.

## 1.5

* iPhone and iPad backups: Meetchi can now get photos, videos, WhatsApp media, message attachments, voice memos and app documents out of a backup made by iTunes or Finder.
  * A backup stores every file under a 40-character code. Meetchi rebuilds the real names and dates from the backup's `Manifest.db`, into folders such as `Photos and videos`, `WhatsApp`, `Messages attachments` and `Voice memos`.
  * It finds backups in the usual places on Windows and macOS, or in any folder you choose, including one recovered from a failed drive.
  * System and cache files are skipped. Encrypted backups are detected, with an explanation of what to do.
  * In the window, use the new "iPhone/iPad backup" button. The preview, file types and choosing files work here as for drives. From a terminal: `meetchi ios-backup [folder] OUTDIR`.
* SanDisk ibi: the drive from an ibi photo box is now recognised alongside the WD My Cloud Home. Files kept in the newer `userStorage` folder are matched back to their database entries. Anything left over is saved as it is.

## 1.4

* The deep scan now names and sorts the files it finds, using the details stored inside each file. Before, it gave them numbered names like `jpg_0000002CE400.jpg`.
  * Photos are named by the date taken and camera, and filed by year and month, e.g. `Photos/2024/2024-07/2024-07-03 10.59.12 Canon EOS 80D.jpg`.
  * Videos are named by the date recorded.
  * Music is named by artist and title, e.g. `Music/Ilaiyaraaja/Ilaiyaraaja - Raja Raja Chozhan.mp3`.
  * Word, Excel, PowerPoint, OpenDocument and PDF files are named by their title and author. Non-English titles such as Tamil are supported.
  * Files with no details inside keep a numbered name in an `Undated` or file type folder. Files with the same name get `(2)`, `(3)` and so on.
  * The carve report gains a "Named from" column. `--plain-names` keeps the old numbered names.
* Fix: two PDFs stored one after another on the disk are no longer merged into one file.

## 1.3

* New name, Meetchi (மீட்சி), with a logo and app icons.
* BitLocker and LUKS detection, with instructions. Recovery from a drive letter on Windows, for an unlocked BitLocker drive.
* The Windows drive list shows SSD or HDD and marks the system drive. A note explains TRIM on SSDs.

## 1.2

* A window for Windows, macOS and Linux, with apps built by GitHub Actions.

## 1.1

* FAT12/16/32 and exFAT recovery, including deleted files and folders.
* A text-only guided mode. Lost NTFS volumes are found automatically. Sector size detection. File type groups.

## 1.0

* Drive cloning with bad sector handling, NTFS and ext4 recovery, WD My Cloud Home rebuild, deep scan.
