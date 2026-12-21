# APK Shelf — Agent & Contributor Notes

Concise architecture rules for working on this repository.

## Layout
- `sorter/` — unattended Docker service (`ubuntu:24.04` + `python3` + `aapt`) that watches `/data/inbox` for `.apk`, `.apks`, and `.xapk`, parses metadata with `aapt dump badging`, moves files atomically into `/data/repo/<App>/`, archives older versions past `KEEP` to `/data/archive/<App>/`, quarantines unreadable files to `/data/quarantine/` with reasons in `/data/state/quarantine.json`, and maintains `/data/state/apps.json`, `/data/state/metadata.json`, and `/data/repo/index.json`.
- `dashboard/` — FastAPI + Jinja2 + vanilla JS service (`python:3.12-slim`) providing Repo/Favourites browsing, Obtainium deep-link & JSON/ZIP exports, Quarantine review, reversible Trash/Undo deletes, Audit log, Dark/Light themes, and responsive mobile card layout.
- `.github/workflows/docker-publish.yml` — builds and pushes multi-arch (`amd64`/`arm64`) images to GHCR.

## Core Rules & Invariants
1. **Keep containers self-contained.** Do not introduce shared Python imports across `sorter/` and `dashboard/`; each has its own Docker build context.
2. **Coordinate shared state with `fcntl.flock`.** Both services use `/data/state/apps.json.lock` (`apps_lock()`) around read–modify–write of `apps.json`, `metadata.json`, `quarantine.json`, and `dashboard.json`. Always write JSON via temp file + `fsync` + `os.replace`.
3. **Never let one bad file block the sorter.** Isolate per-file errors and move unreadable packages to `quarantine/` with the reason saved in `quarantine.json`. Missing/blank labels fall back to the folder name.
4. **Never write credentials into `repo/` or `dashboard.json`.** `OBTAINIUM_USER`/`OBTAINIUM_PASS` stay in env or export responses only.
5. **No `aapt` in the dashboard.** Display metadata comes from `/data/state/metadata.json` (fallback to filename regex).
6. **Zero external CDNs.** Keep CSS, JS, inline SVG icons, and QR SVG generation self-contained so the UI works on private VPN/offline networks.
7. **Single Uvicorn worker.** Admin sessions live in memory with TTL expiry (`SESSION_TTL_SECONDS`).
8. **Plain-HTTP clipboard support.** Use `copyText()` (`navigator.clipboard` with `execCommand("copy")` fallback) so copy actions work over non-HTTPS VPN addresses.
9. **Mobile layout parity.** Desktop table (`> 760px`) uses `table-layout: fixed` with sticky Actions; mobile (`<= 760px`) converts rows to cards and collapses QR behind a toggle. Bump `?v=N` query strings in `dashboard/templates/index.html` when changing CSS/JS/manifest assets.
10. **Graceful shutdown.** Keep `threading.Event().wait(INTERVAL)` + `SIGTERM`/`SIGINT` handling in `sorter/sorter.py`.
11. **Bundle safety.** Keep `MAX_BUNDLE_EXTRACT_BYTES` cap when extracting APKs from `.apks`/`.xapk`.
12. **No personal/host data in tracked files.** Keep IPs, host paths, credentials, and private deployment notes out of git (use `.env` and `AGENTS.local.md`, both gitignored).

## Quick Verification
```bash
docker compose config -q
python3 -m py_compile sorter/sorter.py dashboard/app.py
```
