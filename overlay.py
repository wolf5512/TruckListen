"""TruckDispo-Overlay für das laufende Spiel.

Ein kleines, verschiebbares Fenster immer obenauf: Auftrag, Ampel zum Ziel, Tank,
Reichweite und Tempo, Uhrzeit, Feierabend-Countdown und Trink-Erinnerung.
Ein- und Ausschalten per Optionen-Checkbox oder global mit F8. Position und
Einstellungen stehen in config.json. Ansagen laufen über app.speak(..., force=True).
"""
import ctypes
import datetime
import math
import os
import re
import time
import tkinter as tk
from tkinter import ttk, messagebox

try:  # globale Taste nur unter Windows
    import ctypes.wintypes as wintypes
    _user32 = ctypes.windll.user32 if os.name == "nt" else None
except Exception:
    wintypes, _user32 = None, None

HOTKEY_ID, VK_F8, MOD_NOREPEAT, WM_HOTKEY = 0x5452, 0x77, 0x4000, 0x0312
BG, FG, MUTED = "#1f2328", "#f0f0f0", "#9aa4b2"
TIME_RX = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
REMINDERS = {"Aus": 0, "45 Min.": 45, "60 Min.": 60, "90 Min.": 90}


def rl_clock(now=None):
    """Echte Uhrzeit mit Symbol: Sonne von 06 bis 19 Uhr, Mond von 20 bis 05 Uhr."""
    now = now or datetime.datetime.now()
    symbol = "☀️" if 6 <= now.hour <= 19 else "🌙"
    return f"{symbol} {now:%H:%M}"


