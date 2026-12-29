"""TruckListen - liest nur offizielle .scs-Dateien aus dem ETS2-Installationsordner."""
import ctypes, hashlib, json, socket, os, queue, re, shutil, subprocess, sys, tempfile, threading, time, struct, traceback, urllib.request, zipfile, zlib
import tkinter as tk
import base64, math
from concurrent.futures import ThreadPoolExecutor, as_completed
import unicodedata
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import ttk, filedialog, messagebox
import tkinter.font as tkfont

# Windows-DPI-Awareness aktivieren, bevor Tk-Fenster erzeugt werden.
if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass

VERSION = "6.0.0"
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
    old = data.get("stand")
    if not data.get("depots") or not old or not data.get("proj"):  # ohne Kartendaten neu einlesen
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
UPDATE_URL = "https://raw.githubusercontent.com/wolf5512/TruckListen/main/version.json"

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
SECTOR_RE = re.compile(r"^sec[+-]\d{4}[+-]\d{4}\.(?:base|aux)$", re.I)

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
        re.match(r"^sec[+-]\d{4}[+-]\d{4}\.(base|aux)$", path.rsplit("/", 1)[-1].lower())))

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

BLOCK = re.compile(r"\b(city_data|cargo_data|ferry_data|ferry_connection)\s*:\s*([\w.]+)\s*\{([^{}]*)\}")

def field(body, key):
    m = re.search(rf'\b{key}\s*:\s*"?([^"\r\n]*)', body)
    return m.group(1).strip() if m else ""

def parse(out, status=lambda s: None):
    d = {"cities": {}, "cargo": {}, "ports": {}, "links": [], "companies": {}}
    files = [p for p in (out / "def").rglob("*") if p.suffix.lower() in (".sii", ".sui")
             and p.relative_to(out / "def").parts[0].lower().startswith(WANTED)]
    for number, path in enumerate(files):
        if number % 200 == 0:
            status(f"Werte Spieldateien aus: {number} von {len(files)}")
        try:
            text = path.read_text(encoding="utf-8-sig", errors="replace")
        except OSError as e:
            log(f"Lesefehler {path}: {e}")
            continue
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
    return d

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
    if token.startswith("_"):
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
                return x - 0.5, z - 0.5
        j = data.find(uid, j + 1)
    return sx, sz

def scan_depots(out, d, status):
    """Firmen-Einträge der Kartensektoren: Stadt (8), Prefab (8), Firma (8)."""
    cities = {scs_token(c): c for c in d["cities"] if scs_token(c)}
    firms = {scs_token(f): f for f in d["companies"] if scs_token(f)}
    with RAM_SECTORS_LOCK:
        files = [(p.stem + p.suffix, p.read_bytes()) for p in (out / "map").rglob("*")
                 if p.suffix.lower() in (".base", ".aux")
                 and f"{p.parent.name}/{p.name}".lower() not in RAM_SECTORS]
        files.extend(RAM_SECTORS.values())
    if not cities or not firms or not files:
        return {}
    pattern = trie_regex(cities)  # alle Stadt-Token sind 8 Byte lang
    found, spots = {}, {}
    for number, (filename, data) in enumerate(files):
        if number % 100 == 0:
            status(f"Prüfe Karten-Depots: {number} von {len(files)}")
        for m in pattern.finditer(data):
            i = m.start()
            firm = firms.get(data[i + 16:i + 24])
            if firm and data[i + 8:i + 16] != bytes(8):
                found.setdefault(cities[m.group()], set()).add(firm)
                sector = re.match(r"sec([+-]\d{4})([+-]\d{4})", Path(filename).stem)
                if sector:
                    spot = node_position(data, data[i + 24:i + 32], int(sector[1]), int(sector[2]))
                    spots.setdefault(cities[m.group()], []).append(spot)
    d["pos"] = {c: [sum(v) / len(v) for v in zip(*p)] for c, p in spots.items()}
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
        d["proj"] = read_projection(out, SPIEL["code"])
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
    text = (raw or key or "").strip()
    if key and key.lower() in LOCAL_NAMES:
        return LOCAL_NAMES[key.lower()]
    if text in LOCAL_NAMES:
        return LOCAL_NAMES[text]
    if any(ch in GREEK_CYR for ch in text):
        return text.translate(GREEK_CYR)
    return text

def kind_of(*names):
    s = " ".join(names).lower()
    if re.search(r"tunnel|train|rail", s):
        return "Autozug (laut Name)"
    if re.search(r"river|danube", s):
        return "Flussfähre (laut Name)"
    return "Fähre/Zug (Art nicht belegt)"

def dekey(text):
    """Deutsche Wörterbuch-Sortierung: ä wie a, ö wie o (Köln zwischen Kokkola und Koper)."""
    text = text.lower().replace("ß", "ss").replace("ø", "o").replace("ł", "l").replace("æ", "ae")
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))

def port_rows(d):
    """Eine Zeile pro Verbindung: (Start-ID, Ziel-ID, Startort, Zielort, Art, Richtung)."""
    links = {tuple(x) for x in d.get("links", [])}
    name = lambda k: clean_name(k, d["ports"].get(k, k))
    return sorted(((a, b, name(a), name(b), kind_of(name(a), name(b)),
                    "Hin & Zurück" if (b, a) in links else "Einbahn")
                   for a, b in links), key=lambda r: (dekey(r[2]), dekey(r[3])))

def port_city(d, port):
    """Nur eindeutige Treffer (gleiche ID oder gleicher Name), sonst None."""
    if port in d["cities"]:
        return port
    name = clean_name(port, d["ports"].get(port, port)).lower()
    return next((k for k, n in d["cities"].items() if clean_name(k, n).lower() == name), None)

MIN_CARGOS, MIN_SHARE = 2, 0.05  # Firmenregel: so viele passende Frachten in out/ und so viel Anteil

def matches(d, firm, body):
    """{Anhängername: Belege} - nur Anhänger, die beide Schwellen erreichen."""
    out = d["companies"].get(firm, {}).get("out", [])
    hits = {}
    for x in out:
        for b in d["cargo"].get(x, {}).get("bodies", []):
            name = trailer(b)
            if name and (not body or name == body):
                hits.setdefault(name, {})[x] = b
    return {n: h for n, h in hits.items() if len(h) >= MIN_CARGOS and len(h) >= MIN_SHARE * len(out)}

def port_loads(d, city, body):
    """Nur Grün oder Rot. Leere Liste = Spieldaten fehlen. body=None bedeutet alle Anhänger."""
    if not d.get("depots"):
        return []
    rows = []
    for firm in d["depots"].get(city, []):
        hits = matches(d, firm, body)
        if hits:
            proof = sorted({f"{x}: {b}" for h in hits.values() for x, b in h.items()})
            rows.append(("Grün", firm, ", ".join(proof), ", ".join(sorted(hits)), "belegt"))
    note = "keine passende Firma" if d["depots"].get(city) else "keine Firma in dieser Stadt"
    return rows or [("Rot", "-", "-", "-", note)]

def neighbors(d, city, body, limit=3):
    """Nächste Städte mit Grün; Lage aus den Kartensektoren der Depots."""
    pos = d.get("pos", {})
    if city not in pos:
        return None
    x, z = pos[city]
    found = []
    for other in sorted((c for c in pos if c != city), key=lambda c: (pos[c][0] - x) ** 2 + (pos[c][1] - z) ** 2):
        rows = [r for r in port_loads(d, other, body) if r[0] == "Grün"]
        if rows:
            found.append((other, rows))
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
    known = cfg.get("installed_sha256", "").lower() or sha  # erster Abgleich: nur merken
    return info, sha, num(info["version"]) > num(VERSION) or bool(sha) and sha != known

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
    blob = fetch(info.get("download_url") or info["url"], cfg.get("token"))
    if hashlib.sha256(blob).hexdigest() != info["sha256"].lower():
        raise RuntimeError("SHA-256 stimmt nicht - Update verworfen.")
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
        "ports": ("Häfen, Fokus Startort", "<Control-Key-1>"), "town": ("Stadt & Anhänger, Fokus Stadt", "<Control-Key-2>"),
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

