"""TruckListen - liest nur offizielle .scs-Dateien aus dem ETS2-Installationsordner."""
import ctypes, hashlib, json, math, os, queue, re, shutil, subprocess, sys, tempfile, threading, time, struct, traceback, urllib.request, zipfile, zlib
import tkinter as tk
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
import unicodedata
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
import tkinter.font as tkfont

try:  # In-Game-Overlay liegt in overlay.py neben dieser Datei
    import overlay
except Exception:
    overlay = None
OVERLAY_OUTDATED = False
if overlay is not None and getattr(overlay, "OVERLAY_API", 0) != 2:  # veraltete overlay.py nicht laden
    overlay, OVERLAY_OUTDATED = None, True

# Windows-DPI-Awareness aktivieren, bevor Tk-Fenster erzeugt werden.
if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

VERSION = "6.3.9"
DATA_FORMAT = 2  # 2 = Fährdaten mit Wasser-km; altes Format wird beim nächsten Prüfen neu gelesen
APP = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "TruckListen"
DATA, CONFIG, LOG = APP / "daten.json", APP / "config.json", APP / "truckliste.log"
GAMES = {
    "ets2": {"code": "ets2", "label": "ETS2", "folder": "Euro Truck Simulator 2", "appid": "227300",
             "file": "daten.json", "game": "game", "stamp": "stempel", "trailer": "trailer"},
    "ats": {"code": "ats", "label": "ATS", "folder": "American Truck Simulator", "appid": "270880",
            "file": "daten_ats.json", "game": "game_ats", "stamp": "stempel_ats", "trailer": "trailer_ats"}}
SPIEL = GAMES["ets2"]

def select_game(code):
    """Schaltet Ordner, Mods und Datendatei um. ETS2- und ATS-Daten bleiben getrennt."""
    global SPIEL, DATA
    SPIEL = GAMES.get(code, GAMES["ets2"])
    DATA = APP / SPIEL["file"]
GAME = ""  # wird automatisch gesucht
TIMEOUT = 1200  # Sekunden pro Archiv

def log(text):
    APP.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(str(text).rstrip() + "\n")

def load(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"{path.name} unlesbar: {e}")
        return default

def save(path, obj):
    APP.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)

def hidden(args, timeout, **kw):
    """Einziger Weg, externe Programme zu starten: immer ohne Konsolenfenster."""
    if os.name == "nt":
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kw.update(startupinfo=si, creationflags=subprocess.CREATE_NO_WINDOW)
    kw.setdefault("stdout", subprocess.PIPE)
    return subprocess.run(args, stdin=subprocess.DEVNULL, stderr=subprocess.STDOUT,
                          timeout=timeout, **kw)

def remove(path):
    """Löscht Ordner/Datei, auch schreibgeschützte; Fehlschläge landen nur im Log."""
    def retry(func, name, _):
        try:
            os.chmod(name, 0o700)
            func(name)
        except OSError as e:
            log(f"Nicht gelöscht: {name}: {e}")
    if path.is_dir():
        shutil.rmtree(path, onerror=retry)
    elif path.exists():
        retry(os.unlink, path, None)

def game_packs(game):
    packs = [p for p in (game / "def.scs", game / "base_map.scs") if p.is_file()]
    # Reine Optik- und LKW-Pakete enthalten keine Städte, Fähren oder Firmen
    return packs + [p for p in sorted(game.glob("dlc_*.scs"))
                    if not re.search(r"dlc_(flags_|phys_flags|daf_|man_|volvo_fh|iveco|renault|scania|actros|goodyear|michelin|rocket)"
                                     r"|paint|tuning|metallics|_rims", p.name.lower())]

def fingerprint(game):
    return {p.name.lower(): p.stat().st_size for p in game_packs(Path(game))}

def game_executable(game, code):
    exe = "eurotrucks2.exe" if code == "ets2" else "amtrucks.exe"
    return Path(game) / "bin" / "win_x64" / exe

def basis_path(code):
    return app_dir() / ("daten_basis_ets2.json" if code == "ets2" else "daten_basis_ats.json")

def quick_check(cfg):
    """Sekundenschneller Abgleich nur mit dem jeweils gewählten Spiel."""
    game = Path(cfg.get("game", ""))
    if not game_executable(game, SPIEL["code"]).is_file():
        raise RuntimeError(SPIEL["label"] + " nicht gefunden - bitte den passenden Spielordner unter „Einstellungen“ wählen.")
    data = load(DATA, {})
    if data.get("fmt") != DATA_FORMAT:  # altes Format: Fährdaten (Wasser-km) neu einlesen
        return None
    if "pos" not in data:  # Städte-Positionen für die Live-Erkennung einmalig nachlesen
        return None
    old = data.get("stand")
    if not data.get("depots") or not old:  # ohne Kartendaten neu einlesen
        return None
    if not (game / "def.scs").is_file():
        raise RuntimeError(SPIEL["label"] + "-Dateien nicht gefunden - bitte den passenden Spielordner wählen.")
    now = fingerprint(game)
    changed = sorted(n for n, size in now.items() if old.get(n) != size)
    missing = sorted(set(old) - set(now))
    if changed or missing or mod_stand(cfg["game"]) != data.get("mods", []):  # neu einlesen, damit die Liste zu seinen DLCs passt
        return None
    return "Geprüft: Die Liste passt zu deinem Spiel."

AUTHOR = "Sven Schulz (Sam Robinson)"
CHANNELS = {"main": "Stabil (main)", "vorab-test": "Beta (vorab-test)"}

def channel_url(channel):
    channel = channel if channel in CHANNELS else "main"
    return f"https://raw.githubusercontent.com/wolf5512/TruckListen/{channel}/version.json"

UPDATE_URL = channel_url("main")

def documents():
    if os.name == "nt":
        buf = ctypes.create_unicode_buffer(300)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
            return Path(buf.value)
    return Path.home() / "Documents"

def mod_sources(game):
    """{Paketname wie in profile.sii: [Dateien/Ordner]} aus Mod-Ordner und Workshop."""
    found = {}
    local = documents() / SPIEL["folder"] / "mod"
    if local.is_dir():
        for f in sorted(local.iterdir()):
            if f.is_dir() or f.suffix.lower() in (".scs", ".zip"):
                found[f.name if f.is_dir() else f.stem] = [f]
    shop = Path(game).parent.parent / "workshop" / "content" / SPIEL["appid"]
    if game and shop.is_dir():
        for item in sorted(shop.iterdir()):
            if not (item.name.isdigit() and item.is_dir()):
                continue
            files = [f for f in sorted(item.iterdir()) if f.suffix.lower() in (".scs", ".zip")
                     or (f.is_dir() and ((f / "def").is_dir() or (f / "map").is_dir()))]
            files = [f for f in files if f.stem.lower() == "universal"] or files[-1:]  # eine Version
            if files:
                found[f"mod_workshop_package.{int(item.name):016X}"] = files
    return found

def active_mods():
    """Aktive Mods des zuletzt benutzten Profils. None = profile.sii nicht lesbar (verschlüsselt)."""
    roots = [documents() / SPIEL["folder"]]
    steam = roots[0].parent  # Steam-Cloud-Profile liegen unter Steam/userdata
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = Path(winreg.QueryValueEx(key, "SteamPath")[0])
    except (ImportError, OSError):
        pass
    roots += list(steam.glob(f"userdata/*/{SPIEL['appid']}/remote"))
    profiles = [p for r in roots for pattern in ("profiles/*/profile.sii", "steam_profiles/*/profile.sii")
                for p in r.glob(pattern)]
    if not profiles:
        return None
    try:
        text = max(profiles, key=lambda p: p.stat().st_mtime).read_bytes()
    except OSError:
        return None
    if not text.lstrip(b"\xef\xbb\xbf").startswith(b"SiiNunit"):
        return None
    entries = re.findall(r'active_mods\[(\d+)\]\s*:\s*"([^"|]+)', text.decode("utf-8", "replace"))
    return [name for _, name in sorted(entries, key=lambda e: int(e[0]))]

def mod_files(game):
    """(Dateien in Ladereihenfolge, Hinweis). Ohne lesbares Profil wird nicht geraten."""
    sources = mod_sources(game)
    if not sources:
        return [], ""
    active = active_mods()
    if active is None:
        return [], "Mods nicht berücksichtigt: profile.sii ist nicht lesbar (verschlüsselt)."
    by_name = {k.lower(): v for k, v in sources.items()}
    return [f for name in active for f in by_name.get(name.lower(), [])], ""

def mod_stand(game):
    return [[f.name, f.stat().st_size] for f in mod_files(game)[0]]

def stamp(cfg):
    """Größe und Datum aller Spiel- und Mod-Dateien: ändert sich nichts, wird nicht geprüft."""
    game = Path(cfg["game"])
    files = game_packs(game) if cfg["game"] else []
    files += [f for group in mod_sources(cfg["game"]).values() for f in group]
    mark = []
    for f in files:
        try:
            st = f.stat()
            mark.append([str(f), st.st_size, int(st.st_mtime)])
        except OSError:
            pass
    active = active_mods()
    return hashlib.sha256(json.dumps([mark, active]).encode()).hexdigest()

RAM_SECTORS = {}
RAM_PRIORITY, RAM_ORDER = {}, threading.local()  # höhere Paketnummer (Mod) gewinnt
RAM_SECTORS_LOCK = threading.Lock()
SECTOR_RE = re.compile(r"^sec[+-]\d{4}[+-]\d{4}\.base$", re.I)

def keep_sector(name, data):
    if SECTOR_RE.match(Path(name).name):
        with RAM_SECTORS_LOCK:
            key = f"{Path(name).parent.name}/{Path(name).name}".lower().lstrip("/")
            number = getattr(RAM_ORDER, "number", 0)  # Pakete laufen parallel, daher nach Nummer
            if number >= RAM_PRIORITY.get(key, -1):
                RAM_PRIORITY[key] = number
                RAM_SECTORS[key] = (Path(name).name, data)
        return True
    return False

def extract_mod(path, target):
    """Zip, HashFS oder Ordner; Kartensektoren bleiben ausschließlich im RAM."""
    if path.is_dir():
        count = 0
        for top in ("def", "map"):
            source = path / top
            if not source.is_dir():
                continue
            if top == "def":
                shutil.copytree(source, target / top, dirs_exist_ok=True)
                count += sum(1 for f in source.rglob("*") if f.is_file())
            else:
                for f in source.rglob("*"):
                    if f.is_file() and SECTOR_RE.match(f.name):
                        try:
                            keep_sector(f.relative_to(path).as_posix(), f.read_bytes())
                            count += 1
                        except OSError as e:
                            log(f"Kartensektor {f}: {e}")
        return count
    with open(path, "rb") as f:
        magic = f.read(4)
    if magic == b"SCS#":
        return unpack_hashfs(path, target)
    count = 0
    with zipfile.ZipFile(path) as z:
        for name in z.namelist():
            parts = name.split("/")
            if (name.endswith("/") or ".." in parts or any(c in name for c in "\\:")
                    or parts[0] not in ("def", "map") or not wanted(name, False)):
                continue
            data = z.read(name)
            if parts[0] == "map" and keep_sector(name, data):
                count += 1
                continue
            dest = target / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            count += 1
    return count

def app_dir():
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent

# ---- Direktes Lesen der .scs-Archive (HashFS v2); Format nach sk-zk/TruckLib.HashFs (GPL-2.0); CityHash (c) Google, MIT ----
M = 0xFFFFFFFFFFFFFFFF
K0, K1, K2, K3 = 0xc3a5c85c97cb3127, 0xb492b66fbe98f273, 0x9ae16a3b2f90404f, 0xc949d7c7509e6557

def cityhash64(s):
    """CityHash64 Version 1.0, wie SCS sie für Dateipfade verwendet."""
    n = len(s)
    u64 = lambda i: int.from_bytes(s[i:i + 8], "little")
    rot = lambda v, r: v if r == 0 else ((v >> r) | (v << (64 - r))) & M
    mix = lambda v: v ^ (v >> 47)
    def h16(u, v):
        a = ((u ^ v) * 0x9ddfea08eb382d69) & M
        b = ((v ^ mix(a)) * 0x9ddfea08eb382d69) & M
        return (mix(b) * 0x9ddfea08eb382d69) & M
    def weak(i, a, b):
        w, x, y, z = u64(i), u64(i + 8), u64(i + 16), u64(i + 24)
        a = (a + w) & M
        b = rot((b + a + z) & M, 21)
        c = a
        a = (a + x + y) & M
        b = (b + rot(a, 44)) & M
        return (a + z) & M, (b + c) & M
    if n <= 16:
        if n > 8:
            a, b = u64(0), u64(n - 8)
            return h16(a, rot((b + n) & M, n % 64)) ^ b
        if n >= 4:
            return h16((n + (int.from_bytes(s[:4], "little") << 3)) & M, int.from_bytes(s[n - 4:], "little"))
        if n:
            y, z = s[0] + (s[n >> 1] << 8), n + (s[n - 1] << 2)
            return (mix(((y * K2) ^ (z * K3)) & M) * K2) & M
        return K2
    if n <= 32:
        a, b, c, e = (u64(0) * K1) & M, u64(8), (u64(n - 8) * K2) & M, (u64(n - 16) * K0) & M
        return h16((rot((a - b) & M, 43) + rot(c, 30) + e) & M, (a + rot(b ^ K3, 20) - c + n) & M)
    if n <= 64:
        z = u64(24)
        a = (u64(0) + (n + u64(n - 16)) * K0) & M
        b, c = rot((a + z) & M, 52), rot(a, 37)
        a = (a + u64(8)) & M
        c = (c + rot(a, 7)) & M
        a = (a + u64(16)) & M
        vf, vs = (a + z) & M, (b + rot(a, 31) + c) & M
        a, z = (u64(16) + u64(n - 32)) & M, u64(n - 8)
        b, c = rot((a + z) & M, 52), rot(a, 37)
        a = (a + u64(n - 24)) & M
        c = (c + rot(a, 7)) & M
        a = (a + u64(n - 16)) & M
        wf, ws = (a + z) & M, (b + rot(a, 31) + c) & M
        r = mix(((vf + ws) * K2 + (wf + vs) * K0) & M)
        return (mix((r * K0 + vs) & M) * K2) & M
    x, y = u64(n - 40), (u64(n - 16) + u64(n - 56)) & M
    z = h16((u64(n - 48) + n) & M, u64(n - 24))
    v, w = weak(n - 64, n, z), weak(n - 32, (y + K1) & M, x)
    x = (x * K1 + u64(0)) & M
    for pos in range(0, (n - 1) & ~63, 64):
        x = (rot((x + y + v[0] + u64(pos + 8)) & M, 37) * K1) & M
        y = (rot((y + v[1] + u64(pos + 48)) & M, 42) * K1) & M
        x ^= w[1]
        y = (y + v[0] + u64(pos + 40)) & M
        z = (rot((z + w[0]) & M, 33) * K1) & M
        v = weak(pos, (v[1] * K1) & M, (x + w[0]) & M)
        w = weak(pos + 32, (z + w[1]) & M, (y + u64(pos + 16)) & M)
        z, x = x, z
    return h16((h16(v[0], w[0]) + mix(y) * K1 + z) & M, (h16(v[1], w[1]) + x) & M)

