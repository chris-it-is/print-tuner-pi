"""Welche Dateien aus dem Config-Ordner an Print Tuner gehen.

Nur was Klipper wirklich liest: printer.cfg, alles, was davon per [include …] erreichbar ist (auch mit Platzhaltern,
relativ zur einbindenden Datei – wie klippy/configfile.py), und die Datei aus [save_variables]. Andere Dateien im Ordner (Moonraker, Telegram, Obico,
Crowsnest …) verlassen den Pi nie. Zusätzlich eine Sperrliste für alles, was nach Zugangsdaten aussieht.
"""
from __future__ import annotations

import fnmatch
import posixpath
import re
from typing import Callable

MAX_DATEIEN = 100
MAX_DATEI = 1_000_000
MAX_SUMME = 3_000_000

# nie senden, auch wenn eingebunden: Moonraker-Config, Dienste mit Zugangsdaten, alles mit „secret“, „token“ … im Namen,
# Klippers SAVE_CONFIG-Sicherungen
_NIE = re.compile(r"(^|/)(moonraker[^/]*\.(conf|cfg)|[^/]*(secret|password|passwort|token|credential|apikey|api_key)[^/]*"
                  r"|[^/]*(telegram|obico|octoeverywhere|mobileraker)[^/]*|[^/]*\.env)$", re.I)
_SICHERUNG = re.compile(r"(^|/)printer-\d{8}_\d{6}\.cfg$")
_INCLUDE = re.compile(r"^\[include[ \t]+([^\]\n]+?)[ \t]*\]", re.M)
# [save_variables] filename: ~/printer_data/config/variables.cfg – Klipper liest diese Datei selbst (beim ProForge 5
# stehen dort die Offsets und Dock-Positionen der Print Heads)
_SAVE_VARIABLES = re.compile(r"^\[save_variables\][^\[]*?^[ \t]*filename[ \t]*[:=][ \t]*([^\s#;]+)", re.M | re.S)


def senden(pfad: str, groesse: int) -> bool:
    if not pfad.endswith((".cfg", ".conf")) or groesse > MAX_DATEI:
        return False
    if pfad.startswith(".") or "/." in pfad:  # versteckte Ordner (.theme, .git)
        return False
    if any(ord(c) < 32 or c in '"\\' for c in pfad):  # Steuerzeichen/Anführungszeichen: Einschleusung in den Upload-Kopf (Befund 411)
        return False
    return not (_NIE.search(pfad) or _SICHERUNG.search(pfad))


def includes(text: str, von: str, vorhanden) -> list[str]:
    """Pfade, die `von` per [include …] einbindet (nur aus `vorhanden`, sortiert wie glob in Klipper)."""
    basis = posixpath.dirname(von)
    out: list[str] = []
    for m in _INCLUDE.finditer(text):
        muster = posixpath.normpath(posixpath.join(basis, m.group(1).strip()))
        if muster == ".." or muster.startswith("../") or muster.startswith("/"):
            continue  # außerhalb des Config-Ordners – liest Moonraker nicht
        tiefe = muster.count("/")
        out += sorted(p for p in vorhanden if p.count("/") == tiefe and fnmatch.fnmatchcase(p, muster))
    return out


def sammeln(liste: list[dict], holen: Callable[[str], str]) -> dict[str, str]:
    """Aus Moonrakers Dateiliste (path, size) printer.cfg und alle eingebundenen Dateien lesen – mit den Grenzen der API."""
    groesse = {d["path"]: int(d.get("size", 0)) for d in liste if senden(d["path"], int(d.get("size", 0)))}
    if "printer.cfg" not in groesse:
        return {}
    out: dict[str, str] = {}
    offen, summe = ["printer.cfg"], 0
    while offen and len(out) < MAX_DATEIEN:
        p = offen.pop(0)
        if p in out or summe + groesse[p] > MAX_SUMME:
            continue
        text = holen(p)
        out[p] = text
        summe += groesse[p]
        offen += [q for q in includes(text, p, groesse) if q not in out and q not in offen]
    for text in list(out.values()):
        if (m := _SAVE_VARIABLES.search(text)):
            name = posixpath.basename(m.group(1))
            if name in groesse and name not in out and len(out) < MAX_DATEIEN and summe + groesse[name] <= MAX_SUMME:
                out[name] = holen(name)
                summe += groesse[name]
            break
    return out
