"""Input-Shaper-Messungen (ab Plugin 1.10.0, App 0.7.59) – nur lesend.

Klipper rechnet bei SHAPER_CALIBRATE und TEST_RESONANCES selbst und meldet das Ergebnis als Konsolenzeilen
(Moonraker: notify_gcode_response); die Messkurven schreibt es als CSV nach /tmp
(resonance_tester.py get_filename: /tmp/<calibration_data|resonances>_<achse>[_chip][_punkt]_<name>.csv).
Das Plugin sammelt die Zeilen bis „… data written to <datei> file“, liest genau diese Datei und schickt beides an
Print Tuner. Es rechnet nichts nach: Bewertung und Empfehlung stammen von Klipper.
"""
from __future__ import annotations

import base64
import gzip
import re
import time

MAX_CSV = 2 * 1024 * 1024
MAX_ZEILEN = 200
MAX_WARTEND = 20
# nur Dateien, die Klipper für diese Befehle schreibt – keine anderen Pfade lesen
_DATEI = re.compile(r"^/tmp/(calibration_data|resonances)_[A-Za-z0-9_.,=\-]+\.csv$")
_GESCHRIEBEN = re.compile(r"^(Shaper calibration|Resonances) data written to (\S+) file$")
_ACHSE = re.compile(r"^/tmp/(?:calibration_data|resonances)_(x|y|z|axis=[-0-9.,]+)_")
# Zeilen, die zum Ergebnis gehören (Rest wie „Testing frequency 23 Hz“ wird verworfen)
_RELEVANT = ("Calculating the best input shaper", "Fitted shaper", "To avoid too much smoothing", "Recommended shaper_type",
             "Testing axis", "Disabled [input_shaper]")


def _text(params) -> list[str]:
    """Konsolenzeilen aus notify_gcode_response; Klipper setzt „// “ davor, mehrzeilige Meldungen kommen als ein Text."""
    out = []
    for p in params or []:
        if isinstance(p, str):
            for z in p.split("\n"):
                z = z.strip()
                if z.startswith("//"):
                    z = z[2:].strip()
                if z:
                    out.append(z)
    return out


class Sammler:
    """Sammelt die Zeilen eines Laufs; jede geschriebene CSV schließt eine Messung (je Achse eine)."""

    def __init__(self):
        self._zeilen: list[str] = []

    def zeilen(self, params) -> list[dict]:
        fertig = []
        for z in _text(params):
            m = _GESCHRIEBEN.match(z)
            if m:
                fertig.append({"art": "shaper" if m.group(1).startswith("Shaper") else "resonanzen", "datei": m.group(2),
                               "zeilen": self._zeilen[-MAX_ZEILEN:], "zeit": time.time()})
                self._zeilen = []
            elif z.startswith(_RELEVANT):
                self._zeilen.append(z[:300])
                del self._zeilen[:-MAX_ZEILEN]
        return fertig


def achse(datei: str) -> str | None:
    m = _ACHSE.match(datei or "")
    return m.group(1) if m else None


def csv_lesen(datei: str) -> str | None:
    """Die CSV gzip+base64 – nur Klippers eigene Messdateien unter /tmp, sonst None."""
    if not _DATEI.match(datei or "") or ".." in datei:
        return None
    try:
        with open(datei, "rb") as f:
            roh = f.read(MAX_CSV + 1)
    except OSError:
        return None   # z. B. Dienst noch mit PrivateTmp (vor „Plugin aktualisieren“): dann nur die Zeilen
    if len(roh) > MAX_CSV:
        return None
    return base64.b64encode(gzip.compress(roh, 6)).decode()


def werkzeug(get) -> str | None:
    """Aktives Print Head (toolhead.extruder) – bei Toolchangern misst der Sensor im aktiven Kopf."""
    try:
        r = get("/printer/objects/query?toolhead=extruder")
        return ((r.get("result", r).get("status") or {}).get("toolhead") or {}).get("extruder")
    except Exception:  # noqa: BLE001
        return None


def vorbereiten(messung: dict, get) -> dict:
    out = dict(messung)
    out["achse"] = achse(out["datei"])
    out["werkzeug"] = werkzeug(get)
    gz = csv_lesen(out["datei"])
    if gz:
        out["csv_gz"] = gz
    return out