def wanted(path, is_dir):
    top, *rest = path.split("/")
    if top == "def":
        return not rest or rest[0].lower().startswith(WANTED)
    return top == "map" and (is_dir or bool(
        re.match(r"^sec[+-]\d{4}[+-]\d{4}\.base$", path.rsplit("/", 1)[-1].lower())))

def unpack_hashfs(pack, target):
    """Liest nur die benötigten Dateien aus einem Archiv. Gibt deren Anzahl zurück."""
    with open(pack, "rb") as f:
        head = f.read(44)
        magic, version, salt, method = struct.unpack_from("<4sHH4s", head)
        if magic != b"SCS#" or version not in (1, 2) or method != b"CITY":
            raise ValueError(f"unbekanntes Format {magic} v{version} {method}")
        if version == 2:
            _, elen, _, mlen, estart, mstart = struct.unpack_from("<IIIIQQ", head, 12)
        def table(start, length):
            f.seek(start)
            return zlib.decompress(f.read(length))
        if version == 2:
            entries = {h: (i, c) for h, i, c, _ in struct.iter_unpack("<QIHH", table(estart, elen))}
            meta = table(mstart, mlen)
        else:
            number, start = struct.unpack_from("<IQ", head, 12)
            f.seek(start)
            entries = {e[0]: e for e in struct.iter_unpack("<QQIIII", f.read(32 * number))}

        def read(path):
            found = entries.get(cityhash64(((str(salt) if salt else "") + path).encode("utf-8")))
            if not found:
                return None
            if version == 1:
                _, offset, flags, _, size, csize = found
                if flags & 8:  # verschlüsselt
                    return None
                f.seek(offset)
                return zlib.decompress(f.read(csize)) if flags & 2 else f.read(size)
            pos = found[0] * 4
            kind = meta[pos + 3]
            if kind not in (128, 129):
                return None
            comp, size, _, block = struct.unpack_from("<IIII", meta, pos + 4 * found[1])
            f.seek(block * 16)
            if comp & 0x10000000:  # komprimiert
                return zlib.decompress(f.read(comp & 0x0FFFFFFF))
            return f.read(size & 0x0FFFFFFF)

        todo, files = [""], 0
        if read("") is None:
            todo = ["def", "map"]
        while todo:
            folder = todo.pop()
            listing = read(folder)
            if listing is None:
                continue
            if version == 2:
                total = int.from_bytes(listing[:4], "little")
                pos, names = 4 + total, []
                for length in listing[4:4 + total]:
                    names.append(listing[pos:pos + length].decode("utf-8"))
                    pos += length
            else:
                names = ["/" + n[1:] if n.startswith("*") else n for n in listing.decode("utf-8").split()]
            for name in names:
                is_dir = name.startswith("/")
                name = name.lstrip("/")
                if name in ("", ".", "..") or any(c in name for c in "\\/:"):
                    continue
                path = f"{folder}/{name}" if folder else name
                if (folder == "" and name not in ("def", "map")) or not wanted(path, is_dir):
                    continue
                if is_dir:
                    todo.append(path)
                    continue
                data = read(path)
                if data is not None:
                    if path.startswith("map/") and keep_sector(path, data):
                        files += 1
                        continue
                    dest = target / path
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(data)
                    files += 1
    return files

def extract(cfg, out, status):
    with RAM_SECTORS_LOCK:
        RAM_SECTORS.clear()
        RAM_PRIORITY.clear()
    game, tool = Path(cfg["game"]), Path(cfg["extractor"])
    packs = game_packs(game)
    if not (game / "def.scs").is_file():
        raise RuntimeError(f"def.scs nicht gefunden in {game}")
    mods, note = mod_files(cfg["game"])
    if note:
        log(note)
    packs += mods  # aktive Mods nach dem Spiel, damit sie überschreiben
    errors, start = [], time.time()
    parts = out / "_teile"

    def unpack(number, pack):
        RAM_ORDER.number = number
        target = parts / f"{number:03}"
        target.mkdir(parents=True)
        ok = False
        try:
            reader = extract_mod if pack in mods else unpack_hashfs
            log(f"{pack.name}: {reader(pack, target)} Dateien gelesen")
            ok = True
        except Exception as e:
            log(f"{pack.name}: direktes Lesen fehlgeschlagen: {e}")
            if tool.is_file() and pack not in mods:  # freiwillige Reserve aus den Einstellungen
                try:
                    r = hidden([str(tool), str(pack), str(target)], TIMEOUT, cwd=str(target))
                    ok = not r.returncode
                except (subprocess.TimeoutExpired, OSError) as e2:
                    log(f"{pack.name}: {e2}")
        for item in target.iterdir():  # nur def/ und map/ behalten
            if item.name.lower() not in ("def", "map"):
                remove(item)
        if (target / "def").is_dir():
            for item in (target / "def").iterdir():
                if not item.name.lower().startswith(WANTED):
                    remove(item)
        return ok

    workers = max(2, min(8, os.cpu_count() or 4))
    with ThreadPoolExecutor(workers) as pool:
        jobs = {pool.submit(unpack, n, pack): pack for n, pack in enumerate(packs)}
        for done, job in enumerate(as_completed(jobs), 1):
            if not job.result() and jobs[job] not in mods:
                errors.append(jobs[job].name)
            status(f"Entpacke {done}/{len(packs)} ({workers} gleichzeitig, seit {int(time.time() - start) // 60} Min.)")
    status("Füge entpackte Dateien zusammen ...")
    for target in sorted(parts.iterdir()):  # Reihenfolge wie bisher: späteres Archiv überschreibt
        for file in target.rglob("*"):
            if file.is_file():
                dest = out / file.relative_to(target)
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(file, dest)
    remove(parts)
    return errors

WANTED = ("city", "cargo", "ferry", "company", "map_data")

BLOCK = re.compile(r"\b(city_data|cargo_data|ferry_data|ferry_connection)\s*:\s*([\w.]+)\s*\{([^{}]{0,4000})\}")

def field(body, key):
    m = re.search(rf'\b{key}\s*:\s*"?([^"\r\n]*)', str(body or ""))
    return m.group(1).strip() if m else ""

def parse(out, status=lambda s: None):
    d = {"cities": {}, "cargo": {}, "ports": {}, "links": [], "companies": {}}
    files = [p for p in (out / "def").rglob("*") if p.suffix.lower() in (".sii", ".sui")
             and p.relative_to(out / "def").parts[0].lower().startswith(WANTED)]
    def read_text(path):
        try:
            if path.stat().st_size > 2_000_000:  # riesige Mod-Dateien überspringen
                log(f"Übersprungen (über 2 MB): {path}")
                return None
            return path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as e:
            log(f"Lesefehler {path}: {e}")
            return None

    workers = min(4, os.cpu_count() or 2)
    with ThreadPoolExecutor(workers) as pool:
        for start in range(0, len(files), 400):  # blockweise lesen, damit der Speicher begrenzt bleibt
            chunk = files[start:start + 400]
            for offset, text in enumerate(pool.map(read_text, chunk)):
                number, path = start + offset, chunk[offset]
                if number % 200 == 0:
                    status(f"Werte Spieldateien aus: {number} von {len(files)}")
                if text is None:
                    continue
                parse_text(d, out, path, text)
    return d

def parse_text(d, out, path, text):
        text = re.sub(r"(?m)^\s*(#|//).*$", "", text)
        for kind, ident, body in BLOCK.findall(text):
            parts = ident.split(".")
            if kind == "city_data":
                d["cities"][parts[-1]] = field(body, "city_name") or parts[-1]
            elif kind == "cargo_data":
                d["cargo"][parts[-1]] = {
                    "bodies": re.findall(r"body_types\[\d*\]\s*:\s*(\w+)", body),
                    "adr": field(body, "adr_class"),
                    "groups": re.findall(r"group\[\d*\]\s*:\s*(\w+)", body)}
            elif kind == "ferry_data":
                d["ports"][parts[-1]] = field(body, "ferry_name") or parts[-1]
            elif len(parts) >= 3:
                d["links"].append(parts[-2:])
                if kind == "ferry_connection":  # Wasser-km der Überfahrt, Schlüssel Start|Ziel
                    km = re.search(r"\bdistance\s*:\s*([\d.]+)", body)
                    if km:
                        d.setdefault("ferry_km", {})[f"{parts[-2]}|{parts[-1]}"] = int(float(km.group(1)))
        rel = [s.lower() for s in path.relative_to(out / "def").parts]
        if len(rel) == 4 and rel[0] == "company" and rel[2] in ("editor", "in", "out"):
            c = d["companies"].setdefault(rel[1], {"cities": [], "in": [], "out": []})
            if rel[2] == "editor":
                m = re.search(r"\bcity\s*:\s*([\w.]+)", text)
                key, value = "cities", (m.group(1) if m else path.stem).split(".")[-1]
            else:
                m = re.search(r"\bcargo\s*:\s*([\w.]+)", text)
                key, value = rel[2], (m.group(1) if m else path.stem).split(".")[-1]
            if value not in c[key]:
                c[key].append(value)

TRAILERS = (
    (r"fuel|petrol", "Tankauflieger - Kraftstoff"), (r"chem|acid", "Tankauflieger - Chemie"),
    (r"food|milk", "Tankauflieger - Lebensmittel"), (r"gas", "Gastankauflieger"),
    (r"refriger|reefer", "Kühlauflieger"), (r"insulat|isotherm", "Isolierauflieger"),
    (r"curtain", "Planenauflieger"), (r"dry_?van|box", "Kofferauflieger"),
    (r"flat_?bed|brick", "Pritschenauflieger"), (r"container", "Containerchassis"),
    (r"low_?(bed|boy|loader)", "Tieflader"), (r"dump|tipper", "Kippmulde"), (r"silo|cement", "Siloauflieger"),
    (r"(^|_)log|timber", "Holztransporter"), (r"live_?stock|cattle", "Viehtransporter"))
# Nur kaufbare Formen: Auto-, Glas-, Schüttgut- und Schubbodenauflieger bleiben ausgeblendet

ATS_TRAILERS = (  # US-Bezeichnungen, die in ATS anders heißen
    (r"chip_?van", "Hackschnitzelauflieger"), (r"grain|hopper", "Getreideauflieger"))

def trailer(token):
    """Deutscher Name oder None; interne Kürzel mit _ werden nie angezeigt."""
    if not isinstance(token, str) or token.startswith("_"):
        return None
    rules = (ATS_TRAILERS if SPIEL["code"] == "ats" else ()) + TRAILERS
    return next((name for rx, name in rules if re.search(rx, token.lower())), None)

def scs_token(name):
    chars = "0123456789abcdefghijklmnopqrstuvwxyz_"
    if not 0 < len(name) <= 12 or any(c not in chars for c in name):
        return None
    return sum((chars.index(c) + 1) * 38 ** i for i, c in enumerate(name)).to_bytes(8, "little")

def trie_regex(words):
    """Fasst gemeinsame Anfänge zusammen; viel schneller als hunderte Alternativen."""
    tree = {}
    for word in words:
        node = tree
        for byte in word:
            node = node.setdefault(byte, {})
    def build(node):
        parts = [re.escape(bytes([b])) + build(n) for b, n in sorted(node.items())]
        return b"" if not parts else parts[0] if len(parts) == 1 else b"(?:" + b"|".join(parts) + b")"
    return re.compile(build(tree))

def node_position(data, uid, sx, sz):
    """Genaue Lage aus dem Knoten des Depots (in Sektoreinheiten); sonst Sektormitte."""
    j = data.find(uid) if len(uid) == 8 and uid != bytes(8) else -1
    while j >= 0:
        if j + 20 <= len(data):
            x, _, z = struct.unpack_from("<iii", data, j + 8)
            x, z = x / 256 / 4000, z / 256 / 4000
            if sx - 0.05 <= x <= sx + 1.05 and sz - 0.05 <= z <= sz + 1.05:  # nur plausibel im Sektor
                return x, z  # absolute Sektor-Einheiten, wie alle übrigen Werte in d["pos"]
        j = data.find(uid, j + 1)
    return sx + 0.5, sz + 0.5  # Fallback: Mitte des Sektors, gleiche Einheit

def scan_depots(out, d, status):
    """Firmen-Einträge der Kartensektoren: Stadt (8), Prefab (8), Firma (8).
    Liefert die Depots je Stadt und d["pos"] (Mittelpunkt je Stadt) für die Live-Erkennung."""
    cities = {scs_token(c): c for c in d["cities"] if scs_token(c)}
    firms = {scs_token(f): f for f in d["companies"] if scs_token(f)}
    with RAM_SECTORS_LOCK:
        files = [(p.stem + p.suffix, p.read_bytes()) for p in (out / "map").rglob("*")
                 if p.suffix.lower() == ".base" and f"{p.parent.name}/{p.name}".lower() not in RAM_SECTORS]
        files.extend(RAM_SECTORS.values())
    d["pos"] = {}
    if not cities or not firms or not files:
        return {}
    pattern = trie_regex(cities)  # alle Stadt-Token sind 8 Byte lang

    def search_sector(item):
        filename, data = item
        hits = []
        sector = re.match(r"sec([+-]\d{4})([+-]\d{4})", Path(filename).stem)
        for m in pattern.finditer(data):
            i = m.start()
            firm = firms.get(data[i + 16:i + 24])
            if firm and data[i + 8:i + 16] != bytes(8):
                spot = None
                if sector:
                    spot = node_position(data, data[i + 24:i + 32], int(sector[1]), int(sector[2]))
                hits.append((cities[m.group()], firm, spot))
        return hits

    found, spots = {}, {}
    with ThreadPoolExecutor(min(4, os.cpu_count() or 2)) as pool:
        for number, hits in enumerate(pool.map(search_sector, files)):
            status(f"Prüfe Karten-Depots: {number + 1} von {len(files)}")  # jeder Sektor meldet sich
            for city, firm, spot in hits:
                found.setdefault(city, set()).add(firm)
                if spot is not None:
                    spots.setdefault(city, []).append(spot)
    d["pos"] = {c: [sum(v) / len(v) for v in zip(*p)] for c, p in spots.items()}
    with RAM_SECTORS_LOCK:  # Kartensektoren sind ausgewertet, RAM wieder freigeben
        RAM_SECTORS.clear()
        RAM_PRIORITY.clear()
    return {c: sorted(f) for c, f in found.items()}

