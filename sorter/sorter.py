#!/usr/bin/env python3
"""Sort APKs from inbox into repo/<app>/ and keep the newest KEEP versions.
Every file is handled in isolation: a bad file goes to quarantine, never blocks."""
import argparse, contextlib, fcntl, hashlib, json, os, re, signal, subprocess, tempfile, threading, time, zipfile
from pathlib import Path

DATA = Path(os.environ.get("DATA", "/data"))
KEEP = int(os.environ.get("KEEP", "2"))
SETTLE = int(os.environ.get("SETTLE_SECONDS", "60"))
INTERVAL = int(os.environ.get("SCAN_INTERVAL", "30"))
MAX_BUNDLE_EXTRACT_BYTES = int(os.environ.get("MAX_BUNDLE_EXTRACT_BYTES", str(2 * 1024 * 1024 * 1024)))
_STOP = threading.Event()
REPO, QUAR, ARCHIVE, STATE = DATA / "repo", DATA / "quarantine", DATA / "archive", DATA / "state"
APPS_FILE = STATE / "apps.json"
META_FILE = STATE / "metadata.json"
QUAR_FILE = STATE / "quarantine.json"
LOCK_FILE = STATE / "apps.json.lock"
PKG_EXTS = {".apk", ".apks", ".xapk"}

def is_pkg_file(p):
    return p.is_file() and p.suffix.lower() in PKG_EXTS and not p.name.startswith(".")

def iter_repo_pkgs(d):
    return sorted(f for f in d.iterdir() if is_pkg_file(f))

def log(msg):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), msg, flush=True)

def safe(s):
    return re.sub(r"[^\w.+]+", "_", s).strip("_")

def parse_name(stem):
    """'App Name v1.2 b3 [Premium]' -> ('App Name', ['Premium'])"""
    m = re.search(r"\s+v\d", stem) or re.search(r"\s+[\[(]", stem)
    name, rest = (stem[:m.start()], stem[m.start():]) if m else (stem, "")
    return name.strip(), re.findall(r"[\[(]([^\])]+)[\])]", rest)

def parse_badging(stdout):
    m = re.search(r"^package: name='([^']+)' versionCode='(\d*)' versionName='([^']*)'",
                  stdout, re.M)
    if not m:
        raise ValueError("aapt could not read package info")
    pkg, vc, vn = m.groups()

    label = ""
    for pat in (
        r"^application-label-en:'([^']*)'",
        r"^application-label-en-US:'([^']*)'",
        r"^application-label-en-GB:'([^']*)'",
        r"^application-label:'([^']*)'",
        r"^application:\s+label='([^']*)'",
    ):
        ml = re.search(pat, stdout, re.M)
        if ml and ml.group(1).strip():
            label = ml.group(1).strip()
            break

    ms = re.search(r"^sdkVersion:'([^']*)'", stdout, re.M)
    mt = re.search(r"^targetSdkVersion:'([^']*)'", stdout, re.M)
    mn = re.search(r"^native-code:\s*(.+)$", stdout, re.M)
    abis = re.findall(r"'([^']+)'", mn.group(1)) if mn else []

    return {
        "package": pkg,
        "version_code": int(vc or 0),
        "version_name": vn or vc,
        "label": label,
        "min_sdk": ms.group(1) if ms else "",
        "target_sdk": mt.group(1) if mt else "",
        "abis": abis,
    }

def _run_aapt(apk_path):
    r = subprocess.run(["aapt", "dump", "badging", str(apk_path)],
                       capture_output=True, text=True, errors="replace", timeout=120)
    return parse_badging(r.stdout)

def read_apk(path):
    ext = path.suffix.lower()
    if ext == ".apk":
        return _run_aapt(path)
    if ext in (".apks", ".xapk"):
        with zipfile.ZipFile(path, "r") as zf:
            infos = [zi for zi in zf.infolist() if zi.filename.lower().endswith(".apk") and not zi.is_dir()]
            if not infos:
                raise ValueError(f"{ext} archive contains no .apk files")
            # Prefer base.apk (exact or inside a folder), otherwise largest APK in the bundle.
            base = [zi for zi in infos if Path(zi.filename).name.lower() == "base.apk"]
            chosen = base[0] if base else max(infos, key=lambda zi: zi.file_size)
            if chosen.file_size > MAX_BUNDLE_EXTRACT_BYTES:
                raise ValueError(f"bundle entry {chosen.filename} exceeds extraction limit")
            with tempfile.TemporaryDirectory(prefix="apk_bundle_") as td:
                extracted = Path(td) / "base.apk"
                written = 0
                with zf.open(chosen) as src, open(extracted, "wb") as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > MAX_BUNDLE_EXTRACT_BYTES:
                            raise ValueError(f"bundle entry {chosen.filename} exceeded extraction limit")
                        dst.write(chunk)
                return _run_aapt(extracted)
    raise ValueError(f"unsupported extension: {ext}")