def count_text(target, rows):
    """Anzahl für die Ansage: Standorte bei "Alle Orte", sonst passende Firmen."""
    n = len(rows)
    if target in ("Alle Orte", ""):
        return "keine Standorte. " if n == 0 else f"{n} Standort{'' if n == 1 else 'e'}. "
    if not n or str(rows[0][0]).startswith("✖"):  # "keine passende Firma" steht schon in der Zeile
        return ""
    return f"{n} passende Firm{'a' if n == 1 else 'en'}. "

# ---- Dispo-Karte und WLAN-Tablet-Ansicht ----
# ---- Projektion (Werte nach truckermudgeon/maps; def/map_data hat Vorrang) ----
EARTH = 6370997.0
PROJ = {"ets2": {"sp1": 37.0, "sp2": 65.0, "lat": 50.0, "lon": 15.0, "factor": [-0.000171570875, 0.0001729241463],
                 "offset": [16660.0, 4150.0]},
        "ats": {"sp1": 33.0, "sp2": 45.0, "lat": 39.0, "lon": -96.0, "factor": [-0.00017706234, 0.000176689948],
                "offset": [0.0, 0.0]}}

def read_projection(out, code):
    proj = dict(PROJ[code])
    for path in sorted((out / "def").glob("map_data*.si*")):
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        for key, rx in (("sp1", r"standard_paral+el_1"), ("sp2", r"standard_paral+el_2"),
                        ("lat", "center_lat"), ("lon", "center_long")):
            m = re.search(rx + r"\s*:\s*(-?[\d.]+)", text)
            if m:
                proj[key] = float(m[1])
        for key, rx in (("origin", "map_origin"), ("factor", "map_factor"), ("offset", "map_offset")):
            m = re.search(rx + r"\s*:\s*\(\s*([-\d.eE]+)\s*,\s*([-\d.eE]+)", text)
            if m:
                pair = [float(m[1]), float(m[2])]
                if key == "origin":
                    proj["lat"], proj["lon"] = pair
                elif key != "factor" or max(map(abs, pair)) < 0.01:  # nur Grad je Spieleinheit
                    proj[key] = pair
    return proj

def scs_to_latlon(x, z, proj, code):
    """Spielkoordinaten -> (Breite, Länge) über die inverse Lambert-Kegelprojektion."""
    standard = code == "ets2" and abs(proj["lat"] - 50) < 1 and abs(proj["lon"] - 15) < 1
    sx, sz = math.floor(x / 4000), math.floor(z / 4000)
    x, z = x - proj["offset"][0], z - proj["offset"][1]
    if standard and -14 <= sz <= -2 and sx <= -8 and (sx, sz) != (-8, -2):  # Großbritannien/Irland
        x, z = (x - 31100 / 2) * 0.75, (z - 5500 / 2) * 0.75
    degree = math.pi * EARTH / 180
    px, py = x * proj["factor"][1] * degree, z * proj["factor"][0] * degree
    p1, p2, p0 = (math.radians(proj[k]) for k in ("sp1", "sp2", "lat"))
    t = lambda p: math.tan(math.pi / 4 + p / 2)
    n = math.log(math.cos(p1) / math.cos(p2)) / math.log(t(p2) / t(p1))
    f = math.cos(p1) * t(p1) ** n / n
    r0 = EARTH * f / t(p0) ** n
    r = math.copysign(math.hypot(px, r0 - py), n)
    theta = math.atan2(px, r0 - py)
    lat = 2 * math.atan((EARTH * f / r) ** (1 / n)) - math.pi / 2
    return max(-85, min(85, math.degrees(lat))), proj["lon"] + math.degrees(theta / n)

def mercator(lat, lon, zoom):
    size = 256 * 2 ** zoom
    y = math.asinh(math.tan(math.radians(lat)))
    return (lon + 180) / 360 * size, (1 - y / math.pi) / 2 * size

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

def parse_telemetry(b):
    if not b[0]:
        return None
    f = lambda o: struct.unpack_from("<f", b, o)[0]
    x, _, z = struct.unpack_from("<ddd", b, 2200)
    return {"game": struct.unpack_from("<I", b, 52)[0], "capacity": f(704), "speed": f(768), "fuel": f(820),
            "range": f(828), "warning": bool(b[1564]), "x": x, "z": z,
            "heading": (1 - struct.unpack_from("<d", b, 2224)[0]) % 1 * 360,
            "attached": bool(b[6080]), "body": b[7048:7112].split(b"\0")[0].decode("ascii", "replace")}