def find_game():
    """Sucht ETS2 in allen Steam-Bibliotheken."""
    roots = []
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
            steam = Path(winreg.QueryValueEx(key, "SteamPath")[0])
        roots.append(steam)
        vdf = (steam / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
        roots += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', vdf)]
    except (ImportError, OSError):
        pass
    for root in roots:
        game = root / "steamapps" / "common" / SPIEL["folder"]
        if game_executable(game, SPIEL["code"]).is_file() and (game / "def.scs").is_file():
            return str(game)
    return GAME

def refresh(cfg, status):
    game = Path(cfg.get("game", ""))
    if not game_executable(game, SPIEL["code"]).is_file():
        raise RuntimeError(f"{SPIEL['label']}: {game_executable(game, SPIEL['code'])} nicht gefunden. Bitte den {SPIEL['label']}-Ordner einstellen.")
    status("Vergleiche mit deinem Spiel ...")
    result = quick_check(cfg)
    if result:
        return result
    APP.mkdir(parents=True, exist_ok=True)
    for old in APP.glob("extract*"):  # Reste früherer Läufe
        remove(old)
    out = Path(tempfile.mkdtemp(prefix="extract_", dir=APP))
    try:
        log(f"===== Prüfung gestartet, Version {VERSION}, {time.ctime()}")
        errors = extract(cfg, out, status)
        if not any((out / "def").rglob("*.si*")):
            raise RuntimeError("Die Spielarchive konnten nicht gelesen werden (siehe Log).")
        if not any((out / "map").rglob("*")):
            log("Hinweis: map/ ist leer (für die Listen nicht nötig).")
        status("Werte Spieldateien aus ...")
        d = parse(out, status)
        d["depots"] = scan_depots(out, d, status)
        counts = {k: len(v) for k, v in d.items()}
        counts["depots"] = sum(map(len, d["depots"].values()))
        unknown = sorted({b for g in d["cargo"].values() for b in g["bodies"] if not trailer(b)})
        log(f"Ausgeblendete Anhängertypen: {', '.join(unknown)}")
        log(f"Gefunden: {counts}")
        if not d["cities"] or not d["companies"]:
            raise RuntimeError(f"Keine Städte/Depots erkannt {counts}. Alte Daten bleiben erhalten.")
        if load(DATA, {}).get("depots") and (errors or not d["depots"]):
            raise RuntimeError("Einlesen nicht fehlerfrei (" + (", ".join(errors[:3]) or "keine Depots")
                               + "). Deine bisherigen Daten bleiben erhalten, Details im Log.")
        d["errors"] = errors
        d["stand"] = fingerprint(cfg["game"])
        d["mods"] = mod_stand(cfg["game"])
        d["game_code"] = SPIEL["code"]
        d["fmt"] = DATA_FORMAT
        save(DATA, d)
        msg = (f"Fertig: {counts['cities']} Städte, {counts['companies']} Firmen, {counts['cargo']} Ladungen, "
               f"{counts['ports']} Häfen, {counts['links']} Verbindungen, {counts['depots']} Depots auf der Karte.")
        if not counts["depots"]:
            msg += " ACHTUNG: Kartensektoren nicht lesbar, Ampel bleibt grau."
        missing = [n for k, n in (("cargo", "Ladungen"), ("ports", "Häfen"), ("links", "Verbindungen"))
                   if not counts[k]]
        if missing:
            msg += f" ACHTUNG: keine {', '.join(missing)} erkannt."
        if errors:
            msg += f" Fehler bei {len(errors)} Archiv(en): {', '.join(errors[:3])} (siehe Log)."
        if mod_files(cfg["game"])[1]:
            msg += " " + mod_files(cfg["game"])[1]
        return msg
    finally:
        remove(out)

LOCAL_NAMES = {
    "igoumenitsa": "Igoumenitsa",
    "patras": "Patras",
    "patra": "Patras",
    "Ηγουμενίτσα": "Igoumenitsa",
    "Πάτρα": "Patras",
}

GREEK_CYR = str.maketrans({
    "Α": "A", "Ά": "A", "Β": "V", "Γ": "G", "Δ": "D", "Ε": "E", "Έ": "E",
    "Ζ": "Z", "Η": "I", "Ή": "I", "Θ": "Th", "Ι": "I", "Ί": "I", "Ϊ": "I",
    "Κ": "K", "Λ": "L", "Μ": "M", "Ν": "N", "Ξ": "X", "Ο": "O", "Ό": "O",
    "Π": "P", "Ρ": "R", "Σ": "S", "Τ": "T", "Υ": "Y", "Ύ": "Y", "Ϋ": "Y",
    "Φ": "F", "Χ": "Ch", "Ψ": "Ps", "Ω": "O", "Ώ": "O",
    "α": "a", "ά": "a", "β": "v", "γ": "g", "δ": "d", "ε": "e", "έ": "e",
    "ζ": "z", "η": "i", "ή": "i", "θ": "th", "ι": "i", "ί": "i", "ϊ": "i", "ΐ": "i",
    "κ": "k", "λ": "l", "μ": "m", "ν": "n", "ξ": "x", "ο": "o", "ό": "o",
    "π": "p", "ρ": "r", "σ": "s", "ς": "s", "τ": "t", "υ": "y", "ύ": "y", "ϋ": "y", "ΰ": "y",
    "φ": "f", "χ": "ch", "ψ": "ps", "ω": "o", "ώ": "o",
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "Jo",
    "Ж": "Sch", "З": "S", "И": "I", "Й": "J", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "Ch", "Ц": "Z", "Ч": "Tsch", "Ш": "Sch", "Щ": "Schtsch",
    "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "Ju", "Я": "Ja",
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "jo",
    "ж": "sch", "з": "s", "и": "i", "й": "j", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "ch", "ц": "z", "ч": "tsch", "ш": "sch", "щ": "schtsch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "ju", "я": "ja",
})

def clean_name(key, raw):
    """Übersetzt griechische/kyrillische Orts- und Hafennamen in lesbare lateinische Schrift."""
    key = key if isinstance(key, str) else ""
    text = str(raw or key or "").strip()
    if key and key.lower() in LOCAL_NAMES:
        return LOCAL_NAMES[key.lower()]
    if text in LOCAL_NAMES:
        return LOCAL_NAMES[text]
    if any(ch in GREEK_CYR for ch in text):
        return text.translate(GREEK_CYR)
    return text

def kind_of(*names):
    s = " ".join(str(n) for n in names if n).lower()
    if re.search(r"tunnel|train|rail", s):
        return "Autozug (laut Name)"
    if re.search(r"river|danube", s):
        return "Flussfähre (laut Name)"
    return "Fähre/Zug (Art nicht belegt)"

def dekey(text):
    """Deutsche Wörterbuch-Sortierung: ä wie a, ö wie o (Köln zwischen Kokkola und Koper)."""
    text = str(text or "").lower().replace("ß", "ss").replace("ø", "o").replace("ł", "l").replace("æ", "ae")
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))

def port_city(d, port):
    """Nur eindeutige Treffer (gleiche ID oder gleicher Name), sonst None."""
    if port in d["cities"]:
        return port
    name = clean_name(port, d["ports"].get(port, port)).lower()
    return next((k for k, n in d["cities"].items() if clean_name(k, n).lower() == name), None)

def _gdist(d, a, b):
    """Luftlinie zwischen zwei Städten in km (gleicher Maßstab wie bei den Nachbarorten), None ohne Position."""
    pos = d.get("pos", {})
    if a not in pos or b not in pos:
        return None
    return math.hypot(pos[a][0] - pos[b][0], pos[a][1] - pos[b][1]) * 4

_FERRY_INDEX = {"data": None, "adj": {}}

def ferry_index(d):
    """Überfahrten je Stadt: {Start: [(Zielstadt, Starthafen-ID, Zielhafen-ID)]}; einmal aufgebaut."""
    if _FERRY_INDEX["data"] is not d:
        adj = {}
        for a, b in d.get("links", []):
            ca, cb = port_city(d, a), port_city(d, b)
            if ca and cb and ca != cb:
                adj.setdefault(ca, set()).add((cb, a, b))
        _FERRY_INDEX.update(data=d, adj={k: sorted(v) for k, v in adj.items()})
    return _FERRY_INDEX["adj"]

# Reine Inseln ohne Landweg: Start oder Ziel dort macht eine Fähre zur Pflicht (Namen klein geschrieben)
ISLAND_CITIES = {"london", "manchester", "birmingham", "liverpool", "leeds", "bristol", "edinburgh", "glasgow",
                 "newcastle", "dublin", "cork", "belfast", "galway", "cagliari", "sassari", "olbia", "ajaccio",
                 "bastia", "palermo", "catania", "messina", "syracuse", "visby", "palma", "ibiza", "mahon"}

def is_island(d, city):
    if not city:
        return False
    name = clean_name(city, d.get("cities", {}).get(city, city)).lower()
    return city.lower() in ISLAND_CITIES or name in ISLAND_CITIES

def ferry_options(d, src, dst, live_city=None):
    """Fähren für die Route, rein aus GPS-Positionen und Fährverbindungen.
    'aktiv': Pflicht (Live-Standort am Hafen mit Verkürzung, oder Start/Ziel auf einer Insel).
    'optional': Land oder Wasser möglich (Hafen im Umkreis von Start oder Live-Standort, der näher ans Ziel führt).
    Ergebnis: [(Wasser-km oder None, Starthafen, Zielhafen, Modus)], aktive zuerst, dann kürzeste Überfahrt."""
    if not dst or not d.get("links"):
        return []
    adj = ferry_index(d)
    km, ports = d.get("ferry_km", {}), d.get("ports", {})
    island = is_island(d, dst) or (src != dst and is_island(d, src))
    auto_mode = "aktiv" if island else "optional"
    found = {}

    def take(a, b, mode):
        if found.get((a, b)) != "aktiv":
            found[(a, b)] = mode

    if live_city and live_city != dst:  # 1: am Hafen, Überfahrt bringt deutlich näher ans Ziel -> aktiv
        here = _gdist(d, live_city, dst)
        for cb, a, b in adj.get(live_city, []):
            there = _gdist(d, cb, dst)
            if here and there is not None and there < 0.8 * here:
                take(a, b, "aktiv")
    if not found and src and src != dst:  # 2: direkte Überfahrt zwischen Start und Ziel
        for cb, a, b in adj.get(src, []):
            if cb == dst:
                take(a, b, auto_mode)
    if not found:  # 3: Gesamtstrecke Start-Hafen, Überfahrt, Ziel-Hafen; kürzeste Kombination gewinnt
        def sea(a, b):  # Wasser-km der Überfahrt, sonst Schätzwert 150
            return km.get(f"{a}|{b}", km.get(f"{b}|{a}")) or 150
        best = None
        for origin in dict.fromkeys(c for c in (src, live_city) if c and c != dst):
            base = _gdist(d, origin, dst)
            if not base:
                continue
            for start, links in adj.items():
                gap = _gdist(d, origin, start)
                if gap is None or gap > 350:  # Umkreis: bis 350 Spiel-km um den Startpunkt
                    continue
                for cb, a, b in links:
                    there = _gdist(d, cb, dst)
                    if there is None or there >= 0.75 * base:
                        continue
                    total = gap + sea(a, b) + there
                    if best is None or total < best[0]:
                        best = (total, a, b)
            if best:
                break
        if best:
            take(best[1], best[2], auto_mode)
    rows = [(dist, clean_name(a, ports.get(a, a)), clean_name(b, ports.get(b, b)), mode)
            for ((a, b), mode), dist in ((item, km.get(f"{item[0][0]}|{item[0][1]}",
                                                        km.get(f"{item[0][1]}|{item[0][0]}")))
                                          for item in found.items())]
    return sorted(rows, key=lambda r: (r[3] != "aktiv", r[0] is None, r[0] or 0, dekey(r[1])))

MIN_CARGOS, MIN_SHARE = 2, 0.05  # Firmenregel: so viele passende Frachten in out/ und so viel Anteil

def matches(d, firm, body, no_adr=False):
    """{Anhängername: Belege} - nur Anhänger, die beide Schwellen erreichen."""
    out = d["companies"].get(firm, {}).get("out", [])
    if no_adr:  # Gefahrgut (ADR) herausfiltern
        out = [x for x in out if not d["cargo"].get(x, {}).get("adr")]
    hits = {}
    for x in out:
        for b in d["cargo"].get(x, {}).get("bodies", []):
            name = trailer(b)
            if name and (not body or name == body):
                hits.setdefault(name, {})[x] = b
    return {n: h for n, h in hits.items() if len(h) >= MIN_CARGOS and len(h) >= MIN_SHARE * len(out)}

def port_loads(d, city, body, no_adr=False):
    """Nur Grün oder Rot. Leere Liste = Spieldaten fehlen. body=None bedeutet alle Anhänger."""
    if not d.get("depots"):
        return []
    rows = []
    for firm in d["depots"].get(city, []):
        hits = matches(d, firm, body, no_adr)
        if hits:
            proof = sorted({f"{x}: {b}" for h in hits.values() for x, b in h.items()})
            rows.append(("Grün", firm, ", ".join(proof), ", ".join(sorted(hits)), "belegt"))
    note = "keine passende Firma" if d["depots"].get(city) else "keine Firma in dieser Stadt"
    return rows or [("Rot", "-", "-", "-", note)]

def neighbors(d, city, body, limit=3, no_adr=False):
    """Nächste Städte mit Grün (mit Entfernung in Spiel-km); Lage aus den Kartensektoren der Depots."""
    pos = d.get("pos", {})
    if city not in pos:
        return None
    x, z = pos[city]
    found = []
    for other in sorted((c for c in pos if c != city), key=lambda c: (pos[c][0] - x) ** 2 + (pos[c][1] - z) ** 2):
        rows = [r for r in port_loads(d, other, body, no_adr) if r[0] == "Grün"]
        if rows:
            km = round(math.hypot(pos[other][0] - x, pos[other][1] - z) * 4)
            found.append((other, rows, km))
            if len(found) == limit:
                break
    return found

