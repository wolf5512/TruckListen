"""TruckDispo – In-Game-Overlay (wird von truckliste.py eingebunden).

Zeigt Auftrag, Ziel-Ampel, LKW, Tank, Tempo, Fähre und Uhrzeit über dem Spiel.
Form: schmale Info-Leiste oben (Standard) oder kompakter Kasten. Einstellungen stehen in config.json.
Die Erinnerungen (Trinken, Feierabend) starten bei jedem Programmstart auf Aus und bleiben danach
für die laufende Sitzung aktiv, bis sie ausgeschaltet werden oder TruckDispo beendet wird.
"""
import ctypes
import queue
import threading
import datetime
import time
import os
import re
import tkinter as tk
from ctypes import wintypes
from tkinter import ttk, messagebox

OVERLAY_API = 2  # wird von truckliste.py geprüft: veraltete overlay.py wird nicht geladen
IS_WIN = os.name == "nt"
BG, FG, GREY = "#1b1b1f", "#f2f2f2", "#9a9aa3"
GREEN, RED, ORANGE = "#5fd17a", "#ff6b6b", "#ffb347"
BLUE, ORANGE_BLIND = "#38BDF8", "#FB923C"  # Rot-Grün-Schwäche
BLOCKS = {"auftrag": "Auftrag (Start → Ziel)",
          "ampel": "Ziel-Ampel & Anschlussfirma",
          "lkw": "Mein LKW & Kilometerstand",
          "tank": "Tank & Restreichweite",
          "tempo": "Tempo (km/h bzw. mph)",
          "faehre": "Benötigte Fähre (falls aktiv)",
          "uhr": "Echte Uhrzeit (☀️ / 🌙)"}
FONTS = {9: "Klein (9)", 11: "Normal (11)", 13: "Groß (13)"}
DRINK_STEPS = (0, 45, 60, 90)
DRINK_LABELS = {0: "Aus", 45: "45 Min.", 60: "60 Min.", 90: "90 Min."}
HOTKEY_ID, VK_F8, WM_HOTKEY = 0x5454, 0x77, 0x0312
HOTKEY_F9_ID, VK_F9 = 0x5455, 0x78
SAMPLE = {"title": "Stadt A → Stadt B", "light": "Grün",
          "light_text": "GRÜN · Beispiel (+2)", "truck": "🚛 Renault T · 105k km",
          "tank": "⛽ 320/400 l · 610 km", "speed": "82 km/h",
          "ferry": "⛴ A → B", "warn": False}


def add_eta(text, now):
    """Hängt die reale Ankunftszeit hinter die Restzeit: '⏱ 48 Min.' -> '⏱ 48 Min. (15:30)'."""
    m = re.search(r"⏱ ([^·]+?)\s*$", text)
    if not m:
        return text
    rl = m.group(1).strip()
    secs = sum(int(n) * {"Std": 3600, "Min": 60, "Sek": 1}[u] for n, u in re.findall(r"(\d+)\s*(Std|Min|Sek)", rl))
    if not secs:
        return text
    eta = now + datetime.timedelta(seconds=secs)
    return text[:m.start()] + f"⏱ {rl} ({eta:%H:%M})"

def rl_text(sec):
    """Restzeit kompakt: '48 Min.', '38 Sek.', '1 Std. 25 Min.'."""
    sec = round(sec)
    if sec < 60:
        return f"{sec} Sek."
    if sec < 3600:
        return f"{max(1, round(sec / 60))} Min."
    return f"{sec // 3600} Std. {(sec % 3600) // 60} Min."

def clean_time(text):
    """HH:MM aus der Eingabe, sonst None."""
    m = re.fullmatch(r"\s*(\d{1,2})[:.](\d{2})\s*", text or "")
    if not m:
        return None
    h, minute = int(m[1]), int(m[2])
    return f"{h:02d}:{minute:02d}" if h < 24 and minute < 60 else None


