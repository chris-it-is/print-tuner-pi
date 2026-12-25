"""Live-Stand für die Übersicht (ab Plugin 1.8.0, App 0.7.51) – nur lesend über Moonraker.

- Druck: Status, Datei, Dauer, Fortschritt, Filament (print_stats, virtual_sdcard, display_status); scheiterte er, ab 1.31.0 auch Klippers
  Meldung dazu (print_stats message, nach einem Abbruch abbruch_grund)
- Heizungen: jede Düse (extruder, extruder1 …), Bett, heater_generic – Ist, Soll, Leistung
- Sensoren: temperature_sensor / temperature_fan – Ist
- Feuchte (ab 1.18.0): bme280/htu21d/sht3x/aht10 melden `humidity` (Klipper Status_Reference); Name = Sensorname
- Lüfter (ab 1.21.0): fan, heater_fan, controller_fan, fan_generic, temperature_fan melden `speed` und `rpm`
  (rpm nur mit tachometer_pin, sonst None); Print Tuner erkennt damit einen stehenden Lüfter
- Pi: CPU-Last, Arbeitsspeicher, CPU-Temperatur, Drosselung (/machine/proc_stats)
"""
from __future__ import annotations

import re
import urllib.parse

MAX_OBJEKTE = 60
MAX_MELDUNG = 1000      # Bei einer Abschaltung steht hinter dem Grund noch die Anleitung zum Neustart
_HEIZ = ("extruder", "heater_bed", "heater_generic ")
_SENSOR = ("temperature_sensor ", "temperature_fan ")
_FEUCHTE = ("bme280 ", "htu21d ", "sht3x ", "aht10 ")
_LUEFTER = ("heater_fan ", "controller_fan ", "fan_generic ", "temperature_fan ")
_DRUCK_AN = "Starting SD card print"
_DRUCK_AUS = re.compile(r"^Exiting SD card print \(position (\d+)\)", re.M)


def _ist_luefter(n: str) -> bool:
    return n == "fan" or n.startswith(_LUEFTER)


def _r(antwort):
    return antwort.get("result", antwort) if isinstance(antwort, dict) else antwort


def _zahl(w, stellen: int = 1):
    try:
        return round(float(w), stellen)
    except (TypeError, ValueError):
        return None


def objekte(get) -> list[str]:
    namen = _r(get("/printer/objects/list")).get("objects", [])
    return [n for n in namen if isinstance(n, str) and (n.startswith(_HEIZ) or n.startswith(_SENSOR) or n.startswith(_FEUCHTE) or _ist_luefter(n))][:MAX_OBJEKTE]


def abbruch_grund(log: str, konsole: list[dict]) -> str | None:
    """Klippers Meldung, an der ein abgebrochener Druck scheiterte; leer: Jemand hat ihn abgebrochen; None: So weit ist das Log noch nicht.

    Mit on_error_gcode: CANCEL_PRINT (so richten es Mainsail und Fluidd ein) nennt print_stats einen gescheiterten Druck nur „cancelled“, ohne
    Meldung. Das Log unterscheidet beides (virtual_sdcard.py): Bricht der Druck sich selbst ab, steht dort Position 0, sonst die Stelle in der
    Datei. Welche Zeile davor der Fehler war, sagt die Konsole von Moonraker: Klipper schreibt „!!“ davor. log = das Ende von klippy.log."""
    druck = log[log.rfind(_DRUCK_AN) + 1:]
    m = _DRUCK_AUS.search(druck)
    if not m:
        return None
    zeilen = (str(z.get("message") or "") for z in reversed(konsole if m.group(1) == "0" else []))
    return next((z[3:].strip() for z in zeilen if z.startswith("!! ") and z[3:].strip() in druck[:m.start()]), "")[:MAX_MELDUNG]


def lesen(get, namen: list[str]) -> dict:
    out: dict = {}
    abfrage = {"print_stats": "state,message,filename,print_duration,total_duration,filament_used",
               "virtual_sdcard": "progress", "display_status": "progress", "toolhead": "extruder"}
    for n in namen:
        abfrage[n] = "temperature,target,power" if n.startswith(_HEIZ) else "humidity" if n.startswith(_FEUCHTE) else \
            "temperature,speed,rpm" if n.startswith("temperature_fan ") else "speed,rpm" if _ist_luefter(n) else "temperature"
    try:
        q = "&".join(f"{urllib.parse.quote(k)}={v}" for k, v in abfrage.items())
        s = _r(get("/printer/objects/query?" + q)).get("status", {})
        p = s.get("print_stats", {})
        fortschritt = s.get("display_status", {}).get("progress") or s.get("virtual_sdcard", {}).get("progress")
        out["druck"] = {"status": str(p.get("state") or "")[:20], "datei": str(p.get("filename") or "")[:120],
                        "dauer_s": _zahl(p.get("print_duration"), 0), "gesamt_s": _zahl(p.get("total_duration"), 0),
                        "fortschritt": _zahl(fortschritt, 3), "filament_mm": _zahl(p.get("filament_used"), 0),
                        "werkzeug": str(s.get("toolhead", {}).get("extruder") or "")[:30]}
        if p.get("state") == "error" and p.get("message"):
            out["druck"]["meldung"] = str(p["message"])[:MAX_MELDUNG]
        out["heizungen"] = [{"name": n[:60], "ist": _zahl(s[n].get("temperature")), "soll": _zahl(s[n].get("target")),
                             "leistung": _zahl(s[n].get("power"), 2)} for n in namen if n.startswith(_HEIZ) and n in s]
        out["sensoren"] = [{"name": n[:60], "ist": _zahl(s[n].get("temperature"))} for n in namen if n.startswith(_SENSOR) and n in s]
        feuchte = [{"name": n.split(" ", 1)[1][:60], "wert": _zahl(s[n].get("humidity"))} for n in namen if n.startswith(_FEUCHTE) and n in s]
        luefter = [{"name": n[:60], "speed": _zahl(s[n].get("speed"), 2), "rpm": _zahl(s[n].get("rpm"), 0)}
                   for n in namen if _ist_luefter(n) and n in s]
        if luefter:
            out["luefter"] = luefter
        if feuchte := [f for f in feuchte if f["wert"] is not None and 0 <= f["wert"] <= 100]:
            out["feuchte"] = feuchte
    except Exception:  # noqa: BLE001 – Klipper aus: nur der Pi-Teil
        pass
    try:
        ps = _r(get("/machine/proc_stats"))
        mem = ps.get("system_memory") or {}
        gesamt, frei = mem.get("total"), mem.get("available")
        out["pi"] = {"cpu": _zahl((ps.get("system_cpu_usage") or {}).get("cpu")), "cpu_temp": _zahl(ps.get("cpu_temp")),
                     "ram": _zahl(100 * (1 - frei / gesamt)) if gesamt and frei is not None else None,
                     "ram_gesamt_mb": _zahl(gesamt / 1024, 0) if gesamt else None,
                     "drossel": list((ps.get("throttled_state") or {}).get("flags") or [])[:10]}
    except Exception:  # noqa: BLE001
        pass
    return out
