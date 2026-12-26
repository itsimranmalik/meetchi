<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/meetchi-logo-dark.svg">
    <img src="assets/meetchi-logo.svg" alt="Meetchi" width="440">
  </picture>
</p>

<p align="center"><b>Free data recovery for hard drives, SSDs, USB sticks and memory cards.</b><br>
Windows, macOS and Linux. Reads the damaged drive and never writes to it.</p>

<p align="center"><b>Download:</b>
<a href="https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-Windows.zip">Windows</a> ·
<a href="https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-macOS.zip">macOS</a> ·
<a href="https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-Linux.tar.gz">Linux</a><br>
<a href="#download-and-run">How to open it</a></p>

*Meetchi* (மீட்சி) is Tamil for recovery: getting back something that was lost.

## What it recovers

| Source | What you get back |
|---|---|
| Windows drives (NTFS) | Names, folders and dates, including deleted files. It reports whether each deleted file has been overwritten, and handles fragmented, sparse and compressed files. It finds lost partitions and works with a damaged boot sector or MFT. |
| USB sticks, SD cards, cameras (FAT12/16/32, exFAT) | Names, folders and dates, including deleted files and folders and long file names |
| Mac drives (APFS, HFS+) | Names, folders and dates, including deleted files that the drive's records still describe, files in APFS snapshots and Apple-compressed files (zlib, LZVN and LZFSE). Rebuilds names and folders even when the APFS index is damaged. |
| NAS drives (Synology, UGREEN, QNAP and others) | Select all of the NAS's drives together. Meetchi rebuilds the RAID set (RAID 0, 1, 5, 6, 10 or linear, with one disk missing where the RAID level allows) and any LVM volume (including Synology SHR and thin volumes), then recovers from the Btrfs, ext4 or XFS inside. On Btrfs this includes shared folders, snapshots, compressed files and deleted files. |
| ZFS pools (TrueNAS, FreeNAS, Proxmox, Ubuntu on ZFS) | Select all of the pool's drives together. Single disks, mirrors, RAID-Z1, RAID-Z2 and RAID-Z3 (with one disk missing) and striped pools. Every file system in the pool, with names, folders and dates, every compression type, files that are only in snapshots, and deleted files that the pool's recent transactions still describe. |
| Linux drives (ext2/3/4, Btrfs, XFS, ZFS) | All existing files with names and folders, plus deleted files on Btrfs and ZFS |
| iPhone and iPad backups (made by iTunes or Finder) | Photos, videos, WhatsApp media, message attachments, voice memos and app documents, with their real names and dates. A backup stores them under coded names, so Meetchi rebuilds them from its `Manifest.db`. |
| Anything else, or badly damaged drives | A deep scan finds JPEG, PNG, GIF, BMP, HEIC, camera RAW (CR2, CR3, NEF, ARW, DNG, ORF, PEF, SRW, RAF, RW2), MP4/MOV, AVI, WAV, MP3, PDF, DOCX/XLSX/PPTX, DOC/XLS/PPT, ZIP, 7z, SQLite and WEBP files by their content. It names and sorts them from the details inside each file, for example `Photos/2024/2024-07/2024-07-03 10.59.12 Canon EOS 80D.jpg`, `Music/Artist/Artist - Title.mp3`, or a document's own title. |
| Deleted partitions, wiped partition tables, reformatted drives | The lost partition search reads the whole drive for any file system Meetchi knows. It rebuilds it from whatever copy of its header survives, so a drive quick-formatted from one file system to another often still gives back its old files with names. |
| Videos that won't play | "Repair a video" rebuilds the missing index of an MP4 or MOV, for example a recording cut off by a flat battery, using a video that plays from the same phone or camera. H.264, H.265, ProRes and AV1, with AAC or PCM sound. |
| Encrypted drives and backups | BitLocker drives open with their 48-digit recovery key or password (or no key, if BitLocker is suspended). Encrypted iPhone backups open with the backup password. The window asks for them and never saves them. |
| Failing drives | Clones the drive to an image, reading good areas first and coming back for bad ones. Resumable, with a GNU ddrescue compatible map file. |