class Overlay:
    def __init__(self, app, log):
        self.app, self.log = app, log
        self.win, self.visible = None, False
        self.vars, self.light_label, self.fuel_label = {}, None, None
        self.labels = []
        self.drink_last = time.monotonic()
        self.feier_armed = None  # (Einstellung, Datum): Feierabend steht noch aus
        self.feier_text, self.drink_text = "", ""
        self._off = (0, 0)
        if _user32 and os.name == "nt":
            if _user32.RegisterHotKey(None, HOTKEY_ID, MOD_NOREPEAT, VK_F8):
                self.app.after(150, self._poll_hotkey)
            else:
                log("F8 für das Overlay nicht belegbar (ein anderes Programm nutzt die Taste).")
        self.app.after(1000, self._tick)
        if app.cfg.get("overlay_on"):
            self.set_visible(True, save=False)

    # ---- Sichtbarkeit und Fenster ----
    def toggle(self):
        self.set_visible(not self.visible)

    def set_visible(self, on, save=True):
        self.visible = bool(on)
        if self.visible:
            self._build()
            self._place()
            self.win.deiconify()
            self.win.lift()
        elif self.win is not None:
            self.win.withdraw()
        if hasattr(self.app, "overlay_on"):
            self.app.overlay_on.set(self.visible)
        if save:
            self.app.cfg["overlay_on"] = self.visible
            self.app.save_cfg()
        self._refresh()

    def _build(self):
        if self.win is not None:
            return
        win = self.win = tk.Toplevel(self.app)
        win.withdraw()
        win.overrideredirect(True)  # ohne Fensterrahmen; verschoben wird über die Anzeige
        win.attributes("-topmost", True)
        try:
            win.attributes("-alpha", 0.9)
        except tk.TclError:
            pass
        win.configure(bg=BG)
        frame = tk.Frame(win, bg=BG, padx=10, pady=6)
        frame.pack(fill="both", expand=True)
        head = tk.Frame(frame, bg=BG)
        head.pack(fill="x")
        self.vars = {k: tk.StringVar() for k in ("title", "light", "fuel", "clock", "drink")}
        title = tk.Label(head, textvariable=self.vars["title"], bg=BG, fg=FG, anchor="w",
                         font=("Segoe UI", 11, "bold"))
        title.pack(side="left", fill="x", expand=True)
        for text, command in (("✖", lambda: self.set_visible(False)), ("⚙", self.open_settings)):
            tk.Button(head, text=text, command=command, bg=BG, fg=MUTED, activebackground=BG,
                      activeforeground=FG, bd=0, relief="flat", font=("Segoe UI", 10),
                      cursor="hand2").pack(side="right", padx=2)
        self.light_label = tk.Label(frame, textvariable=self.vars["light"], anchor="w", padx=6, pady=3,
                                    font=("Segoe UI", 11, "bold"))
        self.light_label.pack(fill="x", pady=(4, 2))
        self.fuel_label = tk.Label(frame, textvariable=self.vars["fuel"], bg=BG, fg=FG, anchor="w",
                                   font=("Segoe UI", 10))
        self.fuel_label.pack(fill="x")
        clock = tk.Label(frame, textvariable=self.vars["clock"], bg=BG, fg=MUTED, anchor="w",
                         font=("Segoe UI", 10))
        clock.pack(fill="x")
        drink = tk.Label(frame, textvariable=self.vars["drink"], bg=BG, fg=MUTED, anchor="w",
                         font=("Segoe UI", 10))
        drink.pack(fill="x")
        self.labels = [frame, head, title, self.light_label, self.fuel_label, clock, drink]
        for w in self.labels:  # ziehen über jede Anzeige, nicht über die Knöpfe
            w.bind("<ButtonPress-1>", self._drag_start)
            w.bind("<B1-Motion>", self._drag_move)
            w.bind("<ButtonRelease-1>", self._drag_end)

    def _place(self):
        try:
            x, y = (int(v) for v in self.app.cfg.get("overlay_pos", [60, 60]))
        except (TypeError, ValueError):
            x, y = 60, 60
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        x = max(0, min(x, self.win.winfo_screenwidth() - w))
        y = max(0, min(y, self.win.winfo_screenheight() - h))
        self.win.geometry(f"+{x}+{y}")

    def _drag_start(self, e):
        self._off = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())

    def _drag_move(self, e):
        self.win.geometry(f"+{e.x_root - self._off[0]}+{e.y_root - self._off[1]}")

    def _drag_end(self, e):
        self.app.cfg["overlay_pos"] = [self.win.winfo_x(), self.win.winfo_y()]
        self.app.save_cfg()

    # ---- globale Taste F8 (Windows) ----
    def _poll_hotkey(self):
        try:
            msg = wintypes.MSG()
            while _user32.PeekMessageW(ctypes.byref(msg), None, WM_HOTKEY, WM_HOTKEY, 1):
                if msg.wParam == HOTKEY_ID:
                    self.toggle()
        except Exception as e:
            self.log(f"Overlay-Taste: {e!r}")
        self.app.after(150, self._poll_hotkey)

    # ---- Takt: Erinnerungen und Anzeige ----
    def _tick(self):
        try:
            self._reminders()
            self._refresh()
        except Exception as e:
            self.log(f"Overlay: {e!r}")
        self.app.after(1000, self._tick)

    def _reminders(self):
        cfg, now = self.app.cfg, datetime.datetime.now()
        feier = str(cfg.get("overlay_feierabend") or "")
        self.feier_text = ""
        match = TIME_RX.match(feier)
        if match:
            end = now.replace(hour=int(match[1]), minute=int(match[2]), second=0, microsecond=0)
            left = int((end - now).total_seconds())
            if left > 0:
                self.feier_armed = (feier, now.date())
                self.feier_text = f"🏁 Feierabend in {left // 3600}:{left % 3600 // 60:02d} h"
            else:
                self.feier_text = "🏁 Feierabend erreicht"
                if self.feier_armed == (feier, now.date()):  # Übergang gerade erlebt: einmal ansagen
                    self.feier_armed = None
                    self.app.speak("Dein Feierabend ist erreicht. Mach es gut und komm gut heim.", force=True)
        interval = int(cfg.get("overlay_drink") or 0)
        self.drink_text = "💧 Trink-Erinnerung aus"
        if interval:
            left = interval * 60 - (time.monotonic() - self.drink_last)
            if left <= 0:
                self.drink_last = time.monotonic()
                self.app.speak("Zeit für einen Schluck Wasser. Trink ruhig etwas.", force=True)
                left = interval * 60
            self.drink_text = f"💧 Nächster Schluck in {math.ceil(left / 60)} Min."

    def _refresh(self):
        if not self.visible or self.win is None:
            return
        try:
            data = self.app.overlay_data()
            blind = self.app.colorblind.get()
            bg, fg = {"Grün": ("#0072B2", "white") if blind else ("#1e7a35", "white"),
                      "Rot": ("#E69F00", "black") if blind else ("#c62828", "white")}.get(
                data["light"], ("#555555", "white"))
            self.vars["title"].set(data["title"])
            self.light_label.configure(bg=bg, fg=fg)
            self.vars["light"].set(data["light_text"])
            self.vars["fuel"].set(data["fuel"] + ("  ⚠ Bitte tanken!" if data["warn"] else ""))
            self.fuel_label.configure(fg="#ffb347" if data["warn"] else FG)
            clock = rl_clock()
            self.vars["clock"].set(f"{clock}   {self.feier_text}" if self.feier_text else clock)
            self.vars["drink"].set(self.drink_text)
        except Exception as e:
            self.log(f"Overlay-Anzeige: {e!r}")

    # ---- Einstellungen ----
    def open_settings(self):
        cfg = self.app.cfg
        win = tk.Toplevel(self.app)
        win.title("In-Game-Overlay")
        win.transient(self.app)
        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)
        feier = tk.StringVar(value=str(cfg.get("overlay_feierabend") or ""))
        current = int(cfg.get("overlay_drink") or 0)
        drink = tk.StringVar(value=next((k for k, v in REMINDERS.items() if v == current), "Aus"))
        ttk.Label(frm, text="Feierabend um (HH:MM, leer = aus):").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=feier, width=8).grid(row=0, column=1, sticky="w", padx=(10, 0))
        ttk.Label(frm, text="Trink-Erinnerung:").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Combobox(frm, textvariable=drink, values=list(REMINDERS), state="readonly",
                     width=9).grid(row=1, column=1, sticky="w", padx=(10, 0))

        def save():
            value = feier.get().strip()
            if value and not TIME_RX.match(value):
                return messagebox.showerror("In-Game-Overlay", "Bitte die Uhrzeit im Format HH:MM eingeben, "
                                            "zum Beispiel 18:00.", parent=win)
            cfg["overlay_feierabend"] = value
            cfg["overlay_drink"] = REMINDERS.get(drink.get(), 0)
            self.drink_last = time.monotonic()
            self.feier_armed = None
            self.app.save_cfg()
            win.destroy()
            self._refresh()

        row = ttk.Frame(frm)
        row.grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(row, text="Abbrechen", command=win.destroy).pack(side="right", padx=4)
        ttk.Button(row, text="Speichern", command=save).pack(side="right", padx=4)
