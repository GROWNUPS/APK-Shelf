#!/usr/bin/env python3
"""Private APK Repository Dashboard.
Read/write view over /data with flock-synchronized apps.json updates,
safe trash/restore deletes, quarantine management, and Obtainium exports.
"""
import base64
import contextlib
import fcntl
import hmac
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import time
import zipfile
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import qrcode
import qrcode.image.svg
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

DATA = Path(os.environ.get("DATA", "/data")).resolve()
REPO = DATA / "repo"
INBOX = DATA / "inbox"
QUAR = DATA / "quarantine"
TRASH = DATA / "trash"
STATE = DATA / "state"
BACKUP = DATA / "backup"
APPS_FILE = STATE / "apps.json"
META_FILE = STATE / "metadata.json"
QUAR_FILE = STATE / "quarantine.json"
LOCK_FILE = STATE / "apps.json.lock"
DASH_CONFIG = STATE / "dashboard.json"
AUDIT_LOG = STATE / "audit.log"
PKG_EXTS = {".apk", ".apks", ".xapk"}


def is_pkg_file(p: Path) -> bool:
    return p.is_file() and p.suffix.lower() in PKG_EXTS and not p.name.startswith(".")

ENV_BASE_URL = os.environ.get("OBTAINIUM_BASE_URL", "").strip()
ENV_AUTH_USER = os.environ.get("OBTAINIUM_USER", "").strip()
ENV_AUTH_PASS = os.environ.get("OBTAINIUM_PASS", "")
DASH_PASSWORD = os.environ.get("DASH_PASSWORD", "").strip()
DASH_SECURE_COOKIE = os.environ.get("DASH_SECURE_COOKIE", "").strip().lower() in ("1", "true", "yes")
SESSION_TTL_SECONDS = int(os.environ.get("SESSION_TTL_SECONDS", str(24 * 3600)))

DEFAULT_ADDITIONAL_SETTINGS: dict[str, Any] = {
    "sortByLastLinkSegment": True,
    "versionDetection": False,
}

PRESET_REGEX_SETTINGS: dict[str, Any] = {
    "sortByLastLinkSegment": True,
    "versionStringSource": "default",
    "versionExtractionRegEx": r"_v(\d+(?:\.\d+)*)",
    "matchGroupToUse": "$1",
    "versionDetection": "auto",
    "treatNewAssetSameVersionAsUpdate": "on",
}

COOKIE_NAME = "apk_dash_admin"
_sessions: dict[str, float] = {}


def _valid_session(token: str) -> bool:
    if not token:
        return False
    now = time.monotonic()
    exp = _sessions.get(token)
    if exp is None:
        return False
    if exp <= now:
        _sessions.pop(token, None)
        return False
    return True


def _prune_sessions() -> None:
    now = time.monotonic()
    expired = [t for t, exp in _sessions.items() if exp <= now]
    for t in expired:
        _sessions.pop(t, None)

app = FastAPI(title="APK Shelf", docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory="/app/static"), name="static")
templates = Jinja2Templates(directory="/app/templates")


# ---------------------------------------------------------------------------
# Filesystem, locking & audit helpers
# ---------------------------------------------------------------------------

def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_json(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(p: Path, obj: Any, mode: int | None = None) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, indent=1, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp_name, mode)
        os.replace(tmp_name, p)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextlib.contextmanager
def apps_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lf.fileno(), fcntl.LOCK_UN)


def audit(action: str, target: str, detail: str = "") -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        entry = {
            "ts": now_iso(),
            "action": action,
            "target": target,
            "detail": detail,
        }
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def safe_child(base: Path, name: str) -> Path:
    if (
        not name
        or name in (".", "..")
        or "/" in name
        or "\\" in name
        or "\x00" in name
    ):
        raise HTTPException(status_code=400, detail="Invalid name")
    base_resolved = base.resolve()
    target = (base_resolved / name).resolve()
    try:
        target.relative_to(base_resolved)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid path")
    if target == base_resolved:
        raise HTTPException(status_code=400, detail="Invalid path")
    return target


def require_admin(request: Request) -> None:
    if not DASH_PASSWORD:
        return
    token = request.cookies.get(COOKIE_NAME, "")
    if not _valid_session(token):
        raise HTTPException(status_code=401, detail="Admin mode locked")


def is_admin_unlocked(request: Request) -> bool:
    if not DASH_PASSWORD:
        return True
    token = request.cookies.get(COOKIE_NAME, "")
    return _valid_session(token)


