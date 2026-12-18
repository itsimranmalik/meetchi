# Changelog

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
