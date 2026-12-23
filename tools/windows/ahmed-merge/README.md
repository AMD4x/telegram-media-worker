# Ahmed Merge

Join raw binary parts from Telegram Media Worker in Windows Explorer. The helper runs locally on demand using Windows PowerShell 5.1. It does not upload files, extract archives or combine independent videos.

## Install and use

1. If you have the previous helper, use its own uninstaller first. The new uninstaller only removes Ahmed Merge.
2. Download [install.reg](install.reg) and [uninstall.reg](uninstall.reg) using GitHub’s **Download raw file** button. Review the files before importing them.
3. Run `install.reg` and confirm the Registry prompt. This adds a menu entry for the current user under `HKCU`.
4. Download all parts into one folder. Check the total against the message in Telegram.
5. Right-click the first part and choose `[</> Ahmed Merge </>]`. On Windows 11, check **Show more options**.

Run `uninstall.reg` to remove the menu entry. No separate script, icon file or background service is required.

## File names

| First two parts | Output in the same folder |
| --- | --- |
| `video.mp4.part001`, `video.mp4.part002` | `video.mp4` |
| `archive.zip.001`, `archive.zip.002` | `archive.zip` |
| `movie.001`, `movie.002` | `movie.mkv` if Matroska is detected |

The menu matches the first part by extension only. Supported prefixes are `.part`, `.chunk`, `.split`, `.seg`, `.segment` and a single dot. Each accepts `001`, `01` or `1`. The first part sets the minimum digit width. Parts are joined in numeric order. Unrelated files and original parts are left in place.

## Checks and recovery

- At least two matching parts are required. The helper detects gaps between parts, but cannot detect a missing last part or verify the original content.
- Existing output and temporary files are never overwritten. Allow enough free space for the complete file.
- During the merge, the output has a `.tmp` suffix, such as `video.mp4.tmp`. Windows marks it for deletion if the process stops during copying. After a power failure, check for leftovers before retrying.
- The helper checks the first 8 KiB for common video, audio, image, document and archive signatures. It preserves recognized extensions and keeps the base name if detection fails. Related formats can share a signature.
- Use trusted sources and verify the output before deleting any parts.