def dir_size_and_count(path: Path) -> tuple[int, int]:
    total = 0
    count = 0
    if not path.exists():
        return 0, 0
    for root, _, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
                count += 1
            except OSError:
                pass
    return total, count


# ---------------------------------------------------------------------------
# APK parsing & repo scanning
# ---------------------------------------------------------------------------

def parse_apk_filename(folder: str, filename: str) -> dict[str, Any]:
    lower = filename.lower()
    stem = filename
    for ext in (".apks", ".xapk", ".apk"):
        if lower.endswith(ext):
            stem = filename[: -len(ext)]
            break
    # Strip trailing _<sha8> collision suffix if present for display
    sha_suffix = None
    m_sha = re.search(r"_([0-9a-f]{8})$", stem)
    work = stem
    if m_sha:
        sha_suffix = m_sha.group(1)
        work = stem[: m_sha.start()]

    version_code = 0
    version_name = ""
    tags: list[str] = []

    m_full = re.search(r"_v(.+?)_b(\d+)(?:_(.*))?$", work)
    if m_full:
        version_name = m_full.group(1)
        version_code = int(m_full.group(2))
        if m_full.group(3):
            tags = [t for t in m_full.group(3).split("-") if t]
    else:
        m_b = re.search(r"_b(\d+)", work)
        if m_b:
            version_code = int(m_b.group(1))
        m_v = re.search(r"_v([^_]+)", work)
        if m_v:
            version_name = m_v.group(1)

    return {
        "version_name": version_name or "unknown",
        "version_code": version_code,
        "tags": tags,
        "sha_suffix": sha_suffix,
    }


def display_name_for_folder(folder: str) -> str:
    return re.sub(r"__.*$", "", folder).replace("_", " ").strip() or folder


def load_apps_map() -> tuple[dict[str, str], dict[str, list[str]]]:
    """Return (pkg -> folder, folder -> [pkgs])."""
    apps: dict[str, str] = load_json(APPS_FILE, {})
    by_folder: dict[str, list[str]] = {}
    for pkg, folder in apps.items():
        by_folder.setdefault(folder, []).append(pkg)
    return apps, by_folder


def scan_repo() -> list[dict[str, Any]]:
    _, by_folder = load_apps_map()
    meta_all = load_json(META_FILE, {})
    if not isinstance(meta_all, dict):
        meta_all = {}
    if not REPO.exists():
        return []
    result: list[dict[str, Any]] = []
    for d in sorted(REPO.iterdir(), key=lambda p: p.name.lower()):
        if not d.is_dir():
            continue
        pkgs = sorted(by_folder.get(d.name, []))
        folder_display = display_name_for_folder(d.name)
        apks = []
        total_size = 0
        latest_mtime = 0.0
        for f in d.iterdir():
            if not is_pkg_file(f):
                continue
            try:
                st = f.stat()
            except OSError:
                continue
            parsed = parse_apk_filename(d.name, f.name)
            m = meta_all.get(f"{d.name}/{f.name}")
            meta_ok = isinstance(m, dict) and (not m.get("size") or m.get("size") == st.st_size)
            label = (m.get("label") or "").strip() if meta_ok else ""
            version_name = ((m.get("version_name") or "").strip() if meta_ok else "") or parsed["version_name"]
            version_code = (
                int(m.get("version_code") or 0)
                if meta_ok and m.get("version_code") is not None
                else parsed["version_code"]
            )
            min_sdk = (m.get("min_sdk") or "").strip() if meta_ok else ""
            target_sdk = (m.get("target_sdk") or "").strip() if meta_ok else ""
            abis = m.get("abis") if (meta_ok and isinstance(m.get("abis"), list)) else []
            total_size += st.st_size
            if st.st_mtime > latest_mtime:
                latest_mtime = st.st_mtime
            apks.append({
                "filename": f.name,
                "ext": f.suffix.lower(),
                "size": st.st_size,
                "mtime": st.st_mtime,
                "mtime_iso": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                "label": label,
                "version_name": version_name,
                "version_code": version_code,
                "tags": parsed["tags"],
                "sha_suffix": parsed["sha_suffix"],
                "min_sdk": min_sdk,
                "target_sdk": target_sdk,
                "abis": abis,
                "from_metadata": bool(meta_ok),
            })
        apks.sort(key=lambda x: (x["version_code"], x["mtime"], x["filename"]), reverse=True)
        latest = apks[0] if apks else None
        app_label = (latest["label"] if latest and latest.get("label") else "") or folder_display
        result.append({
            "folder": d.name,
            "name": app_label,
            "folder_display_name": folder_display,
            "has_apk_label": bool(latest and latest.get("label")),
            "package": pkgs[0] if pkgs else "",
            "packages": pkgs,
            "mapped": bool(pkgs),
            "version_count": len(apks),
            "versions": apks,
            "latest_version": latest["version_name"] if latest else "",
            "latest_code": latest["version_code"] if latest else 0,
            "latest_ext": latest["ext"] if latest else ".apk",
            "latest_tags": latest["tags"] if latest else [],
            "total_size": total_size,
            "latest_mtime": latest_mtime,
            "latest_mtime_iso": (
                datetime.fromtimestamp(latest_mtime).astimezone().isoformat(timespec="seconds")
                if latest_mtime
                else ""
            ),
        })
    return result


