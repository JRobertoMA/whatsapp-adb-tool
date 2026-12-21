# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Purpose

WhatsApp doesn't allow exporting a chat filtered by date range (only "entire history"). This
project solves it by pulling the (unencrypted) `msgstore.db` from a **rooted Android device linked
as a companion device** (multi-device) and querying it with plain SQL — see `android/`.

Read [README.md](README.md) and [android/README.md](android/README.md) before making changes —
they document *why* each technical choice was made (root requirement, WAL handling, why the
companion device instead of the primary, etc.), not just how to run the scripts.

There is no automated test suite; the only cross-check this repo has is a historical one (see
below).

### Retired: the ZapZap pipeline

This repo used to have a second, independent extraction path in `zapzap/` (now removed): it
attached to an already-logged-in [ZapZap](https://github.com/rugendata/zapzap) session (a Linux
desktop client wrapping WhatsApp Web) via the Chrome DevTools Protocol and read/downloaded media
straight from WhatsApp Web's internal module system. It was cross-validated against the `android/`
pipeline on a test chat — both agreed on the first available message date. An official WhatsApp
backup of that chat later showed the real history started much earlier: both paths share the same
ceiling (whatever the companion device / WhatsApp Web had synced), so the agreement shows neither
path drops history on its own, not that the history is complete. That gap is what
`parse_whatsapp_backup.py` and `organize_zip_backup.py` cover. It was retired once `android/build_media_catalog.py` covered what it was for
(recovering media the companion device never downloaded) more completely. See
[README.md](README.md)'s "Nota histórica" for a short summary of how it worked, in case it's ever needed
again.

## Commands

```bash
# 1. Pull msgstore.db + wa.db from a rooted companion device over adb
./android/extract_msgstore.sh [out_dir]        # defaults to .

# 2. Export a chat's text + media metadata by contact name or known chat_row_id
python3 android/query_chat.py --contact Ana --since 2026-05-01 \
    --wa-db wa.db --msgstore msgstore.db --out export_ana
python3 android/query_chat.py --chat-row-id 42 --since 2026-05-01 \
    --msgstore msgstore.db --out export_ana

# 3. Recover the actual media files from the primary (non-rooted) device via file_hash match
#    Dedupes by content hash and organizes output into imagenes/videos/gifs/stickers/
#    notas_voz/audio/documentos subfolders (see media_kind.py).
python3 android/match_media.py --media-index export_ana/media_index.json \
    --out export_ana/media

# Optional: catalog ALL WhatsApp media on the primary phone (not just one chat), cross-referenced
# against every chat in msgstore.db — see the catalog section of android/README.md.
python3 android/build_media_catalog.py --db media_catalog.db --scan-device
python3 android/build_media_catalog.py --db media_catalog.db --scan-msgstore msgstore.db --wa-db wa.db
python3 android/build_media_catalog.py --db media_catalog.db --report
# Once built, speed up match_media.py with: --catalog media_catalog.db

# Optional: official WhatsApp export WITHOUT media (.txt) — fills history the companion never
# synced. Needs the catalog's --scan-device already run; touches no device.
python3 android/parse_whatsapp_backup.py "Chat de WhatsApp con Ana.txt" \
    --chat-name Ana --chat-row-id 42 --db media_catalog.db      # or --me "<your name>"
python3 android/parse_whatsapp_backup.py --export-media-index --chat-row-id 42 \
    --db media_catalog.db --out media_index.json                # then feed to match_media.py

# Optional: official export WITH media (.zip) of a chat no phone has anymore — no adb, no msgstore
python3 android/organize_zip_backup.py "Chat de WhatsApp con Ana.zip" --chat-name Ana --out export_ana_zip

# Optional: Bootstrap web UI over all of the above — see android/web/README.md
WEB_USER=... WEB_PASSWORD=... .venv/bin/python android/web/app.py   # from repo root; 0.0.0.0:8081
# (not ../../.venv/bin/python from android/web: Python 3.14 warns on a venv path containing "..")
```

**Python environment.** The project uses its own venv at `.venv/` (repo root, gitignored),
created once with `python3 -m venv .venv && .venv/bin/python -m pip install -r
android/web/requirements.txt`. `.vscode/settings.json` makes VS Code activate it in new terminals,
so the `python3 ...` commands above work as written for the user. Commands Claude runs don't go
through that activation: call `.venv/bin/python` explicitly (e.g. `.venv/bin/python -m py_compile
...`). The web UI spawns every script with `sys.executable`, so starting `app.py` with the venv's
Python is enough for all jobs to run inside it too.

Requires `adb` and a device rooted (Magisk or similar) and linked as a WhatsApp **companion**
device (not primary — that would log out the primary phone). No `sqlite3` CLI dependency; uses
Python's stdlib `sqlite3` module only. Python ≥ 3.9; everything outside `android/web/` is
stdlib-only. With several phones plugged in, prefix any command with `ANDROID_SERIAL=<serial>`.