## iPhone and iPad backups

An iPhone backup on a computer is a folder of thousands of files with names like `3d0d7e5fb2ce288813306e4d4636395e047a3d28`. Meetchi turns it back into something you can browse:

```
Imran's iPhone 2026-12-01/
  Photos and videos/100APPLE/IMG_0001.HEIC
  WhatsApp/Message/Media/...
  Messages attachments/...
  Voice memos/...
  Apps/<app name>/...
```

* **In the window:** click **iPhone/iPad backup**. It shows where backups usually live and lets you choose the folder. Then use Preview to pick files, or Start to copy everything. The file type boxes (Photos, Videos and so on) work here too.
* **From a terminal:** `python meetchi.py ios-backup OUTDIR` finds backups in the usual places. Or name the folder: `python meetchi.py ios-backup "D:\Recovered\Backup" OUTDIR --ext photos`.
* **Where backups are kept:**
  * Windows: `%APPDATA%\Apple Computer\MobileSync\Backup`, or `%USERPROFILE%\Apple\MobileSync\Backup` for the Microsoft Store version of iTunes
  * macOS: `~/Library/Application Support/MobileSync/Backup` (Meetchi needs Full Disk Access to see it)
* **A backup on a failed drive:** recover the drive first, then point Meetchi at the backup folder inside the recovered files.
* **Encrypted backups:** these can't be read without the backup password. Turn off "Encrypt local backup" in iTunes or Finder (this needs the password), make a new backup, and use that.

## Which drives it works with

Meetchi reads the raw drive through the operating system, so the type of drive doesn't matter. It works with:

* hard drives (SATA, IDE or USB)
* SATA SSDs and NVMe SSDs
* USB sticks and SD, microSD and CF cards
* drives taken out of a NAS box or an external enclosure
* disk images, including `.img` files made with `ddrescue`

512-byte and 4K sector drives are both detected automatically.

What you can get back depends on the drive and what happened to it:

| Situation | Hard drive | SSD or NVMe | USB stick or memory card |
|---|---|---|---|
| Drive shows as RAW, asks to be formatted, or the partition is lost | ✓ | ✓ | ✓ |
| Damaged or failing drive (cloned first) | ✓ | ✓ while it still responds | ✓ |
| Deleted files | ✓ unless overwritten | Rarely, see TRIM below | ✓ usually |
| Formatted drive (quick format) | Often | Rarely | Often |
| BitLocker / LUKS encrypted | After unlocking, see below | After unlocking | After unlocking |

**TRIM on SSDs:** when you delete a file on an SSD, Windows, macOS and Linux tell the SSD which blocks are free (TRIM). The SSD then erases them, usually within seconds or minutes. After that, every recovery tool reads zeros there. This includes the expensive commercial ones. On an SSD:
* existing files on a damaged file system can still be recovered
* deleted files usually can't, unless TRIM was off, or the SSD was in a USB enclosure that doesn't pass TRIM through

**Encrypted drives:** many Windows 11 laptops encrypt their internal drive with BitLocker by default. Meetchi recognises BitLocker and explains what to do:
1. Unlock the drive in Windows with its password or recovery key.
2. Recover from its drive letter. In the window, use **Use a drive letter**. From a terminal, use `\\.\E:` as the source.

For Linux LUKS, unlock the drive with `cryptsetup open`, then use `/dev/mapper/NAME` as the source.

**Failing SSDs** often stop responding all at once, instead of slowing down gradually like hard drives. If an SSD is acting strangely, clone it first.

## Before you start

* If the drive clicks, grinds, beeps or does not spin, stop. Software cannot fix that.
* If Windows offers to format or initialise the drive, click Cancel.
* Save recovered files to a different drive from the one you are recovering.

## Download and run

