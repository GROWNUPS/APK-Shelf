<p align="center">
  <img src="dashboard/static/logo.png" alt="APK Shelf logo" width="84" />
</p>

<h1 align="center">APK Shelf</h1>

<p align="center">
  Self-hosted private APK library organizer with an auto-sorting Docker watcher, version archiving, Obtainium deep-link &amp; JSON exports, and a mobile-friendly web UI.
</p>

> **Personal-use notice:** APK Shelf is designed strictly for organizing and self-hosting Android package files you own or are legally entitled to keep and install. Do not use it to redistribute copyrighted software.
<p align="center"><sub><i>🤖 This project was built with AI assistance and is intended for personal use. It may contain bugs or rough edges. Review the code and use it at your own risk, especially before exposing it beyond your local network 🤖</i></sub></p>

---

## 📸 Screenshots (Dark Mode)

| 1. Dashboard | 2. Favourites |
| :---: | :---: |
| ![Dashboard](docs/screenshots/dashboard-dark.png) | ![Favourites](docs/screenshots/favourites-dark.png) |
| *Browse, search, sort, and filter your entire APK library with package IDs, version numbers, file sizes, and quick Obtainium export actions* | *A pinned shortlist of your frequently used apps with the same search, filtering, and one-click Obtainium export controls as the main repo* |

| 3. Obtainium Export Generator | 4. Quarantine |
| :---: | :---: |
| ![Obtainium Export Generator](docs/screenshots/obtainium-generator-dark.png) | ![Quarantine](docs/screenshots/quarantine-dark.png) |
| *Generate a combined `obtainium.json` or per-app ZIP export using your base URL, optional Basic Auth credentials, and a customizable `additionalSettings` template* | *Review APKs that the sorter could not parse via `aapt`, along with the failure reason, file size, timestamp, and cleanup actions* |

| 5. Trash | 6. Audit Log |
| :---: | :---: |
| ![Trash](docs/screenshots/trash-dark.png) | ![Audit Log](docs/screenshots/audit-log-dark.png) |
| *Inspect and restore soft-deleted apps, individual APKs, and quarantined items, including their `apps.json` mappings* | *Track a chronological history of repository actions, affected targets, and change details* |



---

## Features

- **Unattended auto-sorter (`sorter`):**
  - Watches `inbox/` for `.apk`, `.apks`, and `.xapk` files (waits `SETTLE_SECONDS` so active uploads finish cleanly).
  - Parses real metadata via `aapt dump badging` (package name, label, `versionName`, `versionCode`, min/target SDK, ABIs).
  - Organizes files atomically into `repo/<App>/` and keeps the newest `KEEP` versions (default `2`), archiving older versions to `archive/<App>/`.
  - Deduplicates identical uploads by SHA-256; isolates unreadable/corrupt files in `quarantine/` with failure reasons recorded in `state/quarantine.json` — one bad file never blocks the rest.
  - Supports graceful `SIGTERM`/`SIGINT` shutdown and `fcntl.flock` synchronization with the dashboard.
- **Web dashboard (`dashboard`):**
  - Clean, zero-CDN FastAPI + vanilla JS UI with **Dark / Light mode** and **mobile card layout** (plus PWA manifest for *Add to Home Screen*).
  - **Repo & Favourites tabs:** live search across APK label, folder name, package ID, version, and tags; sorting & filter chips; one-click star toggle to mark/unmark Favourites (also supports bulk actions); expandable rows with direct download links, SDK/ABI chips, and full metadata.
  - **Obtainium integration:** per-app popup with inline SVG QR code, copyable JSON & deep link (`obtainium://app/...`), one-tap **Add to Obtainium** button, bulk combined `obtainium.json` export, in-memory `.zip` export (one `.json` per app), and an Admin-locked **Advanced: Global Export Settings** key/value editor (`string`/`boolean`/`number`/`json` rows, **Load regex preset**, and two-way synced Raw JSON).
  - **Admin Mode + reversible Trash:** deletes move apps/APKs/quarantine files to `trash/` with one-click **Restore** (files and `apps.json` mappings) and permanent purge (cleans stale `metadata.json` keys). All mutations append to `state/audit.log`.
  - **Quarantine tab:** shows *why* each file failed with **Retry → inbox** and **Trash** actions.

## Directory Layout

All subdirectories under `APK_DATA_DIR` should live on the **same filesystem** so moves are atomic renames:

| Path | Purpose |
|---|---|
| `inbox/` | Upload landing zone (e.g. FolderSync over WebDAV). Treated as a queue, not storage. |
| `repo/<App>/` | Sorted library (newest `KEEP` versions per app). Serve read-only over HTTP. |
| `archive/<App>/` | Older versions moved out of `repo/` during pruning. |
| `quarantine/` | Files the sorter could not parse. |
| `trash/` | Soft-deleted items from the dashboard (reversible via the Trash tab). |
| `state/` | `apps.json`, `metadata.json`, `quarantine.json`, `dashboard.json` (`0600`), `audit.log`, and lock file. |

## Quick Start

Download `docker-compose.yml` and `.env.example`

```bash
mkdir -p apk-shelf && cd apk-shelf

# Download with curl:
curl -fsSL -o docker-compose.yml https://raw.githubusercontent.com/GROWNUPS/APK-Shelf/main/docker-compose.yml
curl -fsSL -o .env https://raw.githubusercontent.com/GROWNUPS/APK-Shelf/main/.env.example

# Or download with wget:
# wget -O docker-compose.yml https://raw.githubusercontent.com/GROWNUPS/APK-Shelf/main/docker-compose.yml
# wget -O .env https://raw.githubusercontent.com/GROWNUPS/APK-Shelf/main/.env.example

# Edit .env (set APK_DATA_DIR, PUID/PGID, DASH_BIND, and ideally DASH_PASSWORD)
mkdir -p ./data/{inbox,repo,archive,quarantine,trash,state}

docker compose up -d
```

To update later:

```bash
docker compose pull && docker compose up -d
```

Open the dashboard at `http://127.0.0.1:8070` (or the private VPN address you set in `DASH_BIND`).

### Backfilling metadata for an existing `repo/`

If you already have sorted APKs in `repo/`, populate `state/metadata.json` once:

```bash
docker exec apk-shelf-sorter python3 /app/sorter.py --backfill-metadata
```

### Dry run against another folder

```bash
docker exec apk-shelf-sorter python3 /app/sorter.py --src /data/inbox --dry-run
```

## Pairing with FolderSync / WebDAV & Obtainium

APK Shelf intentionally handles **sorting** and **management** while letting your preferred server (e.g. `rclone`, Caddy, Nginx) handle HTTP/WebDAV transport. See [docker-compose.serve.example.yml](docker-compose.serve.example.yml) for a minimal `rclone` example:

1. **Upload side (phone → `inbox/`):** point FolderSync (or any WebDAV client) at your WebDAV endpoint for `inbox/`. Since the sorter drains `inbox/`, use a one-way upload mode that removes/moves local copies after upload (or ignore deletions).
2. **Download side (`repo/` → Obtainium):** serve `repo/` **read-only** over HTTP behind your reverse proxy/VPN (recommended: enable Basic Auth). Never expose `inbox/` writes to the HTTP serve.
3. **Obtainium:**
   - Open the **Obtainium** tab, enter your HTTP base URL, and (in **Admin Mode**) expand **Advanced: Global Export Settings (`additionalSettings`)** to configure global keys that apply to all exports, QR codes, and deep links.
   - Add any Obtainium `additionalSettings` keys with **+ Add field** (`string`, `boolean`, `number`, or `json`), click **Load regex preset** to insert the starter APK Shelf version regex (`_v(\d+(?:\.\d+)*)`, group `$1`, `versionStringSource: "default"`, `versionDetection: "auto"`, `treatNewAssetSameVersionAsUpdate: "on"`), or paste a template exported from Obtainium via **Raw `additionalSettings` JSON** — then click **Save global defaults**.
   - Use **Add to Obtainium** on any app popup, scan the QR code, or export a combined `obtainium.json` / `.zip` of individual JSONs.

## Security Notes

- **Keep it private:** bind `DASH_BIND` to `127.0.0.1` or a private VPN interface (Tailscale / WireGuard / NetBird) and keep `repo/` behind authentication.
- **Set `DASH_PASSWORD`** in `.env` before exposing the dashboard beyond localhost or sharing access. Set `DASH_SECURE_COOKIE=true` when accessing over HTTPS.
- Credentials entered in the Obtainium tab are **never** written to `repo/` or `state/dashboard.json`.
- Keep the dashboard container running with **a single Uvicorn worker** (the default), as admin sessions are held in memory.

## Backup Scope

Recommended directories/files to back up:

- `repo/`
- `archive/`
- `state/apps.json`, `state/metadata.json`, `state/dashboard.json`
- Your `.env` and compose files

Safe to skip: `inbox/`, `quarantine/`, `trash/`.

## License

[MIT](LICENSE)