By convention the data files (`msgstore.db`, `wa.db`, `media_catalog.db`, exports) live in
`android/` — the web UI's defaults (`MSGSTORE_DB`, `EXPORTS_DIR`, …) resolve relative to
`android/`, not the repo root, and the user-facing README runs the scripts from there. All of them
are gitignored and contain unencrypted private messages: never commit them.

## Architecture

### Android pipeline data flow

`extract_msgstore.sh` → `msgstore.db` + `wa.db` (local files) → `query_chat.py` (reads via
`sqlite3` stdlib, no CLI dependency) → `chat.txt`/`chat.json`/`media_index.json` →
`match_media.py` (uses `adb pull` against the *primary* phone, verifying every candidate by
SHA-256, never by filename — WhatsApp's per-day media counter is not unique across chats).

Shared helpers, used by more than one script:
- `media_kind.py` — `classify(mime_type, file_path)` categorizes a *message's* media
  (imagenes/videos/gifs/stickers/notas_voz/audio/documentos), used by `query_chat.py` (writes the
  result into each `media_index.json` entry as `"category"`) and `match_media.py` (picks the
  output subfolder). `classify_folder(root_folder)` is the filesystem-side counterpart — it
  categorizes a physical file by its top-level folder under `Media/` on the device, needed because
  `build_media_catalog.py` scans folders WhatsApp uses (profile photos, statuses, wallpapers) that
  never correspond to a chat message.
- `adb_utils.py` — `adb()`, `sha256_file()`, and `remote_scan(remote_dir)` (hashes+stats every file
  under a device directory via `adb shell`, without pulling the bytes locally first). Batches
  `sha256sum` calls in chunks of 300 paths — passing all ~30k paths to a single
  `find -exec sha256sum {} +` hits "Argument list too long" on large trees (toybox `find` on
  Android, not GNU findutils, doesn't auto-split oversized `-exec +` batches). A non-zero `find`
  exit with output (one unreadable subfolder) is a warning, not an empty result; the optional
  `stats` dict reports `listed`/`hashed` so callers know whether the scan was complete.

Key mechanics:
- `extract_msgstore.sh` force-stops WhatsApp before copying, since `msgstore.db` uses WAL and
  copying while the app writes produces a corrupt "database disk image is malformed" file. It
  pulls into a temp dir inside `OUT_DIR` and only then deletes the local `-wal`/`-shm` and `mv`s
  the new files in: a stale `-wal` left next to a freshly pulled `msgstore.db` gets replayed onto
  it by SQLite, and a failed pull leaves the previous files intact.
- `extract_msgstore.sh` stages the copies in a private `/data/local/tmp/wa_extract_<pid>` (700,
  files 600, owned by adb's `shell` user) and deletes it on exit. Never stage them on `/sdcard`:
  any app with storage permission could read the unencrypted `msgstore.db` there.
- `organize_zip_backup.py` treats attachment names from the `.txt` as untrusted: `find_media_file()`
  only accepts plain basenames and checks the `realpath` stays inside the extraction dir. Without
  that, a crafted `.txt` naming `/etc/passwd` or `../x` made the script move an arbitrary server
  file into the results folder, which the web explorer then serves for download.
- Commands sent through `adb shell` are one string parsed by the phone's shell, so any path or
  pattern interpolated into them goes through `shlex.quote()` (`adb_utils.remote_scan()`,
  `match_media.find_candidates()`).
- `query_chat.py` resolves `--contact` → `wa_contacts.jid` (from `wa.db`) → `jid._id` →
  `chat._id` (`chat_row_id`) in `msgstore.db`. Pass `--chat-row-id` directly to skip the `wa.db`
  dependency if the id is already known.
- `match_media.py` dedupes by `file_hash_hex` before pulling anything: many messages can
  share one physical file (a sticker resent dozens of times only has a real `file_path` on the
  *first* message that used it — later reuses leave it `null` in msgstore.db, so the code checks
  every message sharing a hash, not just the first one seen), and it hashes whatever's already in
  `--out` from a previous run so re-running never re-downloads or duplicates content on disk. It
  runs up to four phases per unique hash, in order: (0, optional) look it up in a
  `--catalog media_catalog.db` if one was built — a direct `adb pull` to the already-known path,
  skipping everything else; (1) direct pull via `message_media.file_path`; (2) hash-scan every file
  under `Media/WhatsApp Stickers/` on-device — sticker filenames embed the date they were *first*
  downloaded, not the date of each message that reused them, so date-based guessing (phase 3)
  essentially never finds them; (3) fallback scanning by the date embedded in filenames
  (`*-YYYYMMDD-*`), hash-verifying each candidate. Writes `media_resultado.json` (every original
  entry plus `saved_as`, so messages that share a file all point at the one copy) and
  `media_faltante.json` (still-unresolved entries) next to `--out`.
- `build_media_catalog.py` builds a SQLite catalog of *all* WhatsApp media on the device — not
  just one chat — in two independently-rerunnable scans: `--scan-device` (every file under
  `Media/` on the primary phone, hash+size+category) and `--scan-msgstore` (every `message_media` row
  across *all* chats in `msgstore.db`, joined against `wa.db` for contact names). `--report` prints
  duplicate/orphan stats by diffing the two tables on hash. This is what `match_media.py
  --catalog` reads from. Re-running `--scan-device` replaces the `files` rows under that `Media/`
  prefix in one transaction (stale paths would otherwise send `--catalog` pulls to deleted files),
  but only when every listed file was hashed; an empty scan exits non-zero and changes nothing.
  Anything that relies on the catalog checks for the `files` table, not just the file's existence
  (`app._catalog_ready()`, `parse_whatsapp_backup.open_catalog()`, `try_catalog_lookup`).
- Official-backup importers are the one place media is matched **by filename, not hash**: a `.txt`
  export only carries each attachment's name, so `parse_whatsapp_backup.py` imports messages into a
  `backup_messages` table in `media_catalog.db` and resolves attachments by exact name against the
  catalog's `files.remote_path` (hence it needs `--scan-device` first). `--export-media-index`
  then emits a `media_index.json` in `query_chat.py`'s format so `match_media.py` can pull the
  files unchanged. `organize_zip_backup.py` reuses `parse_whatsapp_backup.py`'s `.txt` parser and
  `match_media.py`'s owner-folder logic (`Remitente/Categoría/`, or `Compartido/` for stickers and
  content sent by more than one sender) without modifying either. Both need `--me` or
  `--chat-name` to tell which sender is "you".

### Web UI (`android/web/`)

A Flask app (the repo's first non-stdlib Python dependency) that wraps the same CLI scripts for a
browser UI (Bootstrap 5.3.8 via CDN, no frontend build step). It does not import their functions —
it runs them with `subprocess.Popen` and streams captured stdout/stderr as a per-job log, because
redirecting `sys.stdout` to capture progress would be shared mutable state across a threaded Flask
process and break with concurrent jobs. Multi-device support (picking which connected phone is the
companion vs. the primary before running anything that shells out to `adb`) is implemented purely
by setting the `ANDROID_SERIAL` environment variable on each subprocess — `adb`'s own mechanism for
targeting a device without `-s` on every call — so none of `adb_utils.py`, `match_media.py`,
`build_media_catalog.py`, or `extract_msgstore.sh` needed to change for it. `stats.py` computes the
chat list/detail stats live from `msgstore.db` on every request (not from the catalog, which can be
stale or absent).

Things that are easy to break when editing `android/web/`:
- **CSRF.** Every `<form method="post">` needs `<input type="hidden" name="csrf_token" value="{{
  csrf_token() }}">`; `require_auth_and_csrf()` rejects any POST without it (Basic Auth makes the
  browser resend credentials automatically, so without the token any page could trigger a job).
  The session secret lives in `STATE_FILE` so tokens survive a server restart.
- **Jobs are persisted** in `JOBS_DIR` (`<id>.json` + `<id>.log`) and reloaded on startup; running
  ones become `interrumpido`. `JobManager.start()` takes a `lock_key` (the phone serial) and
  returns `None` if another job holds it — route helpers `_start_job()` / `_require_role()` wrap
  this. Subprocesses run with `PYTHONUNBUFFERED=1`, otherwise Python block-buffers piped stdout
  and the live log looks frozen.
- **Progress bar** in `job.html` parses the last log line matching `[<fase> i/N]`; scripts that
  want a progress bar just print that format (`match_media.py` does for its phases).
- **Result explorer** (`/resultados/<raiz>/<path>`) only serves files under `RESULT_ROOTS`
  (`EXPORTS_DIR`, `ZIP_EXPORTS_DIR`) via `safe_join`; never add `ANDROID_DIR` itself there, it
  would expose `msgstore.db`. Exported files come from chats, so any contact controls them: only
  `_file_kind()` image/video/audio extensions are served inline (with a forced type); everything
  else — `.html`, `.svg`, documents — is forced to download, and every file response carries
  `X-Content-Type-Options: nosniff` + `Content-Security-Policy: sandbox`. Serving a sent
  `factura.html` inline would run its script in the app's origin with the Basic Auth session.
- **Export folder names** are `<slug>_c<chat_row_id>_[backup_]<fecha>` (`_export_prefix()`); the chat
  detail finds a chat's last export by that prefix. `_slugify()` folds accents to ASCII and gives
  `chat` for names with no Latin letters, so the slug alone is not unique — never match by it alone.
- **Flask caches templates** without debug mode — restart the server to see template edits.
- Device roles are generic (`companion` / `primary`, "teléfono compañero" / "teléfono principal"),
  never a phone brand; old `moto`/`pixel` keys in `STATE_FILE` are migrated on load.
- UI copy is in Mexican Spanish with *tuteo* ("Asigna", "Sube"), not *voseo*.

See `android/web/README.md`.

## Notes

- No test suite, linter, or build step; these are one-off data-recovery scripts run manually
  against live devices/sessions, not a deployed service (except `android/web/`, a small Flask app
  meant to run locally/on the LAN, not a production deployment).