Download the app for your system below. These links always give you the latest version, and older ones are on the [Releases page](https://github.com/itsimranmalik/meetchi/releases).
You don't need to install Python for these.

| System | File | How to open it |
|---|---|---|
| Windows 10/11 | [`Meetchi-Windows.zip`](https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-Windows.zip) | Unzip it and double-click `Meetchi.exe`. Allow the Administrator prompt. |
| macOS | [`Meetchi-macOS.zip`](https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-macOS.zip) | Unzip it, then right-click `Meetchi` and choose Open the first time. When you start a recovery from a drive, macOS asks for your password. |
| Linux | [`Meetchi-Linux.tar.gz`](https://github.com/itsimranmalik/meetchi/releases/latest/download/Meetchi-Linux.tar.gz) | Extract it and run `./meetchi`. A password prompt appears when it reads a drive. |

The apps are not code-signed yet:

* Windows SmartScreen may say "Windows protected your PC". Click "More info", then "Run anyway".
* macOS needs the right-click and Open step above.

**Or run it with Python (3.8 or newer)** on any system:

```
python meetchi.py
```

On Linux you may need `sudo apt install python3-tk` first. For JPEG photo previews in the window, run `pip install pillow`. The apps already include it. If the window can't open, for example over SSH, run `python meetchi.py wizard` for a text-only guided mode.

Meetchi takes you through recovery one step at a time: choose the drive, choose what you're looking for, scan, pick the files you want, done.

![Choosing a drive](docs/main-window.png)

The drive list shows each drive's name, the volumes on it, its size, type and health, and marks your system drive. Meetchi won't let you save recovered files onto the drive you're recovering.

After the scan you choose exactly what to save. You can browse folders, switch between Photos, Videos, Documents and Music, search, and hide damaged files. You can also preview a photo or open any file before recovering it:

![Choosing files](docs/results-window.png)

The last screen sums up what was recovered and lists any files that may be damaged:

![Done](docs/finish-window.png)

On the "Choose files" step you can see photos as thumbnails and hide likely copies. At the end, Meetchi writes a report page you can search, and offers to move aside files that were recovered more than once.

Meetchi keeps the computer awake during long jobs and lets you know when it has finished. If a job is stopped or the computer restarts, it offers to carry on next time.

### Languages, appearance and drive health

* **Languages:** English, Tamil (தமிழ்), Hindi (हिन्दी), Urdu (اردو) and Arabic (العربية) are built in. In Urdu and Arabic the window is laid out right to left. Choose from the Language menu at the top right. To add another language, run `python meetchi.py lang-template es.json`, fill in the translations, and save the file as `es.json` in the `languages` folder inside Meetchi's settings folder:
  * Windows: `%APPDATA%\Meetchi\languages`
  * macOS: `~/Library/Application Support/Meetchi/languages`
  * Linux: `~/.config/Meetchi/languages`

  Tamil, Hindi, Urdu and Arabic display correctly on Windows and macOS. On Linux, the Tk toolkit draws these scripts poorly (letters out of order or not joined). The Hindi, Urdu and Arabic translations haven't been checked by native speakers yet; corrections are welcome.
* **Appearance:** Automatic (follows your system), Light or Dark.
* **Check drive health:** select a drive and press this button before recovering. Meetchi reads the drive's own diagnostics and tells you in plain words whether it looks healthy, shows warning signs, or is failing. A failing drive is copied first.

  On Windows this works without anything extra. For drives in USB enclosures, and on macOS and Linux, installing [smartmontools](https://www.smartmontools.org/) gives the fullest results.

### How the window works

The window runs as your normal user. It only asks for administrator rights when it reads a whole drive:

* **Windows:** the standard permission prompt
* **macOS:** the system password dialog
* **Linux:** polkit, through `pkexec`

The recovery itself runs as a background process. You can stop it at any time and press Start again to carry on where it left off. Recovered files are given back to your user account, so you don't need administrator rights to open or delete them.

## Commands

The same tool works from a terminal. Run these as Administrator on Windows, or with `sudo` on Mac and Linux.

```
python meetchi.py disks                     list drives
python meetchi.py scan    SOURCE            show partitions (--deep finds lost NTFS volumes)
python meetchi.py recover SOURCE OUTDIR     recover with names
    --ext photos,videos,documents,music,archives,email   or   --ext jpg,pdf
    --deleted-only  --existing-only  --contains Pictures  --min-size N  --max-size N
    --after 2024-01-01  --before 2024-12-31  --exclude "*.tmp,node_modules"
    --list-only     write the report only
    --resume        skip files already recovered
python meetchi.py image   SOURCE drive.img  clone a failing drive (Ctrl+C and rerun to resume)
python meetchi.py carve   SOURCE OUTDIR     deep scan by file content
python meetchi.py wizard                    text-only guided mode
python meetchi.py gui                       open the window
python meetchi.py health  DEVICE            drive health in plain words
python meetchi.py recover DISK1 OUTDIR --also DISK2 --also DISK3    a NAS or RAID set
python meetchi.py recover DISK OUTDIR --search-lost   also look for deleted partitions and reformatted file systems
python meetchi.py repair-video BROKEN.mp4 GOOD.mp4 FIXED.mp4   rebuild a video that won't play
python meetchi.py recover DISK OUTDIR --recovery-key 123456-...  unlock a BitLocker drive (or leave it out to be asked)
python meetchi.py report OUTDIR              an HTML page summarising a recovery
python meetchi.py duplicates OUTDIR --move   move files recovered more than once into one folder
python meetchi.py lang-template FILE.json   phrases to translate for a new language
```

`SOURCE` can be a drive or an image file made with `image`:

* Windows: `\\.\PhysicalDrive2`
* Linux: `/dev/sdb`
* Mac: `/dev/rdisk3`

When you recover from an image, any file that touches a sector the drive could not read is flagged in the report.

## Output

* `Volume1/Existing/...` and `Volume1/Deleted/...`: the recovered files
* `Volume1_report.csv`: every file, its condition (`good`, `possibly overwritten NN%`, `has unreadable sectors`) and where it was saved
* `<device name> <date>/...`: files from an iPhone or iPad backup
* `Carved/...`: files found by the deep scan, sorted into Photos, Videos, Music, Documents and Other

## Logo

The logo files are in `assets/`. They are made by `assets/src/make_logo.py`, which converts all text to outlines, including the Tamil, so the logo looks the same on every system. It shows a drive platter with one recovered sector, inside a "bring it back" arrow.

To set the image shown when the repo link is shared, upload `assets/meetchi-social.png` under **Settings → General → Social preview**.

## Building the apps

The `Build apps` GitHub Actions workflow uses PyInstaller to build the Windows, macOS and Linux apps. You can run it from the Actions tab. Publishing a release on GitHub, for example tag `v1.5`, also builds them and attaches them to the release. The notes come from `CHANGELOG.md`.

## Tests

The `tests/` folder builds damaged disk images and checks the recovered files byte for byte. It covers:

* NTFS: deleted, fragmented, compressed and sparse files, a wiped partition table, boot sector and MFT record
* FAT12/16/32 and exFAT, including deleted files and folders
* ext3 and ext4 variants
* NAS disks made with the real Linux tools on GitHub's machines (`NAS test disks` workflow): a Synology-style SHR (RAID 5 + LVM + Btrfs with shared folders, a snapshot, compression and deleted files), also with a disk missing; RAID 0/1/6/10 and linear arrays, striped LVM, an LVM thin pool with ext4 and XFS thin volumes and a thin snapshot, Btrfs RAID 1 and XFS with 2,600 files
* ZFS pools made with OpenZFS on GitHub's machines (`ZFS test pools` workflow): a TrueNAS-style disk with file systems using LZ4, Zstandard, gzip, LZJB and ZLE compression, a snapshot and deleted files; a mirror read from one disk; RAID-Z1 with 2,600 files, also with a disk missing; RAID-Z2 with a disk missing; a striped pool
* APFS (normal and case sensitive) and HFS+ disks made on GitHub's macOS machines (`Mac test disks` workflow): 3,000 files, fragmented files, hard links, compressed files (zlib and LZFSE, small and large), deleted files, an encrypted volume and a wiped APFS index
* A simulated WD My Cloud Home disk
* Lost partitions: eight file systems on a drive with no partition table (`tests/lost_build.py`), and an ext4 drive quick-formatted as NTFS
* The window in English and Tamil, light and dark, plus screenshots taken on GitHub's Windows and macOS machines (`tests/ci_screens.py`, Window screenshots workflow). Under a virtual display: every step, filtering, sorting, previewing, ticking and recovering chosen files, the deep scan fallback, an iPhone backup, the save-folder guard and resuming an unfinished job
* Imaging with injected bad sectors and a resumed run
* An iPhone backup with coded file names, an encrypted backup, and a SanDisk ibi drive using `userStorage`
* Carving, and naming carved files from their dates, cameras, titles and tags, including real camera RAW samples
* Video repair (`tests/video_repair_test.sh`, needs ffmpeg with libx264, libx265, libsvtav1 and libaom): H.264, H.265, ProRes and AV1
* BitLocker disks in all four Windows 10/11 modes, made on GitHub's Windows machines (`BitLocker test disks` workflow, `tests/bitlocker_verify.py`)
* An encrypted iPhone backup (`tests/ios_encrypted_build.py`), also checked with the separate `iphone_backup_decrypt` tool

They need Linux with ntfs-3g, e2fsprogs, fuse2fs, dosfstools, mtools, exfatprogs, exfat-fuse, ffmpeg, Pillow, python-docx, openpyxl, reportlab and py7zr. They are scripts rather than a pytest suite, and they write their files under `/tmp`.

## Limits

* NAS: Btrfs's own RAID 5/6 across several disks isn't supported yet. RAID 6 with two disks missing can't be rebuilt, and neither can RAID-Z2 or RAID-Z3 with two or more missing.
* ZFS: encrypted datasets, dRAID, ZFS volumes (zvols) and pools from big-endian machines (old SPARC servers) aren't read. Deleted files are found only while the pool's last few dozen transactions still describe them, so the sooner the better.
* Zstandard compressed Btrfs and ZFS files need the Meetchi app, Python 3.14, or the `zstandard` package when running the script. ZFS reads faster with the `lz4` package, which the app includes.
* FileVault encrypted Mac volumes can't be read. BitLocker drives from Windows Vista (the first version of BitLocker) and BitLocker To Go on FAT drives from Vista aren't supported. The AES-CBC "diffuser" mode of Vista and 7 is supported but hasn't been tested on a real drive, because current Windows can't create it. Neither can the internal SSDs of Macs with a T2 or Apple silicon chip, which are encrypted by the hardware.
* Deleted files on APFS: Meetchi finds those that older copies of the drive's index or snapshots still describe. Those copies are reused quickly, so after much use, names may be gone and only the deep scan finds the contents.
* APFS snapshot reading has not been tested on a real snapshot, because they can't be made on GitHub's Mac machines.
* SSDs with TRIM: deleted files are usually gone for good (see above).
* Deleted files on ext4 cannot be rebuilt with names, because ext4 erases where the file was stored.
* Carved videos that were stored in pieces on the disk may be incomplete.
* Video repair: other video formats (MJPEG, VP9) and sound formats (Opus, AC-3) aren't rebuilt yet. Videos that store frames out of order play, but some players may stutter. Minolta MRW photos aren't found by the deep scan.
* Not yet tested on real hardware. The image test fakes bad sectors in software. The Windows drive reading code, the macOS and Linux password prompts and the `.bat` launcher have not been run outside the GitHub build machines. The window has only been tested on Linux.