def get_saved_obtainium_config() -> dict[str, Any]:
    cfg = load_json(DASH_CONFIG, {})
    base_url = (cfg.get("base_url") or ENV_BASE_URL or "").strip()
    additional = cfg.get("additional_settings")
    if not isinstance(additional, dict):
        additional = dict(DEFAULT_ADDITIONAL_SETTINGS)
    return {
        "base_url": base_url,
        "additional_settings": additional,
        "has_env_auth": bool(ENV_AUTH_USER and ENV_AUTH_PASS),
        "env_auth_user": ENV_AUTH_USER,
        "preset_regex_settings": PRESET_REGEX_SETTINGS,
        "default_settings": DEFAULT_ADDITIONAL_SETTINGS,
    }


def build_obtainium_entry(
    app_info: dict[str, Any],
    base_url: str,
    additional_settings: dict[str, Any],
    auth_header: list[dict[str, str]],
) -> dict[str, Any]:
    base = base_url.rstrip("/")
    folder = app_info["folder"]
    folder_url = f"{base}/{quote(folder)}/" if base else f"/{quote(folder)}/"
    latest_fn = app_info["versions"][0]["filename"]
    settings = dict(additional_settings)
    if auth_header:
        settings["requestHeader"] = auth_header
    elif "requestHeader" not in settings:
        settings["requestHeader"] = []

    return {
        "id": app_info["package"] or folder,
        "url": folder_url,
        "author": "apk-repo",
        "name": app_info["name"],
        "installedVersion": None,
        "latestVersion": "0",
        "apkUrls": json.dumps([[latest_fn, folder_url + quote(latest_fn)]]),
        "otherAssetUrls": "[]",
        "preferredApkIndex": 0,
        "additionalSettings": json.dumps(settings),
        "lastUpdateCheck": None,
        "pinned": False,
        "categories": [],
        "releaseDate": None,
        "changeLog": None,
        "overrideSource": "HTML",
        "allowIdChange": False,
    }


def make_auth_header(
    auth_user: str, auth_pass: str, use_env_auth: bool
) -> list[dict[str, str]]:
    user = auth_user.strip()
    pwd = auth_pass
    if not user and not pwd and use_env_auth and ENV_AUTH_USER and ENV_AUTH_PASS:
        user, pwd = ENV_AUTH_USER, ENV_AUTH_PASS
    if user or pwd:
        token = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        return [{"requestHeader": f"Authorization: Basic {token}"}]
    return []


def make_qr_svg(data: str) -> str:
    qr = qrcode.QRCode(
        error_correction=qrcode.constants.ERROR_CORRECT_L,
        box_size=6,
        border=2,
    )
    qr.add_data(data)
    qr.make(fit=True)
    img = qr.make_image(image_factory=qrcode.image.svg.SvgPathImage)
    buf = io.BytesIO()
    img.save(buf)
    return buf.getvalue().decode("utf-8")


def new_trash_id(kind: str, label: str) -> str:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    short = secrets.token_hex(3)
    clean = re.sub(r"[^\w.\-]+", "_", label).strip("_")[:48] or "item"
    return f"{ts}_{short}_{kind}_{clean}"