def load_json(p, default):
    try:
        return json.loads(p.read_text())
    except Exception:
        return default

def save_json(p, obj):
    text = json.dumps(obj, indent=1, sort_keys=True)
    fd, tmp_name = tempfile.mkstemp(dir=p.parent, prefix=p.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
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

def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()

def folder_for(apps, pkg, name):
    if pkg in apps:
        return apps[pkg], False
    base = safe(name) or pkg
    folder = base if base not in set(apps.values()) else f"{base}__{pkg}"
    apps[pkg] = folder
    return folder, True

def prune(folder, dry, planned=()):
    d = REPO / folder
    items = []
    if d.exists():
        for f in iter_repo_pkgs(d):
            m = re.search(r"_b(\d+)", f.name)
            items.append((int(m.group(1)) if m else 0, f.stat().st_mtime, f.name))
    items += [(vc, time.time(), n) for vc, n in planned]
    items.sort(reverse=True)
    removed = []
    for vc, _, name in items[KEEP:]:
        log(f"  archive {'(dry) ' if dry else ''}{folder}/{name}")
        src = d / name
        if not dry and src.exists():
            arch_dir = ARCHIVE / folder
            arch_dir.mkdir(parents=True, exist_ok=True)
            dest = arch_dir / name
            if dest.exists():
                dest = arch_dir / f"{dest.stem}_{int(time.time())}{dest.suffix}"
            os.replace(src, dest)
            removed.append(f"{folder}/{name}")
    return removed

def quarantine(path, why, dry):
    reason = str(why).strip() or type(why).__name__
    log(f"QUARANTINE {path.name}: {reason}")
    if dry:
        return
    QUAR.mkdir(parents=True, exist_ok=True)
    dest = QUAR / path.name
    if dest.exists():
        dest = QUAR / f"{int(time.time())}_{path.name}"
    os.replace(path, dest)
    with apps_lock():
        qmeta = load_json(QUAR_FILE, {})
        if not isinstance(qmeta, dict):
            qmeta = {}
        qmeta[dest.name] = {
            "reason": reason[:500],
            "original_name": path.name,
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        }
        save_json(QUAR_FILE, qmeta)

def sync_quarantine_reasons():
    if not QUAR_FILE.exists():
        return
    present = {p.name for p in QUAR.iterdir() if p.is_file() and not p.name.startswith(".")} if QUAR.exists() else set()
    with apps_lock():
        qmeta = load_json(QUAR_FILE, {})
        if not isinstance(qmeta, dict):
            return
        cleaned = {k: v for k, v in qmeta.items() if k in present}
        if cleaned != qmeta:
            save_json(QUAR_FILE, cleaned)

def process(path, dry, planned, dry_apps=None):
    name, tags = parse_name(path.stem)
    ext = path.suffix.lower()
    info = read_apk(path)
    pkg, vcode, vname = info["package"], info["version_code"], info["version_name"]
    if dry:
        folder, _ = folder_for(dry_apps, pkg, name)
        fname = f"{folder}_v{safe(vname)}_b{vcode}"
        if tags:
            fname += "_" + "-".join(safe(t) for t in tags)
        fname += ext
        log(f"{path.name}  ->  {folder}/{fname}   [{pkg}]")
        planned.setdefault(folder, []).append((vcode, fname))
        return

    src_hash = sha256(path)
    with apps_lock():
        apps = load_json(APPS_FILE, {})
        meta = load_json(META_FILE, {})
        if not isinstance(meta, dict):
            meta = {}
        meta_dirty = False

        folder, dirty = folder_for(apps, pkg, name)
        fname = f"{folder}_v{safe(vname)}_b{vcode}"
        if tags:
            fname += "_" + "-".join(safe(t) for t in tags)
        fname += ext
        dest_dir = REPO / folder
        dest = dest_dir / fname
        log(f"{path.name}  ->  {folder}/{fname}   [{pkg}]")
        dest_dir.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            if sha256(dest) == src_hash:
                log("  identical file already in repo, dropping inbox copy")
                path.unlink()
                key = f"{folder}/{dest.name}"
                if key not in meta:
                    st = dest.stat()
                    meta[key] = {**info, "size": st.st_size, "mtime": int(st.st_mtime)}
                    meta_dirty = True
                for rk in prune(folder, dry):
                    if meta.pop(rk, None) is not None:
                        meta_dirty = True
                if dirty:
                    save_json(APPS_FILE, apps)
                if meta_dirty:
                    save_json(META_FILE, meta)
                return
            dest = dest_dir / f"{dest.stem}_{src_hash[:8]}{ext}"
        os.replace(path, dest)          # same filesystem -> atomic rename
        st = dest.stat()
        meta[f"{folder}/{dest.name}"] = {**info, "size": st.st_size, "mtime": int(st.st_mtime)}
        meta_dirty = True
        if dirty:
            save_json(APPS_FILE, apps)
        for rk in prune(folder, dry):
            meta.pop(rk, None)
        if meta_dirty:
            save_json(META_FILE, meta)

def backfill_metadata():
    STATE.mkdir(parents=True, exist_ok=True)
    if not REPO.exists():
        log("repo directory missing")
        return
    with apps_lock():
        meta = load_json(META_FILE, {})
        if not isinstance(meta, dict):
            meta = {}
    targets = sorted(
        (d.name, f)
        for d in REPO.iterdir() if d.is_dir()
        for f in iter_repo_pkgs(d)
    )
    existing_keys = {f"{folder}/{f.name}" for folder, f in targets}
    updates = {}
    skipped = 0
    failed = 0
    for folder, f in targets:
        key = f"{folder}/{f.name}"
        try:
            st = f.stat()
        except OSError:
            continue
        cur = meta.get(key)
        if isinstance(cur, dict) and cur.get("size") == st.st_size and "label" in cur:
            skipped += 1
            continue
        try:
            info = read_apk(f)
            updates[key] = {**info, "size": st.st_size, "mtime": int(st.st_mtime)}
        except Exception as e:
            failed += 1
            log(f"SKIP {key}: {e}")

    with apps_lock():
        fresh = load_json(META_FILE, {})
        if not isinstance(fresh, dict):
            fresh = {}
        stale = [k for k in fresh if k not in existing_keys]
        for k in stale:
            fresh.pop(k, None)
        fresh.update(updates)
        if updates or stale or not META_FILE.exists():
            save_json(META_FILE, fresh)
    log(f"backfill complete: updated={len(updates)} skipped={skipped} failed={failed} pruned_stale={len(stale)}")

def write_index():
    idx = {}
    for d in sorted(REPO.iterdir()):
        if d.is_dir():
            idx[d.name] = {f.name: f.stat().st_size for f in iter_repo_pkgs(d)}
    idx_path = REPO / "index.json"
    if load_json(idx_path, None) != idx:
        save_json(idx_path, idx)

def scan(src, dry):
    STATE.mkdir(parents=True, exist_ok=True)
    REPO.mkdir(parents=True, exist_ok=True)
    dry_apps = load_json(APPS_FILE, {}) if dry else None
    planned, now = {}, time.time()
    files = sorted(p for p in src.iterdir()
                   if is_pkg_file(p)
                   and now - p.stat().st_mtime >= SETTLE)
    for p in files:
        try:
            process(p, dry, planned, dry_apps)
        except Exception as e:
            try:
                quarantine(p, e, dry)
            except Exception as e2:
                log(f"ERROR handling {p.name}: {e2}")
    if dry:
        for folder, pl in planned.items():
            prune(folder, True, pl)
    else:
        write_index()
        sync_quarantine_reasons()

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(DATA / "inbox"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--backfill-metadata", action="store_true")
    a = ap.parse_args()
    if a.backfill_metadata:
        backfill_metadata()
        return
    src = Path(a.src)
    if a.once or a.dry_run:
        scan(src, a.dry_run)
        return
    def _handle_stop(signum, frame):
        log(f"received signal {signum}, stopping cleanly")
        _STOP.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    log(f"watching {src} every {INTERVAL}s, keeping {KEEP} versions per app")
    while not _STOP.is_set():
        try:
            scan(src, False)
        except Exception as e:
            log(f"scan error: {e}")
        _STOP.wait(INTERVAL)

main()