def light(rows):
    """Beste Farbe der Stadt; Unbewiesenes (Grau) geht vor Rot."""
    colors = {r[0] for r in rows}
    return next(c for c in ("Grün", "Gelb", "Grau", "Rot") if c in colors)

def summary(rows):
    good = sorted({r[2] for r in rows if r[0] in ("Grün", "Gelb")})
    if not good:
        return "nicht nachweisbar" if light(rows) == "Grau" else "keine passende"
    return ", ".join(good[:5]) + (f"  (+{len(good) - 5} weitere)" if len(good) > 5 else "")

def download_bytes(url, timeout, headers=None):
    """HTTPS-Download mit Zertifikatsprüfung; unter Windows über curl.exe (Windows-Zertifikate)."""
    if os.name == "nt" and shutil.which("curl.exe"):
        cmd = ["curl.exe", "-sSLf", "--proto", "=https", "--proto-redir", "=https"]
        short = timeout <= 15  # Kartenkacheln
        if short:
            cmd += ["--max-time", str(timeout)]
        else:  # Update: abbrechen nur, wenn 30 s lang fast nichts fließt
            cmd += ["--connect-timeout", "20", "--speed-time", "30", "--speed-limit", "1024",
                    "--retry", "3", "--retry-delay", "2"]
        for k, v in (headers or {}).items():
            cmd += ["-H", f"{k}: {v}"]
        cmd.append(url)
        r = hidden(cmd, timeout + 5 if short else None)
        if r.returncode != 0:
            log("curl: " + r.stdout[-300:].decode("utf-8", "replace"))
            raise RuntimeError(f"Download fehlgeschlagen (curl {r.returncode})")
        return r.stdout
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # Zertifikatsprüfung bleibt an
        return r.read()

def fetch(url, token):
    if not url.lower().startswith("https://"):
        raise RuntimeError("Update-Adresse muss mit https:// beginnen.")
    headers = {"Accept": "application/octet-stream", "User-Agent": "TruckListen"}
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = "Bearer " + token
    return download_bytes(url, 60, headers)

def check_update(cfg):
    """Liest version.json: (info, sha256, Update oder stiller Fix vorhanden)."""
    url = cfg["update_url"]
    url += f"{'&' if '?' in url else '?'}t={int(time.time())}"  # keine veraltete version.json aus dem Cache
    info = json.loads(fetch(url, cfg.get("token")).decode("utf-8-sig"))
    num = lambda v: [int(x) for x in v.split(".")]
    sha = info.get("sha256", "").lower()
    return info, sha, num(info["version"]) > num(VERSION)  # gleiche Version = nichts tun

def update(cfg, status):
    """version.json: {"version": "...", "download_url": "https://.../TruckListen_Setup.exe", "sha256": "..."}"""
    if cfg.get("updater_aktiv") is not True:
        return f"Der Updater ist noch nicht freigeschaltet. Installiert ist Version {VERSION}."
    if not getattr(sys, "frozen", False):
        raise RuntimeError("Updates gehen nur mit der TruckListen.exe.")
    info, sha, available = check_update(cfg)
    if not cfg.get("installed_sha256") and sha:
        cfg["installed_sha256"] = sha
        save(CONFIG, cfg)
    if not available:
        return f"Version {VERSION} ist aktuell."
    status("Lade Update ...")
    link = info.get("download_url") or info["url"]
    link += f"{'&' if '?' in link else '?'}t={int(time.time())}"
    blob = fetch(link, cfg.get("token"))
    if hashlib.sha256(blob).hexdigest() != info["sha256"].lower():
        log("SHA-256 stimmt nicht - Update verworfen.")
        return "Update verworfen: Prüfsumme stimmt nicht (Details im Log)."
    setup = Path(tempfile.gettempdir()) / "TruckListen_Setup_Update.exe"
    setup.write_bytes(blob)
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    previous = cfg.get("installed_sha256", "")
    cfg["installed_sha256"] = sha
    save(CONFIG, cfg)
    try:
        subprocess.Popen([str(setup), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], creationflags=flags)
    except OSError:  # Setup startet nicht: Update später wieder anbieten
        cfg["installed_sha256"] = previous
        save(CONFIG, cfg)
        raise
    return "UPDATE"

SIZES = {11: "Normal (11)", 14: "Groß (14)", 17: "Sehr groß (17)"}

KEYS = {"help": ("Hilfe", "<Key-F1>"), "check": ("Jetzt prüfen", "<Key-F5>"),
        "town": ("Stadt & Anhänger, Fokus Stadt", "<Control-Key-2>"),
        "trailer": ("Fokus Mein Anhänger", "<Control-Key-a>"), "speech": ("Sprachausgabe ein/aus", "<Key-F6>")}

def key_text(sequence):
    names = {"Control": "Strg", "Shift": "Umschalt"}
    return "+".join(names.get(p, p.upper() if len(p) == 1 else p)
                    for p in sequence.strip("<>").split("-") if p != "Key")

def key_from_event(keysym, state):
    """Tastenfolge für Tk oder None, wenn die Taste beim Tippen stören würde."""
    ctrl, shift = state & 0x4, state & 0x1
    alt = state & (0x20000 if os.name == "nt" else 0x8)
    function_key = re.fullmatch(r"F([1-9]|1[0-2])", keysym)
    if keysym in ("Escape", "Tab") or (alt and keysym == "F4") or not (function_key or ctrl or alt):
        return None
    mods = ("Control-" if ctrl else "") + ("Alt-" if alt else "") + ("Shift-" if shift else "")
    return f"<{mods}Key-{keysym.lower() if len(keysym) == 1 else keysym}>"

VOICES = {"female": ("Weiblich (Katja)", "de-DE-KatjaNeural", "Female"),
          "male": ("Männlich (Conrad)", "de-DE-ConradNeural", "Male")}

def mci(command):
    """MP3-Wiedergabe mit Windows-Bordmitteln; True bei Erfolg."""
    return ctypes.windll.winmm.mciSendStringW(command, None, 0, None) == 0

def speech_clean(text):
    """Macht Text für die Stimme sprechbar: Unterstriche und Gedankenstriche weg, Bindestrich-Begriffe glätten."""
    text = str(text).replace("—", ",").replace("Tankauflieger - Kraftstoff", "Kraftstofftankauflieger")
    text = re.sub(r"\s[-–]\s", " ", text)
    return text.replace("(ok)", "").replace("_", " ")

def count_text(target, rows):
    """Standortzahl für „Alle Orte“ in der Ansage."""
    n = len(rows)
    return "keine Standorte. " if n == 0 else "ein Standort. " if n == 1 else f"{n} Standorte. "

# ---- Telemetrie (scs-telemetry.dll 1.12.1, nur lesend) ----
def read_telemetry():
    """Öffnet nur den vom Plugin angelegten Speicher; legt nie selbst einen an."""
    if os.name != "nt":
        return None
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenFileMappingW.restype = k.MapViewOfFile.restype = ctypes.c_void_p
    k.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_size_t]
    k.UnmapViewOfFile.argtypes = k.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = k.OpenFileMappingW(4, False, "Local\\SCSTelemetry")
    if not handle:
        return None
    view = k.MapViewOfFile(handle, 4, 0, 0, 7112)
    try:
        return parse_telemetry(ctypes.string_at(view, 7112)) if view else None
    finally:
        if view:
            k.UnmapViewOfFile(view)
        k.CloseHandle(handle)

def speed_text(speed):
    """Tempo wie im Spiel: km/h in ETS2, mph in ATS (der Rohwert kommt in m/s)."""
    if SPIEL["code"] == "ats":
        return f"{abs(speed) * 2.23694:.0f} mph"
    return f"{abs(speed) * 3.6:.0f} km/h"

def odo_text(odo):
    """Kilometerstand wie im Spiel: km in ETS2, Meilen in ATS (Rohwert in km)."""
    if not math.isfinite(odo) or odo < 0:
        return ""
    if SPIEL["code"] == "ats":
        return f"{int(round(odo * 0.621371)):,} mi".replace(",", ".")
    return f"{int(round(odo)):,} km".replace(",", ".")

def parse_telemetry(b):
    if not b[0]:
        return None
    f = lambda o: struct.unpack_from("<f", b, o)[0]
    s = lambda o, n: b[o:o + n].split(b"\0")[0].decode("ascii", "replace").strip()
    x, y, z = struct.unpack_from("<ddd", b, 2200)
    odo, brand, name = f(1056), s(2364, 64), s(2492, 64)
    return {"game": struct.unpack_from("<I", b, 52)[0], "capacity": f(704), "speed": f(948), "fuel": f(1000),
            "range": f(1008), "fuel_ok": 0 <= f(1000) <= f(704) * 1.01 + 1 and f(704) > 0, "warning": f(704) > 0 and 0 < f(1000) <= f(704) and (f(1000) / f(704) < 0.15 or 0 < f(1008) < 150), "x": x, "y": y, "z": z,
            "heading": (1 - struct.unpack_from("<f", b, 2224)[0]) % 1 * 360,  # SDK: Orientierung als float32 nach der Position
            "attached": bool(b[6080]), "body": b[7048:7112].split(b"\0")[0].decode("ascii", "replace"), "job": parse_job(b),
            "truck_brand": brand, "truck_name": name, "truck": f"{brand} {name}".strip(),
            "odometer": odo, "odo_text": odo_text(odo)}

# Auftragsfelder im Shared Memory: Offsets am laufenden Spiel verifiziert (Local\SCSTelemetry).
JOB_LAYOUT = {"cargo_id": (2556, 64), "city_dst_id": (2684, 64), "city_src_id": (2940, 64), "job_market": (3404, 32)}

def parse_job(b):
    """Aktiver Auftrag: {src, dst, cargo, market} oder None (kein Auftrag)."""
    if not JOB_LAYOUT:
        return None
    def text(key):
        off, length = JOB_LAYOUT[key]
        return b[off:off + length].split(b"\0")[0].decode("ascii", "replace").strip().lower()
    dst = text("city_dst_id")
    if not dst:
        return None
    return {"src": text("city_src_id"), "dst": dst, "cargo": text("cargo_id"), "market": text("job_market")}

class TelemetryMixin:
    def telemetry_bar(self, parent):
        """Live-Telemetrie im Tab „Stadt & Anhänger“: Schalter und Statuszeile (Tank, Reichweite, Tempo)."""
        bar = ttk.Frame(parent, padding=(6, 4))
        bar.pack(fill="x")
        self.live = tk.BooleanVar(value=bool(self.cfg.get("live", False)))
        self.live_job, self.truck, self.last_city = None, None, None
        self.last_job_key, self.fuel_warned = None, False
        self.manual_trailer = False
        self.last_tel_trailer = ""
        self.tel_trailer = "Alle"
        self.manual_view = False  # eigenes Nachschauen: Live steuert die Anzeige erst wieder nach 📍
        self.fuel_text = tk.StringVar()
        ttk.Checkbutton(bar, text="Live-Telemetrie (nur lokal)", variable=self.live,
                        command=self.toggle_live).pack(side="left", padx=3)
        ttk.Label(bar, textvariable=self.fuel_text).pack(side="left", padx=10)
        if self.live.get():
            self.live_job = self.after(1500, self.tick_live)

    def toggle_live(self):
        self.cfg["live"] = self.live.get()
        save(CONFIG, self.cfg)
        if self.live_job:
            self.after_cancel(self.live_job)
            self.live_job = None
        if not self.live.get():
            self.truck = None
            self.tel_trailer = "Alle"
            self.show_job()
            self.fuel_text.set("")
            return
        source = app_dir() / "scs-telemetry.dll"
        game = Path(self.cfg.get(SPIEL["game"], ""))
        target = game / "bin" / "win_x64" / "plugins" / "scs-telemetry.dll"
        try:
            if not (game / "bin" / "win_x64").is_dir():
                raise OSError("Spielordner nicht gefunden")
            if not target.is_file():
                target.parent.mkdir(exist_ok=True)
                shutil.copy2(source, target)
                messagebox.showinfo("TruckDispo", "Telemetrie-Plugin installiert. Starte das Spiel neu und bestätige "
                                    "einmalig den Hinweis zu den erweiterten SDK-Funktionen.")
        except OSError as e:
            self.live.set(False)
            self.cfg["live"] = False
            save(CONFIG, self.cfg)
            return messagebox.showerror("TruckDispo", f"Plugin konnte nicht installiert werden: {e}")
        self.tick_live()

    def tick_live(self):
        self.live_job = self.after(50, self.tick_live)
        if self.busy:  # während eines Scans keine Telemetrie-Zugriffe (der Termin bleibt erhalten)
            return
        try:
            t = read_telemetry()
            if t and t["game"] != {"ets2": 1, "ats": 2}[SPIEL["code"]]:
                t = None
            self.apply_telemetry(t)
        except Exception as e:  # Takt läuft weiter; Details stehen im Log
            log(f"Telemetrie: {e!r}\n{traceback.format_exc()}")

    def apply_telemetry(self, t):
        self.truck = t
        if not t or not t.get("attached"):
            self.tel_trailer = "Alle"
        elif trailer(t["body"]):  # Anhänger bleibt gemerkt, solange er angehängt ist
            self.tel_trailer = trailer(t["body"])
        self.live_city = None  # nächste Stadt per GPS, auch während eines Auftrags (Fährenerkennung)
        if t:
            spots = {c: (p[0] * 4000 - t["x"]) ** 2 + (p[1] * 4000 - t["z"]) ** 2
                     for c, p in self.data.get("pos", {}).items()}
            near = min(spots, key=spots.get, default=None)
            if near and spots[near] < 3000 ** 2:
                self.live_city = near
        job = (t or {}).get("job")
        table_key = ((job["src"], job["dst"], job["cargo"]) if job else None, self.last_city, self.live_city,
                     self.tel_trailer, self.no_adr.get(), id(self.data))
        if hasattr(self, "job_tree") and table_key != getattr(self, "table_key", None):
            self.table_key = table_key
            self.show_job()
        if not t:
            self.fuel_text.set("Live: warte auf das Spiel (gewähltes Spiel mit Plugin starten).")
            return
        if time.time() - getattr(self, "last_diag", 0) >= 10:  # Diagnose: Rohwerte ins Log
            self.last_diag = time.time()
            log(f"Telemetrie x={t['x']:.1f} y={t['y']:.1f} z={t['z']:.1f} heading={t['heading']:.1f}")
        warn = "  ⚠ Bitte tanken!" if t["warning"] else ""
        tank = (f"Tank {t['fuel']:.0f} von {t['capacity']:.0f} l, Restreichweite {t['range']:.0f} km, "
                f"{speed_text(t['speed'])}{warn}")
        tr = trailer(t["body"]) if t["attached"] else None
        if tr != self.last_tel_trailer:
            self.manual_trailer = False
        self.last_tel_trailer = tr or ""
        if tr and tr in self.trailer["values"] and not self.manual_trailer and tr != self.trailer.get():
            self.trailer.set(tr)
            self.user_show()
        cities = self.data.get("cities", {})
        job = t.get("job")
        if job and job["dst"] in cities:  # aktiver Auftrag: Zielstadt einstellen, Auftrag anzeigen
            src = clean_name(job["src"], cities[job["src"]]) if job["src"] in cities else "?"
            dst = clean_name(job["dst"], cities[job["dst"]])
            self.fuel_text.set(f"Auftrag: {src} → {dst} | {tank}")
            key = (job["src"], job["dst"], job["cargo"])
            if key != self.last_job_key:  # neuer Auftrag: Zielstadt setzen, einmal ansagen
                self.last_job_key = key
                label = next((n for n, k in self.city_ids.items() if k == job["dst"]), None)
                src_label = next((n for n, k in self.city_ids.items() if k == job["src"]), None)
                dst_label = next((n for n, k in self.city_ids.items() if k == job["dst"]), None)
                if dst_label and src_label and not self.manual_view:  # Startort = Auftragsstart, Zielort = Auftragsziel
                    self.target.set(src_label)
                    self.dest.set(dst_label)
                    self.show()
                body = None if self.trailer.get() == "Alle" else self.trailer.get()
                self.speak(f"Neuer Auftrag von {src} nach {dst}. " + self.spoken_city(job["dst"], dst, body)
                           + self.ferry_speech(job["src"], job["dst"]))
        else:  # ohne Auftrag: nächste Stadt in der Nähe erkennen
            self.fuel_text.set(tank)
            self.last_job_key = None
            spots = {c: (p[0] * 4000 - t["x"]) ** 2 + (p[1] * 4000 - t["z"]) ** 2
                     for c, p in self.data.get("pos", {}).items()}
            city = min(spots, key=spots.get, default=None)
            if city and spots[city] < 3000 ** 2 and city != self.last_city:
                self.last_city = city
                self.show_job()
                label = next((n for n, k in self.city_ids.items() if k == city), None)
                if label and not self.manual_view:  # eigene Auswahl wird nicht überschrieben
                    self.target.set(label)
                    self.dest.set("Kein Ziel")
                    self.show()
        if t["warning"]:  # Kraftstoffwarnung einmal pro Tankfüllung
            if not self.fuel_warned:
                self.fuel_warned = True
                self.speak("Achtung, der Kraftstoff wird knapp. Bitte bald tanken.")
        else:
            self.fuel_warned = False

    def company_info(self, event, tree=None):
        """Doppelklick auf eine Zeile: ausgehende und eingehende Frachten der Firma."""
        tree = tree or self.tree
        iid = tree.identify_row(event.y)
        if not iid:
            return
        firm = str(tree.item(iid, "values")[1]).split("  —  ")[-1].strip()
        comp = self.data.get("companies", {}).get(firm)
        if not comp:
            return messagebox.showinfo("TruckDispo", f"Keine Firmendaten zu „{firm}“ gefunden.")

        def names(ids):
            if not ids:
                return "keine"
            text = "\n".join(f"• {x}" for x in sorted(ids)[:40])
            return text + (f"\n… und {len(ids) - 40} weitere" if len(ids) > 40 else "")
        messagebox.showinfo("TruckDispo", f"Firma: {firm}\n\nAusgehende Frachten (out): {len(comp['out'])}\n"
                            f"{names(comp['out'])}\n\nEingehende Frachten (in): {len(comp['in'])}\n{names(comp['in'])}")