def make_unique_path(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stem, suffix = dest.stem, dest.suffix
    return dest.with_name(f"{stem}_{int(time.time())}{suffix}")


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class UnlockRequest(BaseModel):
    password: str = ""


class DeleteAppRequest(BaseModel):
    confirm: str


class FavouritesRequest(BaseModel):
    folders: list[str] = Field(default_factory=list)
    action: Literal["add", "remove"] = "add"


class ObtainiumSettingsRequest(BaseModel):
    base_url: str = ""
    additional_settings: dict[str, Any] = Field(default_factory=lambda: dict(DEFAULT_ADDITIONAL_SETTINGS))


class ObtainiumExportRequest(BaseModel):
    folders: list[str] = Field(default_factory=list)
    base_url: str = ""
    auth_user: str = ""
    auth_pass: str = ""
    use_env_auth: bool = False
    additional_settings: dict[str, Any] | None = None
    mode: Literal["combined", "zip"] = "combined"


# ---------------------------------------------------------------------------
# Routes: UI & health
# ---------------------------------------------------------------------------

@app.get("/health")
def health():
    return {"ok": True}


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return FileResponse("/app/static/favicon.ico", media_type="image/x-icon")


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    return templates.TemplateResponse(request, "index.html", {})


# ---------------------------------------------------------------------------
# Routes: status & auth
# ---------------------------------------------------------------------------

@app.get("/api/status")
def api_status(request: Request):
    apps = scan_repo()
    apk_count = sum(a["version_count"] for a in apps)
    repo_size = sum(a["total_size"] for a in apps)
    trash_size, trash_files = dir_size_and_count(TRASH)
    trash_entries = (
        sum(1 for p in TRASH.iterdir() if p.is_dir()) if TRASH.exists() else 0
    )
    inbox_count = (
        sum(1 for p in INBOX.iterdir() if p.is_file() and not p.name.startswith("."))
        if INBOX.exists()
        else 0
    )
    quar_count = (
        sum(1 for p in QUAR.iterdir() if p.is_file() and not p.name.startswith("."))
        if QUAR.exists()
        else 0
    )
    du = shutil.disk_usage(DATA)
    return {
        "disk": {
            "total": du.total,
            "used": du.used,
            "free": du.free,
            "percent": round(du.used / du.total * 100, 1) if du.total else 0,
        },
        "counts": {
            "apps": len(apps),
            "apks": apk_count,
            "unmapped": sum(1 for a in apps if not a["mapped"]),
            "multi_version": sum(1 for a in apps if a["version_count"] > 1),
            "inbox": inbox_count,
            "quarantine": quar_count,
            "trash": trash_entries,
            "trash_files": trash_files,
        },
        "sizes": {
            "repo": repo_size,
            "trash": trash_size,
        },
        "backup_exists": BACKUP.exists() and any(BACKUP.iterdir()),
        "auth_required": bool(DASH_PASSWORD),
        "admin_unlocked": is_admin_unlocked(request),
        "obtainium": get_saved_obtainium_config(),
        "favourites": sorted(set(load_json(DASH_CONFIG, {}).get("favourites") or [])),
    }


@app.post("/api/admin/unlock")
def api_admin_unlock(body: UnlockRequest, response: Response):
    if not DASH_PASSWORD:
        return {"ok": True, "auth_required": False}
    if not hmac.compare_digest(body.password, DASH_PASSWORD):
        time.sleep(0.5)
        raise HTTPException(status_code=403, detail="Invalid password")
    _prune_sessions()
    token = secrets.token_urlsafe(32)
    _sessions[token] = time.monotonic() + SESSION_TTL_SECONDS
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=DASH_SECURE_COOKIE,
    )
    return {"ok": True, "auth_required": True}


@app.post("/api/admin/lock")
def api_admin_lock(request: Request, response: Response):
    token = request.cookies.get(COOKIE_NAME, "")
    _sessions.pop(token, None)
    response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Routes: repo browsing & deletion (soft delete to trash/)
# ---------------------------------------------------------------------------

@app.get("/dl/{folder}/{filename}")
def download_apk(folder: str, filename: str):
    app_dir = safe_child(REPO, folder)
    if not app_dir.is_dir():
        raise HTTPException(status_code=404, detail="App folder not found")
    apk_path = safe_child(app_dir, filename)
    if not is_pkg_file(apk_path):
        raise HTTPException(status_code=404, detail="Package file not found")
    media = (
        "application/vnd.android.package-archive"
        if apk_path.suffix.lower() == ".apk"
        else "application/octet-stream"
    )
    return FileResponse(
        path=apk_path,
        media_type=media,
        filename=filename,
    )


@app.get("/api/apps")
def api_apps():
    return {"apps": scan_repo()}


