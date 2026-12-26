"""Was Klipper gemessen, aber noch nicht gespeichert hat (ab Plugin 1.37.0, App 0.9.44) – nur lesend.

PID_CALIBRATE, AXIS_TWIST_COMPENSATION_CALIBRATE, PROBE_CALIBRATE und Z_OFFSET_APPLY_PROBE legen ihr Ergebnis nur im Speicher ab, bis jemand
SAVE_CONFIG ausführt (configfile.py). Startet Klipper vorher neu, ist es weg. Das Plugin schickt es deshalb mit jedem Lebenszeichen, und
Print Tuner hebt es auf. Das Mesh bleibt hier weg: Das misst Klipper vor jedem Druck neu, und es kommt schon mit der Druckhistorie (mesh.py).
"""
from __future__ import annotations

import re

MAX_ABSCHNITTE, MAX_OPTIONEN, MAX_WERT = 40, 20, 4000
_PID = re.compile(r"^\s*PID_CALIBRATE\b(.*)", re.I)


def _status(get) -> dict:
    r = get("/printer/objects/query?configfile=save_config_pending_items")
    return ((r.get("result", r).get("status") or {}).get("configfile") or {})


def _feld(text: str, name: str) -> str | None:
    m = re.search(rf"\b{name}=(\S+)", text, re.I)
    return m.group(1).strip("\"'") if m else None


def ziel(get, heizung: str) -> float | None:
    """Bei welcher Temperatur zuletzt gemessen wurde: der jüngste PID_CALIBRATE-Befehl für diese Heizung in Moonrakers Konsole."""
    kurz = heizung.split()[-1].lower()
    for z in reversed(get("/server/gcode_store?count=1000")["result"].get("gcode_store") or []):
        m = _PID.match(str(z.get("message") or "")) if z.get("type") == "command" else None
        if m and (_feld(m.group(1), "HEATER") or "").lower() == kurz:
            try:
                return float(_feld(m.group(1), "TARGET") or "")
            except ValueError:
                return None
    return None


class Messwerte:
    """Merkt sich zu jeder PID-Messung die Temperatur, damit die Konsole nur nach einer neuen gelesen wird."""

    def __init__(self):
        self._ziele: dict[str, tuple[str, float | None]] = {}

    def lesen(self, get) -> dict | None:
        """{werte: {Abschnitt: {Option: Wert}}, ziele: {Heizung: °C}}; None: Klipper sagt es nicht (aus, oder zu alt)."""
        offen = _status(get).get("save_config_pending_items")
        if not isinstance(offen, dict):
            return None
        werte = {str(a)[:80]: {str(o).lower()[:60]: str(w)[:MAX_WERT] for o, w in list(x.items())[:MAX_OPTIONEN]}
                 for a, x in offen.items() if isinstance(x, dict) and x and not str(a).startswith("bed_mesh")}
        werte = dict(list(werte.items())[:MAX_ABSCHNITTE])
        ziele = {}
        for a, x in werte.items():
            if "pid_kp" not in x:
                continue
            kennung = f"{x['pid_kp']}|{x.get('pid_ki')}|{x.get('pid_kd')}"
            if self._ziele.get(a, ("",))[0] != kennung:
                try:
                    self._ziele[a] = (kennung, ziel(get, a))
                except Exception:  # noqa: BLE001 – ohne Konsole fehlt nur die Temperatur
                    self._ziele[a] = (kennung, None)
            if (z := self._ziele[a][1]) is not None:
                ziele[a] = z
        return {"werte": werte, "ziele": ziele}


def angekuendigt(params) -> bool:
    """Nennt die Konsole gerade SAVE_CONFIG? Klipper sagt das nach jeder Messung, die darauf wartet: gleich melden, nicht erst nach einer Minute."""
    return any("SAVE_CONFIG" in p for p in params or [] if isinstance(p, str))