WEB_PAGE = """<!doctype html><html lang="de"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TruckDispo Karte</title><style>html,body,#m{margin:0;height:100%;font:15px sans-serif;background:#aad3df;color:#111}canvas{touch-action:none}
.dunkel{filter:invert(1) hue-rotate(180deg) brightness(.95)}
.b{position:fixed;z-index:1000;background:#fff;border-radius:8px;padding:8px}#t{right:8px;top:8px}
#i{left:8px;right:8px;bottom:20px;white-space:pre-line;max-height:32vh;overflow:auto}</style>
<div id="m"></div><div class="b" id="t"><label><input type="checkbox" id="o">Nur grüne/blaue Ziele</label> <button id="f">Gesamtkarte</button>
<button id="c">LKW zentrieren</button> <label><input type="checkbox" id="k">Dunkel</label></div><div class="b" id="i">Lade ...</div><script>
const $=i=>document.getElementById(i);let d=null,sel=null,key='',view=null,pc=null,started=false;
const el=(t,a)=>Object.assign(document.createElement(t),a),shown=k=>d.cities[k].ok||!$('o').checked,
keys=()=>Object.keys(d.cities).filter(k=>d.cities[k].ll&&shown(k)).sort((a,b)=>d.cities[a].ok-d.cities[b].ok),col=q=>q.ok?d.green:'#8a6a6a';
function show(){const q=d.cities[sel];$('i').textContent=(q?q.n+'\\n'+(q.firms.join('\\n')||'keine passende Ladung'):'Stadt antippen. Anhänger: '+d.trailer)
+(d.tour.length?'\\nTour: '+d.tour.map(k=>d.cities[k].n).join(' > '):'')+(d.fuel?'\\n'+d.fuel:'')}
function pick(k){sel=k;view.draw();show()}
function leaf(){const map=L.map('m',{zoomControl:false,maxBoundsViscosity:1}).setView([50,10],4),layer=L.layerGroup().addTo(map);let tiles,fitZoom=4;
const base=()=>{if(tiles)tiles.remove();tiles=L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png',
{subdomains:'abc',className:$('k').checked?'dunkel':'',attribution:'&copy; OpenStreetMap-Mitwirkende'}).addTo(map)};$('k').onchange=base;base();
const v={fit(){const a=keys().map(k=>d.cities[k].ll);if(a.length){const b=L.latLngBounds(a),padLat=Math.max(.02,(b.getNorth()-b.getSouth())*.05),padLon=Math.max(.02,(b.getEast()-b.getWest())*.05),bounds=L.latLngBounds([b.getSouth()-padLat,b.getWest()-padLon],[b.getNorth()+padLat,b.getEast()+padLon]);map.setMinZoom(0);map.setMaxBounds(bounds);map.fitBounds(b,{padding:[map.getSize().x*.03,map.getSize().y*.03]});fitZoom=map.getZoom();map.setMinZoom(fitZoom);map.setMaxBounds(bounds)}},
center(){if(d.truck)map.setView(d.truck.ll,Math.max(map.getZoom(),fitZoom))},
draw(){layer.clearLayers();const zoom=map.getZoom(),near=zoom>=fitZoom+2,used=[];
for(const [a,b] of d.ferries)if(d.cities[a].ll&&d.cities[b].ll&&shown(a)&&shown(b))L.polyline([d.cities[a].ll,d.cities[b].ll],{color:'#345',weight:1,dashArray:'5 4'}).addTo(layer);
const tour=d.tour.map(k=>d.cities[k].ll).filter(Boolean);L.polyline(tour,{color:'#e6a100',weight:4}).addTo(layer);L.polyline(d.track,{color:'#7a1fa2',weight:3}).addTo(layer);
for(const k of keys()){const q=d.cities[k],radius=zoom>=fitZoom+2?5.5:zoom===fitZoom+1?4:3;L.circleMarker(q.ll,{radius,color:zoom>=fitZoom+2?(q.port?'#111':'#fff'):'transparent',weight:zoom>=fitZoom+2&&(q.ok||q.port)?1:0,fillColor:col(q),fillOpacity:1}).on('click',()=>pick(k)).addTo(layer)}
for(const k of keys().reverse()){const q=d.cities[k],must=k===sel||d.tour.includes(k);if(!must&&!q.ok&&!near)continue;
const p=map.latLngToContainerPoint(q.ll),w=q.n.length*8,dx=zoom<=fitZoom?30:near?2:14,dy=zoom<=fitZoom?33:near?19:26;if(!must&&used.some(u=>Math.abs(u[0]-p.x)<(u[2]+w)/2+dx&&Math.abs(u[1]-p.y)<dy))continue;used.push([p.x,p.y,w]);
L.tooltip({permanent:true,direction:'right'}).setLatLng(q.ll).setContent(el('span',{textContent:q.n})).addTo(layer)}
if(d.truck){const a=el('div',{textContent:'▲'});a.style.cssText='font-size:24px;color:#d00;transform:rotate('+d.truck.heading+'deg)';
L.marker(d.truck.ll,{icon:L.divIcon({html:a,className:'',iconSize:[24,24]})}).addTo(layer)}}};map.on('zoomend',()=>d&&v.draw());return v}
function plain(){const c=el('canvas',{}),g=c.getContext('2d');$('m').replaceChildren(c);let s=null,x=0,y=0,drag=null;
const M=q=>[(q[1]+180)/360,(1-Math.asinh(Math.tan(q[0]*Math.PI/180))/Math.PI)/2],P=q=>{const m=M(q);return[m[0]*s+x,m[1]*s+y]};
const path=(a,col,w)=>{g.strokeStyle=col;g.lineWidth=w;g.beginPath();a.forEach((q,n)=>g[n?'lineTo':'moveTo'](...P(q)));g.stroke()};
const v={fit(){const a=keys().map(k=>M(d.cities[k].ll));if(!a.length)return;const xs=a.map(p=>p[0]),ys=a.map(p=>p[1]),x0=Math.min(...xs),x1=Math.max(...xs),y0=Math.min(...ys),y1=Math.max(...ys);
s=.94*Math.min(innerWidth/(x1-x0||1),innerHeight/(y1-y0||1));x=innerWidth/2-(x0+x1)/2*s;y=innerHeight/2-(y0+y1)/2*s;v.draw()},
center(){if(d.truck){const p=P(d.truck.ll);x+=innerWidth/2-p[0];y+=innerHeight/2-p[1];v.draw()}},
draw(){c.width=innerWidth;c.height=innerHeight;if(s===null)return;
for(const [a,b] of d.ferries)if(d.cities[a].ll&&d.cities[b].ll)path([d.cities[a].ll,d.cities[b].ll],'#567',1);
path(d.tour.map(k=>d.cities[k].ll).filter(Boolean),'#e6a100',4);path(d.track,'#7a1fa2',3);
for(const k of keys()){const q=d.cities[k],p=P(q.ll);g.fillStyle=col(q);g.beginPath();g.arc(p[0],p[1],q.ok?4:2,0,7);g.fill();if(k===sel||d.tour.includes(k)){g.fillStyle='#111';g.fillText(q.n,p[0]+8,p[1])}}
if(d.truck){const p=P(d.truck.ll);g.fillStyle='#d00';g.fillRect(p[0]-6,p[1]-6,12,12)}}};
c.onwheel=e=>{e.preventDefault();const f=e.deltaY<0?1.3:1/1.3;x=e.clientX-(e.clientX-x)*f;y=e.clientY-(e.clientY-y)*f;s*=f;v.draw()};
c.onpointerdown=e=>drag=[e.clientX,e.clientY,0];c.onpointermove=e=>{if(!drag)return;const a=e.clientX-drag[0],b=e.clientY-drag[1];x+=a;y+=b;drag=[e.clientX,e.clientY,drag[2]+Math.abs(a)+Math.abs(b)];v.draw()};
c.onpointerup=e=>{if(drag&&drag[2]<8&&d)pick(keys().find(k=>{const p=P(d.cities[k].ll);return Math.hypot(p[0]-e.clientX,p[1]-e.clientY)<18})||null);drag=null};return v}
$('o').onchange=()=>d&&view.draw();$('f').onclick=()=>d&&view.fit();$('c').onclick=()=>d&&view.center();
async function load(){try{const t=await(await fetch('data.json')).text();if(t!==key){const n=JSON.parse(t);key=t;if(n.cities){const fresh=!d||d.game!==n.game;d=n;if(!d.cities[sel])sel=null;
if(d.only!==pc){pc=d.only;$('o').checked=pc}if(fresh)view.fit();view.draw();show()}}}catch(e){$('i').textContent='Keine Verbindung zum PC.'}setTimeout(load,1500)}
function start(make){if(started)return;started=true;view=make();load()}
document.head.append(el('link',{rel:'stylesheet',href:'https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.css',integrity:'sha384-sHL9NAb7lN7rfvG5lfHpm643Xkcjzp4jFvuavGOndn6pjVqS6ny56CAt3nsEVT4H',crossOrigin:'anonymous'}),
el('script',{src:'https://cdn.jsdelivr.net/npm/leaflet@1.9.4/dist/leaflet.js',integrity:'sha384-cxOPjt7s7Iz04uaHJceBmS+qpjv2JkIHNVcuOrM+YHwZOmJGBXI00mdUXEq65HTH',crossOrigin:'anonymous',onload:()=>start(leaf),onerror:()=>start(plain)}));
setTimeout(()=>start(plain),5000);
</script>"""

def lan_address():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("10.255.255.255", 1))  # sendet nichts
            return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"

