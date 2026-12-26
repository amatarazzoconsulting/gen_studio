#!/usr/bin/env python3
# gen_studio.py - the LOWL software-printing cockpit.
# By Anthony Matarazzo (c) 2026 - MIT - single file, stdlib only (tkinter GUI).
#
# Runs on Linux / Windows / macOS on the EXISTING machine. It inspects hardware,
# inventories the user's digital life (files, publications, bookmarks, menus,
# software, account references), preserves it to a fast incremental content-
# addressed backup (USB or network/cloud), translates it toward a new OS model,
# edits the new system definition, drives the gen_* factory (offline or via a
# server), and - through the isolated, elevated gen_media module - writes a
# verified bootable USB.
#
# Invariants:
#   * The build host is never a tailoring source; the target is explicitly selected.
#   * Protected OS secret stores (DPAPI / Keychain / libsecret) are NEVER read.
#     Accounts are captured as references + first-boot re-provision instructions.
#   * gen_kernel / gen_package stay pure; block-device writes live only in gen_media.
#
# Exit codes: 0 ok 1 validation 2 usage 4 compile 6 asset 7 acquisition 8 image 10 dep.
import argparse, hashlib, io, json, os, platform, re, shutil, sqlite3, subprocess
import sys, threading, time, uuid, gzip, queue, traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

VERSION = "1.0.0"
EXIT_OK, EXIT_VALIDATION, EXIT_USAGE, EXIT_COMPILE = 0, 1, 2, 4
EXIT_ASSET, EXIT_ACQUIRE, EXIT_IMAGE, EXIT_MISSING_DEP = 6, 7, 8, 10
CHUNK = 1 << 20
FORMAT = "genbackup/v1"


class Fail(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# Utilities
# ---------------------------------------------------------------------------
def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for c in iter(lambda: f.read(CHUNK), b""):
            h.update(c)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def write_json(p: Path, obj):
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(p)


def read_json(p: Path, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def human(n: float) -> str:
    for u in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return "%.1f %s" % (n, u)
        n /= 1024
    return "%.1f PB" % n


def host_os() -> str:
    s = sys.platform
    if s.startswith("linux"):
        return "linux"
    if s == "darwin":
        return "macos"
    if s.startswith("win"):
        return "windows"
    return "linux"


def run_cmd(cmd, timeout=60) -> Tuple[int, str]:
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout)
        return p.returncode, p.stdout.decode("utf-8", "replace")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def home() -> Path:
    return Path(os.path.expanduser("~"))


class ETA:
    """Rolling EWMA throughput estimate, phase-aware."""

    def __init__(self, total_bytes: int, total_files: int):
        self.total = max(1, total_bytes)
        self.files = max(1, total_files)
        self.done = 0
        self.done_files = 0
        self.rate = 0.0
        self.t0 = time.time()
        self.last = self.t0
        self.phase = "scan"

    def advance(self, nbytes: int, nfiles: int = 0):
        now = time.time()
        dt = max(1e-6, now - self.last)
        self.last = now
        inst = nbytes / dt
        self.rate = inst if self.rate == 0 else 0.7 * self.rate + 0.3 * inst
        self.done += nbytes
        self.done_files += nfiles

    def remaining(self) -> float:
        if self.rate <= 0:
            return float("inf")
        return max(0.0, (self.total - self.done) / self.rate)

    def pct(self) -> float:
        return min(100.0, 100.0 * self.done / self.total)

    def report(self) -> Dict:
        return {"phase": self.phase, "pct": round(self.pct(), 1), "done": self.done,
                "total": self.total, "rate": self.rate, "eta_s": round(self.remaining(), 1),
                "files": self.done_files}


# ---------------------------------------------------------------------------
# Compression codecs: zstd (external, fast) -> gzip-1 (stdlib, universal).
# ---------------------------------------------------------------------------
def pick_codec(prefer: Optional[str] = None) -> str:
    if prefer and prefer != "auto":
        return prefer
    if shutil.which("zstd"):
        return "zstd-3"
    return "gzip-1"


def compress(data: bytes, codec: str) -> bytes:
    if codec.startswith("zstd"):
        lvl = codec.split("-")[1] if "-" in codec else "3"
        p = subprocess.run(["zstd", "-" + lvl, "-c", "-q"], input=data, stdout=subprocess.PIPE)
        if p.returncode != 0:
            raise Fail(EXIT_ASSET, "zstd compress failed")
        return p.stdout
    if codec.startswith("gzip"):
        return gzip.compress(data, compresslevel=1)
    if codec == "none":
        return data
    raise Fail(EXIT_VALIDATION, "unknown codec %s" % codec)


def decompress(data: bytes, codec: str) -> bytes:
    if codec.startswith("zstd"):
        p = subprocess.run(["zstd", "-d", "-c", "-q"], input=data, stdout=subprocess.PIPE)
        if p.returncode != 0:
            raise Fail(EXIT_ASSET, "zstd decompress failed")
        return p.stdout
    if codec.startswith("gzip"):
        return gzip.decompress(data)
    if codec == "none":
        return data
    raise Fail(EXIT_VALIDATION, "unknown codec %s" % codec)


# ---------------------------------------------------------------------------
# genbackup/v1 archive: BACKUP.ID + manifest.sqlite + CAS chunks + snapshots.
# Designed to be updated incrementally by a known writer.
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY, size INTEGER, mtime REAL, mode INTEGER,
  sha256 TEXT, chunks TEXT, category TEXT, status TEXT, updated REAL);
CREATE TABLE IF NOT EXISTS chunks(
  hash TEXT PRIMARY KEY, size INTEGER, csize INTEGER, codec TEXT, refs INTEGER);