class App(TelemetryMixin, tk.Tk):
    def __init__(self):
        super().__init__()
        for font_name in ("TkDefaultFont", "TkTextFont"):
            tkfont.nametofont(font_name).configure(family="Segoe UI", size=11)
        style = ttk.Style(self)
        style.configure(".", font=("Segoe UI", 11))
        style.configure("TButton", font=("Segoe UI", 11, "bold"))
        style.configure("Treeview", font=("Segoe UI", 11, "bold"), rowheight=30)
        self.title("TruckDispo " + VERSION)
        self.geometry("1100x650")
        self.resizable(True, True)
        self.minsize(820, 520)
        self.cfg = {"game": GAME, "extractor": "",
                    "update_url": UPDATE_URL, "updater_aktiv": True, "token": "", **load(CONFIG, {})}
        self.cfg["update_url"] = channel_url(self.cfg.get("kanal"))  # fest je Update-Kanal
        if not self.cfg.get("updater_freigeschaltet"):  # alte config.json einmalig umstellen
            self.cfg.update(updater_aktiv=True, updater_freigeschaltet=True)
        self.cfg.setdefault("game_ats", "")
        self.cfg.setdefault("voice_vol", 100)
        self.update_idletasks()
        self.restore_geometry()
        if self.cfg.get("win_zoomed") and os.name == "nt":
            self.state("zoomed")
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        select_game(self.cfg.get("spiel", "ets2"))
        self.title(f"TruckDispo {VERSION} – {SPIEL['label']}")
        if not (Path(self.cfg[SPIEL["game"]]) / "def.scs").is_file():
            self.cfg[SPIEL["game"]] = find_game()
        if not Path(self.cfg["extractor"]).is_file():
            folders = (Path(sys.executable).parent, Path(__file__).parent, Path(self.cfg["game"]))
            found = next((f / "scs_extractor.exe" for f in folders if (f / "scs_extractor.exe").is_file()), None)
            self.cfg["extractor"] = str(found or self.cfg["extractor"])
        save(CONFIG, self.cfg)
        icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "trucklisten.ico"
        if os.name == "nt" and icon.is_file():
            self.iconbitmap(default=str(icon))
        self.data = load(DATA, {})
        self.data_cache = {}  # Spieldaten je Spiel im Speicher
        basis = basis_path(SPIEL["code"])
        if not self.data.get("depots") and basis.is_file():
            self.data = load(basis, {})
            save(DATA, self.data)
        self.q, self.busy = queue.Queue(), False
        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        self.check = ttk.Button(bar, text="Jetzt prüfen", command=lambda: self.job(refresh))
        self.check.pack(side="left", padx=3)
        ttk.Button(bar, text="⚙ Einstellungen", command=self.settings).pack(side="left", padx=3)
        self.colorblind = tk.BooleanVar(value=bool(self.cfg.get("colorblind", False)))
        style.configure("TMenubutton", font=("Segoe UI", 11))
        menu = tk.Menu(self, tearoff=0, font=("Segoe UI", 11))
        menu.add_checkbutton(label="Rot-Grün-Schwäche (Blau/Orange)", variable=self.colorblind,
                             command=self.toggle_colorblind)
        self.fontsize = tk.IntVar(value=self.cfg.get("font_size") if self.cfg.get("font_size") in SIZES else 11)
        self.tts = tk.BooleanVar(value=bool(self.cfg.get("tts", False)))
        self.speaker = None
        sizes = tk.Menu(menu, tearoff=0)
        for size, label in SIZES.items():
            sizes.add_radiobutton(label=label, value=size, variable=self.fontsize, command=self.change_font)
        menu.add_cascade(label="Schriftgröße", menu=sizes)
        menu.add_checkbutton(label="Ergebnis vorlesen (Sprachausgabe)", variable=self.tts, command=self.toggle_tts)
        if overlay:
            self.overlay_on = tk.BooleanVar(value=bool(self.cfg.get("overlay_on", False)))
            menu.add_checkbutton(label="In-Game-Overlay (F8)", variable=self.overlay_on, command=self.toggle_overlay)
            menu.add_command(label="Overlay-Einstellungen ...", command=self.overlay_settings)
        self.voice = tk.StringVar(value=self.cfg.get("tts_voice") if self.cfg.get("tts_voice") in VOICES else "female")
        self.speech_id = 0
        self.ferry_key_cache, self.ferry_text_cache = None, ""
        voices = tk.Menu(menu, tearoff=0)
        for key, (label, _, _) in VOICES.items():
            voices.add_radiobutton(label=label, value=key, variable=self.voice, command=self.change_voice)
        menu.add_cascade(label="Stimme", menu=voices)
        menu.add_separator()
        menu.add_command(label="Alle Einstellungen ...", command=self.settings)
        menu.add_command(label="Tastatur-Hilfe", command=lambda: self.settings(3))
        self.menus = (menu, sizes, voices)
        menu.add_command(label="Log öffnen", command=self.open_log)
        self.game = tk.StringVar(value=SPIEL["code"])
        games = tk.Menu(menu, tearoff=0)
        for code, info in GAMES.items():
            games.add_radiobutton(label=info["label"], value=code, variable=self.game, command=self.switch_game)
        games.add_separator()
        games.add_command(label="Ordner wählen ...", command=lambda: self.settings(0))
        menu.insert_cascade(0, label="Spiel & Ordner", menu=games)
        menu.insert_separator(1)
        self.game_menu = games
        for code in ("ats", "ets2"):
            ttk.Radiobutton(bar, text=GAMES[code]["label"], value=code, variable=self.game, style="Toolbutton",
                            command=self.switch_game).pack(side="right", padx=2)
        games.add_separator()
        self.channel = tk.StringVar(value=self.cfg.get("kanal") if self.cfg.get("kanal") in CHANNELS else "main")
        channels = self.channel_menu = tk.Menu(menu, tearoff=0)
        for key, label in CHANNELS.items():
            channels.add_radiobutton(label=label, value=key, variable=self.channel, command=self.change_channel)
        menu.add_cascade(label="Update-Kanal", menu=channels)
        games.add_checkbutton(label="Live-GPS & Tank-Check (nur lokal)", variable=tk.BooleanVar(),
                              command=lambda: None)
        self.live_entry = games.index("end")
        ttk.Button(bar, text="Update suchen", command=lambda: self.job(update)).pack(side="left", padx=3)
        self.update_badge = ttk.Label(bar, text="", font=("Segoe UI", 11, "bold"), foreground="#1b7a2e")
        self.update_badge.pack(side="left", padx=8)
        ttk.Label(self, text="© 2027 " + AUTHOR, padding=(6, 0)).pack(side="bottom", anchor="e")
        self.status = tk.StringVar(value="Bereit.")
        ttk.Label(self, textvariable=self.status, padding=6, wraplength=1060).pack(side="bottom", fill="x")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=220)
        self.progress.pack(side="left", padx=10)
        self.pages()
        self.apply_font()
        self.fill()
        try:
            self.speed_fmt = speed_text  # für den Fahrtenschreiber-Check im Overlay
            self.overlay = overlay.Overlay(self, log) if overlay else None
        except Exception as e:
            log(f"Overlay nicht gestartet: {e!r}")
            self.overlay = None
        self.shortcuts()
        self.after(100, self.poll)
        self.after(1500, self.background_check)
        if not self.data.get("depots"):  # nur ohne jede Spieldaten automatisch einlesen
            self.after(800, lambda: self.job(refresh))
        elif (mark := stamp(self.game_cfg())) != self.cfg.get(SPIEL["stamp"]):  # still merken, nichts neu lesen
            self.cfg[SPIEL["stamp"]] = mark
            save(CONFIG, self.cfg)

    def pages(self):
        town = ttk.Frame(self)
        town.pack(fill="both", expand=True)
        self.telemetry_bar(town)
        self.game_menu.entryconfigure(self.live_entry, variable=self.live, command=self.toggle_live)
        columns = ttk.Frame(town, padding=6)
        columns.pack(fill="both", expand=True)
        columns.columnconfigure(0, weight=1, uniform="half")
        columns.columnconfigure(1, weight=1, uniform="half")
        columns.rowconfigure(0, weight=1)
        left_col = ttk.LabelFrame(columns, text="Schnellsuche", padding=6)
        right_col = ttk.LabelFrame(columns, text="Aktiver Auftrag / Live", padding=6)
        left_col.grid(row=0, column=0, sticky="nsew", padx=(0, 3))
        right_col.grid(row=0, column=1, sticky="nsew", padx=(3, 0))
        search = ttk.Frame(left_col)
        search.pack(fill="x", pady=(0, 5))
        ttk.Label(search, text="Stadt nachschauen").pack(side="left", padx=(0, 5))
        self.single_search = ttk.Combobox(search, width=20)
        self.single_search.pack(side="left", fill="x", expand=True)
        self.single_search.set("")
        self.livesearch(self.single_search, self.user_show)
        self.single_search.bind("<FocusIn>", lambda e: self.single_search.selection_range(0, "end"), add="+")
        ttk.Button(search, text="✖", width=3, command=self.clear_search).pack(side="left", padx=3)
        trailer_line = ttk.Frame(left_col)
        trailer_line.pack(fill="x", pady=3)
        ttk.Label(trailer_line, text="Mein Anhänger").pack(side="left", padx=(0, 5))
        self.trailer = ttk.Combobox(trailer_line, state="readonly", width=21)
        self.trailer.pack(side="left", fill="x", expand=True)
        self.trailer.bind("<<ComboboxSelected>>", lambda e: self.select_manual_trailer())
        self.no_adr = tk.BooleanVar(value=False)
        ttk.Checkbutton(left_col, text="Nur ohne ADR (Gefahrgut)", variable=self.no_adr,
                        command=self.show).pack(anchor="w", pady=4)
        self.info = tk.StringVar()
        ttk.Label(left_col, textvariable=self.info, wraplength=440).pack(anchor="w")
        self.tree = self.table(left_col, (("Ampel", 110), ("Firma", 200), ("Ladung", 190)))
        self.tree.bind("<Double-1>", lambda e: self.company_info(e, self.tree))
        self.route_label = tk.StringVar(value="Aktueller Standort: unbekannt")
        ttk.Label(right_col, textvariable=self.route_label, font=("Segoe UI", 11, "bold"),
                  wraplength=440).pack(anchor="w", pady=(0, 6))
        self.job_tree = self.table(right_col, (("Station / Ampel", 130), ("Firma", 230), ("Ladung", 140)))
        self.job_tree.bind("<Double-1>", lambda e: self.company_info(e, self.job_tree))
        self.cargo = self.tree  # bestehende Schnittstelle für Farbschema
        self.target = ttk.Combobox(town, state="readonly")
        self.dest = ttk.Combobox(town, state="readonly")
        self.apply_colors()

    def apply_colors(self):
        """Ampelfarben; im Farbmodus Okabe-Ito Blau/Orange."""
        blind = self.colorblind.get()
        for tag, color, text in (("Grün", "#0072B2" if blind else "#c8efc8", "white" if blind else "black"),
                                 ("Gelb", "#fff0a8", "black"),
                                 ("Rot", "#E69F00" if blind else "#ff0000", "black" if blind else "white"),
                                 ("Grau", "#dddddd", "black")):
            for tree in (self.tree, self.job_tree):
                tree.tag_configure(tag, background=color, foreground=text, font=("Segoe UI", self.fontsize.get(), "bold"))
        self.job_tree.tag_configure("Fähre", background="#1d5fb8", foreground="white",
                                    font=("Segoe UI", self.fontsize.get(), "bold"))
        self.job_tree.tag_configure("Option", background="#eef3fb", foreground="#4a6284",
                                    font=("Segoe UI", self.fontsize.get()))

    def signal(self, color, mark="✔"):
        if color == "Grün":
            return mark + (" BLAU (OK)" if self.colorblind.get() else " GRÜN")
        if color == "Rot":
            return "✖ ORANGE" if self.colorblind.get() else "✖ ROT"
        return color.upper()

    def toggle_colorblind(self):
        self.cfg["colorblind"] = self.colorblind.get()
        save(CONFIG, self.cfg)
        self.apply_colors()
        if self.data:
            self.show()

    def livesearch(self, box, command):
        """Beschreibbares Feld; alle Treffer werden gezeigt, gewählt wird erst per Klick oder Enter."""
        box.configure(state="normal")
        popup = tk.Listbox(self, exportselection=False, activestyle="dotbox")

        def commit(value):
            box.set(value)
            popup.place_forget()
            box.focus_set()
            command()

        def typed(event):
            if event.keysym in ("Escape", "Tab"):
                return popup.place_forget()
            if event.keysym in ("Return", "Down", "Up", "Left", "Right", "Shift_L", "Shift_R"):
                return
            text = dekey(box.get().strip())
            if not text:  # leeres Feld = alle
                popup.place_forget()
                return command()
            hits = [v for v in box["values"] if v not in ("Alle", "Alle Orte", "Kein Ziel") and text in dekey(v)]
            hits.sort(key=lambda v: not dekey(v).startswith(text))
            popup.delete(0, "end")
            if not hits:
                return popup.place_forget()
            popup.insert("end", *hits)
            popup.configure(height=min(len(hits), 12))
            popup.place(x=box.winfo_rootx() - self.winfo_rootx(),
                        y=box.winfo_rooty() - self.winfo_rooty() + box.winfo_height(),
                        width=box.winfo_width())
            popup.lift()

        def down(event):
            if not popup.winfo_ismapped():
                return None
            popup.focus_set()
            popup.selection_set(0)
            popup.activate(0)
            return "break"

        def move(step):
            i = max(0, min(popup.size() - 1, popup.index("active") + step))
            popup.selection_clear(0, "end")
            popup.selection_set(i)
            popup.activate(i)
            popup.see(i)
            return "break"

        box.bind("<KeyRelease>", typed)
        box.bind("<Down>", down)
        box.bind("<<ComboboxSelected>>", lambda e: (popup.place_forget(), command()))
        popup.bind("<Down>", lambda e: move(1))
        popup.bind("<Up>", lambda e: move(-1))
        popup.bind("<Return>", lambda e: commit(popup.get("active")))
        popup.bind("<ButtonRelease-1>", lambda e: commit(popup.get(popup.nearest(e.y))))
        popup.bind("<Escape>", lambda e: (popup.place_forget(), box.focus_set()))
        for widget in (box, popup):
            widget.bind("<FocusOut>", lambda e: self.after(200, lambda: str(self.tk.call("focus")) not in (str(box), str(popup))
                                                           and popup.place_forget()), add="+")

    def table(self, parent, columns):
        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        tree = ttk.Treeview(frame, columns=[c for c, _ in columns], show="headings")
        for c, w in columns:
            tree.heading(c, text=c)
            tree.column(c, width=w)
        y = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=y.set)
        y.pack(side="right", fill="y")
        tree.pack(fill="both", expand=True)
        return tree

    def show_all(self):
        self.info.set("Stadt nachschauen eingeben.")

    def insert_city_block(self, city, body, tree=None):
        tree = tree or self.tree
        rows = port_loads(self.data, city, body, self.no_adr.get())
        for color, firm, cargo, bodies, note in rows:
            tree.insert("", "end", values=(self.signal(color), firm,
                        "Ladung vorhanden" if color == "Grün" else note), tags=(color,))
        near = None
        if rows and rows[0][0] == "Rot":
            near = neighbors(self.data, city, body, no_adr=self.no_adr.get())
            labels = ("1. Ganz nah:", "2. Etwas weiter:", "3. Weiter weg:")
            for idx, (other, found, _km) in enumerate(near or [], 1):
                name = clean_name(other, self.data["cities"].get(other, other))
                for r in found:
                    tree.insert("", "end", values=(self.signal("Grün", "➔"),
                                f"{labels[idx - 1]} {name.upper()} — {r[1]}", "Ladung vorhanden"), tags=("Grün",))
        return rows, near

    def show(self):
        self.tree.delete(*self.tree.get_children())
        if self.trailer.get() and self.trailer.get() != self.cfg.get(SPIEL["trailer"]):
            self.cfg[SPIEL["trailer"]] = self.trailer.get()
            save(CONFIG, self.cfg)
        body = None if self.trailer.get() in ("", "Alle") else self.trailer.get()
        city = self.city_ids.get(self.single_search.get().strip())
        if city:
            rows, near = self.insert_city_block(city, body, self.tree)
            self.info.set("Ladungen, die du hier abholen kannst" if rows[0][0] == "Grün"
                          else "Keine passende Firma hier; mögliche Ausweichorte:")
        else:
            self.info.set("Stadt nachschauen eingeben." if not self.single_search.get().strip()
                          else "Bitte eine gültige Stadt wählen.")
        self.show_job() 

    def select_manual_trailer(self):
        self.manual_trailer = True
        self.user_show()

    def clear_search(self):
        self.single_search.set("")
        self.tree.delete(*self.tree.get_children())
        self.info.set("Stadt nachschauen eingeben.")

    def show_job(self):
        self.job_tree.delete(*self.job_tree.get_children())
        body = None if self.tel_trailer == "Alle" else self.tel_trailer
        job = self.truck.get("job") if self.truck else None
        cities = self.data.get("cities", {})
        if job:
            src, dst = job.get("src"), job.get("dst")
            src_name = clean_name(src, cities.get(src, src or "unbekannt"))
            dst_name = clean_name(dst, cities.get(dst, dst or "unbekannt"))
            self.route_label.set(f"Auftrag: {src_name} → {dst_name}")
            for title, city in (("(Startort)", src), ("(Zielort)", dst)):
                if title == "(Zielort)":  # Fähre zwischen den beiden Stationen
                    self.insert_ferry(src, dst)
                self.job_tree.insert("", "end", values=(title, clean_name(city, cities.get(city, city or "?")), ""))
                if city in cities:
                    self.insert_city_block(city, body, self.job_tree)
        else:
            city = self.last_city if self.truck else None
            name = clean_name(city, cities.get(city, city)) if city else "unbekannt"
            self.route_label.set(f"Aktueller Standort: {name}")
            if city in cities:
                self.insert_city_block(city, body, self.job_tree)

    def insert_ferry(self, src, dst):
        """Fähre für die Route in der 2-Spalten-Ansicht: 'aktiv' als blaue Zeile, sonst eine dezente Option."""
        options = ferry_options(self.data, src, dst, self.live_city or self.last_city)
        active = [o for o in options if o[3] == "aktiv"]
        for km, start, end, _mode in active:
            dist = f"{km} km über Wasser" if km is not None else "Entfernung unbekannt"
            self.job_tree.insert("", "end", values=("⛴ FÄHRE", f"Starthafen: {start} → Zielhafen: {end}", dist),
                                 tags=("Fähre",))
        if not active and options:
            km, start, end, _mode = options[0]
            dist = f"{km} km über Wasser" if km is not None else "Entfernung unbekannt"
            self.job_tree.insert("", "end", values=("⛴ MÖGLICH", f"Optional: Starthafen {start} → Zielhafen {end}", dist),
                                 tags=("Option",))

    def fill(self):
        d = self.data
        if not d:
            self.status.set("Noch keine Daten - bitte „Jetzt prüfen“ klicken.")
            return
        cities = d.get("cities", {})
        self.city_ids = {clean_name(k, n): k for k, n in cities.items()}
        self.target["values"] = ["Alle Orte", *sorted(self.city_ids, key=dekey)]
        self.single_search["values"] = sorted(self.city_ids, key=dekey)
        if self.single_search.get() not in self.city_ids:
            self.single_search.set("")
        self.dest["values"] = ["Kein Ziel", *sorted(self.city_ids, key=dekey)]
        if self.dest.get() not in self.dest["values"]:
            self.dest.set("Kein Ziel")
        self.trailer["values"] = ["Alle", *sorted({trailer(b) for c in d.get("cargo", {}).values() for b in c["bodies"]} - {None}, key=dekey)]
        saved = self.cfg.get(SPIEL["trailer"])
        self.trailer.set(saved if saved in self.trailer["values"] else "Alle")
        self.show()

    def change_channel(self):
        self.cfg["kanal"] = self.channel.get()
        self.cfg["update_url"] = channel_url(self.cfg["kanal"])
        save(CONFIG, self.cfg)
        self.update_started = False
        self.status.set(f"Update-Kanal: {CHANNELS[self.cfg['kanal']]}")
        self.background_check()

    def background_check(self):
        """Leiser Update-Check im Hintergrund; ohne Netz passiert einfach nichts."""
        if not getattr(sys, "frozen", False) or self.cfg.get("updater_aktiv") is not True:
            return
        cfg = dict(self.cfg)
        def work():
            try:
                _, sha, available = check_update(cfg)
                self.q.put(("checked", (sha, available)))
            except Exception as e:
                log(f"Update-Check übersprungen: {e}")
        threading.Thread(target=work, daemon=True).start()

    def show_uptodate(self, ok):
        self.update_badge.configure(text=f"✔ Version {VERSION} ist aktuell" if ok else "")

    def restore_geometry(self):
        """Gespeicherte Fensterposition nur auf einem aktiven Monitor wiederherstellen."""
        m = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", str(self.cfg.get("win_geometry", "")))
        if not m:
            return
        w, h, x, y = map(int, m.groups())
        if w < 400 or h < 300 or w > 10000 or h > 10000:
            return
        if os.name != "nt":
            return
        try:
            class POINT(ctypes.Structure):
                _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
            user32 = ctypes.windll.user32
            user32.MonitorFromPoint.argtypes = (POINT, ctypes.c_uint)
            user32.MonitorFromPoint.restype = ctypes.c_void_p
            if not user32.MonitorFromPoint(POINT(x, y), 0):
                return
            self.geometry(f"{w}x{h}{x:+d}{y:+d}")
        except (AttributeError, OSError, ValueError):
            return

    def offer_update(self):
        if getattr(self, "update_started", False) or getattr(self, "asking", False):
            return  # Update läuft schon oder die Frage ist bereits offen
        if self.busy:  # erst den laufenden Vorgang abwarten
            self.after(3000, self.offer_update)
        else:
            self.asking = True
            try:
                if messagebox.askyesno("TruckDispo Update", "Eine neue Version oder ein Fix ist verfügbar. "
                                       "Jetzt automatisch installieren?", parent=self):
                    self.job(update)
            finally:
                self.asking = False

    def game_cfg(self):
        """Einstellungen mit dem Ordner des gewählten Spiels."""
        return dict(self.cfg, game=self.cfg.get(SPIEL["game"], ""))

    def switch_game(self):
        code = self.game.get()
        if code == SPIEL["code"]:
            return
        if self.busy:
            self.game.set(SPIEL["code"])
            messagebox.showinfo("TruckDispo", "Bitte erst den laufenden Vorgang abwarten.")
            return
        self.cfg["win_geometry"] = self.geometry()
        save(CONFIG, self.cfg)
        self.stop_speaking()
        self.data_cache[SPIEL["code"]] = self.data  # aktuelle Spieldaten merken
        select_game(code)
        self.truck = None
        self.cfg["spiel"] = code
        if not game_executable(self.cfg.get(SPIEL["game"], ""), SPIEL["code"]).is_file():
            self.cfg[SPIEL["game"]] = find_game()
        save(CONFIG, self.cfg)
        self.title(f"TruckDispo {VERSION} – {SPIEL['label']}")
        self.data = self.data_cache.get(code) or load(DATA, {})  # zuvor geladene Daten aus dem Speicher
        self.city_ids = {}
        for tree in (self.tree, self.job_tree):
            tree.delete(*tree.get_children())
        for box in (self.target, self.dest, self.trailer):
            box["values"] = ()
            box.set("")
        self.info.set("")
        self.last_city = None
        self.single_search.set("")
        self.show_job()
        self.fill()
        if self.data.get("depots"):
            self.status.set(SPIEL["label"] + " geladen.")
        elif (Path(self.cfg[SPIEL["game"]]) / "def.scs").is_file():
            self.job(refresh)
        else:
            self.status.set(f"{SPIEL['label']} nicht gefunden - Ordner unter „Einstellungen“ wählen.")
        if self.live.get():  # sofort neu verbinden, DLL für das neue Spiel prüfen, ohne 1 s Wartezeit
            self.toggle_live()

    def job(self, func):
        if self.busy:
            messagebox.showinfo("TruckDispo", "Es läuft bereits ein Vorgang, bitte warten.")
            return
        if func is update:
            self.update_started = True
        self.busy = True
        self.check.state(["disabled"])
        self.progress.start(12)
        self.status.set("Gestartet - bitte warten, das kann mehrere Minuten dauern ...")
        cfg = self.game_cfg()
        last_msg = [0.0]  # Status-Meldungen höchstens alle 0,4 s an die Oberfläche
        def status(s):
            if time.monotonic() - last_msg[0] >= 0.4:
                last_msg[0] = time.monotonic()
                self.q.put(("info", s))
        def work():
            try:
                self.q.put(("done", func(cfg, status)))
            except Exception as e:
                log(traceback.format_exc())
                self.q.put(("done", f"FEHLER: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            while not self.q.empty():
                kind, text = self.q.get()
                if kind == "speech":
                    self.play(*text)
                    continue
                if kind == "checked":
                    sha, available = text
                    if not self.cfg.get("installed_sha256") and sha:
                        self.cfg["installed_sha256"] = sha
                        save(CONFIG, self.cfg)
                    if not available and not self.busy:
                        self.status.set(f"Version {VERSION} ist aktuell.")
                    self.show_uptodate(not available)
                    if available:
                        self.after(0, self.offer_update)
                    continue
                self.status.set(text)
                if kind == "done":
                    self.finish(text)
        finally:
            self.after(100, self.poll)

    def finish(self, text):
        self.busy = False
        self.progress.stop()
        if text == "UPDATE":
            self.destroy()
            return
        self.check.state(["!disabled"])
        saved = load(CONFIG, {}).get("installed_sha256")  # vom Update-Vorgang gemerkt
        if saved:
            self.cfg["installed_sha256"] = saved
        if text.startswith("FEHLER"):
            messagebox.showerror("TruckDispo", text)
            return
        if text.startswith(f"Version {VERSION} ist aktuell"):
            self.show_uptodate(True)
        if text.startswith(("Fertig", "Geprüft")):
            self.cfg[SPIEL["stamp"]] = stamp(self.game_cfg())
            save(CONFIG, self.cfg)
        if text.startswith("Fertig"):
            self.data = load(DATA, {})
            self.fill()
            self.status.set(text)
        if not text.startswith(("Fertig", "Geprüft", f"Version {VERSION} ist aktuell")):
            messagebox.showinfo("TruckDispo", text)  # bei Erfolg kein blockierendes Popup

    def report_callback_exception(self, exc, value, tb):
        log("".join(traceback.format_exception(exc, value, tb)))
        if time.time() - getattr(self, "last_error_popup", 0) < 60:  # im Takt nicht jedes Mal ein Fenster
            return
        self.last_error_popup = time.time()
        frames = traceback.extract_tb(tb)
        where = f" ({frames[-1].name}, Zeile {frames[-1].lineno})" if frames else ""
        messagebox.showerror("TruckDispo", f"Fehler: {value}{where} (Details im Log)")

    def open_log(self):
        log("")
        if os.name == "nt":
            os.startfile(LOG)

    def settings(self, page=0):
        old = getattr(self, "settings_window", None)
        if old and old.winfo_exists():
            old.destroy()
        win = self.settings_window = tk.Toplevel(self)
        win.title("Einstellungen")
        win.resizable(True, True)  # echtes Windows-Fenster: Minimieren, Maximieren, Schließen, frei vergrößerbar
        win.geometry("1060x620")
        win.minsize(820, 560)
        nav = tk.Listbox(win, exportselection=False, width=26, height=6, font=("Segoe UI", self.fontsize.get()))
        nav.pack(side="left", fill="y", padx=8, pady=8)
        holder = ttk.Frame(win, padding=12)
        holder.pack(side="left", fill="both", expand=True)

        def folders(f):
            f.columnconfigure(1, weight=1)
            variables = {"game": tk.StringVar(value=self.cfg.get("game", "")),
                         "game_ats": tk.StringVar(value=self.cfg.get("game_ats", ""))}
            for row, (key, label) in enumerate((("game", "ETS2-Ordner:"), ("game_ats", "ATS-Ordner:"))):
                ttk.Label(f, text=label).grid(row=row * 2, column=0, sticky="w", pady=(4, 0))
                ttk.Entry(f, textvariable=variables[key], width=55).grid(row=row * 2 + 1, column=0, sticky="ew")

                def browse(k=key):
                    chosen = filedialog.askdirectory(parent=win)
                    if chosen:
                        variables[k].set(chosen)
                ttk.Button(f, text="...", width=4, command=browse).grid(row=row * 2 + 1, column=1, padx=6)

            def ok():
                self.cfg["game"] = variables["game"].get().strip()
                self.cfg["game_ats"] = variables["game_ats"].get().strip()
                save(CONFIG, self.cfg)
                win.destroy()
            ttk.Button(f, text="Speichern", command=ok).grid(row=4, column=0, sticky="w", pady=12)
            ttk.Label(f, text="Update-Kanal").grid(row=5, column=0, sticky="w", pady=(8, 0))
            for i, (key, label) in enumerate(CHANNELS.items()):
                ttk.Radiobutton(f, text=label, value=key, variable=self.channel,
                                command=self.change_channel).grid(row=6 + i, column=0, sticky="w", padx=16)
            live_text = tk.StringVar()

            def live_status():
                live_text.set("Live-Telemetrie: " + ("an (Plugin im Spiel aktiv)" if self.live.get() else "aus"))

            def toggle_and_show():
                self.toggle_live()
                live_status()
            live_status()
            ttk.Checkbutton(f, text="Live-Telemetrie (nur lokal)", variable=self.live,
                            command=toggle_and_show).grid(row=8, column=0, sticky="w", pady=(12, 0))
            ttk.Label(f, textvariable=live_text).grid(row=9, column=0, sticky="w")

        def access(f):
            ttk.Checkbutton(f, text="Rot-Grün-Schwäche (Blau/Orange)", variable=self.colorblind,
                            command=self.toggle_colorblind).pack(anchor="w", pady=4)
            ttk.Label(f, text="Schriftgröße").pack(anchor="w", pady=(12, 0))
            for size, label in SIZES.items():
                ttk.Radiobutton(f, text=label, value=size, variable=self.fontsize,
                                command=self.change_font).pack(anchor="w", padx=16)
            ttk.Label(f, wraplength=460, justify="left",
                      text="Bei Rot-Grün-Schwäche erscheinen Ampel und Hinweise in Blau und Orange statt in Rot und Grün."
                      ).pack(anchor="w", pady=12)

        def overlay_page(f):
            if self.overlay:
                self.overlay.build_page(f)
            else:
                ttk.Label(f, wraplength=460, justify="left",
                          text="Bitte die aktuelle overlay.py aus dem Setup verwenden.").pack(anchor="w")

        def voice_keys(f):
            ttk.Checkbutton(f, text="Ergebnis vorlesen (Sprachausgabe)", variable=self.tts,
                            command=self.toggle_tts).pack(anchor="w", pady=4)
            ttk.Label(f, text="Stimme").pack(anchor="w", pady=(10, 0))
            for key, (label, _, _) in VOICES.items():
                ttk.Radiobutton(f, text=label, value=key, variable=self.voice,
                                command=self.change_voice).pack(anchor="w", padx=16)
            ttk.Label(f, text="Lautstärke").pack(anchor="w", pady=(10, 0))
            volume = tk.DoubleVar(value=max(0, min(100, int(self.cfg.get("voice_vol", 100)))))

            def set_volume(value):
                self.cfg["voice_vol"] = max(0, min(100, int(float(value))))
                save(CONFIG, self.cfg)
            ttk.Scale(f, from_=0, to=100, variable=volume, command=set_volume,
                      orient="horizontal", length=320).pack(anchor="w", pady=4)
            ttk.Label(f, wraplength=460, justify="left",
                      text="Katja und Conrad brauchen Internet (der vorgelesene Text geht an Microsoft). "
                           "Ohne Internet liest eine Windows-Stimme.").pack(anchor="w", pady=6)
            ttk.Separator(f).pack(fill="x", pady=8)
            helping(f)

        def helping(f):
            table = ttk.Frame(f)
            table.pack(anchor="w")
            hint = tk.StringVar(value="Esc stoppt das Vorlesen.")
            shown = {}

            def refresh_keys():
                for action, var in shown.items():
                    var.set(key_text(self.keys[action]))

            def capture(action):
                hint.set("Jetzt die neue Taste drücken (F-Taste oder mit Strg/Alt). Esc bricht ab.")

                def pressed(event):
                    if event.keysym.startswith(("Control", "Shift", "Alt", "Super", "Win", "ISO")):
                        return "break"
                    sequence = key_from_event(event.keysym, event.state)
                    used = next((KEYS[a][0] for a, k in self.keys.items() if k == sequence and a != action), None)
                    if event.keysym != "Escape" and (not sequence or used):
                        hint.set(f"Schon belegt: {used}" if used else "Bitte F-Taste oder Kombination mit Strg/Alt.")
                        return "break"
                    win.unbind("<KeyPress>")
                    if sequence and event.keysym != "Escape":
                        self.set_keys({**self.keys, action: sequence})
                        refresh_keys()
                    hint.set("Esc stoppt das Vorlesen.")
                    return "break"

                win.bind("<KeyPress>", pressed)
                win.focus_set()

            for row, (action, (label, _)) in enumerate(KEYS.items()):
                shown[action] = tk.StringVar()
                ttk.Label(table, text=label).grid(row=row, column=0, sticky="w", pady=2)
                ttk.Label(table, textvariable=shown[action]).grid(row=row, column=1, sticky="w", padx=12)
                ttk.Button(table, text="Ändern", command=lambda a=action: capture(a)).grid(row=row, column=2)
            refresh_keys()
            ttk.Label(f, textvariable=hint, wraplength=520).pack(anchor="w", pady=4)

            def reset():
                self.set_keys({a: k for a, (_, k) in KEYS.items()})
                refresh_keys()

            ttk.Button(f, text="Standard-Tasten wiederherstellen", command=reset).pack(anchor="w")
            ttk.Label(f, text="F8: In-Game-Overlay ein/aus (auch während des Spiels)").pack(anchor="w")
            ttk.Label(f, text="F9: Overlay-Einstellungen öffnen (auch während des Spiels)").pack(anchor="w")
            ttk.Button(f, text="Log öffnen", command=self.open_log).pack(anchor="w", pady=10)
            ttk.Label(f, wraplength=460, justify="left", text="Liest ausschließlich lokal installierte Spieldateien von Euro Truck Simulator 2 und American Truck Simulator aus. Live-Telemetrie: scs-telemetry 1.12.1, RenCloud, MIT-Lizenz, Copyright (c) 2014 Hans (Lizenztext liegt im Programmordner).").pack(anchor="w", pady=4)
            ttk.Label(f, text=f"TruckDispo {VERSION}\n© 2027 {AUTHOR}").pack(anchor="w")

        pages = (("Spiel & Ordner", folders), ("Anzeige & Barrierefreiheit", access),
                 ("In-Game-Overlay", overlay_page), ("Sprache & Tasten", voice_keys))

        def show_page(event=None):
            if not nav.curselection():
                return
            for child in holder.winfo_children():
                child.destroy()
            pages[nav.curselection()[0]][1](holder)

        for title, _ in pages:  # neue Module hier in "pages" ergänzen
            nav.insert("end", title)
        nav.bind("<<ListboxSelect>>", show_page)
        nav.selection_set(page)
        nav.activate(page)
        show_page()
        nav.focus_set()
        win.wait_visibility()
        win.grab_set()
        return win

    def apply_font(self):
        size = self.fontsize.get()
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=size)
        style = ttk.Style(self)
        for name in (".", "TMenubutton", "Treeview.Heading"):
            style.configure(name, font=("Segoe UI", size))
        style.configure("TButton", font=("Segoe UI", size, "bold"))
        style.configure("Treeview", font=("Segoe UI", size, "bold"), rowheight=int(size * 2.7))
        for menu in (*self.menus, self.game_menu, self.channel_menu):
            menu.configure(font=("Segoe UI", size))
        for box in (self.target, self.dest, self.trailer, self.single_search):
            box.configure(font=("Segoe UI", size))
        self.apply_colors()

    def change_font(self):
        self.cfg["font_size"] = self.fontsize.get()
        save(CONFIG, self.cfg)
        self.apply_font()

    def toggle_tts(self):
        self.cfg["tts"] = self.tts.get()
        save(CONFIG, self.cfg)
        if not self.tts.get():
            return self.stop_speaking()
        self.announce()

    def change_voice(self):
        self.cfg["tts_voice"] = self.voice.get()
        save(CONFIG, self.cfg)
        self.speak("Stimme auf " + ("männlich" if self.voice.get() == "male" else "weiblich") + " umgestellt.")

    def stop_speaking(self):
        self.speech_id += 1  # noch ladende Ansagen verfallen
        if os.name == "nt":
            mci("close trucklisten")
        if self.speaker and self.speaker.poll() is None:
            self.speaker.terminate()
        self.speaker = None
        for old in APP.glob("sprache_*.mp3"):
            try:
                old.unlink()
            except OSError:
                pass

    def speak(self, text, force=False):
        """Natürliche Stimme im Hintergrund laden; klappt das nicht, liest Windows.
        force=True spricht auch bei ausgeschalteter Vorlesefunktion (Overlay-Erinnerungen)."""
        text = speech_clean(text)
        self.stop_speaking()
        if not (self.tts.get() or force) or os.name != "nt":
            return
        number, voice = self.speech_id, VOICES[self.voice.get()][1]
        text = text[:1500]
        path = APP / f"sprache_{os.getpid()}_{number}.mp3"

        def work():
            try:
                import asyncio, edge_tts
                APP.mkdir(parents=True, exist_ok=True)
                asyncio.run(asyncio.wait_for(edge_tts.Communicate(text, voice, rate="-5%").save(str(path)), 8))
                self.q.put(("speech", (number, path, text, force)))
            except Exception as e:
                log(f"Online-Stimme nicht verfügbar: {e!r}")
                self.q.put(("speech", (number, None, text, force)))

        threading.Thread(target=work, daemon=True).start()

    def play(self, number, path, text, force=False):
        if number != self.speech_id or not (self.tts.get() or force):
            if path:
                path.unlink(missing_ok=True)
            return
        if path and mci(f'open "{path}" type mpegvideo alias trucklisten') and mci("play trucklisten"):
            return
        self.speak_windows(text)

    def speak_windows(self, text):
        script = ("Add-Type -AssemblyName System.Speech; "
                  "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; $s.Rate = -1; "
                  "$s.Volume = [Math]::Max(0,[Math]::Min(100,[int]$env:TL_VOLUME)); "
                  "$de = @($s.GetInstalledVoices() | ForEach-Object VoiceInfo | Where-Object { $_.Culture.Name -like 'de*' }); "
                  "$v = $de | Where-Object { $_.Gender -eq $env:TL_GENDER } | Select-Object -First 1; "
                  "if ($v) { $s.SelectVoice($v.Name) } else { "
                  "if ($de) { $s.SelectVoice($de[0].Name) }; $s.Speak('Diese Stimme ist auf diesem Computer nicht installiert.') }; "
                  "$s.Speak($env:TL_TEXT)")
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        try:
            self.speaker = subprocess.Popen(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                env=dict(os.environ, TL_TEXT=text, TL_GENDER=VOICES[self.voice.get()][2],
                         TL_VOLUME=str(max(0, min(100, int(self.cfg.get("voice_vol", 100))))),), startupinfo=si,
                creationflags=subprocess.CREATE_NO_WINDOW,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError as e:
            log(f"Sprachausgabe nicht möglich: {e}")

    def spoken_city(self, city, label, body):
        """Ansage zu einer Stadt: passende Firmen mit Namen oder, wenn keine frei ist, der nächste Ausweichort."""
        greens = [r for r in port_loads(self.data, city, body, self.no_adr.get()) if r[0] == "Grün"]
        if not greens:
            near = neighbors(self.data, city, body, no_adr=self.no_adr.get()) or []
            if near and near[0][1]:
                other, found, _km = near[0]
                ort = clean_name(other, self.data["cities"].get(other, other))
                return f"In {label} gibt es keine passende Firma. Am nächsten liegt {ort}, dort gibt es Ladung bei {found[0][1]}. "
            return f"In {label} gibt es keine passende Firma. "
        if len(greens) == 1:
            return f"In {label} gibt es eine passende Firma: {greens[0][1]}. "
        names = [r[1] for r in greens[:3]]
        liste = ", ".join(names[:-1]) + " und " + names[-1]
        return f"In {label} gibt es {len(greens)} passende Firmen, zum Beispiel {liste}. "

    def city_speech(self, label, body):
        """Ansage für eine Stadt über ihren Anzeigenamen."""
        city = self.city_ids.get(label)
        return self.spoken_city(city, label, body) if city else ""

    def announce(self):
        """Liest den Live-Auftrag oder die Schnellsuche vor, zum Schluss den Anhänger."""
        body = None if self.trailer.get() in ("", "Alle") else self.trailer.get()
        searched = self.single_search.get().strip()
        if searched in self.city_ids:
            text = self.city_speech(searched, body)
        else:
            job = self.truck.get("job") if self.truck else None
            if job:
                cities = self.data.get("cities", {})
                src, dst = job.get("src"), job.get("dst")
                a = clean_name(src, cities.get(src, src or "unbekannt"))
                b = clean_name(dst, cities.get(dst, dst or "unbekannt"))
                text = f"Dein aktueller Auftrag führt von {a} nach {b}. "
                if dst in cities:
                    text += self.spoken_city(dst, b, body)
                text += self.ferry_speech(src, dst)
            elif self.last_city and self.truck:
                city = self.last_city
                label = clean_name(city, self.data.get("cities", {}).get(city, city))
                text = f"Dein aktueller Standort ist {label}. " + self.spoken_city(city, label, body)
            else:
                text = "Der aktuelle Standort ist noch nicht bekannt. "
        text += "Für alle Anhänger." if body is None else f"Für deinen Anhänger: {body}."
        self.speak(text)

    def ferry_speech(self, src, dst):
        """Ansage zur Fähre: Pflicht bzw. Live-Hafen klar nennen, sonst als Möglichkeit erwähnen."""
        live = self.live_city or self.last_city
        options = ferry_options(self.data, src, dst, live)
        if not options:
            return ""
        _km, start, end, mode = options[0]
        if mode != "aktiv":
            return f"Als Alternative gäbe es auch eine Fähre von {start} nach {end}. "
        here = clean_name(live, self.data.get("cities", {}).get(live, live)) if live else ""
        if here and here.lower() in start.lower():
            return f"Du bist am Hafen {start}. Mit der Fähre nach {end} kommst du dem Ziel ein Stück näher. "
        return f"Dafür brauchst du eine Fähre von {start} nach {end}. "

    def overlay_data(self):
        """Immer vollständige Werte fürs Overlay, auch wenn einzelne Teile fehlen."""
        out = {"title": "Kein Auftrag", "light": None, "light_text": "Kein Ziel gewählt",
               "truck": "🚛 Telemetrie aus", "tank": "Telemetrie aus", "fuel": "Telemetrie aus",
               "speed": "", "ferry": "", "warn": False}
        try:
            out.update(self._overlay_data())
        except Exception as e:
            log(f"Overlay-Daten: {e!r}")
        out["fuel"] = out.get("tank") or ""
        return out

    def _overlay_data(self):
        """Werte für das In-Game-Overlay, nur Lesen: Auftrag, Ampel, LKW, Tank, Tempo, Fähre."""
        cities = self.data.get("cities", {})
        body = None if self.tel_trailer == "Alle" else self.tel_trailer
        job = self.truck.get("job") if self.truck else None
        out = {"title": "Kein Auftrag", "light": None, "light_text": "Kein Ziel gewählt",
               "truck": "🚛 Telemetrie aus", "tank": "Warte auf das Spiel" if self.live.get() else "Telemetrie aus",
               "speed": "", "ferry": "", "warn": False}
        target = None
        if job and job.get("dst") in cities:
            target = job["dst"]
            src_id = job.get("src") or ""
            src = clean_name(src_id, cities.get(src_id, src_id or "?"))
            out["title"] = f"{src} → {clean_name(target, cities[target])}"
            key = (src_id, target, self.live_city or self.last_city, id(self.data))
            if self.ferry_key_cache != key:  # Fährsuche nur bei Änderung, nicht bei jedem Takt
                self.ferry_key_cache = key
                self.ferry_text_cache = self._ferry_line(src_id, target)
            out["ferry"] = self.ferry_text_cache
        else:
            name = self.single_search.get().strip()
            target = getattr(self, "city_ids", {}).get(name)
            if target:
                out["title"] = f"Schnellsuche: {name}"
        if target and self.data.get("depots"):
            out.update(self._overlay_light(target, body))
        if self.truck:
            t = self.truck
            out["truck"] = f"🚛 {t['truck'] or 'Unbekannter LKW'}" + (f" · {t['odo_text']}" if t["odo_text"] else "")
            out["tank"] = f"⛽ {t['fuel']:.0f} von {t['capacity']:.0f} l · {t['range']:.0f} km"
            out["speed"] = speed_text(t["speed"])
            out["warn"] = bool(t["warning"])
        return out

    def _ferry_line(self, src, dst):
        """Fähre nur, wenn sie wirklich nötig ist (Modus aktiv)."""
        options = ferry_options(self.data, src, dst, self.live_city or self.last_city)
        if not options or options[0][3] != "aktiv":
            return ""
        _km, start, end, _mode = options[0]
        return f"⛴ {start} → {end}"

    def _overlay_light(self, city, body):
        """Ampel zur Zielstadt; Ergebnis wird gemerkt, bis sich Auswahl, Anhänger oder Daten ändern."""
        key = (city, body, self.no_adr.get(), id(self.data))
        if getattr(self, "_light_key", None) != key:
            self._light_key, self._light_val = key, self._light_rows(city, body)
        return self._light_val

    def _light_rows(self, city, body):
        cities = self.data.get("cities", {})
        rows = port_loads(self.data, city, body, self.no_adr.get())
        if light(rows) == "Grün":
            firms = [r[1] for r in rows if r[0] == "Grün"]
            more = f" (+{len(firms) - 3})" if len(firms) > 3 else ""
            return {"light": "Grün", "light_text": "GRÜN · " + ", ".join(firms[:3]) + more}
        near = neighbors(self.data, city, body, limit=1, no_adr=self.no_adr.get()) or []
        if near and near[0][1]:
            other = near[0][0]
            name = clean_name(other, cities.get(other, other))
            return {"light": "Rot", "light_text": f"ROT · 1. Ganz nah: {name.upper()}"}
        return {"light": "Rot", "light_text": "ROT · keine Ausweichorte bekannt"}

    def save_cfg(self):
        save(CONFIG, self.cfg)

    def toggle_overlay(self):
        if getattr(self, "overlay", None):
            self.overlay.set_visible(self.overlay_on.get())

    def overlay_settings(self):
        if getattr(self, "overlay", None):
            self.overlay.open_settings()

    def user_show(self):
        self.show()
        self.announce()

    def user_pick(self):
        """Eigene Auswahl in Startort oder Zielort: die Live-Anzeige bleibt stehen, bis 📍 gedrückt wird."""
        self.manual_view = True
        self.user_show()

    def follow_live(self):
        """📍: Live-Steuerung wieder einschalten und laufenden Auftrag bzw. aktuellen Standort sofort übernehmen."""
        self.manual_view = False
        self.last_job_key, self.last_city = None, None
        if self.truck:
            self.apply_telemetry(self.truck)
        self.show()

    def shortcuts(self):
        saved = self.cfg.get("keys", {})
        self.keys = {a: saved.get(a, default) for a, (_, default) in KEYS.items()}
        self.bound = []
        self.bind_keys()
        self.bind_all("<Escape>", lambda e: self.stop_speaking(), add="+")
        self.bind_all("<Key-F8>", lambda e: self.overlay.toggle()
                      if getattr(self, "overlay", None) and not self.overlay.hotkey else None, add="+")
        self.bind_all("<Key-F9>", lambda e: self.overlay.open_settings()
                      if getattr(self, "overlay", None) and not self.overlay.hotkey_f9 else None, add="+")
        if self.data:
            self.status.set(f"Bereit. ({key_text(self.keys['help'])} = Tastatur-Hilfe)")

    def bind_keys(self):
        def focus(box):
            box.focus_set()
            box.selection_range(0, "end")

        def speech():
            self.tts.set(not self.tts.get())
            self.toggle_tts()

        actions = {"help": lambda: self.settings(3), "check": lambda: self.job(refresh), "speech": speech,
                   "town": lambda: focus(self.single_search),
                   "trailer": lambda: focus(self.trailer)}
        for sequence in self.bound:
            self.unbind_all(sequence)
        self.bound = []
        for action, sequence in self.keys.items():
            variants = [sequence]
            letter = re.search(r"Key-([a-z])>$", str(sequence))
            if letter and "Shift" not in sequence:  # auch bei Feststelltaste
                variants.append(sequence[:-2] + letter[1].upper() + ">")
            for variant in variants:
                try:
                    self.bind_all(variant, lambda e, run=actions[action]: run())
                    self.bound.append(variant)
                except tk.TclError as e:
                    log(f"Taste nicht nutzbar {variant}: {e}")
        menu = self.menus[0]
        menu.entryconfigure(menu.index("Tastatur-Hilfe*"), label=f"Tastatur-Hilfe ({key_text(self.keys['help'])})")

    def set_keys(self, keys):
        self.keys = keys
        self.cfg["keys"] = keys
        save(CONFIG, self.cfg)
        self.bind_keys()

    def destroy(self):
        try:
            try:
                getattr(getattr(self, "overlay", None), "close", lambda: None)()
            except Exception as e:
                log(f"Overlay beim Beenden: {e!r}")
            try:
                win = getattr(self, "settings_window", None)
                if win is not None and win.winfo_exists():
                    win.destroy()
            except Exception:
                pass
            try:
                self.cfg["win_geometry"] = self.geometry()
                self.cfg["win_zoomed"] = self.state() == "zoomed"
                save(CONFIG, self.cfg)
            except Exception as e:
                log(f"Fensterposition nicht gespeichert: {e}")
            if hasattr(self, "speaker"):
                self.stop_speaking()
            super().destroy()
        except Exception:
            pass
        finally:
            os._exit(0)

if __name__ == "__main__":
    if "--basis" in sys.argv:  # nur für build_setup.bat
        sys.stdout.reconfigure(errors="replace")
        cfg_basis = load(CONFIG, {})
        code = cfg_basis.get("spiel", "ets2")
        select_game(code)
        data = load(DATA, {})
        if not data.get("depots") or not data.get("stand") or data.get("game_code") != code or data.get("fmt") != DATA_FORMAT:
            print("Liste ist unvollständig - lese die Spieldaten jetzt ein (einige Minuten) ...")
            game = cfg_basis.get(SPIEL["game"], "")
            if not game_executable(game, code).is_file():
                game = find_game()
            try:
                if data.pop("stand", None):
                    save(DATA, data)
                print(refresh({"game": game, "extractor": ""}, lambda t: print(t, flush=True)))
                data = load(DATA, {})
            except Exception as e:
                log(traceback.format_exc())
                print(f"Einlesen nicht möglich: {e}")
                data = data if data.get("depots") else load(DATA, {})
                if not data.get("depots"):
                    sys.exit("Keine Liste vorhanden - bitte Meldung oben und das Log schicken.")
                print("Nehme die vorhandene Liste. Der Tester liest beim ersten Start selbst ein.")
        num = tuple(int(x) for x in VERSION.split(".")) + (0,)
        strings = {"CompanyName": AUTHOR, "FileDescription": "TruckDispo", "ProductName": "TruckDispo",
                   "LegalCopyright": "© 2027 " + AUTHOR, "FileVersion": VERSION, "ProductVersion": VERSION}
        table = ", ".join(f"StringStruct({k!r}, {v!r})" for k, v in strings.items())
        Path("version_info.txt").write_text(
            f"VSVersionInfo(ffi=FixedFileInfo(filevers={num}, prodvers={num}), kids=[StringFileInfo("
            f"[StringTable('040704B0', [{table}])]), VarFileInfo([VarStruct('Translation', [1031, 1200])])])",
            encoding="utf-8")
        basis_out = Path("daten_basis_ets2.json" if code == "ets2" else "daten_basis_ats.json")
        basis_out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        sys.exit(0)
    if "--selftest" in sys.argv:
        buf = bytearray(7112)
        buf[0] = 1
        struct.pack_into("<f", buf, 1056, 105051.4)
        buf[2364:2364 + 7] = b"Renault"
        buf[2492:2492 + 1] = b"T"
        select_game("ets2")
        t = parse_telemetry(bytes(buf))
        assert t["truck"] == "Renault T", t["truck"]
        assert t["odo_text"] == "105.051 km", t["odo_text"]
        select_game("ats")
        t = parse_telemetry(bytes(buf))
        assert t["odo_text"] == f"{round(105051.4 * 0.621371):,} mi".replace(",", "."), t["odo_text"]
        select_game("ets2")
        assert overlay is not None, "overlay.py nicht ladbar"
        assert overlay.clean_time("8:5") is None and overlay.clean_time("18:30") == "18:30"
        assert overlay.spoken_time("18:30") == "18 Uhr 30" and overlay.spoken_time("18:00") == "18 Uhr"
        assert overlay.frame_problems([("50 km/h", "#fff")], ["50 km/h"], "50 km/h") == []
        assert overlay.frame_problems([("50 km/h", "#fff")], ["40 km/h"], "50 km/h")  # Abweichung erkannt
        assert overlay.frame_problems([("Auftrag", "#fff")], ["Auftrag"], "50 km/h")  # fehlendes Tempo erkannt
        tk.Tk().destroy()
        print("Selbsttest OK")
        sys.exit(0)
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        mutex = kernel.CreateMutexW(None, False, "TruckListenEinmal")
        if ctypes.get_last_error() == 183:  # läuft schon
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo("TruckDispo", "TruckDispo ist bereits geöffnet.")
            sys.exit(0)
    App().mainloop()
