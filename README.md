# hdd-recover

Gets files back from hard drives, external drives, USB sticks, SD cards and NAS drives.
It is one Python file with no dependencies, and it never writes to the drive you are recovering.

## What it recovers

| Source | What you get back |
|---|---|
| Windows drives (NTFS) | Names, folders and dates, including deleted files. It reports whether each deleted file has been overwritten, and handles fragmented, sparse and compressed files. It finds lost partitions and works with a damaged boot sector or MFT. |
| USB sticks, SD cards, cameras (FAT12/16/32, exFAT) | Names, folders and dates, including deleted files and folders and long file names |
| Linux and NAS drives (ext2/3/4) | All existing files with names and folders |
| WD My Cloud Home | The real folders and names, rebuilt from the device's `index.db`. The device stores files under random IDs. |
| Anything else, or badly damaged drives | Deep scan finds JPEG, PNG, GIF, BMP, HEIC, MP4/MOV, AVI, WAV, MP3, PDF, DOCX/XLSX/PPTX, DOC/XLS/PPT, ZIP, 7z, SQLite and WEBP files by their content (no names) |
| Failing drives | Clones the drive to an image, reading good areas first and coming back for bad ones. Resumable, with a GNU ddrescue compatible map file. |

## Before you start

* If the drive clicks, grinds, beeps or does not spin, stop. Software cannot fix that.
* If Windows offers to format or initialise the drive, click Cancel.
* Save recovered files to a different drive from the one you are recovering.

## Download and run

Download the app for your system from the **Actions** tab, or from **Releases** once a version is tagged.
You don't need to install Python for these.

| System | File | How to open it |
|---|---|---|
| Windows 10/11 | `HDD-Recover-Windows.zip` | Unzip it and double-click `HDD-Recover.exe`. Allow the Administrator prompt. |
| macOS | `HDD-Recover-macOS.zip` | Unzip it, then right-click `HDD Recover` and choose Open the first time. When you start a recovery from a drive, macOS asks for your password. |
| Linux | `HDD-Recover-Linux.tar.gz` | Extract it and run `./hdd-recover`. A password prompt appears when it reads a drive. |

The apps are not code-signed yet:

* Windows SmartScreen may say "Windows protected your PC". Click "More info", then "Run anyway".
* macOS needs the right-click and Open step above.

**Or run it with Python (3.8 or newer)** on any system:

```
python hdd_recover.py
```

On Linux you may need `sudo apt install python3-tk` first. If the window can't open, for example over SSH, run `python hdd_recover.py wizard` for a text-only guided mode.

![Main window](docs/main-window.png)

Choose **Show me what can be recovered first** to get a list of everything found. You can search it, filter it by existing, deleted or good files, and pick exactly what to save:

![Choosing files](docs/results-window.png)

### How the window works

The window runs as your normal user. It only asks for administrator rights when it reads a whole drive:

* **Windows:** the standard permission prompt
* **macOS:** the system password dialog
* **Linux:** polkit, through `pkexec`

The recovery itself runs as a background process. You can stop it at any time and press Start again to carry on where it left off. Recovered files are given back to your user account, so you don't need administrator rights to open or delete them.

## Commands

The same tool works from a terminal. Run these as Administrator on Windows, or with `sudo` on Mac and Linux.

```
python hdd_recover.py disks                     list drives
python hdd_recover.py scan    SOURCE            show partitions (--deep finds lost NTFS volumes)
python hdd_recover.py recover SOURCE OUTDIR     recover with names
    --ext photos,videos,documents,music,archives,email   or   --ext jpg,pdf
    --deleted-only  --existing-only  --contains Pictures  --min-size N
    --list-only     write the report only
    --resume        skip files already recovered
python hdd_recover.py image   SOURCE drive.img  clone a failing drive (Ctrl+C and rerun to resume)
python hdd_recover.py carve   SOURCE OUTDIR     deep scan by file content
python hdd_recover.py wizard                    text-only guided mode
python hdd_recover.py gui                       open the window
```

`SOURCE` can be a drive or an image file made with `image`:

* Windows: `\\.\PhysicalDrive2`
* Linux: `/dev/sdb`
* Mac: `/dev/rdisk3`

When you recover from an image, any file that touches a sector the drive could not read is flagged in the report.

## Output

* `Volume1/Existing/...` and `Volume1/Deleted/...`: the recovered files
* `Volume1_report.csv`: every file, its condition (`good`, `possibly overwritten NN%`, `has unreadable sectors`) and where it was saved
* `MyCloudHome/...`: files from a WD My Cloud Home
* `Carved/...`: files found by the deep scan

## Building the apps

The `Build apps` GitHub Actions workflow uses PyInstaller to build the Windows, macOS and Linux apps. You can run it from the Actions tab. Pushing a tag such as `v1.2` also builds them and attaches them to a release.

## Tests

The `tests/` folder builds damaged disk images and checks the recovered files byte for byte. It covers:

* NTFS: deleted, fragmented, compressed and sparse files, a wiped partition table, boot sector and MFT record
* FAT12/16/32 and exFAT, including deleted files and folders
* ext3 and ext4 variants
* A simulated WD My Cloud Home disk
* The window, run under a virtual display: a preview scan, choosing files, recovering only those files, falling back to the deep scan, and stopping
* Imaging with injected bad sectors and a resumed run
* Carving

They need Linux with ntfs-3g, e2fsprogs, fuse2fs, dosfstools, mtools, exfatprogs, exfat-fuse, ffmpeg, Pillow, python-docx, openpyxl, reportlab and py7zr. They are scripts rather than a pytest suite, and they write their files under `/tmp`.

## Limits

* Mac drives (APFS, HFS+) and multi-disk NAS volumes (mdadm, LVM, btrfs) are only covered by the deep scan.
* Deleted files on ext4 cannot be rebuilt with names, because ext4 erases where the file was stored.
* Carved videos that were stored in pieces on the disk may be incomplete.
* Not yet tested on real hardware. The image test fakes bad sectors in software. The Windows drive reading code, the macOS and Linux password prompts and the `.bat` launcher have not been run outside the GitHub build machines. The window has only been tested on Linux.