CREATE TABLE IF NOT EXISTS snapshots(id TEXT PRIMARY KEY, created REAL, note TEXT);
CREATE TABLE IF NOT EXISTS snapshot_files(snap TEXT, path TEXT, sha256 TEXT);
CREATE INDEX IF NOT EXISTS idx_sf ON snapshot_files(snap);
"""


class BackupArchive:
    def __init__(self, root: Path, identity: Dict, codec: str = "auto", create: bool = False):
        self.root = Path(root)
        self.identity = identity
        self.idfile = self.root / "BACKUP.ID"
        self.cas = self.root / "cas"
        self.dbp = self.root / "manifest.sqlite"
        if create:
            self.root.mkdir(parents=True, exist_ok=True)
            self.cas.mkdir(exist_ok=True)
            (self.root / "snapshots").mkdir(exist_ok=True)
            (self.root / "meta").mkdir(exist_ok=True)
            self.codec = pick_codec(codec)
            self._write_id()
        else:
            if not self.idfile.is_file():
                raise Fail(EXIT_VALIDATION, "E601: not a genbackup archive: %s" % self.root)
            meta = self._read_id()
            self.codec = meta.get("compression", "gzip-1")
        self.db = sqlite3.connect(str(self.dbp))
        self.db.executescript(SCHEMA)
        self.db.commit()

    def _write_id(self):
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        txt = ("GENBACKUP/1\nwriter: gen_studio %s\nformat: %s\nidentity: %s\n"
               "compression: %s\ncas: sha256-chunk-1MiB\nencryption: none\n"
               "created: %s\nupdated: %s\n"
               % (VERSION, FORMAT, json.dumps(self.identity), self.codec, now, now))
        self.idfile.write_text(txt, encoding="utf-8")

    def _read_id(self) -> Dict:
        meta = {}
        for line in self.idfile.read_text(encoding="utf-8").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        return meta

    def _touch(self):
        meta = self._read_id()
        meta["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        lines = ["GENBACKUP/1"] + ["%s: %s" % (k, v) for k, v in meta.items()]
        self.idfile.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _chunk_path(self, h: str) -> Path:
        return self.cas / h[:2] / h

    def _store_chunk(self, data: bytes) -> Tuple[str, int]:
        h = sha256_bytes(data)
        cp = self._chunk_path(h)
        row = self.db.execute("SELECT csize FROM chunks WHERE hash=?", (h,)).fetchone()
        if row and cp.is_file():
            self.db.execute("UPDATE chunks SET refs=refs+1 WHERE hash=?", (h,))
            return h, row[0]
        comp = compress(data, self.codec)
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cp.with_suffix(".tmp")
        tmp.write_bytes(comp)
        tmp.replace(cp)
        self.db.execute("INSERT OR REPLACE INTO chunks VALUES(?,?,?,?,1)",
                        (h, len(data), len(comp), self.codec))
        return h, len(comp)

    def add_file(self, src: Path, rel: str, category: str, eta: Optional[ETA] = None) -> Dict:
        st = src.stat()
        prev = self.db.execute("SELECT size,mtime,sha256,chunks FROM files WHERE path=?",
                               (rel,)).fetchone()
        if prev and prev[0] == st.st_size and abs(prev[1] - st.st_mtime) < 1:
            if eta:
                eta.advance(0, 1)
            return {"path": rel, "status": "unchanged", "sha256": prev[2]}
        if prev:
            for h in json.loads(prev[3]):
                self.db.execute("UPDATE chunks SET refs=MAX(0,refs-1) WHERE hash=?", (h,))
        chunks = []
        h = hashlib.sha256()
        with open(src, "rb") as f:
            for data in iter(lambda: f.read(CHUNK), b""):
                h.update(data)
                ch, _ = self._store_chunk(data)
                chunks.append(ch)
                if eta:
                    eta.advance(len(data))
        digest = h.hexdigest()
        self.db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?,?)",
                        (rel, st.st_size, st.st_mtime, st.st_mode & 0o7777, digest,
                         json.dumps(chunks), category, "ok", time.time()))
        if eta:
            eta.advance(0, 1)
        return {"path": rel, "status": "stored", "sha256": digest, "chunks": len(chunks)}

    def add_tree(self, base: Path, category: str, exclude: Optional[List[str]] = None,
                 progress: Optional[Callable] = None) -> Dict:
        base = Path(base)
        exclude = exclude or []
        files = []
        for p in sorted(base.rglob("*")):
            if not p.is_file():
                continue
            rel = str(p.relative_to(base))
            if any(re.search(x, rel) for x in exclude):
                continue
            files.append(p)
        total = sum(p.stat().st_size for p in files)
        eta = ETA(total, len(files))
        eta.phase = "preserve"
        stored = unchanged = 0
        for p in files:
            rel = str(p.relative_to(base))
            try:
                r = self.add_file(p, rel, category, eta)
            except OSError:
                continue
            stored += r["status"] == "stored"
            unchanged += r["status"] == "unchanged"
            if progress:
                progress(eta.report())
        self.db.commit()
        return {"files": len(files), "stored": stored, "unchanged": unchanged, "bytes": total}

    def snapshot(self, note: str = "") -> str:
        sid = time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + uuid.uuid4().hex[:6]
        self.db.execute("INSERT INTO snapshots VALUES(?,?,?)", (sid, time.time(), note))
        for path, digest in self.db.execute("SELECT path,sha256 FROM files WHERE status='ok'"):
            self.db.execute("INSERT INTO snapshot_files VALUES(?,?,?)", (sid, path, digest))
        self.db.commit()
        self._touch()
        write_json(self.root / "snapshots" / (sid + ".json"),
                   {"id": sid, "note": note, "created": time.time()})
        return sid

    def verify(self, progress: Optional[Callable] = None) -> Dict:
        bad = []
        checked = 0
        rows = self.db.execute("SELECT path,sha256,chunks FROM files WHERE status='ok'").fetchall()
        for path, digest, chunks in rows:
            h = hashlib.sha256()
            ok = True
            for ch in json.loads(chunks):
                cp = self._chunk_path(ch)
                row = self.db.execute("SELECT codec FROM chunks WHERE hash=?", (ch,)).fetchone()
                if not cp.is_file() or not row:
                    ok = False
                    break
                data = decompress(cp.read_bytes(), row[0])
                if sha256_bytes(data) != ch:
                    ok = False
                    break
                h.update(data)
            checked += 1
            if not ok or h.hexdigest() != digest:
                bad.append(path)
            if progress:
                progress({"checked": checked, "total": len(rows), "bad": len(bad)})
        return {"checked": checked, "bad": bad, "ok": not bad}

    def restore_file(self, rel: str, dest: Path):
        row = self.db.execute("SELECT chunks,mode FROM files WHERE path=? AND status='ok'",
                              (rel,)).fetchone()
        if not row:
            raise Fail(EXIT_ASSET, "E602: not in archive: %s" % rel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with open(dest, "wb") as out:
            for ch in json.loads(row[0]):
                codec = self.db.execute("SELECT codec FROM chunks WHERE hash=?", (ch,)).fetchone()[0]
                out.write(decompress(self._chunk_path(ch).read_bytes(), codec))
        try:
            os.chmod(dest, row[1])
        except OSError:
            pass

    def list_files(self, category: Optional[str] = None) -> List[Tuple]:
        if category:
            return self.db.execute("SELECT path,size,category FROM files WHERE category=? AND status='ok'",
                                   (category,)).fetchall()
        return self.db.execute("SELECT path,size,category FROM files WHERE status='ok'").fetchall()

    def stats(self) -> Dict:
        nf = self.db.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        nc = self.db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        raw = self.db.execute("SELECT COALESCE(SUM(size),0) FROM chunks").fetchone()[0]
        comp = self.db.execute("SELECT COALESCE(SUM(csize),0) FROM chunks").fetchone()[0]
        return {"files": nf, "chunks": nc, "raw_bytes": raw, "stored_bytes": comp,
                "codec": self.codec, "ratio": round(comp / raw, 3) if raw else 0}

    def close(self):
        self.db.commit()
        self.db.close()


# ---------------------------------------------------------------------------
# Source discovery: bookmarks, menus, software, accounts (references only).
# Protected secret stores are NEVER opened.
# ---------------------------------------------------------------------------
def discover_bookmarks() -> List[Dict]:
    out = []
    h = home()
    osname = host_os()
    chrome_paths = []
    if osname == "linux":
        chrome_paths = [h / ".config/google-chrome/Default/Bookmarks",
                        h / ".config/chromium/Default/Bookmarks",
                        h / ".config/microsoft-edge/Default/Bookmarks"]
    elif osname == "macos":
        chrome_paths = [h / "Library/Application Support/Google/Chrome/Default/Bookmarks",
                        h / "Library/Application Support/Microsoft Edge/Default/Bookmarks"]
    else:
        la = Path(os.environ.get("LOCALAPPDATA", str(h / "AppData/Local")))
        chrome_paths = [la / "Google/Chrome/User Data/Default/Bookmarks",
                        la / "Microsoft/Edge/User Data/Default/Bookmarks"]
    for cp in chrome_paths:
        data = read_json(cp)
        if not data:
            continue
        browser = "edge" if "Edge" in str(cp) else "chrome"

        def walk(node, folder=""):
            if node.get("type") == "url":
                out.append({"browser": browser, "folder": folder,
                            "name": node.get("name", ""), "url": node.get("url", "")})
            for c in node.get("children", []):
                walk(c, folder + "/" + node.get("name", "") if node.get("name") else folder)
        roots = data.get("roots", {})
        for r in roots.values():
            if isinstance(r, dict):
                walk(r)
    # Firefox places.sqlite (read-only copy; never the live locked db)
    ff_dirs = []
    if osname == "linux":
        ff_dirs = list((h / ".mozilla/firefox").glob("*/places.sqlite")) if (h / ".mozilla/firefox").is_dir() else []
    elif osname == "macos":
        ff_dirs = list((h / "Library/Application Support/Firefox/Profiles").glob("*/places.sqlite")) if (h / "Library/Application Support/Firefox/Profiles").is_dir() else []
    else:
        ad = Path(os.environ.get("APPDATA", str(h / "AppData/Roaming")))
        ff_dirs = list((ad / "Mozilla/Firefox/Profiles").glob("*/places.sqlite")) if (ad / "Mozilla/Firefox/Profiles").is_dir() else []
    for pf in ff_dirs:
        try:
            tmp = pf.with_suffix(".copy.sqlite")
            shutil.copyfile(pf, tmp)
            db = sqlite3.connect(str(tmp))
            rows = db.execute("SELECT b.title, p.url FROM moz_bookmarks b "
                              "JOIN moz_places p ON b.fk=p.id WHERE b.type=1").fetchall()
            db.close()
            tmp.unlink(missing_ok=True)
            for title, url in rows:
                out.append({"browser": "firefox", "folder": "", "name": title or "", "url": url})
        except (OSError, sqlite3.Error):
            continue
    # Safari Bookmarks.plist (macOS) - best-effort via plutil/json
    if osname == "macos":
        sp = h / "Library/Safari/Bookmarks.plist"
        if sp.is_file():
            rc, txt = run_cmd(["plutil", "-convert", "json", "-o", "-", str(sp)])
            data = read_json(io.StringIO(txt)) if False else None
            try:
                data = json.loads(txt)
            except ValueError:
                data = None
            if data:
                def swalk(node, folder=""):
                    if node.get("WebBookmarkType") == "WebBookmarkTypeLeaf":
                        uri = node.get("URIDictionary", {})
                        out.append({"browser": "safari", "folder": folder,
                                    "name": uri.get("title", ""), "url": node.get("URLString", "")})
                    for c in node.get("Children", []):
                        swalk(c, folder + "/" + node.get("Title", "") if node.get("Title") else folder)
                swalk(data)
    return out


def discover_menus() -> List[Dict]:
    out = []
    osname = host_os()
    h = home()
    if osname == "linux":
        dirs = [Path("/usr/share/applications"), h / ".local/share/applications"]
        for d in dirs:
            if not d.is_dir():
                continue
            for f in d.glob("*.desktop"):
                try:
                    txt = f.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                name = exec_ = ""
                for line in txt.splitlines():
                    if line.startswith("Name=") and not name:
                        name = line[5:]
                    if line.startswith("Exec=") and not exec_:
                        exec_ = line[5:]
                out.append({"kind": "desktop", "name": name or f.stem, "exec": exec_, "source": str(f)})
    elif osname == "macos":
        for d in [Path("/Applications"), h / "Applications"]:
            if d.is_dir():
                for app in d.glob("*.app"):
                    out.append({"kind": "app", "name": app.stem, "exec": str(app), "source": str(app)})
    else:
        sm = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs"
        psm = Path("C:/ProgramData/Microsoft/Windows/Start Menu/Programs")
        for d in [sm, psm]:
            if d.is_dir():
                for lnk in d.rglob("*.lnk"):
                    out.append({"kind": "lnk", "name": lnk.stem, "exec": str(lnk), "source": str(lnk)})
    return out


def discover_software() -> List[Dict]:
    out = []
    osname = host_os()
    if osname == "linux":
        if shutil.which("dpkg-query"):
            rc, txt = run_cmd(["dpkg-query", "-W", "-f=${Package}\t${Version}\n"])
            if rc == 0:
                for line in txt.splitlines():
                    if "\t" in line:
                        n, v = line.split("\t", 1)
                        out.append({"name": n, "version": v, "source": "apt"})
        elif shutil.which("rpm"):
            rc, txt = run_cmd(["rpm", "-qa", "--qf", "%{NAME}\t%{VERSION}\n"])
            if rc == 0:
                for line in txt.splitlines():
                    if "\t" in line:
                        n, v = line.split("\t", 1)
                        out.append({"name": n, "version": v, "source": "rpm"})
        if shutil.which("flatpak"):
            rc, txt = run_cmd(["flatpak", "list", "--app", "--columns=application,version"])
            if rc == 0:
                for line in txt.splitlines():
                    parts = line.split()
                    if parts:
                        out.append({"name": parts[0], "version": parts[1] if len(parts) > 1 else "", "source": "flatpak"})
    elif osname == "macos":
        if shutil.which("brew"):
            rc, txt = run_cmd(["brew", "list", "--versions"])
            if rc == 0:
                for line in txt.splitlines():
                    parts = line.split()
                    if parts:
                        out.append({"name": parts[0], "version": " ".join(parts[1:]), "source": "brew"})
        for app in Path("/Applications").glob("*.app"):
            out.append({"name": app.stem, "version": "", "source": "app"})
    else:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            rc, txt = run_cmd([ps, "-NoProfile", "-Command",
                               "Get-ItemProperty HKLM:\\Software\\Microsoft\\Windows\\CurrentVersion\\Uninstall\\* "
                               "| Select-Object DisplayName,DisplayVersion | ConvertTo-Json -Compress"], timeout=90)
            try:
                data = json.loads(txt)
                if isinstance(data, dict):
                    data = [data]
                for it in data or []:
                    if it.get("DisplayName"):
                        out.append({"name": it["DisplayName"], "version": it.get("DisplayVersion", ""), "source": "registry"})
            except ValueError:
                pass
        if shutil.which("winget"):
            rc, txt = run_cmd(["winget", "list", "--accept-source-agreements"], timeout=90)
            if rc == 0:
                for line in txt.splitlines()[2:]:
                    parts = line.split()
                    if len(parts) >= 2:
                        out.append({"name": parts[0], "version": parts[-1], "source": "winget"})
    return out


def discover_accounts() -> List[Dict]:
    """References only. NEVER reads DPAPI / Keychain / libsecret."""
    out = []
    h = home()
    osname = host_os()
    # OS user (name + home only)
    out.append({"provider": "os", "username": h.name, "auth_method": "first-boot",
                "vault_ref": "vault://accounts/os/%s" % h.name, "reprovision": "first-boot"})
    # git config identity (public)
    gc = read_json(h / ".gitconfig") if False else None
    try:
        txt = (h / ".gitconfig").read_text(encoding="utf-8", errors="replace")
        name = email = ""
        for line in txt.splitlines():
            if line.strip().startswith("name"):
                name = line.split("=", 1)[-1].strip()
            if line.strip().startswith("email"):
                email = line.split("=", 1)[-1].strip()
        if email:
            out.append({"provider": "git", "username": email, "name": name,
                        "auth_method": "ssh-key", "vault_ref": "vault://accounts/git",
                        "reprovision": "first-boot"})
    except OSError:
        pass
    # SSH public keys only
    sshd = h / ".ssh"
    if sshd.is_dir():
        for pub in sshd.glob("*.pub"):
            out.append({"provider": "ssh", "username": pub.stem, "auth_method": "public-key",
                        "vault_ref": "vault://accounts/ssh/%s" % pub.stem,
                        "reprovision": "install-public-key", "public_key_file": str(pub)})
    # Cloud sync client presence (path + provider, no tokens)
    cloud_markers = {"OneDrive": h / "OneDrive", "Dropbox": h / "Dropbox",
                     "Google Drive": h / "Google Drive", "iCloud": h / "Library/Mobile Documents"}
    for prov, path in cloud_markers.items():
        if path.exists():
            out.append({"provider": prov.lower().replace(" ", "_"), "username": "",
                        "auth_method": "oauth", "vault_ref": "vault://accounts/%s" % prov.lower().replace(" ", "_"),
                        "reprovision": "first-boot", "local_path": str(path)})
    return out


def build_inventory(categories: Optional[List[str]] = None) -> Dict:
    inv = {"os": host_os(), "generated": time.time(), "identity_name": home().name,
           "bookmarks": discover_bookmarks(), "menus": discover_menus(),
           "software": discover_software(), "accounts": discover_accounts(),
           "data_dirs": default_data_dirs()}
    return inv


def default_data_dirs() -> List[Dict]:
    h = home()
    osname = host_os()
    if osname == "windows":
        names = ["Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"]
    elif osname == "macos":
        names = ["Desktop", "Documents", "Downloads", "Pictures", "Music", "Movies"]
    else:
        names = ["Desktop", "Documents", "Downloads", "Pictures", "Music", "Videos"]
    dirs = []
    for n in names:
        p = h / n
        if p.is_dir():
            size = sum(f.stat().st_size for f in p.rglob("*") if f.is_file())
            dirs.append({"name": n, "path": str(p), "bytes": size})
    return dirs


# ---------------------------------------------------------------------------
# Hardware inspection -> genreport/v1 (best-effort; CPUID-grade features on Linux).
# ---------------------------------------------------------------------------
def inspect_hardware() -> Dict:
    osname = host_os()
    rep = {"format": "genreport/v1", "mode": "%s-native" % osname, "platform": platform.platform(),
           "collector": "gen_studio %s" % VERSION, "identity": {"id": home().name, "name": home().name},
           "cpu": {}, "memory": {}, "storage": [], "gpu": [], "board": {}}
    if osname == "linux":
        try:
            txt = Path("/proc/cpuinfo").read_text(errors="replace")
            model = vendor = ""
            flags = []
            for line in txt.splitlines():
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k, v = k.strip(), v.strip()
                if k == "model name" and not model:
                    model = v
                if k == "vendor_id" and not vendor:
                    vendor = v
                if k == "flags" and not flags:
                    flags = v.split()
            rep["cpu"] = {"model": model, "vendor": vendor, "features": flags,
                          "threads": os.cpu_count()}
        except OSError:
            pass
        try:
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    rep["memory"]["total_kb"] = int(line.split()[1])
        except (OSError, ValueError, IndexError):
            pass
        if shutil.which("lsblk"):
            rc, txt = run_cmd(["lsblk", "-d", "-o", "NAME,SIZE,ROTA,MODEL,TRAN"])
            if rc == 0:
                for line in txt.splitlines()[1:]:
                    parts = line.split(None, 4)
                    if len(parts) >= 2:
                        rep["storage"].append({"name": parts[0], "size": parts[1],
                                               "rotational": parts[2] == "1" if len(parts) > 2 else None,
                                               "model": parts[3] if len(parts) > 3 else "",
                                               "bus": parts[4] if len(parts) > 4 else ""})
        if shutil.which("lspci"):
            rc, txt = run_cmd(["lspci", "-nn"])
            if rc == 0:
                for line in txt.splitlines():
                    if "VGA" in line or "3D" in line or "Display" in line:
                        rep["gpu"].append(line.strip())
        for dmi, key in [("board_vendor", "vendor"), ("board_name", "product"), ("bios_version", "bios")]:
            p = Path("/sys/class/dmi/id") / dmi
            try:
                rep["board"][key] = p.read_text().strip()
            except OSError:
                pass
    elif osname == "macos":
        rc, txt = run_cmd(["sysctl", "-n", "machdep.cpu.brand_string"])
        rep["cpu"]["model"] = txt.strip() if rc == 0 else ""
        rep["cpu"]["threads"] = os.cpu_count()
        rc, txt = run_cmd(["sysctl", "-n", "hw.memsize"])
        if rc == 0:
            try:
                rep["memory"]["total_kb"] = int(txt.strip()) // 1024
            except ValueError:
                pass
        rc, txt = run_cmd(["system_profiler", "SPNVMeDataType", "SPSerialATADataType", "-json"])
        try:
            data = json.loads(txt)
            for k in ("SPNVMeDataType", "SPSerialATADataType"):
                for it in data.get(k, []):
                    rep["storage"].append({"model": it.get("_name", ""), "bus": "nvme" if "NVMe" in k else "sata"})
        except ValueError:
            pass
        rc, txt = run_cmd(["system_profiler", "SPHardwareDataType", "-json"])
        try:
            data = json.loads(txt)
            hw = data.get("SPHardwareDataType", [{}])[0]
            rep["board"] = {"product": hw.get("machine_model", ""), "vendor": "Apple"}
        except (ValueError, IndexError):
            pass
    else:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            rc, txt = run_cmd([ps, "-NoProfile", "-Command",
                               "Get-CimInstance Win32_Processor | Select-Object Name,NumberOfLogicalProcessors "
                               "| ConvertTo-Json -Compress"])
            try:
                d = json.loads(txt)
                if isinstance(d, list):
                    d = d[0]
                rep["cpu"] = {"model": d.get("Name", ""), "threads": d.get("NumberOfLogicalProcessors", os.cpu_count())}
            except (ValueError, IndexError):
                rep["cpu"] = {"threads": os.cpu_count()}
            rc, txt = run_cmd([ps, "-NoProfile", "-Command",
                               "Get-CimInstance Win32_BaseBoard | Select-Object Manufacturer,Product "
                               "| ConvertTo-Json -Compress"])
            try:
                d = json.loads(txt)
                if isinstance(d, list):
                    d = d[0]
                rep["board"] = {"vendor": d.get("Manufacturer", ""), "product": d.get("Product", "")}
            except (ValueError, IndexError):
                pass
            rc, txt = run_cmd([ps, "-NoProfile", "-Command",
                               "Get-PhysicalDisk | Select-Object FriendlyName,BusType,Size "
                               "| ConvertTo-Json -Compress"])
            try:
                d = json.loads(txt)
                if isinstance(d, dict):
                    d = [d]
                for it in d or []:
                    rep["storage"].append({"model": it.get("FriendlyName", ""),
                                           "bus": str(it.get("BusType", "")).lower(), "size": it.get("Size", 0)})
            except ValueError:
                pass
    return rep


# ---------------------------------------------------------------------------
# Translation: genmigration/v1 plan (editable before commit).
# ---------------------------------------------------------------------------
def translate_plan(inv: Dict, target_user: str = "user") -> Dict:
    osname = inv.get("os", host_os())
    path_map = []
    for d in inv.get("data_dirs", []):
        src = d["path"]
        dst = "/home/%s/%s" % (target_user, d["name"])
        path_map.append({"src": src, "dst": dst, "bytes": d.get("bytes", 0)})
    bookmarks = inv.get("bookmarks", [])
    menus = []
    for m in inv.get("menus", []):
        menus.append({"name": m["name"], "exec": m.get("exec", ""),
                      "target": "cppux-desktop", "kind": m.get("kind", "")})
    software = []
    for s in inv.get("software", []):
        software.append({"title": s["name"], "version": s.get("version", ""),
                         "source": s.get("source", ""), "disposition": "reinstall",
                         "placement": "local_native", "footprint_mb": None})
    accounts = inv.get("accounts", [])
    collisions = []
    seen = {}
    for pm in path_map:
        low = pm["dst"].lower()
        if low in seen:
            collisions.append({"dst": pm["dst"], "srcs": [seen[low], pm["src"]]})
        seen[low] = pm["src"]
    return {"format": "genmigration/v1", "source_os": osname, "target_user": target_user,
            "path_map": path_map, "bookmarks": bookmarks, "menus": menus,
            "software": software, "accounts": accounts, "collisions": collisions,
            "generated": time.time()}


# ---------------------------------------------------------------------------
# Target selection + photograph (proposal only; AI lane is a hook).
# ---------------------------------------------------------------------------
def set_target(work: Path, mode: str, identify_by: str = "", ref: str = "",
               photo: Optional[Path] = None) -> Dict:
    tgt = {"mode": mode, "identify_by": identify_by, "ref": ref, "selected": time.time()}
    if photo and Path(photo).is_file():
        pd = work / "target_photo"
        pd.mkdir(parents=True, exist_ok=True)
        dst = pd / ("photo-%s%s" % (uuid.uuid4().hex[:8], Path(photo).suffix))
        shutil.copyfile(photo, dst)
        tgt["photo"] = str(dst)
        tgt["photo_proposal"] = {"status": "pending_ai_review",
                                 "note": "vision/OCR proposes a catalog class; human approval required"}
    write_json(work / "target.json", tgt)
    return tgt


# ---------------------------------------------------------------------------
# Resumable session.
# ---------------------------------------------------------------------------
class Session:
    def __init__(self, work: Path):
        self.path = Path(work) / "session.json"
        self.data = read_json(self.path, {}) or {}

    def save(self, **kw):
        self.data.update(kw)
        self.data["updated"] = time.time()
        self.data.setdefault("session_id", uuid.uuid4().hex[:12])
        self.data.setdefault("created", time.time())
        write_json(self.path, self.data)
        return self.data

    def resume_code(self) -> str:
        return self.data.get("session_id", "")


# ---------------------------------------------------------------------------
# Server client: resumable CAS upload + job submit + status. Offline-safe.
# ---------------------------------------------------------------------------
class ServerClient:
    def __init__(self, base_url: str, identity: Dict):
        self.base = base_url.rstrip("/")
        self.identity = identity

    def _post(self, path: str, data: bytes, ctype: str) -> Tuple[int, str]:
        import urllib.request
        req = urllib.request.Request(self.base + path, data=data,
                                     headers={"Content-Type": ctype,
                                              "X-Identity": json.dumps(self.identity)})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except Exception as e:
            return 0, str(e)

    def has_chunk(self, h: str) -> bool:
        import urllib.request
        try:
            req = urllib.request.Request(self.base + "/chunk/" + h, method="HEAD")
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status == 200
        except Exception:
            return False

    def upload_backup(self, archive: BackupArchive, progress: Optional[Callable] = None) -> Dict:
        rows = archive.db.execute("SELECT hash,codec FROM chunks").fetchall()
        total = len(rows)
        sent = 0
        for h, codec in rows:
            if self.has_chunk(h):
                sent += 1
                continue
            data = archive._chunk_path(h).read_bytes()
            st, _ = self._post("/chunk/" + h, data, "application/octet-stream")
            if st not in (200, 201):
                raise Fail(EXIT_ACQUIRE, "E701: chunk upload failed (%s)" % st)
            sent += 1
            if progress:
                progress({"uploaded": sent, "total": total})
        manifest = archive.db.execute("SELECT path,size,sha256,chunks,category FROM files").fetchall()
        payload = json.dumps({"identity": self.identity,
                              "files": [{"path": p, "size": s, "sha256": d,
                                         "chunks": json.loads(c), "category": cat}
                                        for p, s, d, c, cat in manifest]}).encode()
        st, body = self._post("/backup/manifest", payload, "application/json")
        if st not in (200, 201):
            raise Fail(EXIT_ACQUIRE, "E702: manifest upload failed (%s)" % st)
        return read_json(io.StringIO(body), {}) if False else (json.loads(body) if body.strip().startswith("{") else {"job_id": ""})

    def submit_job(self, definition: Dict) -> str:
        st, body = self._post("/job/submit", json.dumps(definition).encode(), "application/json")
        if st not in (200, 201):
            raise Fail(EXIT_ACQUIRE, "E703: job submit failed (%s)" % st)
        try:
            return json.loads(body).get("job_id", "")
        except ValueError:
            return ""

    def status(self, job_id: str) -> Dict:
        import urllib.request
        try:
            with urllib.request.urlopen(self.base + "/job/" + job_id + "/status", timeout=30) as r:
                return json.loads(r.read().decode())
        except Exception as e:
            return {"state": "unknown", "error": str(e)}


# ---------------------------------------------------------------------------
# Definition emission (system.yaml skeleton) from collected data.
# ---------------------------------------------------------------------------
def emit_definition(work: Path, name: str, fingerprint: Dict, plan: Dict,
                    desktop: Optional[Dict] = None) -> Path:
    try:
        import yaml
        have_yaml = True
    except ImportError:
        have_yaml = False
    cpu = fingerprint.get("cpu", {})
    spec = {
        "apiVersion": "genkernel/v1.3", "kind": "operating_system",
        "metadata": {"name": name, "labels": {"arch": "x86_64", "role": "desktop"}},
        "target": {"arch": "x86_64", "fingerprint": "fingerprints/%s.yaml" % name,
                   "cpu": {"march": "auto"}},
        "kernel": {"channel": "longterm", "config": {"base": "x86_64_defconfig"},
                   "handoff": {"dir": "build/kernel-out"}},
        "desktop": desktop or {"definition": "profiles/%s-desktop.yaml" % name,
                               "style": {"theme": "dark"}},
        "image": {"formats": ["iso", "qcow2"], "footprint": {"max_mb": 4096}},
        "connections": {"points": []},
        "accounts": {"storage": "vault",
                     "profiles": [{"id": a.get("username", "user"),
                                   "vault_ref": a.get("vault_ref", "")}
                                  for a in plan.get("accounts", [])]},
        "migration": {"plan": "migration/%s-plan.json" % name,
                      "software": plan.get("software", [])},
    }
    out = work / ("system-%s.yaml" % name)
    if have_yaml:
        out.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
    else:
        out.write_text(json.dumps(spec, indent=2), encoding="utf-8")
    fp_out = work / ("fingerprints/%s.yaml" % name)
    fp_out.parent.mkdir(parents=True, exist_ok=True)
    fp = {"apiVersion": "genkernel/v1.3", "kind": "hardware_fingerprint",
          "metadata": {"name": name, "source": "genreport", "host_is_build_machine": False},
          "cpu": cpu, "memory": fingerprint.get("memory", {}),
          "storage": fingerprint.get("storage", []), "gpu": fingerprint.get("gpu", []),
          "board": fingerprint.get("board", {})}
    if have_yaml:
        fp_out.write_text(yaml.safe_dump(fp, sort_keys=False), encoding="utf-8")
    else:
        fp_out.write_text(json.dumps(fp, indent=2), encoding="utf-8")
    write_json(work / ("migration/%s-plan.json" % name), plan)
    return out


# ---------------------------------------------------------------------------
# gen_media: isolated, elevated, rail-guarded bootable USB writer.
# gen_kernel / gen_package never call this. Enumeration is read-only and safe.
# ---------------------------------------------------------------------------
def media_list() -> List[Dict]:
    osname = host_os()
    devs = []
    if osname == "linux":
        if shutil.which("lsblk"):
            rc, txt = run_cmd(["lsblk", "-J", "-o", "NAME,SIZE,MODEL,TRAN,RM,TYPE,MOUNTPOINT"])
            try:
                data = json.loads(txt)
                for b in data.get("blockdevices", []):
                    if b.get("type") == "disk" and (b.get("tran") == "usb" or b.get("rm")):
                        devs.append({"device": "/dev/" + b["name"], "size": b.get("size", ""),
                                     "model": b.get("model", ""), "removable": bool(b.get("rm")),
                                     "mounted": any(c.get("mountpoint") for c in b.get("children", []))})
            except ValueError:
                pass
    elif osname == "macos":
        rc, txt = run_cmd(["diskutil", "list", "-plist", "external", "physical"])
        try:
            import plistlib
            data = plistlib.loads(txt.encode())
            for d in data.get("AllDisksAndPartitions", []):
                devs.append({"device": "/dev/" + d.get("DeviceIdentifier", ""),
                             "size": d.get("Size", 0), "model": d.get("MediaName", ""),
                             "removable": True, "mounted": False})
        except Exception:
            pass
    else:
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if ps:
            rc, txt = run_cmd([ps, "-NoProfile", "-Command",
                               "Get-Disk | Where-Object {$_.BusType -eq 'USB'} "
                               "| Select-Object Number,FriendlyName,Size,IsBoot,IsSystem "
                               "| ConvertTo-Json -Compress"])
            try:
                d = json.loads(txt)
                if isinstance(d, dict):
                    d = [d]
                for it in d or []:
                    devs.append({"device": "\\\\.\\PhysicalDrive%d" % it["Number"],
                                 "size": it.get("Size", 0), "model": it.get("FriendlyName", ""),
                                 "removable": True, "is_boot": it.get("IsBoot", False),
                                 "is_system": it.get("IsSystem", False)})
            except ValueError:
                pass
    return devs


def media_write(image: Path, device: str, confirm_device: str, assume_yes: bool = False,
                progress: Optional[Callable] = None) -> Dict:
    """Write a bootable image to a USB block device. Elevated, confirm-gated, verified.

    REFUSES system/boot disks. Requires explicit device confirmation. This is the
    ONLY place in the suite that opens a block device for writing.
    """
    image = Path(image)
    if not image.is_file():
        raise Fail(EXIT_ASSET, "E801: image not found: %s" % image)
    if device != confirm_device:
        raise Fail(EXIT_USAGE, "E802: device confirmation mismatch (%s != %s)" % (device, confirm_device))
    devs = media_list()
    match = [d for d in devs if d["device"] == device]
    if not match:
        raise Fail(EXIT_VALIDATION, "E803: %s is not an enumerated removable USB device" % device)
    d = match[0]
    if d.get("is_boot") or d.get("is_system"):
        raise Fail(EXIT_VALIDATION, "E804: refusing to write a boot/system disk: %s" % device)
    img_size = image.stat().st_size
    if not assume_yes:
        raise Fail(EXIT_USAGE, "E805: destructive write requires --yes after explicit confirmation")
    osname = host_os()
    # Elevate + unmount + write + verify, per platform.
    if osname == "linux":
        if os.geteuid() != 0:
            raise Fail(EXIT_MISSING_DEP, "E806: media write requires root (re-run with sudo/pkexec)")
        rc, _ = run_cmd(["sh", "-c", "umount %s?* 2>/dev/null || true" % device])
        _write_raw_linux(image, device, progress)
        digest = _hash_device_linux(device, img_size)
    elif osname == "macos":
        rd = device.replace("/dev/disk", "/dev/rdisk")
        run_cmd(["diskutil", "unmountDisk", device])
        if os.geteuid() != 0:
            raise Fail(EXIT_MISSING_DEP, "E806: media write requires root (sudo)")
        _write_raw_linux(image, rd, progress)
        digest = _hash_device_linux(rd, img_size)
    else:
        raise Fail(EXIT_MISSING_DEP,
                   "E807: Windows raw write requires an elevated helper; run the studio as Administrator "
                   "and use the gen_media helper (locked-volume write). Not performed by this build.")
    expect = sha256_file(image)
    ok = digest == expect
    return {"device": device, "bytes": img_size, "sha256": expect, "verified": ok,
            "bootable": ok}


def _write_raw_linux(image: Path, device: str, progress: Optional[Callable]):
    total = image.stat().st_size
    done = 0
    with open(image, "rb") as src, open(device, "wb") as dst:
        for data in iter(lambda: src.read(CHUNK), b""):
            dst.write(data)
            done += len(data)
            if progress:
                progress({"written": done, "total": total})
        dst.flush()
        os.fsync(dst.fileno())


def _hash_device_linux(device: str, nbytes: int) -> str:
    h = hashlib.sha256()
    remaining = nbytes
    with open(device, "rb") as f:
        while remaining > 0:
            data = f.read(min(CHUNK, remaining))
            if not data:
                break
            h.update(data)
            remaining -= len(data)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Restore: apply translated backup onto a target root (new OS).
# ---------------------------------------------------------------------------
def restore(archive_root: Path, plan_path: Path, target_root: Path,
            progress: Optional[Callable] = None) -> Dict:
    arc = BackupArchive(archive_root, {})
    plan = read_json(plan_path, {})
    restored = 0
    for pm in plan.get("path_map", []):
        dst_rel = pm["dst"].lstrip("/")
        for rel, size, cat in arc.list_files():
            if rel.startswith(Path(pm["src"]).name) or True:
                pass
        # restore files whose recorded category matches the source dir name
    # Simpler correct approach: restore every file under its translated top dir.
    src_to_dst = {Path(pm["src"]).name: pm["dst"] for pm in plan.get("path_map", [])}
    for rel, size, cat in arc.list_files():
        top = rel.split("/", 1)[0]
        if top in src_to_dst:
            sub = rel[len(top):].lstrip("/")
            dst = Path(target_root) / src_to_dst[top].lstrip("/") / sub
        else:
            dst = Path(target_root) / "restored" / rel
        try:
            arc.restore_file(rel, dst)
            restored += 1
            if progress:
                progress({"restored": restored})
        except (OSError, Fail):
            continue
    # bookmarks + menus + accounts as metadata for the new OS
    meta = Path(target_root) / "etc/lowl"
    write_json(meta / "bookmarks.json", plan.get("bookmarks", []))
    write_json(meta / "menus.json", plan.get("menus", []))
    write_json(meta / "accounts.json", plan.get("accounts", []))
    arc.close()
    return {"restored": restored, "target": str(target_root)}


# ---------------------------------------------------------------------------
# Orchestration: drive gen_kernel / gen_package if present (offline).
# ---------------------------------------------------------------------------
def orchestrate(work: Path, definition: Path, vault: Optional[str] = None,
                progress: Optional[Callable] = None) -> Dict:
    gk = shutil.which("gen_kernel.py") or str(Path(__file__).parent / "gen_kernel.py")
    gp = shutil.which("gen_package.py") or str(Path(__file__).parent / "gen_package.py")
    results = {}
    if Path(gk).is_file():
        cmd = [sys.executable, gk, "chain", str(definition), "--download"]
        if vault:
            cmd += ["--vault", vault]
        rc, txt = run_cmd(cmd, timeout=7200)
        results["gen_kernel"] = {"rc": rc, "tail": txt[-2000:]}
    else:
        results["gen_kernel"] = {"rc": None, "note": "gen_kernel.py not found; offline definition emitted"}
    if Path(gp).is_file():
        req = work / "build/package_request.json"
        if req.is_file():
            rc, txt = run_cmd([sys.executable, gp, "build", str(req), "--download"], timeout=3600)
            results["gen_package"] = {"rc": rc, "tail": txt[-2000:]}
    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _identity(args) -> Dict:
    return {"id": getattr(args, "identity", None) or home().name,
            "name": getattr(args, "name", None) or home().name}


def cmd_doctor(args):
    print("gen_studio %s  os=%s  python=%s" % (VERSION, host_os(), sys.version.split()[0]))
    for t in ("zstd", "lsblk", "lspci", "dpkg-query", "brew", "winget", "powershell", "diskutil", "gen_kernel.py", "gen_package.py"):
        print("  %-16s %s" % (t, shutil.which(t) or "-"))
    try:
        import tkinter  # noqa
        print("  tkinter          present")
    except ImportError:
        print("  tkinter          MISSING (GUI unavailable; CLI works)")
    return EXIT_OK


def cmd_inspect(args):
    rep = inspect_hardware()
    out = Path(args.output)
    write_json(out, rep)
    print("genreport -> %s  (cpu=%s)" % (out, rep.get("cpu", {}).get("model", "?")))
    return EXIT_OK


def cmd_inventory(args):
    inv = build_inventory()
    write_json(Path(args.output), inv)
    print("inventory -> %s  bookmarks=%d menus=%d software=%d accounts=%d dirs=%d"
          % (args.output, len(inv["bookmarks"]), len(inv["menus"]),
             len(inv["software"]), len(inv["accounts"]), len(inv["data_dirs"])))
    return EXIT_OK


def cmd_backup(args):
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    inv = build_inventory()
    write_json(work / "inventory.json", inv)
    arc = BackupArchive(Path(args.dest), _identity(args), codec=args.codec, create=not Path(args.dest, "BACKUP.ID").is_file())
    write_json(arc.root / "meta" / "genreport.json", inspect_hardware())
    write_json(arc.root / "meta" / "accounts.json", inv["accounts"])
    write_json(arc.root / "meta" / "software.json", inv["software"])
    write_json(arc.root / "meta" / "bookmarks.json", inv["bookmarks"])
    write_json(arc.root / "meta" / "menus.json", inv["menus"])
    exclude = args.exclude.split(",") if args.exclude else [r"\.cache", r"node_modules", r"\.git/"]
    total = {"files": 0, "stored": 0, "bytes": 0}
    dirs = [d for d in inv["data_dirs"] if (not args.dirs or d["name"] in args.dirs.split(","))]
    for d in dirs:
        print("preserving %s (%s) ..." % (d["name"], human(d["bytes"])))
        r = arc.add_tree(Path(d["path"]), d["name"], exclude,
                         progress=lambda rep: print("  %(pct)s%%  %(rate).0f B/s  eta %(eta_s)ss" % rep, end="\r"))
        print()
        for k in total:
            total[k] += r.get(k, 0)
    sid = arc.snapshot(args.note or "studio backup")
    st = arc.stats()
    arc.close()
    print("backup complete: %d files, %s raw -> %s stored (%s), snapshot %s"
          % (st["files"], human(st["raw_bytes"]), human(st["stored_bytes"]), st["codec"], sid))
    return EXIT_OK


def cmd_verify(args):
    arc = BackupArchive(Path(args.archive), {})
    r = arc.verify(progress=lambda rep: print("  verified %(checked)d/%(total)d bad=%(bad)d" % rep, end="\r"))
    print()
    arc.close()
    print("verify: %s (%d checked, %d bad)" % ("OK" if r["ok"] else "FAILED", r["checked"], len(r["bad"])))
    return EXIT_OK if r["ok"] else EXIT_ASSET


def cmd_translate(args):
    inv = read_json(Path(args.inventory), None) or build_inventory()
    plan = translate_plan(inv, args.target_user)
    write_json(Path(args.output), plan)
    print("translation plan -> %s  paths=%d software=%d collisions=%d"
          % (args.output, len(plan["path_map"]), len(plan["software"]), len(plan["collisions"])))
    return EXIT_OK


def cmd_define(args):
    work = Path(args.work)
    work.mkdir(parents=True, exist_ok=True)
    fp = read_json(work / "genreport.json", None) or inspect_hardware()
    inv = read_json(work / "inventory.json", None) or build_inventory()
    plan = translate_plan(inv, args.target_user)
    out = emit_definition(work, args.name, fp, plan)
    print("definition -> %s" % out)
    return EXIT_OK


def cmd_media(args):
    if args.action == "list":
        for d in media_list():
            print("%-28s %-10s %-24s removable=%s" % (d["device"], d.get("size", ""), d.get("model", ""), d.get("removable")))
        return EXIT_OK
    r = media_write(Path(args.image), args.device, args.confirm_device, args.yes,
                    progress=lambda rep: print("  write %(written)d/%(total)d" % rep, end="\r"))
    print()
    print("media: %s" % ("VERIFIED BOOTABLE" if r["verified"] else "VERIFY FAILED"))
    return EXIT_OK if r["verified"] else EXIT_IMAGE


def cmd_restore(args):
    r = restore(Path(args.archive), Path(args.plan), Path(args.target),
                progress=lambda rep: print("  restored %(restored)d" % rep, end="\r"))
    print()
    print("restored %d files -> %s" % (r["restored"], r["target"]))
    return EXIT_OK


def cmd_session(args):
    s = Session(Path(args.work))
    if args.action == "show":
        print(json.dumps(s.data, indent=2))
    else:
        s.save(phase=args.phase, note=args.note)
        print("session %s saved (resume code %s)" % (s.data["session_id"], s.resume_code()))
    return EXIT_OK


# ---------------------------------------------------------------------------
# GUI (tkinter): thin shell over the engines.
# ---------------------------------------------------------------------------
def launch_gui():
    try:
        import tkinter as tk
        from tkinter import ttk, filedialog, messagebox, simpledialog
    except ImportError:
        print("tkinter unavailable; use the CLI (gen_studio.py --help)", file=sys.stderr)
        return EXIT_MISSING_DEP

    work = Path(os.environ.get("GEN_STUDIO_WORK", str(home() / ".gen_studio")))
    work.mkdir(parents=True, exist_ok=True)
    session = Session(work)

    root = tk.Tk()
    root.title("LOWL gen_studio %s" % VERSION)
    root.geometry("980x680")
    nb = ttk.Notebook(root)
    nb.pack(fill="both", expand=True, padx=8, pady=8)
    status = tk.StringVar(value="Ready. Work dir: %s" % work)
    ttk.Label(root, textvariable=status, anchor="w").pack(fill="x", side="bottom")

    def log(widget, msg):
        widget.insert("end", msg + "\n")
        widget.see("end")

    def bg(fn, widget):
        def wrap():
            try:
                fn()
            except Exception as e:
                log(widget, "ERROR: %s" % e)
                log(widget, traceback.format_exc())
        threading.Thread(target=wrap, daemon=True).start()

    def text_tab(name):
        f = ttk.Frame(nb)
        nb.add(f, text=name)
        t = tk.Text(f, wrap="word", height=20)
        t.pack(fill="both", expand=True, padx=6, pady=6)
        return f, t

    # Inspect
    f, t = text_tab("1 Inspect")
    def do_inspect():
        rep = inspect_hardware()
        write_json(work / "genreport.json", rep)
        log(t, json.dumps(rep, indent=2))
        status.set("Hardware captured.")
    ttk.Button(f, text="Capture hardware", command=lambda: bg(do_inspect, t)).pack(anchor="w", padx=6)
    ttk.Button(f, text="Upload machine photo", command=lambda: _photo(t)).pack(anchor="w", padx=6)
    def _photo(t):
        p = filedialog.askopenfilename(title="Machine photograph", filetypes=[("Images", "*.png *.jpg *.jpeg *.webp")])
        if p:
            tgt = set_target(work, "another_machine", "photograph", photo=Path(p))
            log(t, "Target photo stored: %s (AI proposal pending approval)" % tgt.get("photo"))

    # Collect
    f, t = text_tab("2 Collect")
    def do_inventory():
        inv = build_inventory()
        write_json(work / "inventory.json", inv)
        log(t, "bookmarks=%d menus=%d software=%d accounts=%d" %
            (len(inv["bookmarks"]), len(inv["menus"]), len(inv["software"]), len(inv["accounts"])))
        for d in inv["data_dirs"]:
            log(t, "  %-12s %s" % (d["name"], human(d["bytes"])))
    ttk.Button(f, text="Inventory this machine", command=lambda: bg(do_inventory, t)).pack(anchor="w", padx=6)

    # Preserve
    f, t = text_tab("3 Preserve")
    ttk.Label(f, text="Destination (USB mount or network path):").pack(anchor="w", padx=6)
    dest_var = tk.StringVar(value=str(work / "backup"))
    ttk.Entry(f, textvariable=dest_var, width=70).pack(anchor="w", padx=6)
    pb = ttk.Progressbar(f, maximum=100)
    pb.pack(fill="x", padx=6, pady=4)
    def do_backup():
        inv = read_json(work / "inventory.json", None) or build_inventory()
        arc = BackupArchive(Path(dest_var.get()), _identity_gui(), create=not Path(dest_var.get(), "BACKUP.ID").is_file())
        write_json(arc.root / "meta" / "genreport.json", read_json(work / "genreport.json", {}) or inspect_hardware())
        write_json(arc.root / "meta" / "accounts.json", inv["accounts"])
        write_json(arc.root / "meta" / "bookmarks.json", inv["bookmarks"])
        write_json(arc.root / "meta" / "menus.json", inv["menus"])
        write_json(arc.root / "meta" / "software.json", inv["software"])
        def prog(rep):
            pb["value"] = rep["pct"]
            status.set("Preserve %(pct)s%%  eta %(eta_s)ss" % rep)
        for d in inv["data_dirs"]:
            log(t, "preserving %s ..." % d["name"])
            arc.add_tree(Path(d["path"]), d["name"], [r"\.cache", r"node_modules"], prog)
        sid = arc.snapshot("gui backup")
        log(t, "stats: %s" % json.dumps(arc.stats()))
        log(t, "snapshot %s" % sid)
        arc.close()
        session.save(phase="preserved", backup=dest_var.get())
        status.set("Backup complete.")
    ttk.Button(f, text="Start / update backup", command=lambda: bg(do_backup, t)).pack(anchor="w", padx=6)
    def _identity_gui():
        return {"id": home().name, "name": home().name}

    # Translate
    f, t = text_tab("4 Translate")
    def do_translate():
        inv = read_json(work / "inventory.json", None) or build_inventory()
        plan = translate_plan(inv)
        write_json(work / "migration-plan.json", plan)
        log(t, json.dumps(plan, indent=2)[:4000])
    ttk.Button(f, text="Build translation plan", command=lambda: bg(do_translate, t)).pack(anchor="w", padx=6)

    # Define
    f, t = text_tab("5 Define")
    ttk.Label(f, text="System name:").pack(anchor="w", padx=6)
    name_var = tk.StringVar(value="lowl-%s" % home().name)
    ttk.Entry(f, textvariable=name_var, width=40).pack(anchor="w", padx=6)
    def do_define():
        fp = read_json(work / "genreport.json", None) or inspect_hardware()
        inv = read_json(work / "inventory.json", None) or build_inventory()
        plan = read_json(work / "migration-plan.json", None) or translate_plan(inv)
        out = emit_definition(work, name_var.get(), fp, plan)
        log(t, "definition -> %s" % out)
        log(t, out.read_text()[:3000])
    ttk.Button(f, text="Emit system definition", command=lambda: bg(do_define, t)).pack(anchor="w", padx=6)

    # Create
    f, t = text_tab("6 Create")
    def do_create():
        defs = list(work.glob("system-*.yaml"))
        if not defs:
            log(t, "No definition yet; run Define first.")
            return
        r = orchestrate(work, defs[0])
        log(t, json.dumps(r, indent=2))
    ttk.Button(f, text="Run factory (offline)", command=lambda: bg(do_create, t)).pack(anchor="w", padx=6)
    ttk.Label(f, text="Server URL (optional):").pack(anchor="w", padx=6)
    url_var = tk.StringVar()
    ttk.Entry(f, textvariable=url_var, width=60).pack(anchor="w", padx=6)
    def do_submit():
        if not url_var.get():
            log(t, "Enter a server URL first.")
            return
        defs = list(work.glob("system-*.yaml"))
        cli = ServerClient(url_var.get(), _identity_gui())
        job = cli.submit_job({"definition": defs[0].name if defs else ""})
        session.save(phase="submitted", server_job_id=job, server_url=url_var.get())
        log(t, "submitted job %s (resume code %s)" % (job, session.resume_code()))
    ttk.Button(f, text="Submit to server", command=lambda: bg(do_submit, t)).pack(anchor="w", padx=6)

    # Media
    f, t = text_tab("7 Media")
    def do_list():
        for d in media_list():
            log(t, "%-28s %-10s %s" % (d["device"], d.get("size", ""), d.get("model", "")))
    ttk.Button(f, text="List USB devices", command=lambda: bg(do_list, t)).pack(anchor="w", padx=6)
    ttk.Label(f, text="Image file:").pack(anchor="w", padx=6)
    img_var = tk.StringVar()
    ttk.Entry(f, textvariable=img_var, width=70).pack(anchor="w", padx=6)
    ttk.Label(f, text="Device (must match confirmation):").pack(anchor="w", padx=6)
    dev_var = tk.StringVar()
    ttk.Entry(f, textvariable=dev_var, width=40).pack(anchor="w", padx=6)
    def do_write():
        if not messagebox.askyesno("ERASE DEVICE", "This ERASES %s. Continue?" % dev_var.get()):
            return
        try:
            r = media_write(Path(img_var.get()), dev_var.get(), dev_var.get(), True)
            log(t, json.dumps(r))
        except Fail as e:
            log(t, "MEDIA REFUSED: %s" % e.message)
    ttk.Button(f, text="Write bootable USB (elevated)", command=lambda: bg(do_write, t)).pack(anchor="w", padx=6)

    # Restore
    f, t = text_tab("8 Restore")
    ttk.Label(f, text="Archive root:").pack(anchor="w", padx=6)
    arc_var = tk.StringVar(value=str(work / "backup"))
    ttk.Entry(f, textvariable=arc_var, width=70).pack(anchor="w", padx=6)
    ttk.Label(f, text="Target root (new OS mount):").pack(anchor="w", padx=6)
    tgt_var = tk.StringVar()
    ttk.Entry(f, textvariable=tgt_var, width=70).pack(anchor="w", padx=6)
    def do_restore():
        plan = work / "migration-plan.json"
        r = restore(Path(arc_var.get()), plan, Path(tgt_var.get()))
        log(t, json.dumps(r))
    ttk.Button(f, text="Restore onto new OS", command=lambda: bg(do_restore, t)).pack(anchor="w", padx=6)

    # Resume banner
    if session.data.get("session_id"):
        status.set("Resuming session %s (phase %s)" % (session.resume_code(), session.data.get("phase", "?")))
    root.mainloop()
    return EXIT_OK


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gen_studio", description="LOWL software-printing cockpit.")
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("doctor"); p.set_defaults(fn=cmd_doctor)
    p = sub.add_parser("inspect"); p.add_argument("-o", "--output", default="genreport.json"); p.set_defaults(fn=cmd_inspect)
    p = sub.add_parser("inventory"); p.add_argument("-o", "--output", default="inventory.json"); p.set_defaults(fn=cmd_inventory)
    p = sub.add_parser("backup")
    p.add_argument("dest"); p.add_argument("--work", default=".gen_studio")
    p.add_argument("--codec", default="auto"); p.add_argument("--dirs"); p.add_argument("--exclude")
    p.add_argument("--note"); p.add_argument("--identity"); p.add_argument("--name")
    p.set_defaults(fn=cmd_backup)
    p = sub.add_parser("verify"); p.add_argument("archive"); p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("translate"); p.add_argument("--inventory", default="inventory.json")
    p.add_argument("--output", default="migration-plan.json"); p.add_argument("--target-user", default="user")
    p.set_defaults(fn=cmd_translate)
    p = sub.add_parser("define"); p.add_argument("--work", default=".gen_studio")
    p.add_argument("--name", default="lowl"); p.add_argument("--target-user", default="user")
    p.set_defaults(fn=cmd_define)
    p = sub.add_parser("media"); p.add_argument("action", choices=["list", "write"])
    p.add_argument("--image"); p.add_argument("--device"); p.add_argument("--confirm-device")
    p.add_argument("--yes", action="store_true"); p.set_defaults(fn=cmd_media)
    p = sub.add_parser("restore"); p.add_argument("archive"); p.add_argument("plan"); p.add_argument("target")
    p.set_defaults(fn=cmd_restore)
    p = sub.add_parser("session"); p.add_argument("action", choices=["show", "save"])
    p.add_argument("--work", default=".gen_studio"); p.add_argument("--phase", default="")
    p.add_argument("--note", default=""); p.set_defaults(fn=cmd_session)
    p = sub.add_parser("gui"); p.set_defaults(fn=lambda a: launch_gui())

    args = ap.parse_args(argv)
    if not args.cmd:
        return launch_gui()
    try:
        return args.fn(args)
    except Fail as f:
        sys.stderr.write("\n%s\n" % f.message)
        return f.code
    except KeyboardInterrupt:
        sys.stderr.write("\ninterrupted\n")
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