@app.delete("/api/apps/{folder}")
def api_delete_app(folder: str, body: DeleteAppRequest, request: Request):
    require_admin(request)
    if body.confirm != folder:
        raise HTTPException(status_code=400, detail="Confirmation name does not match folder name")
    target = safe_child(REPO, folder)
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="App folder not found")

    with apps_lock():
        apps = load_json(APPS_FILE, {})
        removed_mappings = {pkg: f for pkg, f in apps.items() if f == folder}
        for pkg in removed_mappings:
            apps.pop(pkg, None)

        TRASH.mkdir(parents=True, exist_ok=True)
        trash_id = new_trash_id("app", folder)
        trash_dir = TRASH / trash_id
        trash_dir.mkdir(parents=True, exist_ok=False)
        files = [f.name for f in sorted(target.iterdir()) if is_pkg_file(f)]
        size, _ = dir_size_and_count(target)
        os.replace(target, trash_dir / "files")

        meta = {
            "id": trash_id,
            "type": "app",
            "folder": folder,
            "packages": sorted(removed_mappings.keys()),
            "removed_mappings": removed_mappings,
            "files": files,
            "size": size,
            "deleted_at": now_iso(),
        }
        save_json(trash_dir / "meta.json", meta)
        if removed_mappings:
            save_json(APPS_FILE, apps)

    audit("delete_app", folder, f"packages={list(removed_mappings.keys())} files={len(files)} trash={trash_id}")
    return {"ok": True, "trash_id": trash_id, "files": len(files)}


@app.delete("/api/apps/{folder}/versions/{filename}")
def api_delete_version(folder: str, filename: str, request: Request):
    require_admin(request)
    app_dir = safe_child(REPO, folder)
    if not app_dir.is_dir():
        raise HTTPException(status_code=404, detail="App folder not found")
    apk_path = safe_child(app_dir, filename)
    if not is_pkg_file(apk_path):
        raise HTTPException(status_code=404, detail="Package file not found")

    with apps_lock():
        TRASH.mkdir(parents=True, exist_ok=True)
        trash_id = new_trash_id("apk", f"{folder}_{filename}")
        trash_dir = TRASH / trash_id
        files_dir = trash_dir / "files"
        files_dir.mkdir(parents=True, exist_ok=False)
        size = apk_path.stat().st_size
        os.replace(apk_path, files_dir / filename)

        remaining = [f for f in app_dir.iterdir() if is_pkg_file(f)]
        removed_folder = False
        removed_mappings: dict[str, str] = {}
        if not remaining:
            # Remove empty folder first; only drop apps.json mappings if rmdir succeeded.
            try:
                app_dir.rmdir()
                removed_folder = True
            except OSError:
                removed_folder = False
            if removed_folder:
                apps = load_json(APPS_FILE, {})
                removed_mappings = {pkg: f for pkg, f in apps.items() if f == folder}
                for pkg in removed_mappings:
                    apps.pop(pkg, None)
                if removed_mappings:
                    save_json(APPS_FILE, apps)

        meta = {
            "id": trash_id,
            "type": "apk",
            "folder": folder,
            "filename": filename,
            "packages": sorted(removed_mappings.keys()),
            "removed_mappings": removed_mappings,
            "removed_folder": removed_folder,
            "files": [filename],
            "size": size,
            "deleted_at": now_iso(),
        }
        save_json(trash_dir / "meta.json", meta)

    audit(
        "delete_apk",
        f"{folder}/{filename}",
        f"removed_folder={removed_folder} trash={trash_id}",
    )
    return {"ok": True, "trash_id": trash_id, "removed_folder": removed_folder}


# ---------------------------------------------------------------------------
# Routes: Obtainium generator & helpers
# ---------------------------------------------------------------------------

@app.post("/api/favourites")
def api_favourites(body: FavouritesRequest):
    for f in body.folders:
        safe_child(REPO, f)
    with apps_lock():
        cfg = load_json(DASH_CONFIG, {})
        if not isinstance(cfg, dict):
            cfg = {}
        favs = set(cfg.get("favourites") or [])
        if body.action == "add":
            favs.update(body.folders)
        else:
            favs.difference_update(body.folders)
        cfg["favourites"] = sorted(favs)
        cfg["updated_at"] = now_iso()
        save_json(DASH_CONFIG, cfg, mode=0o600)
    return {"ok": True, "favourites": cfg["favourites"]}


