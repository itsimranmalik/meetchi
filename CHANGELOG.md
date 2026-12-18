# Changelog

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