def on_screen(x, y):
    """Liegt der Punkt (x, y) auf einem aktiven Monitor? Wie in restore_geometry (MonitorFromPoint)."""
    if not IS_WIN:
        return True
    try:
        class POINT(ctypes.Structure):
            _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
        user32 = ctypes.windll.user32
        user32.MonitorFromPoint.argtypes = (POINT, ctypes.c_uint)
        user32.MonitorFromPoint.restype = ctypes.c_void_p
        return bool(user32.MonitorFromPoint(POINT(x, y), 0))
    except (AttributeError, OSError, ValueError):
        return False

def frame_problems(items, shown, speed_expected):
    """Fahrtenschreiber: stimmt die Anzeige mit den Daten überein?
    items: [(Text, Farbe)] aus den Daten, shown: Texte, die die Labels tatsächlich zeigen,
    speed_expected: erwarteter Tempo-Text (oder None, wenn der Baustein aus ist). Leere Liste = alles passt."""
    problems = []
    if len(items) != len(shown):
        problems.append(f"Anzahl Anzeigen weicht ab ({len(shown)} statt {len(items)})")
    for (text, _fg), label_text in zip(items, shown):
        if text != label_text:
            problems.append(f"Anzeige weicht ab: {label_text!r} statt {text!r}")
    if speed_expected is not None and speed_expected not in [text for text, _fg in items]:
        problems.append(f"Tempo nicht angezeigt (erwartet {speed_expected!r})")
    return problems

def spoken_time(hhmm):
    """18:30 → „18 Uhr 30“, damit die Stimme die Uhrzeit natürlich spricht."""
    h, minute = (int(x) for x in hhmm.split(":"))
    return f"{h} Uhr" if minute == 0 else f"{h} Uhr {minute}"