def validate_additional_settings(raw: dict[str, Any], strip_auth: bool = False) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="additional_settings must be a JSON object")
    clean: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or not k.strip():
            raise HTTPException(status_code=400, detail="additional_settings keys must be non-empty strings")
        key = k.strip()
        if strip_auth and key == "requestHeader":
            continue
        clean[key] = v
    regex = clean.get("versionExtractionRegEx")
    if regex is not None and regex != "":
        if not isinstance(regex, str):
            raise HTTPException(status_code=400, detail="versionExtractionRegEx must be a string")
        try:
            re.compile(regex)
        except re.error as exc:
            raise HTTPException(status_code=400, detail=f"Invalid versionExtractionRegEx: {exc}")
    return clean


@app.post("/api/obtainium/settings")
def api_save_obtainium_settings(body: ObtainiumSettingsRequest, request: Request):
    require_admin(request)
    # Validate regex and strip any requestHeader credentials before persisting to disk.
    clean_settings = validate_additional_settings(body.additional_settings, strip_auth=True)
    with apps_lock():
        existing = load_json(DASH_CONFIG, {})
        if not isinstance(existing, dict):
            existing = {}
        cfg = {
            **existing,
            "base_url": body.base_url.strip(),
            "additional_settings": clean_settings,
            "updated_at": now_iso(),
        }
        save_json(DASH_CONFIG, cfg, mode=0o600)
    audit("save_obtainium_settings", "dashboard.json", f"base_url={cfg['base_url']} keys={sorted(clean_settings.keys())}")
    return {"ok": True, "obtainium": get_saved_obtainium_config()}


@app.get("/api/apps/{folder}/obtainium")
def api_app_obtainium(
    folder: str,
    base_url: str = "",
    use_env_auth: bool = False,
):
    safe_child(REPO, folder)
    apps = {a["folder"]: a for a in scan_repo()}
    info = apps.get(folder)
    if not info:
        raise HTTPException(status_code=404, detail="App not found")
    if not info["versions"]:
        raise HTTPException(status_code=400, detail="App has no APKs")

    cfg = get_saved_obtainium_config()
    eff_base = (base_url or cfg["base_url"]).strip()
    auth_header = make_auth_header("", "", use_env_auth)
    entry = build_obtainium_entry(info, eff_base, cfg["additional_settings"], auth_header)
    payload = {"apps": [entry]}
    entry_compact = json.dumps(entry, separators=(",", ":"))
    obt_link = f"obtainium://app/{quote(entry_compact, safe='')}"
    qr_svg = make_qr_svg(obt_link) if len(obt_link) <= 2000 else None
    return {
        "folder": folder,
        "name": info["name"],
        "entry": entry,
        "payload": payload,
        "link": obt_link,
        "link_length": len(obt_link),
        "qr_svg": qr_svg,
        "qr_too_long": len(obt_link) > 2000,
        "has_auth": bool(auth_header),
    }


@app.post("/api/obtainium/export")
def api_obtainium_export(body: ObtainiumExportRequest):
    cfg = get_saved_obtainium_config()
    eff_base = (body.base_url or cfg["base_url"]).strip()
    eff_settings = body.additional_settings if body.additional_settings is not None else cfg["additional_settings"]
    eff_settings = validate_additional_settings(eff_settings, strip_auth=False)

    auth_header = make_auth_header(body.auth_user, body.auth_pass, body.use_env_auth)
    repo_apps = {a["folder"]: a for a in scan_repo()}
    if body.folders:
        selected = [repo_apps[f] for f in body.folders if f in repo_apps and repo_apps[f]["versions"]]
    else:
        selected = [a for a in repo_apps.values() if a["versions"]]
    selected.sort(key=lambda a: a["folder"].lower())

    if not selected:
        raise HTTPException(status_code=400, detail="No valid apps selected")

    if body.mode == "combined":
        entries = [build_obtainium_entry(a, eff_base, eff_settings, auth_header) for a in selected]
        content = json.dumps({"apps": entries}, indent=1).encode("utf-8")
        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="obtainium.json"'},
        )

    # mode == "zip": one JSON file per app, built fully in memory (tiny & fast)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for a in selected:
            entry = build_obtainium_entry(a, eff_base, eff_settings, auth_header)
            data = json.dumps({"apps": [entry]}, indent=1).encode("utf-8")
            zf.writestr(f"{a['folder']}.json", data)
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="obtainium-apps.zip"'},
    )