class MapMixin:
    def map_page(self, nb):
        page = ttk.Frame(nb)
        nb.add(page, text="🗺️ Dispo-Karte")
        self.map_tab, self.server, self.web_state = page, None, b"{}"
        self.tour, self.picked, self.view, self.drag, self.cities, self.ferries = [], None, None, None, {}, []
        self.auto_fit, self.truck, self.track, self.live_job, self.last_track = True, None, [], None, 0
        self.tiles, self.tile_wait, self.pool = {}, set(), ThreadPoolExecutor(4)
        self.only_green, self.planning, self.tablet, self.record = (tk.BooleanVar() for _ in range(4))
        self.live = tk.BooleanVar(value=bool(self.cfg.get("live", False)))
        bars = [ttk.Frame(page, padding=(4, 2)) for _ in range(3)]
        for bar in bars:
            bar.pack(fill="x")

        def add(row, widget, **options):
            widget(bars[row], **options).pack(side="left", padx=3)

        add(0, ttk.Label, text="Anhänger")
        self.map_trailer = ttk.Combobox(bars[0], state="readonly", width=24)
        self.map_trailer.pack(side="left")
        self.map_trailer.bind("<<ComboboxSelected>>", lambda e: self.pick_trailer())
        add(0, ttk.Checkbutton, text="Tour planen", variable=self.planning)
        add(0, ttk.Button, text="Etappe zurück", command=lambda: self.cut_tour(-1))
        add(0, ttk.Button, text="Tour löschen", command=lambda: self.cut_tour(0))
        add(1, ttk.Checkbutton, text="Nur grüne/blaue Ziele", variable=self.only_green, command=self.map_refresh)
        add(1, ttk.Button, text="Gesamtkarte", command=self.map_fit)
        add(1, ttk.Checkbutton, text="📱 Tablet-Ansicht (WLAN)", variable=self.tablet, command=self.toggle_tablet)
        self.address = tk.StringVar()
        ttk.Entry(bars[1], textvariable=self.address, state="readonly", width=26).pack(side="left")
        add(2, ttk.Checkbutton, text="Live-GPS & Tank-Check (nur lokal)", variable=self.live, command=self.toggle_live)
        add(2, ttk.Button, text="LKW zentrieren", command=self.center_truck)
        add(2, ttk.Checkbutton, text="Route als Spur aufzeichnen", variable=self.record)
        add(2, ttk.Button, text="Spur speichern", command=self.save_track)
        add(2, ttk.Button, text="Spur laden", command=self.load_track)
        add(2, ttk.Button, text="Spur löschen", command=self.clear_track)
        self.fuel_text = tk.StringVar()
        ttk.Label(page, textvariable=self.fuel_text, padding=(6, 0)).pack(fill="x")
        body = ttk.Frame(page)
        body.pack(fill="both", expand=True)
        self.side = tk.Text(body, width=34, wrap="word", state="disabled")
        self.side.pack(side="right", fill="y")
        c = self.canvas = tk.Canvas(body, background="#aad3df", highlightthickness=0)
        c.pack(side="left", fill="both", expand=True)
        c.bind("<ButtonPress-1>", lambda e: setattr(self, "drag", (e.x, e.y, 0)))
        c.bind("<B1-Motion>", self.map_drag)
        c.bind("<ButtonRelease-1>", self.map_click)
        c.bind("<MouseWheel>", lambda e: self.map_zoom(1 if e.delta > 0 else -1, e.x, e.y))
        c.bind("<Configure>", lambda e: self.map_draw())
        nb.bind("<<NotebookTabChanged>>", lambda e: self.map_refresh(), add="+")
        if self.live.get():
            self.live_job = self.after(1500, self.tick_live)

    def latlon(self, x, z):
        code = SPIEL["code"]
        return scs_to_latlon(x, z, self.data.get("proj") or PROJ[code], code)

    def map_cities(self):
        d, choice = self.data, self.map_trailer.get()
        body = None if choice in ("", "Alle") else choice
        ports = {port_city(d, p) for p in d.get("ports", {})}
        result = {}
        for city, (sx, sz) in d.get("pos", {}).items():
            green = [r for r in port_loads(d, city, body) if r[0] == "Grün"]
            x, z = (sx + 0.5) * 4000, (sz + 0.5) * 4000
            result[city] = {"n": clean_name(city, d["cities"].get(city, city)), "xz": [x, z], "ll": self.latlon(x, z),
                            "ok": bool(green), "port": city in ports,
                            "firms": [f"{r[1].replace('_', ' ')}: {r[3]}" for r in green]}
        return result

    def map_refresh(self):
        if self.nb.select() != str(self.map_tab) and not self.server:
            return
        self.map_trailer["values"] = self.trailer["values"]
        self.map_trailer.set(self.trailer.get())
        self.cities = self.map_cities() if self.data.get("depots") else {}
        for n, city in enumerate(self.tour):  # Etappen ohne Anschlussladung fallen weg
            if city not in self.cities or not self.cities[city]["ok"]:
                del self.tour[n:]
                break
        links = [(port_city(self.data, a), port_city(self.data, b)) for a, b in self.data.get("links", [])]
        self.ferries = sorted({tuple(sorted(x)) for x in links if x[0] in self.cities and x[1] in self.cities})
        self.map_draw()
        self.map_side()

    def colors_for_map(self):
        return ("#0072B2", "#E69F00") if self.colorblind.get() else ("#1a9e3f", "#ff0000")

    def shown(self, city):
        return self.cities[city]["ok"] or not self.only_green.get()

    def screen(self, ll):
        zoom, ox, oy = self.view
        x, y = mercator(*ll, zoom)
        return x - ox, y - oy

    def map_fit(self):
        self.auto_fit = True
        self.map_draw()

    def fit_view(self, w, h):
        lats, lons = zip(*(v["ll"] for v in self.cities.values()))
        for zoom in range(12, 1, -1):  # größte Stufe, in der alles zwischen 3 % und 97 % liegt
            x0, y0 = mercator(max(lats), min(lons), zoom)
            x1, y1 = mercator(min(lats), max(lons), zoom)
            if x1 - x0 <= w * 0.94 and y1 - y0 <= h * 0.94:
                break
        self.fit_zoom = zoom
        return [zoom, (x0 + x1 - w) / 2, (y0 + y1 - h) / 2]

    def clamp_view(self, w, h):
        if not self.view or not self.cities:
            return
        zoom, ox, oy = self.view
        zoom = max(getattr(self, "fit_zoom", zoom), min(12, zoom))
        scale = 2 ** (zoom - self.view[0])
        ox, oy = ox * scale, oy * scale
        pts = [mercator(*v["ll"], zoom) for v in self.cities.values()]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        mx = max(24, (max(xs) - min(xs)) * .05)
        my = max(24, (max(ys) - min(ys)) * .05)
        lo_x, hi_x = min(xs) - mx, max(xs) + mx - w
        lo_y, hi_y = min(ys) - my, max(ys) + my - h
        ox = (lo_x + hi_x) / 2 if lo_x > hi_x else max(lo_x, min(hi_x, ox))
        oy = (lo_y + hi_y) / 2 if lo_y > hi_y else max(lo_y, min(hi_y, oy))
        self.view = [zoom, ox, oy]

    def tile(self, key):
        if key in self.tiles:
            return self.tiles[key]
        if key not in self.tile_wait:
            self.tile_wait.add(key)
            self.pool.submit(self.fetch_tile, key)

    def fetch_tile(self, key):
        zoom, x, y = key
        path, data = APP / "tiles_osm" / f"{zoom}_{x}_{y}.png", None
        try:
            if path.is_file():
                data = path.read_bytes()
            else:
                url = f"https://tile.openstreetmap.org/{zoom}/{x}/{y}.png"
                data = download_bytes(url, 8, {"User-Agent": "TruckDispo/6.0 (https://github.com/wolf5512/TruckListen)"})
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
        except (OSError, RuntimeError, subprocess.SubprocessError) as e:
            log(f"Kachel {key}: {e}")
        self.q.put(("tile", (key, data)))

    def tile_done(self, key, data):
        if not data:  # offline: nach einer Minute erneut versuchen
            return self.after(60000, self.tile_wait.discard, key)
        self.tile_wait.discard(key)
        if len(self.tiles) > 300:
            self.tiles.clear()
        try:
            self.tiles[key] = tk.PhotoImage(data=base64.b64encode(data))
        except tk.TclError as e:
            return log(f"Kachel unlesbar {key}: {e}")
        if not getattr(self, "redraw_job", None):
            self.redraw_job = self.after(150, self.map_draw)

    def map_draw(self):
        self.redraw_job = None
        c = self.canvas
        c.delete("all")
        if not self.cities:
            c.create_text(20, 20, anchor="nw", text="Keine Koordinaten - bitte einmal „Jetzt prüfen“.")
            return
        w, h = max(c.winfo_width(), 200), max(c.winfo_height(), 200)
        if self.auto_fit or not self.view:
            self.view = self.fit_view(w, h)
        self.clamp_view(w, h)
        zoom, ox, oy = self.view
        for tx in range(int(ox // 256), int((ox + w) // 256) + 1):
            for ty in range(max(0, int(oy // 256)), min(2 ** zoom, int((oy + h) // 256) + 1)):
                image = self.tile((zoom, tx % 2 ** zoom, ty))
                if image:
                    c.create_image(tx * 256 - ox, ty * 256 - oy, anchor="nw", image=image)
        at = {k: self.screen(v["ll"]) for k, v in self.cities.items()}
        for a, b in self.ferries:
            if self.shown(a) and self.shown(b):
                c.create_line(*at[a], *at[b], fill="#334455", dash=(4, 4))
        for a, b in zip(self.tour, self.tour[1:]):
            c.create_line(*at[a], *at[b], width=4, fill="#e6a100", arrow="last")
        if len(self.track) > 1:
            c.create_line(*[n for p in self.track for n in self.screen(self.latlon(*p))], width=3, fill="#7a1fa2")
        fit_zoom = getattr(self, "fit_zoom", zoom)
        near = zoom >= fit_zoom + 2
        green = self.colors_for_map()[0]
        order = sorted(filter(self.shown, self.cities), key=lambda k: self.cities[k]["ok"])
        for city in order:
            (x, y), info = at[city], self.cities[city]
            r = (2.75 if zoom >= fit_zoom + 2 else 2.0 if zoom == fit_zoom + 1 else 1.5)
            c.create_oval(x - r, y - r, x + r, y + r, fill=green if info["ok"] else "#8a6a6a",
                          outline=("black" if info["port"] else "white" if info["ok"] else "") if zoom >= fit_zoom + 2 else "")
        first = [k for k in (self.picked, *self.tour) if k in self.cities]
        used, font = [], ("Segoe UI", max(9, self.fontsize.get() - 2), "bold")
        label_candidates = first + [k for k in order[::-1] if near or self.cities[k]["ok"]]
        min_dx, min_dy = (30, 15) if zoom <= fit_zoom else (2, 1) if near else (14, 8)
        for city in dict.fromkeys(label_candidates):
            x, y = at[city]
            if not (0 <= x <= w and 0 <= y <= h):
                continue
            item = c.create_text(x + 8, y, anchor="w", text=self.cities[city]["n"], font=font, fill="#111111")
            box = c.bbox(item)
            if any(box[0] < b[2] + min_dx and box[2] > b[0] - min_dx and
                   box[1] < b[3] + min_dy and box[3] > b[1] - min_dy for b in used):
                c.delete(item)
            else:
                used.append(box)
        if self.truck:
            x, y = self.screen(self.latlon(self.truck["x"], self.truck["z"]))
            a = math.radians(self.truck["heading"])
            tip = lambda turn, size: (x + math.sin(a + turn) * size, y - math.cos(a + turn) * size)
            c.create_polygon(*tip(0, 14), *tip(2.5, 11), *tip(-2.5, 11), fill="#d00000", outline="white", width=2)
        text = c.create_text(w - 4, h - 4, anchor="se", text="© OpenStreetMap-Mitwirkende", font=("Segoe UI", 8))
        c.tag_lower(c.create_rectangle(c.bbox(text), fill="white", outline=""), text)

    def map_side(self):
        info = self.cities.get(self.picked)
        lines = ([info["n"], "Ladung vorhanden" if info["ok"] else "Keine passende Ladung", *info["firms"], ""]
                 if info else ["Stadt anklicken.", "Schwarzer Rand = Hafen.", ""])
        if self.tour:
            lines += ["Tour:"] + [f"{n}. {self.cities[c]['n']}" for n, c in enumerate(self.tour, 1)]
        chosen = self.map_trailer.get()
        if chosen not in ("", "Alle") and (not self.picked or not self.cities.get(self.picked, {}).get("ok")):
            green_cities = [c for c, v in self.cities.items() if v["ok"]]
            if green_cities:
                if self.truck:
                    origin = (self.truck["x"] / 4000, self.truck["z"] / 4000)
                elif self.picked in self.data.get("pos", {}):
                    origin = self.data["pos"][self.picked]
                else:
                    coords = list(self.data.get("pos", {}).values())
                    origin = (sum(x for x, _ in coords) / len(coords), sum(z for _, z in coords) / len(coords)) if coords else (0, 0)
                nearest = min(green_cities, key=lambda c: (self.data["pos"][c][0]-origin[0])**2 + (self.data["pos"][c][1]-origin[1])**2)
                sx, sz = self.data["pos"][nearest]
                km = math.hypot((sx-origin[0])*4, (sz-origin[1])*4)
                lines += [f"Billigste Schnellreise: {self.cities[nearest]['n']} (~{km*1.15:.0f} €)"]
        self.side.configure(state="normal", font=("Segoe UI", self.fontsize.get()))
        self.side.delete("1.0", "end")
        self.side.insert("1.0", "\n".join(lines))
        self.side.configure(state="disabled")
        self.web_update()

    def web_update(self):
        if not self.server:
            return
        green, red = self.colors_for_map()
        truck = self.truck and {"ll": self.latlon(self.truck["x"], self.truck["z"]), "heading": self.truck["heading"]}
        self.web_state = json.dumps({
            "game": SPIEL["code"], "trailer": self.trailer.get() or "Alle", "green": green, "cities": self.cities,
            "ferries": self.ferries, "tour": self.tour, "only": self.only_green.get(), "truck": truck,
            "track": [self.latlon(*p) for p in self.track], "fuel": self.fuel_text.get()}).encode("utf-8")

    def map_drag(self, e):
        if not self.drag or not self.view:
            return
        x, y, moved = self.drag
        self.auto_fit = False
        before = self.view[1:]
        self.view[1] -= e.x - x
        self.view[2] -= e.y - y
        self.clamp_view(max(self.canvas.winfo_width(), 200), max(self.canvas.winfo_height(), 200))
        self.canvas.move("all", before[0] - self.view[1], before[1] - self.view[2])
        self.drag = (e.x, e.y, moved + abs(e.x - x) + abs(e.y - y))

    def map_zoom(self, step, x, y):
        if not self.view:
            return
        zoom, ox, oy = self.view
        new = max(getattr(self, "fit_zoom", zoom), min(12, zoom + step))
        f = 2 ** (new - zoom)
        self.auto_fit = False
        self.view = [new, (ox + x) * f - x, (oy + y) * f - y]
        self.map_draw()

    def map_click(self, e):
        moved, self.drag = self.drag and self.drag[2], None
        if moved is None or not self.cities:
            return
        if moved > 5:
            return self.map_draw()
        dist = lambda k: (self.screen(self.cities[k]["ll"])[0] - e.x) ** 2 + (self.screen(self.cities[k]["ll"])[1] - e.y) ** 2
        near = min(filter(self.shown, self.cities), key=dist, default=None)
        if not near or dist(near) > 144:
            return
        self.picked = near
        if self.planning.get():
            if not self.cities[near]["ok"]:
                self.status.set("Nicht als Etappe: Dort gibt es keine Anschlussladung.")
            elif not self.tour or self.tour[-1] != near:
                self.tour.append(near)
        self.map_draw()
        self.map_side()

    def cut_tour(self, keep):
        del self.tour[keep if keep else 0:]
        self.map_refresh()

    def pick_trailer(self):
        self.trailer.set(self.map_trailer.get())
        self.user_show()

    # ---- Live-GPS ----
    def toggle_live(self):
        self.cfg["live"] = self.live.get()
        save(CONFIG, self.cfg)
        if self.live_job:
            self.after_cancel(self.live_job)
            self.live_job = None
        if not self.live.get():
            self.truck = None
            self.fuel_text.set("")
            return self.map_refresh()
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
        self.live_job = self.after(1000, self.tick_live)
        try:
            t = read_telemetry()
            if t and t["game"] != {"ets2": 1, "ats": 2}[SPIEL["code"]]:
                t = None
            self.apply_telemetry(t)
        except (OSError, ValueError, struct.error) as e:
            log(f"Telemetrie: {e}")

    def apply_telemetry(self, t):
        self.truck = t
        if not t:
            self.fuel_text.set("Live: warte auf das Spiel (gewähltes Spiel mit Plugin starten).")
            return
        warn = "  ⚠ Bitte tanken!" if t["warning"] else ""
        self.fuel_text.set(f"Tank {t['fuel']:.0f} von {t['capacity']:.0f} l, Restreichweite {t['range']:.0f} km, "
                           f"{abs(t['speed']) * 3.6:.0f} km/h{warn}")
        name = trailer(t["body"]) if t["attached"] else None
        if name and name != self.trailer.get() and name in self.trailer["values"]:
            self.trailer.set(name)
            self.user_show()
        spots = {c: ((p[0] + .5) * 4000 - t["x"]) ** 2 + ((p[1] + .5) * 4000 - t["z"]) ** 2
                 for c, p in self.data.get("pos", {}).items()}
        city = min(spots, key=spots.get, default=None)
        if city and spots[city] < 3000 ** 2 and city != self.picked:
            self.picked = city
            label = next((n for n, k in self.city_ids.items() if k == city), None)
            if label:
                self.target.set(label)
                self.show()
        if self.record.get() and time.time() - self.last_track >= 3:
            self.last_track = time.time()
            self.track.append([round(t["x"]), round(t["z"])])
        self.map_refresh()

    def center_truck(self):
        if not self.truck or not self.view:
            self.status.set("Noch keine Live-Position.")
            return
        zoom = max(self.view[0], 8)
        x, y = mercator(*self.latlon(self.truck["x"], self.truck["z"]), zoom)
        self.view = [zoom, x - self.canvas.winfo_width() / 2, y - self.canvas.winfo_height() / 2]
        self.auto_fit = False
        self.map_draw()

    def save_track(self):
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("Spur", "*.json")])
        if path:
            try:
                Path(path).write_text(json.dumps({"game": SPIEL["code"], "points": self.track,
                                                  "trailer": self.trailer.get() or "Alle", "tour": self.tour},
                                                 ensure_ascii=False), encoding="utf-8")
            except OSError as e:
                messagebox.showerror("TruckDispo", f"Speichern nicht möglich: {e}")

    def load_track(self):
        path = filedialog.askopenfilename(filetypes=[("Spur", "*.json")])
        if not path:
            return
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
            if data["game"] != SPIEL["code"]:
                raise ValueError("Die Spur gehört zum anderen Spiel.")
            points = [[float(x), float(z)] for x, z in data["points"]]
            tour = [str(city) for city in data.get("tour", [])]
            name = str(data.get("trailer", ""))
            self.track = points
        except (OSError, ValueError, KeyError, TypeError) as e:
            return messagebox.showerror("TruckDispo", f"Spur nicht lesbar: {e}")
        if name in self.trailer["values"]:
            self.trailer.set(name)
            self.show()
        self.tour = [city for city in tour if city in self.data.get("pos", {})]
        self.map_refresh()
        if len(self.tour) < len(tour):
            self.status.set("Ein Teil der Tour passt nicht zu deiner Karte oder deinem Stand und wurde gekürzt.")

    def clear_track(self):
        if self.track and messagebox.askyesno("TruckDispo", "Aufgezeichnete Spur wirklich löschen?"):
            self.track = []
            self.map_refresh()

    def toggle_tablet(self):
        if not self.tablet.get():
            return self.stop_tablet()
        app = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                page = {"/": (WEB_PAGE.encode("utf-8"), "text/html"),
                        "/data.json": (app.web_state, "application/json")}.get(self.path)
                if not page:
                    return self.send_error(404)
                self.send_response(200)
                self.send_header("Content-Type", page[1] + "; charset=utf-8")
                self.send_header("Content-Length", str(len(page[0])))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(page[0])

            def log_message(self, *args):
                pass  # die fensterlose EXE hat keine Konsole

        for port in range(8765, 8771):
            try:
                self.server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
                break
            except OSError as e:
                log(f"Port {port}: {e}")
        if not self.server:
            self.tablet.set(False)
            return messagebox.showerror("TruckDispo", "Tablet-Ansicht konnte nicht starten (siehe Log).")
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.address.set(f"http://{lan_address()}:{port}")
        self.map_refresh()

    def stop_tablet(self):
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.address.set("")

class App(MapMixin, tk.Tk):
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
        self.cfg = {"game": GAME, "extractor": "",
                    "update_url": UPDATE_URL, "updater_aktiv": True, "token": "", **load(CONFIG, {})}
        self.cfg["update_url"] = UPDATE_URL  # fest eingetragen
        if not self.cfg.get("updater_freigeschaltet"):  # alte config.json einmalig umstellen
            self.cfg.update(updater_aktiv=True, updater_freigeschaltet=True)
        self.cfg.setdefault("game_ats", "")
        self.cfg.setdefault("voice_vol", 100)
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
        basis = basis_path(SPIEL["code"])
        if not self.data.get("depots") and basis.is_file():
            self.data = load(basis, {})
            save(DATA, self.data)
        self.q, self.busy = queue.Queue(), False
        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        self.check = ttk.Button(bar, text="Jetzt prüfen", command=lambda: self.job(refresh))
        self.check.pack(side="left", padx=3)
        self.colorblind = tk.BooleanVar(value=bool(self.cfg.get("colorblind", False)))
        style.configure("TMenubutton", font=("Segoe UI", 11))
        options = ttk.Menubutton(bar, text="Optionen ▾")
        menu = tk.Menu(options, tearoff=0, font=("Segoe UI", 11))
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
        self.voice = tk.StringVar(value=self.cfg.get("tts_voice") if self.cfg.get("tts_voice") in VOICES else "female")
        self.speech_id = 0
        voices = tk.Menu(menu, tearoff=0)
        for key, (label, _, _) in VOICES.items():
            voices.add_radiobutton(label=label, value=key, variable=self.voice, command=self.change_voice)
        menu.add_cascade(label="Stimme", menu=voices)
        menu.add_separator()
        menu.add_command(label="Alle Einstellungen ...", command=self.settings)
        menu.add_command(label="Tastatur-Hilfe", command=lambda: self.settings(2))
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
        games.add_checkbutton(label="Live-GPS & Tank-Check (nur lokal)", variable=tk.BooleanVar(),
                              command=lambda: None)
        self.live_entry = games.index("end")
        options["menu"] = menu
        options.pack(side="left", padx=3)
        ttk.Button(bar, text="Update suchen", command=lambda: self.job(update)).pack(side="left", padx=3)
        ttk.Label(self, text="© 2026 " + AUTHOR, padding=(6, 0)).pack(side="bottom", anchor="e")
        self.status = tk.StringVar(value="Bereit.")
        ttk.Label(self, textvariable=self.status, padding=6, wraplength=1060).pack(side="bottom", fill="x")
        self.progress = ttk.Progressbar(bar, mode="indeterminate", length=220)
        self.progress.pack(side="left", padx=10)
        self.pages()
        self.apply_font()
        self.fill()
        self.shortcuts()
        self.after(100, self.poll)
        self.after(1500, self.background_check)
        if not self.data.get("depots"):  # nur ohne jede Spieldaten automatisch einlesen
            self.after(800, lambda: self.job(refresh))
        elif (mark := stamp(self.game_cfg())) != self.cfg.get(SPIEL["stamp"]):  # still merken, nichts neu lesen
            self.cfg[SPIEL["stamp"]] = mark
            save(CONFIG, self.cfg)

    def pages(self):
        nb = self.nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True)
        harbour, town = ttk.Frame(nb), ttk.Frame(nb)
        nb.add(harbour, text="Häfen")
        nb.add(town, text="Stadt & Anhänger")
        self.map_page(nb)
        self.game_menu.entryconfigure(self.live_entry, variable=self.live, command=self.toggle_live)
        top = ttk.Frame(harbour, padding=6)
        top.pack(fill="x")
        ttk.Label(top, text="Ich fahre von").pack(side="left", padx=4)
        self.start = ttk.Combobox(top, state="readonly", width=30)
        self.start.pack(side="left")
        self.livesearch(self.start, self.user_ports)
        self.ports = self.table(harbour, (("Startort", 320), ("Zielort", 320), ("Art", 260), ("Richtung", 160)))
        pick = ttk.Frame(town, padding=6)
        pick.pack(fill="x")
        self.target = ttk.Combobox(pick, state="readonly", width=30)
        self.trailer = ttk.Combobox(pick, state="readonly", width=24)
        for label, box in (("Stadt", self.target), ("Mein Anhänger", self.trailer)):
            ttk.Label(pick, text=label).pack(side="left", padx=4)
            box.pack(side="left")
            box.bind("<<ComboboxSelected>>", lambda e: self.user_show())
        self.livesearch(self.target, self.user_show)
        self.info = tk.StringVar()
        ttk.Label(pick, textvariable=self.info).pack(side="left", padx=10)
        self.cargo = self.table(town, (("Ampel", 140), ("Firma", 240), ("Ladung", 260), ("Anhänger", 420)))
        self.apply_colors()

    def apply_colors(self):
        """Ampelfarben; im Farbmodus Okabe-Ito Blau/Orange."""
        blind = self.colorblind.get()
        for tag, color, text in (("Grün", "#0072B2" if blind else "#c8efc8", "white" if blind else "black"),
                                 ("Gelb", "#fff0a8", "black"),
                                 ("Rot", "#E69F00" if blind else "#ff0000", "black" if blind else "white"),
                                 ("Grau", "#dddddd", "black")):
            self.cargo.tag_configure(tag, background=color, foreground=text, font=("Segoe UI", self.fontsize.get(), "bold"))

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
        self.map_refresh()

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
            hits = [v for v in box["values"] if v not in ("Alle", "Alle Orte") and text in dekey(v)]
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
        """Jeder Ort mit Ladestelle; bei "Alle" auch Firmen ohne zugeordnete Abholfracht."""
        body = None if self.trailer.get() == "Alle" else self.trailer.get()
        places = spots = 0
        depots = self.data.get("depots", {})
        for city in sorted(depots, key=lambda c: dekey(clean_name(c, self.data["cities"].get(c, c)))):
            rows = [r for r in port_loads(self.data, city, body) if r[0] == "Grün"]
            places += bool(rows)
            spots += len(rows)
            name = clean_name(city, self.data["cities"].get(city, city))
            for r in rows:
                self.cargo.insert("", "end", values=(self.signal("Grün"), f"{name.upper()}  —  {r[1]}",
                                                     "Ladung vorhanden", r[3]), tags=("Grün",))
        self.info.set(f"{places} Orte, {spots} Ladestellen" if depots else "Bitte zuerst „Jetzt prüfen“")

    def show(self):
        self.cargo.delete(*self.cargo.get_children())
        if self.trailer.get() and self.trailer.get() != self.cfg.get(SPIEL["trailer"]):
            self.cfg[SPIEL["trailer"]] = self.trailer.get()  # Anhänger merken
            save(CONFIG, self.cfg)
        if self.target.get() in ("Alle Orte", ""):
            return self.show_all()
        city = self.city_ids.get(self.target.get())
        if not city:
            self.info.set("Bitte eine Stadt wählen.")
            return
        body = None if self.trailer.get() == "Alle" else self.trailer.get()
        rows = port_loads(self.data, city, body)
        for color, firm, cargo, bodies, note in rows:
            self.cargo.insert("", "end", values=(self.signal(color), firm,
                                                 "Ladung vorhanden" if color == "Grün" else note, bodies),
                              tags=(color,))
        if not rows:
            self.info.set("Spieldaten fehlen - bitte „Jetzt prüfen“")
            return
        info = "Ladungen, die du hier abholen kannst"
        if rows[0][0] == "Rot":
            near = neighbors(self.data, city, body)
            if near is None:
                info = "Für Nachbarstädte einmal „Jetzt prüfen“"
            else:
                info = "Nächste Städte mit passender Firma:"
                for other, found in near:
                    name = clean_name(other, self.data["cities"].get(other, other))
                    for r in found:
                        self.cargo.insert("", "end", values=(self.signal("Grün", "➔"), f"{name.upper()}  —  {r[1]}",
                                                             "Ladung vorhanden", r[3]), tags=("Grün",))
        if self.data.get("errors"):
            info += "  |  Achtung: Einlesen war unvollständig (siehe Log)"
        self.info.set(info)

    def show_ports(self):
        self.ports.delete(*self.ports.get_children())
        for row in port_rows(self.data):
            if self.start.get() in ("Alle", "", row[2]):
                self.ports.insert("", "end", values=row[2:])

    def fill(self):
        d = self.data
        if not d:
            self.status.set("Noch keine Daten - bitte „Jetzt prüfen“ klicken.")
            return
        cities = d.get("cities", {})
        self.city_ids = {clean_name(k, n): k for k, n in cities.items()}
        self.target["values"] = ["Alle Orte", *sorted(self.city_ids, key=dekey)]
        self.trailer["values"] = ["Alle", *sorted({trailer(b) for c in d.get("cargo", {}).values() for b in c["bodies"]} - {None}, key=dekey)]
        saved = self.cfg.get(SPIEL["trailer"])
        self.trailer.set(saved if saved in self.trailer["values"] else "Alle")
        self.start["values"] = ["Alle", *sorted({r[2] for r in port_rows(d)}, key=dekey)]
        self.start.set("Alle")
        self.show_ports()
        self.show()
        self.map_refresh()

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
        self.stop_speaking()
        select_game(code)
        self.truck, self.track, self.auto_fit = None, [], True
        self.cfg["spiel"] = code
        if not game_executable(self.cfg.get(SPIEL["game"], ""), SPIEL["code"]).is_file():
            self.cfg[SPIEL["game"]] = find_game()
        save(CONFIG, self.cfg)
        self.title(f"TruckDispo {VERSION} – {SPIEL['label']}")
        self.data, self.city_ids = load(DATA, {}), {}
        for tree in (self.ports, self.cargo):
            tree.delete(*tree.get_children())
        for box in (self.start, self.target, self.trailer):
            box["values"] = ()
            box.set("")
        self.info.set("")
        self.tour, self.picked, self.view, self.cities, self.ferries = [], None, None, {}, []
        self.fill()
        self.map_refresh()
        if self.data.get("depots"):
            self.status.set(SPIEL["label"] + " geladen.")
        elif (Path(self.cfg[SPIEL["game"]]) / "def.scs").is_file():
            self.job(refresh)
        else:
            self.status.set(f"{SPIEL['label']} nicht gefunden - Ordner unter „Einstellungen“ wählen.")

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
        def work():
            try:
                self.q.put(("done", func(cfg, lambda s: self.q.put(("info", s)))))
            except Exception as e:
                log(traceback.format_exc())
                self.q.put(("done", f"FEHLER: {e}"))
        threading.Thread(target=work, daemon=True).start()

    def poll(self):
        try:
            while not self.q.empty():
                kind, text = self.q.get()
                if kind == "tile":
                    self.tile_done(*text)
                    continue
                if kind == "speech":
                    self.play(*text)
                    continue
                if kind == "checked":
                    sha, available = text
                    if not self.cfg.get("installed_sha256") and sha:
                        self.cfg["installed_sha256"] = sha
                        save(CONFIG, self.cfg)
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
        if text.startswith(("Fertig", "Geprüft")):
            self.cfg[SPIEL["stamp"]] = stamp(self.game_cfg())
            save(CONFIG, self.cfg)
        if text.startswith("Fertig"):
            self.data = load(DATA, {})
            self.fill()
            self.status.set(text)
        messagebox.showinfo("TruckDispo", text)

    def report_callback_exception(self, exc, value, tb):
        log("".join(traceback.format_exception(exc, value, tb)))
        messagebox.showerror("TruckDispo", f"Fehler: {value} (Details im Log)")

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
        win.transient(self)
        nav = tk.Listbox(win, exportselection=False, width=22, height=10, font=("Segoe UI", self.fontsize.get()))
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

        def access(f):
            ttk.Checkbutton(f, text="Rot-Grün-Schwäche (Blau/Orange)", variable=self.colorblind,
                            command=self.toggle_colorblind).pack(anchor="w", pady=4)
            ttk.Label(f, text="Schriftgröße").pack(anchor="w", pady=(8, 0))
            for size, label in SIZES.items():
                ttk.Radiobutton(f, text=label, value=size, variable=self.fontsize,
                                command=self.change_font).pack(anchor="w", padx=16)
            ttk.Checkbutton(f, text="Ergebnis vorlesen (Sprachausgabe)", variable=self.tts,
                            command=self.toggle_tts).pack(anchor="w", pady=8)
            for key, (label, _, _) in VOICES.items():
                ttk.Radiobutton(f, text=label, value=key, variable=self.voice,
                                command=self.change_voice).pack(anchor="w", padx=16)
            ttk.Label(f, text="Stimme & Sprache – Lautstärke").pack(anchor="w", pady=(10, 0))
            volume = tk.IntVar(value=max(0, min(100, int(self.cfg.get("voice_vol", 100)))))
            def set_volume(value):
                self.cfg["voice_vol"] = max(0, min(100, int(float(value))))
                save(CONFIG, self.cfg)
            ttk.Scale(f, from_=0, to=100, variable=volume, command=set_volume, orient="horizontal").pack(fill="x", pady=4)
            ttk.Label(f, textvariable=tk.StringVar(value="0                         50                         100")).pack(anchor="w")
            ttk.Label(f, wraplength=460, text="Katja und Conrad brauchen Internet (der vorgelesene Text geht an "
                      "Microsoft). Ohne Internet liest eine Windows-Stimme.").pack(anchor="w", pady=6)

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
            ttk.Button(f, text="Log öffnen", command=self.open_log).pack(anchor="w", pady=10)
            ttk.Label(f, wraplength=460, justify="left", text="Karte: © OpenStreetMap-Mitwirkende; "
                      "Tablet: Leaflet 1.9.4 (BSD-2-Clause). Live-GPS: scs-telemetry 1.12.1, RenCloud, "
                      "MIT-Lizenz, Copyright (c) 2014 Hans (Lizenztext liegt im Programmordner).").pack(anchor="w", pady=4)
            ttk.Label(f, text=f"TruckDispo {VERSION}\n© 2026 {AUTHOR}").pack(anchor="w")

        pages = (("Spiel & Ordner", folders), ("Barrierefreiheit", access), ("Bedienung & Hilfe", helping))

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

    def apply_font(self):
        size = self.fontsize.get()
        for name in ("TkDefaultFont", "TkTextFont", "TkHeadingFont", "TkMenuFont"):
            tkfont.nametofont(name).configure(family="Segoe UI", size=size)
        style = ttk.Style(self)
        for name in (".", "TMenubutton", "Treeview.Heading"):
            style.configure(name, font=("Segoe UI", size))
        style.configure("TButton", font=("Segoe UI", size, "bold"))
        style.configure("Treeview", font=("Segoe UI", size, "bold"), rowheight=int(size * 2.7))
        for menu in (*self.menus, self.game_menu):
            menu.configure(font=("Segoe UI", size))
        for box in (self.start, self.target, self.trailer):
            box.configure(font=("Segoe UI", size))
        self.apply_colors()
        self.map_refresh()

    def change_font(self):
        self.cfg["font_size"] = self.fontsize.get()
        save(CONFIG, self.cfg)
        self.apply_font()

    def toggle_tts(self):
        self.cfg["tts"] = self.tts.get()
        save(CONFIG, self.cfg)
        if not self.tts.get():
            return self.stop_speaking()
        self.announce(self.nb.index("current"))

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

    def speak(self, text):
        """Natürliche Stimme im Hintergrund laden; klappt das nicht, liest Windows."""
        self.stop_speaking()
        if not self.tts.get() or os.name != "nt":
            return
        number, voice = self.speech_id, VOICES[self.voice.get()][1]
        text = text[:1500]
        path = APP / f"sprache_{os.getpid()}_{number}.mp3"

        def work():
            try:
                import asyncio, edge_tts
                APP.mkdir(parents=True, exist_ok=True)
                asyncio.run(asyncio.wait_for(edge_tts.Communicate(text, voice, rate="-5%").save(str(path)), 8))
                self.q.put(("speech", (number, path, text)))
            except Exception as e:
                log(f"Online-Stimme nicht verfügbar: {e!r}")
                self.q.put(("speech", (number, None, text)))

        threading.Thread(target=work, daemon=True).start()

    def play(self, number, path, text):
        if number != self.speech_id or not self.tts.get():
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
                  "if ($de) { $s.SelectVoice($de[0].Name) }; $s.Speak('Diese Stimme ist ohne Internet nicht installiert.') }; "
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

    def announce(self, tab):
        """Sagt kurz, was die Tabelle gerade zeigt."""
        tree = self.ports if tab == 0 else self.cargo
        rows = [tree.item(i)["values"] for i in tree.get_children()]
        if tab == 0:
            start = self.start.get() or "Alle"
            text = (f"{len(rows)} Verbindungen." if start == "Alle" else
                    f"Von {start}: " + ", ".join(str(r[1]) for r in rows[:10]) + ".")
        else:
            parts = [f"{str(r[0]).strip('✔➔✖ ').lower()}, {r[1] if str(r[1]) != '-' else r[2]}" for r in rows[:5]]
            text = f"{self.target.get() or 'Alle Orte'}, {self.trailer.get()}. {count_text(self.target.get(), rows)}" + ". ".join(parts)
            text = text.replace("(ok)", "").replace("_", " ").replace("—", ",")
        self.speak(text)

    def user_show(self):
        self.show()
        self.map_refresh()
        self.announce(1)

    def user_ports(self):
        self.show_ports()
        self.announce(0)

    def shortcuts(self):
        saved = self.cfg.get("keys", {})
        self.keys = {a: saved.get(a, default) for a, (_, default) in KEYS.items()}
        self.bound = []
        self.bind_keys()
        self.bind_all("<Escape>", lambda e: self.stop_speaking(), add="+")
        if self.data:
            self.status.set(f"Bereit. ({key_text(self.keys['help'])} = Tastatur-Hilfe)")

    def bind_keys(self):
        def focus(tab, box):
            self.nb.select(tab)
            box.focus_set()
            box.selection_range(0, "end")

        def speech():
            self.tts.set(not self.tts.get())
            self.toggle_tts()

        actions = {"help": lambda: self.settings(2), "check": lambda: self.job(refresh), "speech": speech,
                   "ports": lambda: focus(0, self.start), "town": lambda: focus(1, self.target),
                   "trailer": lambda: focus(1, self.trailer)}
        for sequence in self.bound:
            self.unbind_all(sequence)
        self.bound = []
        for action, sequence in self.keys.items():
            variants = [sequence]
            letter = re.search(r"Key-([a-z])>$", sequence)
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
        if hasattr(self, "speaker"):
            self.stop_speaking()
        if getattr(self, "server", None):
            self.stop_tablet()
        super().destroy()

if __name__ == "__main__":
    if "--basis" in sys.argv:  # nur für build_setup.bat
        sys.stdout.reconfigure(errors="replace")
        cfg_basis = load(CONFIG, {})
        code = cfg_basis.get("spiel", "ets2")
        select_game(code)
        data = load(DATA, {})
        if not data.get("depots") or not data.get("proj") or not data.get("stand") or data.get("game_code") != code:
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
                   "LegalCopyright": "© 2026 " + AUTHOR, "FileVersion": VERSION, "ProductVersion": VERSION}
        table = ", ".join(f"StringStruct({k!r}, {v!r})" for k, v in strings.items())
        Path("version_info.txt").write_text(
            f"VSVersionInfo(ffi=FixedFileInfo(filevers={num}, prodvers={num}), kids=[StringFileInfo("
            f"[StringTable('040704B0', [{table}])]), VarFileInfo([VarStruct('Translation', [1031, 1200])])])",
            encoding="utf-8")
        basis_out = Path("daten_basis_ets2.json" if code == "ets2" else "daten_basis_ats.json")
        basis_out.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        sys.exit(0)
    if "--selftest" in sys.argv:
        tk.Tk().destroy()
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
