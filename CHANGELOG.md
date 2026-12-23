# Changelog

All notable changes to this repository can be documented in this file.

The format loosely follows "Keep a Changelog" style, with simple sections for Added, Changed, Fixed, and Security.

## [Unreleased]

## [v1.7.0] — 2026-12-23

### Added

- Added best-effort TLS intermediate certificate recovery for direct and intermediate HTTPS document downloads, including bounded issuer lookups and automated regression tests.
- Added support for confirmation links and download forms when direct document URLs return intermediate HTML pages.

### Changed

- Renamed the optional Windows helper to [Ahmed Merge](tools/windows/ahmed-merge/). It uses Windows PowerShell 5.1 to join numbered parts, check for gaps between available parts, recognize common file signatures, and clean up incomplete output when a merge stops.
- Users of the previous AMD4x Merge helper should run its own uninstaller before installing Ahmed Merge.
- Network helper changes now trigger a worker image rebuild, and TLS regression tests run during the image build.
- Updated the scripts guide, troubleshooting notes, supported platforms, and Windows helper documentation.

### Fixed

- Fixed garbled Arabic document filenames in download headers.
- Preserve the original file extension when shortening long torrent and repacked ZIP names for split uploads. All parts share one base name.

### Security

- The TLS recovery path validates intermediary certificates against existing trusted roots and keeps hostname and certificate verification enabled; no custom curl trust or proxy policy is overridden.
- Recovery applies bounded issuer fetching, public-target checks, guarded redirects, and verified HTTPS for recovered downloads. Existing successful download paths remain unchanged.

## [v1.6.0] — 2026-06-21

### Security

- Hardened GitHub Actions logs so original media/source URLs, requested output filenames, package rename maps, Telegram progress identifiers, and bot dispatch keys are not passed through workflow `env:` blocks where GitHub can print them before masking starts.
- Updated sensitive workflow input handling to load values inside runtime steps from `GITHUB_EVENT_PATH`, then mask them immediately before use.
- Removed sensitive caller correlation data from workflow titles. Bot integrations should keep `dispatch_key` opaque and store chat/message/user/source mappings on the bot side.

### Fixed

- Improved Package Inspector metadata fetching for magnet links used by Package Browser / Repacker flows.
- Extracted magnet `tr=` trackers and passed them to `aria2c`, stored torrent metadata in a dedicated metadata directory, and searched additional runner paths for the resulting `.torrent` file.
- Added compact, safe torrent metadata diagnostics such as `TORRENT_METADATA_FETCH_RC` and `TORRENT_METADATA_FILE_FOUND` without printing magnet links, info hashes, or user filenames.

### Changed

- Updated the worker image dependency install to use `yt-dlp[default,curl-cffi]`.
- Documented the log-safety boundary for sensitive workflow inputs while keeping public workflow input names and bot dispatch behavior unchanged.

## [v1.5.0] — 2026-05-14

### Added

- Added `audio-media.yml` as a standalone audio extraction and conversion workflow.
- Added `scripts/audio_media/audio_media_worker.py` for downloading audio, converting video URLs to audio, resolving metadata fallback sources, and sending audio or voice output to Telegram.
- Added `docs/audio-media-worker.md` with public usage notes for the audio worker.
- Added `examples/audio-media` as a workflow dispatch example.

### Changed

- Updated the README, workflow reference, supported-platforms guide, bot usage guide, architecture notes, secrets documentation, troubleshooting guide, and scripts guide for the new audio workflow.
- Updated repository positioning to include audio extraction and video-to-audio conversion alongside download, conversion, inspection, repacking, and Telegram delivery.

### Notes

- Spotify-style links do not expose direct audio streams. The audio worker uses source metadata to resolve an equivalent public audio source when possible.
- The workflow supports `mp3`, `m4a`, `raw`, and Telegram `voice` output modes.

## [v1.4.0] — 2026-05-03

### Added

- Added the Package Inspector / Repacker workflow family and supporting scripts to inspect a package-like source, return an encrypted manifest to the bot, browse and select items, rename files or folders, and repack the final selection into a Telegram ZIP document.
- Added Package Inspector / Repacker references to the README, bot usage guide, workflow reference, architecture notes, supported-platforms guide, troubleshooting guide, scripts guide, and secrets documentation.
- Added package workflow dispatch examples under `examples/package-inspect.json` and `examples/package-repack.json`.
- Documented Package Browser ordering as part of the Package Inspector / Repacker bot UI: the most recently renamed item stays at the top of the current list, older renamed items follow, and unchanged items remain below.

### Security

- Documented `PACKAGE_MANIFEST_KEY` as the shared secret used for encrypted Package Inspector manifests.
- Clarified that Package Inspector manifests are temporary encrypted `.enc` files under `.package_manifests/` and should be deleted by the bot after successful read/decrypt.
- Documented that source URLs, manifest contents, selected indexes, file names, and `rename_map_json` should not be printed into public GitHub Actions logs.

### Notes

- Rename ordering is bot-side UI state only; `package-repack.yml` still receives only selected indexes and the final `rename_map_json`.

## [v1.3.0] — 2026-05-03

### Added

- Added `video-compress.yml` and `scripts/video_compress/video_compress_worker.py` for remote video compression and Telegram delivery as a video, a document, or a ZIP-wrapped document.
- Added automatic timestamped filenames, optional custom output names, and Telegram progress updates.
- Added `docs/video-compress.md` with manual run and bot-side dispatch examples.

### Notes

- `compression_level` ranges from `1` (lightest compression) to `100` (strongest); higher values mean stronger compression, not higher quality.

## [v1.2.0] — 2026-05-01

### Added

- Added AMD4x Merge, an optional Windows Explorer helper for joining downloaded split files by right-clicking the first `.part001` or `.001` part.
- Added registry files for installing and removing the helper, and documented it in the README and user guides.

### Notes

- The helper runs locally on the user's PC to restore split parts. It does not change GitHub Actions workflows, Telegram upload behavior, secrets, runtime logic, or workflow inputs.

## [v1.1.1] — 2026-05-01

### Fixed

- Fixed delivery of selected torrent files after bot dispatch, routed eligible small documents through Telegram's public Bot API, and handled Unicode filenames safely during upload.
- Fixed split-document delivery and retained the final Telegram progress message as a completion summary.

### Changed

- Documented how to rejoin ordered `.part001` chunks on Windows, Linux, and macOS. Split parts are raw file data, not archives.

## [v1.1.0] — 2026-05-01

### Added

- Added a controlled torrent-to-Telegram document workflow for magnet links and direct `.torrent` URLs, with file listing grouped by folder, selected indexes or ranges, and all-file mode.
- Added Telegram Local Bot API delivery and automatic splitting for oversized documents.

## [v1.0.0] — 2026-05-01

### Added

- Four working workflow families: `remote-media.yml`, `youtube-video-local-api.yml`, `tiktok-direct-local-api.yml`, and `facebook-long-video-local-api.yml`.
- Automated Docker image build with daily version checks for yt-dlp and Deno.
- Public README documentation.
- Security policy.
- Secrets reference guide.
- Supported platforms guide.
- Troubleshooting guide.
- Bot integration notes.
- Example workflow input payloads.
- Issue and pull request templates.

### Security

- Added guidance for handling Telegram tokens, Telegram API credentials, cookies, private URLs, and sanitized logs.