class Overlay:
    def __init__(self, app, log):
        self.app, self.log, self.cfg = app, log, app.cfg
        self.win = self.content = self.buttons = self.btn_drink = None
        self.pv = self.drink_box = None
        self.visible = False  # vom Nutzer eingeschaltet (F8 / Schalter)
        self.shown = False    # Fenster tatsächlich sichtbar (nur bei laufendem Spiel)
        self.was_running = False
        self._last_tick_m = None     # Fahrtenschreiber: Zeitpunkt des letzten Takts (Monotonic-Uhr)
        self._last_report = -1e9     # Fahrtenschreiber-Meldungen höchstens alle 30 Sekunden
        self.placed = False
        self.sig = None
        self.drink, self.drink_next = 0, None      # Trink-Erinnerung: startet immer auf Aus
        self.feier_on, self.feier_done, self.feier_hhmm = False, None, ""  # Feierabend-Erinnerung: startet immer auf Aus
        self.drag = None
        self.ferry_key, self.ferry_text = None, ""
        self.hotkey = False
        self.hotkey_f9 = False
        self._hk_queue = queue.Queue()
        self._hk_thread_id = None
        self._hk_win = None  # kein Tk-Fenster: Tk würde WM_HOTKEY im eigenen Nachrichtenfluss verwerfen
        if IS_WIN:
            ready = threading.Event()
            self._hk_ready = ready
            threading.Thread(target=self._hotkey_thread, daemon=True).start()
            ready.wait(2)
        self.closed = False
        self._tick_job = app.after(50, self._tick)
        if self.cfg.get("overlay_on"):  # war es beim letzten Mal an, bleibt es an
            self._start_job = app.after(400, lambda: self.set_visible(True))

    # ---------- Einstellungen lesen ----------
    def _form(self):
        return self.cfg.get("overlay_form") if self.cfg.get("overlay_form") in ("bar", "box") else "bar"

    def _font(self):
        size = self.cfg.get("overlay_font", 11)  # config.json kann beliebige Werte enthalten
        return size if isinstance(size, int) and not isinstance(size, bool) and size in FONTS else 11

    def _alpha_pct(self):
        """Transparenz 0–100 %; unbekannter oder fehlender Wert = 10 %."""
        try:
            value = int(round(float(self.cfg.get("overlay_transparency"))))
        except (TypeError, ValueError):
            value = 10
        return max(0, min(100, value))

    def _apply_transparency(self):
        """0 % voller Hintergrund; 1–99 % stufenlos durchsichtig; 100 % Hintergrund unsichtbar, Schrift bleibt scharf."""
        if not self.win or not self.win.winfo_exists():
            return
        pct = self._alpha_pct()
        try:  # nur Windows: Farbe BG wird komplett durchsichtig
            self.win.attributes("-transparentcolor", BG if pct == 100 else "")
        except tk.TclError:
            pass
        self.win.attributes("-alpha", 1.0 if pct in (0, 100) else max(0.15, 1.0 - pct / 100))

    def _blocks(self):
        saved = self.cfg.get("overlay_items")
        if not isinstance(saved, dict):
            saved = {}
        return {k: bool(saved.get(k, True)) for k in BLOCKS}

    def _feier_time(self, now=None):
        now = now or datetime.datetime.now()
        h, minute = (int(x) for x in self.feier_hhmm.split(":"))
        return now.replace(hour=h, minute=minute, second=0, microsecond=0)

    # ---------- Sichtbarkeit & Fenster ----------
    def set_visible(self, on):
        on = bool(on)
        self.cfg["overlay_on"] = on
        self.app.save_cfg()
        if self.app.overlay_on.get() != on:
            self.app.overlay_on.set(on)
        self.visible = on
        self._sync_window()

    def _game_running(self):
        """Nur wenn das gewählte Spiel läuft und Telemetrie Daten liefert."""
        return self.app.truck is not None and bool(self.app.live.get())

    def _sync_window(self):
        """Fenster zeigen, solange Overlay an ist UND das Spiel läuft; sonst komplett verstecken."""
        want = self.visible and self._game_running()
        if want:
            self._ensure_window()
            if not self.shown:
                self.shown = True
                self.sig = None
                self._refresh()
                self._place()
                self.placed = True
                self.win.deiconify()
        elif self.shown:
            self._save_pos()
            self.shown = False
            try:
                if self.win is not None:
                    self.win.withdraw()
            except tk.TclError:
                pass

    def toggle(self):
        self.app.overlay_on.set(not self.app.overlay_on.get())
        self.app.toggle_overlay()

    def _ensure_window(self):
        if self.win and self.win.winfo_exists():
            return
        w = self.win = tk.Toplevel(self.app)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=BG)
        self.content = tk.Frame(w, bg=BG, padx=10, pady=4)
        self.buttons = tk.Frame(w, bg=BG)
        font = ("Segoe UI", self._font(), "bold")
        self.btn_drink = tk.Label(self.buttons, bg=BG, fg=FG, font=font, cursor="hand2", padx=6)
        self.btn_drink.pack(side="left")
        self.btn_drink.bind("<Button-1>", lambda e: self.cycle_drink())
        w.bind("<ButtonPress-1>", self._drag_start)
        w.bind("<B1-Motion>", self._drag_move)
        w.bind("<ButtonRelease-1>", self._drag_end)
        self._layout()
        self._apply_transparency()

    def _layout(self):
        if not self.win:
            return
        bar = self._form() == "bar"
        self.content.grid(row=0, column=0, sticky="w")
        if bar:
            self.buttons.grid(row=0, column=1, padx=(12, 0), sticky="w")
        else:
            self.buttons.grid(row=1, column=0, padx=10, pady=(0, 4), sticky="w")

    def _place(self):
        """Gespeicherte Position übernehmen, wenn sie auf einem aktiven Monitor liegt (auch negativ/Zweitmonitor).
        Sonst oben mittig auf dem Hauptmonitor."""
        if not self.win:
            return
        pos = self.cfg.get("overlay_pos")
        m = re.fullmatch(r"\+(-?\d+)\+(-?\d+)", pos) if isinstance(pos, str) else None
        if m and on_screen(int(m[1]), int(m[2])):
            self.win.geometry(f"+{int(m[1])}+{int(m[2])}")
            return
        self.win.update_idletasks()  # Standard: oben mittig
        x = max(0, self.app.winfo_screenwidth() // 2 - self.win.winfo_reqwidth() // 2)
        self.win.geometry(f"+{x}+0")

    def _save_pos(self):
        """Position merken – nur solange das Fenster sichtbar ist (nie nach withdraw)."""
        if not self.shown or self.win is None:
            return
        try:
            self.cfg["overlay_pos"] = f"+{self.win.winfo_x()}+{self.win.winfo_y()}"
            self.app.save_cfg()
        except tk.TclError:
            pass

    def _drag_start(self, e):
        self.drag = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y(), False)

    def _drag_move(self, e):
        if self.drag:
            ox, oy, _ = self.drag
            self.win.geometry(f"+{e.x_root - ox}+{e.y_root - oy}")
            self.drag = (ox, oy, True)

    def _drag_end(self, e):
        if self.drag and self.drag[2]:
            self.cfg["overlay_pos"] = f"+{self.win.winfo_x()}+{self.win.winfo_y()}"
            self.app.save_cfg()
        self.drag = None

    # ---------- Inhalt ----------
    def _colorblind(self):
        var = getattr(self.app, "colorblind", None)
        try:
            return bool(var.get()) if var is not None else False
        except Exception:
            return False

    def _items(self, d, now):
        on = self._blocks()
        items = []
        blind = self._colorblind()
        if on["auftrag"]:
            title = d.get("title") or ""
            nd = float((getattr(self.app, "truck", None) or {}).get("nav_dist") or 0)
            if nd > 0:  # reale Restzeit: Kilometer (ohne Seeweg) * 2,8 s
                nd_km = nd / 1000.0
                sw_var = getattr(self.app, "tour_seeweg", None)
                try:
                    sw = float(sw_var.get() or 0) if sw_var is not None else 0.0
                except ValueError:
                    sw = 0.0
                prev = getattr(self, "_prev_nd_km", None)
                if prev is not None and sw > 0 and prev - nd_km >= 35.0:  # Fähre benutzt: Sprung vom Seeweg abziehen
                    sw = max(0.0, sw - (prev - nd_km))
                    if sw_var is not None:
                        sw_var.set(f"{sw:.0f}")
                self._prev_nd_km = nd_km
                eff_km = nd_km - sw if sw > 0 and nd_km > sw else nd_km
                rl_sec = eff_km * 2.8
                title = re.sub(r"\s*·?\s*⏱ [^·]*$", "", title)
                eta = now + datetime.timedelta(seconds=rl_sec)
                km_txt = f"{int(round(eff_km)):,}".replace(",", ".") + " km"
                title += f" · {km_txt} · ⏱ {rl_text(rl_sec)} ({eta:%H:%M})"
            items.append((title, FG))
        if on["ampel"]:
            light = d.get("light")
            txt = d.get("light_text") or ""
            if blind:
                txt = txt.replace("GRÜN", "BLAU").replace("ROT", "ORANGE")
                fg = BLUE if light == "Grün" else ORANGE_BLIND if light == "Rot" else GREY
            else:
                fg = GREEN if light == "Grün" else RED if light == "Rot" else GREY
            items.append((txt, fg))
        if on["lkw"]:
            items.append((d.get("truck") or "", FG))
        if on["tank"]:
            warn = d.get("warn")
            items.append(((d.get("tank") or "") + ("  ⚠ Bitte tanken!" if warn else ""), ORANGE if warn else FG))
        if on["tempo"] and d.get("speed"):
            items.append((d.get("speed") or "", FG))
        if on["faehre"] and d.get("ferry"):
            items.append((d.get("ferry") or "", FG))
        if on["uhr"]:
            icon = "☀️" if 6 <= now.hour < 20 else "🌙"
            items.append((f"{icon} {now:%H:%M}", FG))
        return items

    def _fill(self, frame, items, form, size, bg=BG):
        """Labels bleiben bestehen, solange Anzahl, Form und Schrift gleich sind; nur der Text wird aktualisiert.
        Gibt True zurück, wenn die Labels neu aufgebaut wurden."""
        shape = (form, len(items), size)
        rebuilt = getattr(frame, "_shape", None) != shape
        if rebuilt:
            frame._shape = shape
            for child in frame.winfo_children():
                child.destroy()
            font = ("Segoe UI", size, "bold")
            frame._labels = []
            if not items:
                lbl = tk.Label(frame, text="Keine Bausteine gewählt", bg=bg, fg=GREY, font=font)
                lbl.pack(anchor="w")
                frame._labels.append(lbl)
            for i in range(len(items)):
                if form == "bar":
                    if i:
                        tk.Label(frame, text="│", bg=bg, fg=GREY, font=font).pack(side="left", padx=8)
                    lbl = tk.Label(frame, bg=bg, font=font)
                    lbl.pack(side="left")
                else:
                    lbl = tk.Label(frame, bg=bg, font=font, anchor="w", justify="left")
                    lbl.pack(anchor="w", pady=1)
                frame._labels.append(lbl)
        for lbl, (text, fg) in zip(frame._labels, items):
            lbl.configure(text=text, fg=fg)  # 50-ms-Takt: nur Text und Farbe
        return rebuilt

    def _refresh(self, now=None):
        if not self.shown or not self.win:
            return
        now = now or datetime.datetime.now()
        items = self._items(self.app.overlay_data(), now)
        if self._fill(self.content, items, self._form(), self._font()):
            self._layout()
        truck = self.app.truck
        fmt = getattr(self.app, "speed_fmt", None)
        expected = fmt(truck["speed"]) if truck and fmt and self._blocks().get("tempo") else None
        for problem in frame_problems(items, [lbl.cget("text") for lbl in self.content._labels], expected):
            self._report(problem)
        if self.btn_drink:
            self.btn_drink.configure(text=f"💧 {DRINK_LABELS[self.drink]}")

    def _report(self, msg):
        """Fahrtenschreiber-Meldung ins Log, höchstens alle 30 Sekunden."""
        mono = time.monotonic()
        if mono - self._last_report >= 30:
            self._last_report = mono
            self.log(f"Fahrtenschreiber: {msg}")

    def _preview(self):
        try:
            if self.pv is None or not self.pv.winfo_exists():
                return
        except tk.TclError:
            return
        self._fill(self.pv, self._items(SAMPLE, datetime.datetime.now()), self._form(), 9)

    # ---------- Erinnerungen ----------
    def _tick(self):
        try:
            self._poll_hotkey()
            now = datetime.datetime.now()
            running = self._game_running()
            mono = time.monotonic()
            if running and self._last_tick_m is not None and mono - self._last_tick_m > 0.35:
                self._report(f"Takt-Hänger {int((mono - self._last_tick_m) * 1000)} ms bei laufendem Spiel")
            self._last_tick_m = mono if running else None
            if running and not self.was_running and self.drink:  # Spielstart: Trink-Takt beginnt neu
                self.drink_next = now + datetime.timedelta(minutes=self.drink)
            self.was_running = running
            self._sync_window()
            if running:
                self._remind(now)
            self._refresh(now)
        except Exception as e:
            self.log(f"Overlay: {e!r}")
        if not self.closed:
            self._tick_job = self.app.after(50, self._tick)

    def _hotkey_thread(self):
        """Eigener Thread: F8 (Overlay ein/aus) und F9 (Einstellungen) über RegisterHotKey."""
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        self._hk_thread_id = kernel32.GetCurrentThreadId()
        for name, ident, vk, attr in (("F8", HOTKEY_ID, VK_F8, "hotkey"), ("F9", HOTKEY_F9_ID, VK_F9, "hotkey_f9")):
            try:
                setattr(self, attr, bool(user32.RegisterHotKey(None, ident, 0, vk)))
            except Exception as e:
                self.log(f"{name}-Hotkey nicht möglich: {e!r}")
            if not getattr(self, attr):
                self.log(f"{name}-Hotkey nicht registriert (Taste vielleicht von einem anderen Programm belegt).")
        self._hk_ready.set()
        msg = wintypes.MSG()
        try:
            while (self.hotkey or self.hotkey_f9) and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self._hk_queue.put("toggle")
                elif msg.message == WM_HOTKEY and msg.wParam == HOTKEY_F9_ID:
                    self._hk_queue.put("settings")
        except Exception as e:
            self.log(f"Hotkey-Schleife beendet: {e!r}")
        finally:
            if self.hotkey:
                user32.UnregisterHotKey(None, HOTKEY_ID)
            if self.hotkey_f9:
                user32.UnregisterHotKey(None, HOTKEY_F9_ID)

        """Eigener Thread: RegisterHotKey und GetMessage in einem Thread, unabhängig von Tk."""
        user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
        self._hk_thread_id = kernel32.GetCurrentThreadId()
        try:
            self.hotkey = bool(user32.RegisterHotKey(None, HOTKEY_ID, 0, VK_F8))
        except Exception as e:
            self.log(f"F8-Hotkey nicht möglich: {e!r}")
        if not self.hotkey:
            self.log("F8-Hotkey nicht registriert (Taste vielleicht von einem anderen Programm belegt).")
        self._hk_ready.set()
        msg = wintypes.MSG()
        try:
            while self.hotkey and user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                    self._hk_queue.put(1)
        except Exception as e:
            self.log(f"F8-Hotkey-Schleife beendet: {e!r}")
        finally:
            if self.hotkey:
                user32.UnregisterHotKey(None, HOTKEY_ID)

    def _poll_hotkey(self):
        """Im Tk-Takt: Treffer aus der Warteschlange holen und umschalten."""
        while True:
            try:
                item = self._hk_queue.get_nowait()
            except queue.Empty:
                return
            if item == "settings":
                self.open_settings()
            else:
                self.toggle()

    def _remind(self, now):
        if self.drink and self.drink_next and now >= self.drink_next:
            self.drink_next = now + datetime.timedelta(minutes=self.drink)
            self.app.speak("Zeit für eine kurze Trinkpause. Bitte trink ein paar Schlucke Wasser.", force=True)
        if self.feier_hhmm:
            target = self._feier_time(now)
            if now >= target and self.feier_done != now.date():
                self.feier_done = now.date()
                self.app.speak("Es ist Feierabend-Zeit. Such dir bald einen sicheren Parkplatz und erhol dich gut.",
                               force=True)

    def set_drink(self, minutes):
        self.drink = minutes
        now = datetime.datetime.now()
        self.drink_next = now + datetime.timedelta(minutes=minutes) if minutes else None
        if self.drink_box is not None:
            try:
                self.drink_box.set(DRINK_LABELS[minutes])
            except tk.TclError:
                self.drink_box = None
        if minutes:
            self.app.speak(f"Trink-Erinnerung ist eingeschaltet. Ich erinnere dich alle {minutes} Minuten ans Trinken.",
                           force=True)
        else:
            self.app.speak("Trink-Erinnerung ist ausgeschaltet.", force=True)
        self._refresh()

    def cycle_drink(self):
        i = DRINK_STEPS.index(self.drink) if self.drink in DRINK_STEPS else 0
        self.set_drink(DRINK_STEPS[(i + 1) % len(DRINK_STEPS)])

    def set_feier(self, hhmm):
        """Feierabend-Erinnerung setzen; leere Zeit = aus. Gilt für die laufende Sitzung."""
        hhmm = clean_time(hhmm) or ""
        self.feier_hhmm = hhmm
        if hhmm:
            now = datetime.datetime.now()
            self.feier_done = now.date() if now >= self._feier_time(now) else None  # heute schon vorbei: ab morgen
            self.app.speak(f"Ich erinnere dich um {spoken_time(hhmm)} an den Feierabend.", force=True)
        else:
            self.feier_done = None
            self.app.speak("Feierabend-Erinnerung ist ausgeschaltet.", force=True)

    # ---------- Direkt-Bedienung & Einstellungen ----------
    def open_settings(self):
        """Overlay-Einstellungen im Vordergrund, auch über dem laufenden Spiel. Erneuter Aufruf schließt sie."""
        old = getattr(self.app, "settings_window", None)
        try:
            if old is not None and old.winfo_exists():
                old.destroy()
                return
        except tk.TclError:
            pass
        win = self.app.settings(2)
        if win is None:
            return
        win.attributes("-topmost", True)
        win.lift()
        win.focus_force()
        if IS_WIN:
            try:
                hwnd = int(win.wm_frame(), 16)  # echtes Fenster-Handle des Rahmens
            except (ValueError, tk.TclError):
                hwnd = win.winfo_id()
            try:
                ctypes.windll.user32.SetForegroundWindow(hwnd)
            except Exception:
                pass

    def close(self):
        """Beim Beenden: keine Jobs mehr, Hotkey frei, Fenster weg. Fehler werden verschluckt."""
        try:
            self._save_pos()
        except Exception:
            pass
        self.closed = True
        for job in (getattr(self, "_tick_job", None), getattr(self, "_start_job", None)):
            if job:
                try:
                    self.app.after_cancel(job)
                except Exception:
                    pass
        self._tick_job = self._start_job = None
        if IS_WIN and self._hk_thread_id:
            try:  # WM_QUIT beendet die Nachrichtenschleife; der Thread gibt den Hotkey selbst frei
                ctypes.windll.user32.PostThreadMessageW(self._hk_thread_id, 0x0012, 0, 0)
            except Exception:
                pass
        self.hotkey = False
        # Der Hotkey hängt am Programm-Thread, es gibt kein eigenes Hilfsfenster (_hk_win ist immer leer).
        for name in ("win", "_hk_win"):
            widget = getattr(self, name, None)
            setattr(self, name, None)
            if widget is not None:
                try:
                    widget.destroy()
                except Exception:
                    pass
        self.visible = False
        self.shown = False

    def build_page(self, parent):
        """Reiter „In-Game-Overlay“: Optionen links, Erinnerungen und Live-Vorschau rechts."""
        left, right = ttk.Frame(parent), ttk.Frame(parent)
        left.grid(row=0, column=0, sticky="nw", padx=(0, 18))
        right.grid(row=0, column=1, sticky="nw")

        ttk.Checkbutton(left, text="In-Game-Overlay aktivieren (F8)", variable=self.app.overlay_on,
                        command=self.app.toggle_overlay).pack(anchor="w")
        ttk.Label(left, wraplength=400, justify="left",
                  text="Tipp: Im Spiel unter Grafik → Vollbildmodus ausschalten (oder Startoption -windowed -noborder)."
                  ).pack(anchor="w", pady=(2, 8))

        form = ttk.LabelFrame(left, text="Form", padding=6)
        form.pack(fill="x", pady=4)
        self.form_var = tk.StringVar(value=self._form())
        for value, text in (("bar", "Schmale Info-Leiste oben (wie Trucky)"), ("box", "Kompakter Kasten (mehrzeilig)")):
            ttk.Radiobutton(form, text=text, value=value, variable=self.form_var,
                            command=self._changed).pack(anchor="w")

        optik = ttk.LabelFrame(left, text="Optik", padding=6)
        optik.pack(fill="x", pady=4)
        row = ttk.Frame(optik)
        row.pack(fill="x")
        ttk.Label(row, text="Transparenz").pack(side="left")
        self.alpha_var = tk.DoubleVar(value=self._alpha_pct())
        self.alpha_text = tk.StringVar(value=f"{self._alpha_pct()} %")
        ttk.Scale(row, from_=0, to=100, variable=self.alpha_var, command=self._alpha_moved,
                  length=170).pack(side="left", padx=8)
        ttk.Label(row, textvariable=self.alpha_text, width=6).pack(side="left")
        row = ttk.Frame(optik)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text="Schrift").pack(side="left")
        self.font_var = tk.IntVar(value=self._font())
        for size, text in FONTS.items():
            ttk.Radiobutton(row, text=text, value=size, variable=self.font_var,
                            command=self._changed).pack(side="left", padx=6)

        blocks = ttk.LabelFrame(left, text="Bausteine", padding=6)
        blocks.pack(fill="x", pady=4)
        self.block_vars = {k: tk.BooleanVar(value=v) for k, v in self._blocks().items()}
        for key, text in BLOCKS.items():
            ttk.Checkbutton(blocks, text=text, variable=self.block_vars[key],
                            command=self._changed).pack(anchor="w")

        reminders = ttk.LabelFrame(right, text="Erinnerungen", padding=6)
        reminders.pack(fill="x", pady=4)
        row = ttk.Frame(reminders)
        row.pack(fill="x")
        self.feier_text = tk.StringVar(value=self.feier_hhmm)
        ttk.Label(row, text="Feierabend (HH:MM)").pack(side="left")
        entry = ttk.Entry(row, textvariable=self.feier_text, width=7)
        entry.pack(side="left", padx=6)
        entry.bind("<Return>", lambda e: self._save_feier_time())
        entry.bind("<FocusOut>", lambda e: self._save_feier_time())
        row = ttk.Frame(reminders)
        row.pack(fill="x", pady=(6, 0))
        ttk.Label(row, text="Trinken alle").pack(side="left")
        self.drink_box = ttk.Combobox(row, values=list(DRINK_LABELS.values()), state="readonly", width=9)
        self.drink_box.set(DRINK_LABELS[self.drink])
        self.drink_box.pack(side="left", padx=6)
        self.drink_box.bind("<<ComboboxSelected>>", self._drink_picked)
        self.drink_box.bind("<KeyPress>", lambda e: "break" if e.char and e.char.isprintable() else None, add="+")  # kein Piepton
        ttk.Label(reminders, wraplength=330, justify="left",
                  text="Feierabend leer = aus. Beide Erinnerungen starten bei jedem Programmstart auf Aus "
                       "und bleiben danach bis zum Ausschalten aktiv.").pack(anchor="w", pady=(6, 0))

        preview = ttk.LabelFrame(right, text="Live-Vorschau", padding=6)
        preview.pack(fill="x", pady=4)
        self.pv = tk.Frame(preview, bg=BG, padx=10, pady=8)
        self.pv.pack(fill="x")
        ttk.Button(right, text="Position zurücksetzen", command=self._reset_position).pack(anchor="w", pady=6)
        self._preview()

    def _changed(self):
        self.cfg["overlay_form"] = self.form_var.get()
        self.cfg["overlay_font"] = int(self.font_var.get())
        self.cfg["overlay_transparency"] = int(round(float(self.alpha_var.get())))
        self.cfg["overlay_items"] = {k: bool(v.get()) for k, v in self.block_vars.items()}
        self.app.save_cfg()
        self._apply()

    def _alpha_moved(self, value):
        self.alpha_text.set(f"{int(round(float(value)))} %")
        self._changed()

    def _apply(self):
        if self.win and self.win.winfo_exists():
            self._apply_transparency()
            self._layout()
        self.sig = None
        self._refresh()
        self._preview()

    def _save_feier_time(self):
        raw = self.feier_text.get().strip()
        if not raw:
            if self.feier_hhmm:
                self.set_feier("")
            return
        text = clean_time(raw)
        if text is None:
            messagebox.showwarning("TruckDispo", "Bitte eine Uhrzeit im Format HH:MM eingeben, zum Beispiel 18:00.")
            self.feier_text.set(self.feier_hhmm)
            return
        self.feier_text.set(text)
        if text != self.feier_hhmm:
            self.set_feier(text)

    def _drink_picked(self, event=None):
        minutes = next(k for k, v in DRINK_LABELS.items() if v == self.drink_box.get())
        self.set_drink(minutes)

    def _reset_position(self):
        self.cfg["overlay_pos"] = ""
        self.app.save_cfg()
        self._place()