# ---------------------------------------------------------------------------
# Routes: Quarantine
# ---------------------------------------------------------------------------

def _drop_quarantine_reason(filename: str) -> None:
    if not QUAR_FILE.exists():
        return
    with apps_lock():
        qmeta = load_json(QUAR_FILE, {})
        if isinstance(qmeta, dict) and qmeta.pop(filename, None) is not None:
            save_json(QUAR_FILE, qmeta)


def _prune_metadata_for_trash(meta_list: list[dict[str, Any]]) -> None:
    keys: list[str] = []
    for m in meta_list:
        folder = m.get("folder")
        if not folder:
            continue
        for fn in m.get("files") or []:
            keys.append(f"{folder}/{fn}")
    if not keys or not META_FILE.exists():
        return
    with apps_lock():
        meta = load_json(META_FILE, {})
        if not isinstance(meta, dict):
            return
        dirty = False
        for k in keys:
            if k in meta:
                folder, fn = k.split("/", 1)
                if not (REPO / folder / fn).exists():
                    meta.pop(k, None)
                    dirty = True
        if dirty:
            save_json(META_FILE, meta)


@app.get("/api/quarantine")
def api_quarantine():
    qmeta = load_json(QUAR_FILE, {})
    if not isinstance(qmeta, dict):
        qmeta = {}
    items = []
    if QUAR.exists():
        for f in sorted(QUAR.iterdir(), key=lambda p: p.name.lower()):
            if not f.is_file() or f.name.startswith("."):
                continue
            st = f.stat()
            qm = qmeta.get(f.name) if isinstance(qmeta.get(f.name), dict) else {}
            items.append({
                "filename": f.name,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "mtime_iso": datetime.fromtimestamp(st.st_mtime).astimezone().isoformat(timespec="seconds"),
                "reason": qm.get("reason", ""),
                "quarantined_at": qm.get("ts", ""),
            })
    return {"items": items}


@app.post("/api/quarantine/{filename}/retry")
def api_quarantine_retry(filename: str, request: Request):
    require_admin(request)
    src = safe_child(QUAR, filename)
    if not src.is_file():
        raise HTTPException(status_code=404, detail="File not found in quarantine")
    INBOX.mkdir(parents=True, exist_ok=True)
    dest = make_unique_path(INBOX / filename)
    os.replace(src, dest)
    _drop_quarantine_reason(filename)
    audit("retry_quarantine", filename, f"moved_to=inbox/{dest.name}")
    return {"ok": True, "inbox_name": dest.name}


@app.delete("/api/quarantine/{filename}")
def api_quarantine_delete(filename: str, request: Request):
    require_admin(request)
    src = safe_child(QUAR, filename)
    if not src.is_file():
        raise HTTPException(status_code=404, detail="File not found in quarantine")
    TRASH.mkdir(parents=True, exist_ok=True)
    trash_id = new_trash_id("quar", filename)
    trash_dir = TRASH / trash_id
    files_dir = trash_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=False)
    size = src.stat().st_size
    os.replace(src, files_dir / filename)
    _drop_quarantine_reason(filename)
    meta = {
        "id": trash_id,
        "type": "quarantine",
        "filename": filename,
        "files": [filename],
        "size": size,
        "deleted_at": now_iso(),
    }
    save_json(trash_dir / "meta.json", meta)
    audit("delete_quarantine", filename, f"trash={trash_id}")
    return {"ok": True, "trash_id": trash_id}


# ---------------------------------------------------------------------------
# Routes: Trash (Undo / Purge)
# ---------------------------------------------------------------------------

@app.get("/api/trash")
def api_trash():
    items = []
    if TRASH.exists():
        for d in sorted(TRASH.iterdir(), key=lambda p: p.name, reverse=True):
            if not d.is_dir():
                continue
            meta = load_json(d / "meta.json", None)
            if not isinstance(meta, dict):
                size, cnt = dir_size_and_count(d)
                meta = {
                    "id": d.name,
                    "type": "unknown",
                    "files": [],
                    "size": size,
                    "deleted_at": "",
                    "file_count": cnt,
                }
            meta["id"] = d.name
            items.append(meta)
    return {"items": items}


