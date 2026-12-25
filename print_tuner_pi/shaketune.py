"""Ergebnisse von Shake&Tune (ab 1.35.0, App 0.9.41) – nur lesend, nur über Moonraker.

Shake&Tune (https://github.com/Frix-x/klippain-shaketune) legt je Messung ein Bild in den Config-Ordner ([shaketune] result_folder, Vorgabe
ShakeTune_results, darin je Art ein Unterordner). Die Zahlen dazu stehen nur auf der Konsole. Das Plugin schickt beides an Print Tuner, egal
ob der Test aus Print Tuner oder aus Mainsail kam:
- die Bilder, die Print Tuner noch nicht hat, auch ältere (Shake&Tune selbst behält nur die letzten zehn je Art)
- die Konsolenzeilen dieses Laufs aus Moonrakers Speicher. Er hält die letzten 1000 Zeilen, bei älteren Bildern fehlen sie also.
Es rechnet nichts nach, ändert nichts und löscht nichts.
"""
from __future__ import annotations

import base64
import logging
import re
import time
import urllib.parse

from . import shaper
from .http import HttpFehler

log = logging.getLogger("print-tuner-pi")

MAX_BILD = 2_900_000     # mit base64 und den Zeilen unter der Grenze des Servers (http.MAX_ANFRAGE)
MAX_BILDER = 60          # so viele nennt das Plugin, die neuesten zuerst (fünf Arten, je zehn)
MAX_ZEILEN = 120
FRISCH_S = 600           # nur bei einem Lauf von eben gehört der aktive Print Head sicher zur Messung
_BILD = re.compile(r"^(?:beltscomparison|inputshaper|axesmap|vibrationsprofile|staticfrequency)_(\d{8}_\d{6})(?:_axis_[XY])?\.png$")
_FERTIG = "graphs created successfully"           # steht nach dem Speichern des Bilds auf der Konsole
_LAUT = ("Testing frequency", "Current speed")    # je Frequenz oder Geschwindigkeit eine Zeile, rund 200 je Messung


def ist_bild(pfad) -> bool:
    return bool(_BILD.match(str(pfad or "").rsplit("/", 1)[-1]))


def fertig(params) -> bool:
    """Sagt die Konsole (notify_gcode_response), dass ein Bild fertig ist?"""
    return any(_FERTIG in z for z in shaper._text(params))


def bilder(liste: list[dict]) -> list[dict]:
    """Shake&Tunes Bilder aus Moonrakers Dateiliste des Config-Ordners: [{name, pfad, groesse, geaendert, gemessen}], das neueste zuerst.
    Die Zeit im Namen ist der Beginn der Messung in der Zeitzone des Pi."""
    aus: dict[str, dict] = {}
    for d in liste:
        pfad = str(d.get("path") or "")
        name = pfad.rsplit("/", 1)[-1]
        m = _BILD.match(name)
        if not m or (name in aus and len(aus[name]["pfad"]) <= len(pfad)):   # dasselbe Bild in zwei Ordnern: eine Kopie
            continue
        try:
            gemessen = time.mktime(time.strptime(m.group(1), "%Y%m%d_%H%M%S"))
        except (ValueError, OverflowError):
            continue
        aus[name] = {"name": name, "pfad": pfad, "groesse": int(d.get("size") or 0), "geaendert": float(d.get("modified") or 0), "gemessen": gemessen}
    return sorted(aus.values(), key=lambda b: -b["gemessen"])[:MAX_BILDER]


def zeilen(speicher: list[dict], von: float, bis: float) -> list[str]:
    """Was in dieser Zeit auf der Konsole stand (Moonrakers gcode_store), ohne die Zeilen je Frequenz."""
    aus: list[str] = []
    for e in speicher:
        if e.get("type") == "response" and von <= float(e.get("time") or 0) <= bis:
            aus += [z[:300] for z in shaper._text([e.get("message")]) if not z.startswith(_LAUT)]
    return aus[-MAX_ZEILEN:]


def senden(get, pt) -> int:
    """Alle Bilder schicken, die Print Tuner noch nicht hat. get(pfad, roh=False) fragt Moonraker, pt(pfad, daten) Print Tuner. → Anzahl"""
    da = bilder(get("/server/files/list?root=config")["result"])
    if not da:
        return 0
    fehlen = pt("/shaketune/liste", {"bilder": [{"name": b["name"], "gemessen": b["gemessen"]} for b in da]}).get("fehlen") or []
    da = [b for b in da if b["name"] in fehlen]
    if not da:
        return 0
    speicher = get("/server/gcode_store?count=1000")["result"].get("gcode_store") or []
    n = 0
    for b in da:
        daten = {"name": b["name"], "gemessen": b["gemessen"], "zeilen": zeilen(speicher, b["gemessen"] - 2, b["geaendert"] + 5)}
        if time.time() - b["geaendert"] < FRISCH_S:
            daten["werkzeug"] = shaper.werkzeug(get)
        try:
            if b["groesse"] <= MAX_BILD:      # größer nur mit sehr hoher dpi: dann ohne Bild, die Zahlen kommen trotzdem
                daten["daten"] = base64.b64encode(get("/server/files/config/" + urllib.parse.quote(b["pfad"]), roh=True)).decode()
            pt("/shaketune", daten)
            n += 1
        except HttpFehler as e:
            if e.status not in (400, 404, 413, 422):
                raise
            log.warning("Shake&Tune: %s übersprungen (%s)", b["name"], e)   # inzwischen gelöscht oder abgelehnt: Die anderen gehen trotzdem
    return n
