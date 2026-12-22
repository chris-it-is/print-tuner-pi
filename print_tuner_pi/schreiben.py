"""Config-Änderungen von Print Tuner schreiben (ab 1.12.0) – nur nach Freigabe auf dem Pi.

Ablauf: Print Tuner meldet im Lebenszeichen `config_schreiben` (die der Nutzer im Browser bestätigt hat). Das Plugin
- schreibt nur, wenn auf dem Pi `python -m print_tuner_pi schreiben an` ausgeführt wurde (Feld „schreiben“ in
  zugang.json; ein Server allein kann die Freigabe nicht setzen),
- nimmt nur Dateien, die es selbst an Print Tuner schickt (keine moonraker.conf, keine Zugangsdaten),
- lehnt neue Abschnitte [gcode_shell_command …] ab,
- prüft je Datei, dass der heutige Inhalt noch der ist, gegen den vorgeschlagen wurde (sonst nichts schreiben),
- legt vor dem Schreiben eine Sicherung in config/print_tuner_sicherung/<Zeit>/<Pfad> an und
- schreibt dann über Moonrakers Datei-API. Klipper startet es nicht neu – das macht der Nutzer (RESTART).
"""
from __future__ import annotations

import hashlib
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import dateien

SICHERUNG = "print_tuner_sicherung"
MAX_DATEIEN = 20
_SHELL = re.compile(r"^\[\s*(gcode_shell_command|shell_command)\b", re.I | re.M)


class Abgelehnt(Exception):
    pass


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def hochladen(moonraker: str, pfad: str, inhalt: str, timeout: float = 30) -> None:
    """Eine Datei in den Config-Ordner schreiben (POST /server/files/upload, multipart)."""
    ordner, _, name = pfad.rpartition("/")
    grenze = uuid.uuid4().hex
    teile = []
    for k, v in (("root", "config"), ("path", ordner)):
        teile.append(f'--{grenze}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    teile.append(f'--{grenze}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                 f"Content-Type: text/plain\r\n\r\n".encode() + inhalt.encode("utf-8") + b"\r\n")
    teile.append(f"--{grenze}--\r\n".encode())
    req = urllib.request.Request(moonraker.rstrip("/") + "/server/files/upload", data=b"".join(teile), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={grenze}", "User-Agent": "print-tuner-pi"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
    except urllib.error.HTTPError as e:
        raise Abgelehnt(f"Moonraker lehnt das Schreiben von {pfad} ab ({e.code})") from None


def pruefen(auftrag: dict, lesen) -> list[tuple[str, str, str]]:
    """Auftrag gegen die Regeln prüfen; Ergebnis [(pfad, alt, neu)]. `lesen(pfad)` liefert den heutigen Inhalt."""
    liste = auftrag.get("dateien") or []
    if not liste or len(liste) > MAX_DATEIEN:
        raise Abgelehnt("Auftrag ohne Dateien oder zu groß")
    out = []
    for f in liste:
        pfad, neu = str(f.get("pfad") or ""), f.get("neu")
        if not isinstance(neu, str) or ".." in pfad.split("/") or pfad.startswith("/") or not dateien.senden(pfad, len(neu.encode())):
            raise Abgelehnt(f"{pfad}: diese Datei schreibt das Plugin nicht")
        alt = lesen(pfad)
        if sha(alt) != f.get("alt_sha"):
            raise Abgelehnt(f"{pfad} wurde inzwischen geändert – in Print Tuner neu prüfen lassen")
        if len(_SHELL.findall(neu)) > len(_SHELL.findall(alt)):
            raise Abgelehnt(f"{pfad}: neue Abschnitte gcode_shell_command schreibt das Plugin nie")
        out.append((pfad, alt, neu))
    return out


def ausfuehren(moonraker: str, auftrag: dict, lesen, erlaubt: bool) -> dict:
    """Prüfen, sichern, schreiben. Ergebnis für Print Tuner: {ok, text, sicherung}."""
    if not erlaubt:
        return {"ok": False, "text": "Auf dem Pi nicht freigegeben – „python -m print_tuner_pi schreiben an“", "sicherung": []}
    gesichert: list[str] = []
    zeit = time.strftime("%Y%m%d-%H%M%S")
    try:
        liste = pruefen(auftrag, lesen)
        for pfad, alt, _ in liste:
            ziel = f"{SICHERUNG}/{zeit}/{pfad}"
            hochladen(moonraker, ziel, alt)
            gesichert.append(ziel)
        for pfad, _, neu in liste:
            hochladen(moonraker, pfad, neu)
    except Abgelehnt as e:
        return {"ok": False, "text": str(e), "sicherung": []}
    except OSError as e:
        return {"ok": False, "text": f"Schreiben fehlgeschlagen ({type(e).__name__})", "sicherung": gesichert}
    return {"ok": True, "text": f"{len(liste)} Datei(en) geschrieben, Sicherung in {SICHERUNG}/{zeit} – Klipper neu starten (RESTART)",
            "sicherung": gesichert}


def lesen_ueber(mr_get):
    return lambda p: mr_get("/server/files/config/" + urllib.parse.quote(p), roh=True).decode("utf-8")