@app.post("/api/trash/{entry_id}/restore")
def api_trash_restore(entry_id: str, request: Request):
    require_admin(request)
    trash_dir = safe_child(TRASH, entry_id)
    if not trash_dir.is_dir():
        raise HTTPException(status_code=404, detail="Trash entry not found")
    meta = load_json(trash_dir / "meta.json", None)
    if not isinstance(meta, dict):
        raise HTTPException(status_code=400, detail="Trash metadata missing")

    kind = meta.get("type")
    files_dir = trash_dir / "files"

    with apps_lock():
        if kind == "app":
            folder = meta["folder"]
            dest = safe_child(REPO, folder)
            if dest.exists():
                raise HTTPException(status_code=409, detail=f"repo/{folder} already exists")
            REPO.mkdir(parents=True, exist_ok=True)
            os.replace(files_dir, dest)
            removed_mappings = meta.get("removed_mappings") or {}
            if removed_mappings:
                apps = load_json(APPS_FILE, {})
                for pkg, f in removed_mappings.items():
                    if pkg not in apps:
                        apps[pkg] = f
                save_json(APPS_FILE, apps)
            shutil.rmtree(trash_dir, ignore_errors=True)
            audit("restore_app", folder, f"from={entry_id}")
            return {"ok": True, "restored": folder}

        if kind == "apk":
            folder = meta["folder"]
            filename = meta["filename"]
            src = safe_child(files_dir, filename)
            if not src.is_file():
                raise HTTPException(status_code=404, detail="APK missing in trash entry")
            app_dir = safe_child(REPO, folder)
            app_dir.mkdir(parents=True, exist_ok=True)
            dest = safe_child(app_dir, filename)
            if dest.exists():
                raise HTTPException(status_code=409, detail=f"{folder}/{filename} already exists")
            os.replace(src, dest)
            removed_mappings = meta.get("removed_mappings") or {}
            if removed_mappings:
                apps = load_json(APPS_FILE, {})
                for pkg, f in removed_mappings.items():
                    if pkg not in apps:
                        apps[pkg] = f
                save_json(APPS_FILE, apps)
            shutil.rmtree(trash_dir, ignore_errors=True)
            audit("restore_apk", f"{folder}/{filename}", f"from={entry_id}")
            return {"ok": True, "restored": f"{folder}/{filename}"}

        if kind == "quarantine":
            filename = meta["filename"]
            src = safe_child(files_dir, filename)
            if not src.is_file():
                raise HTTPException(status_code=404, detail="File missing in trash entry")
            QUAR.mkdir(parents=True, exist_ok=True)
            dest = make_unique_path(QUAR / filename)
            os.replace(src, dest)
            shutil.rmtree(trash_dir, ignore_errors=True)
            audit("restore_quarantine", dest.name, f"from={entry_id}")
            return {"ok": True, "restored": dest.name}

    raise HTTPException(status_code=400, detail=f"Unsupported trash type: {kind}")


@app.delete("/api/trash/{entry_id}")
def api_trash_purge(entry_id: str, request: Request):
    require_admin(request)
    trash_dir = safe_child(TRASH, entry_id)
    if not trash_dir.is_dir():
        raise HTTPException(status_code=404, detail="Trash entry not found")
    meta = load_json(trash_dir / "meta.json", None)
    shutil.rmtree(trash_dir)
    if isinstance(meta, dict):
        _prune_metadata_for_trash([meta])
    audit("purge_trash", entry_id, "")
    return {"ok": True}


@app.post("/api/trash/empty")
def api_trash_empty(request: Request):
    require_admin(request)
    count = 0
    metas = []
    if TRASH.exists():
        for d in list(TRASH.iterdir()):
            if d.is_dir():
                m = load_json(d / "meta.json", None)
                if isinstance(m, dict):
                    metas.append(m)
                shutil.rmtree(d)
                count += 1
    if metas:
        _prune_metadata_for_trash(metas)
    audit("empty_trash", "trash/", f"purged={count}")
    return {"ok": True, "purged": count}


# ---------------------------------------------------------------------------
# Routes: Audit log
# ---------------------------------------------------------------------------

@app.get("/api/audit")
def api_audit(limit: int = 100):
    limit = max(1, min(limit, 500))
    if not AUDIT_LOG.exists():
        return {"entries": []}
    with open(AUDIT_LOG, "r", encoding="utf-8", errors="replace") as f:
        tail = list(deque(f, maxlen=limit))
    entries = []
    for line in reversed(tail):
        line = line.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except Exception:
            entries.append({"ts": "", "action": "raw", "target": "", "detail": line})
    return {"entries": entries}
