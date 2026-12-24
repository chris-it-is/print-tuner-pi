"""Config-Änderungen von Print Tuner schreiben (ab 1.12.0) – nur nach Freigabe auf dem Pi.

Ablauf: Print Tuner meldet im Lebenszeichen `config_schreiben` (die der Nutzer im Browser bestätigt hat). Das Plugin
- schreibt nur, wenn auf dem Pi `python -m print_tuner_pi schreiben an` ausgeführt wurde (Feld „schreiben“ in
  zugang.json; ein Server allein kann die Freigabe nicht setzen),
- nimmt nur Dateien, die es selbst an Print Tuner schickt (keine moonraker.conf, keine Zugangsdaten),
- lehnt neue und geänderte Abschnitte [gcode_shell_command …] ab (ab 1.24.0 auch geänderte Befehle in vorhandenen),
- prüft je Datei, dass der heutige Inhalt noch der ist, gegen den vorgeschlagen wurde (sonst nichts schreiben),
- legt vor dem Schreiben eine Sicherung in config/print_tuner_sicherung/<Zeit>/<Pfad> an,
- schreibt über Moonrakers Datei-API und liest jede Datei zur Kontrolle zurück und
- schreibt ganz oder gar nicht (ab 1.24.0): Scheitert eine Datei, bekommen alle wieder den alten Inhalt.
Klipper startet es hier nicht neu: Das macht der Nutzer, oder ab 1.29.0 klipper_neustart.py nach eigener Bestätigung.
"""
from __future__ import annotations

import hashlib
import http.client
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import Counter

from . import dateien
from .http import HalbeAntwort, HttpFehler

SICHERUNG = "print_tuner_sicherung"
MAX_DATEIEN = 20
_KOPF = re.compile(r"^\[([^\]]*)\]?")
_SHELL = re.compile(r"^\s*(gcode_shell_command|shell_command)\b", re.I)


class Abgelehnt(Exception):
    pass


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def shell_abschnitte(text: str) -> Counter:
    """Alle Abschnitte [gcode_shell_command …] mit ihrem Inhalt. Klipper liest auch eingerückte Kopfzeilen und den Block
    von SAVE_CONFIG („#*# “), deshalb zählen beide mit; Kommentare und Leerzeilen zählen nicht."""
    out, block = [], None
    for zeile in text.splitlines():
        roh = zeile[3:].removeprefix(" ") if zeile.startswith("#*#") else zeile
        z = roh.strip()
        if not z or z[0] in "#;":
            continue
        m = _KOPF.match(z)
        if block is not None and (not m or roh[0].isspace()):
            block.append(z)       # auch „  [ -f x ] && …“ im Befehl: eingerückt gehört es zum Wert darüber
        elif m:
            block = [z] if _SHELL.match(m.group(1)) else None
            if block:
                out.append(block)
    return Counter("\n".join(b) for b in out)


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
    except http.client.HTTPException as e:   # ab 1.27.0: abgerissen; der Aufrufer liest zurück und stellt den alten Stand her
        raise HalbeAntwort(f"Antwort unvollständig ({type(e).__name__})") from None


def pruefen(auftrag: dict, lesen) -> list[tuple[str, str, str]]:
    """Auftrag gegen die Regeln prüfen; Ergebnis [(pfad, alt, neu)] der Dateien, die noch zu schreiben sind.
    `lesen(pfad)` liefert den heutigen Inhalt. Steht der neue Inhalt schon da, ist die Datei fertig: So übersteht ein
    Auftrag, dass nur die Rückmeldung an Print Tuner verloren ging."""
    liste = auftrag.get("dateien") or []
    if not liste or len(liste) > MAX_DATEIEN:
        raise Abgelehnt("Auftrag ohne Dateien oder zu groß")
    out = []
    for f in liste:
        pfad, neu = str(f.get("pfad") or ""), f.get("neu")
        if not isinstance(neu, str) or ".." in pfad.split("/") or pfad.startswith("/") or not dateien.senden(pfad, len(neu.encode())):
            raise Abgelehnt(f"{pfad}: diese Datei schreibt das Plugin nicht")
        try:
            alt = lesen(pfad)
        except HttpFehler as e:
            raise Abgelehnt(f"{pfad} gibt es auf dem Pi nicht mehr – in Print Tuner neu prüfen lassen" if e.status == 404
                            else f"{pfad} lässt sich nicht lesen (Moonraker {e.status})") from None
        except UnicodeDecodeError:
            raise Abgelehnt(f"{pfad} enthält Zeichen, die kein UTF-8 sind – bitte in Mainsail neu speichern") from None
        if alt == neu:
            continue
        if sha(alt) != f.get("alt_sha"):
            raise Abgelehnt(f"{pfad} wurde inzwischen geändert – in Print Tuner neu prüfen lassen")
        if shell_abschnitte(neu) - shell_abschnitte(alt):
            raise Abgelehnt(f"{pfad}: neue oder geänderte Abschnitte gcode_shell_command schreibt das Plugin nie")
        out.append((pfad, alt, neu))
    return out


def _sicher_schreiben(moonraker: str, pfad: str, inhalt: str, lesen) -> str | None:
    """Schreiben und zur Kontrolle zurücklesen; Ergebnis None oder der Grund in Worten."""
    try:
        hochladen(moonraker, pfad, inhalt)
        return None if lesen(pfad) == inhalt else "unvollständig geschrieben"
    except Abgelehnt as e:
        return str(e)
    except HttpFehler as e:
        return f"Moonraker {e.status}"
    except (OSError, ValueError) as e:
        return type(e).__name__


def ausfuehren(moonraker: str, auftrag: dict, lesen, erlaubt: bool) -> dict:
    """Prüfen, sichern, schreiben. Ergebnis für Print Tuner: {ok, text, sicherung}."""
    if not erlaubt:
        return {"ok": False, "text": "Auf dem Pi nicht freigegeben – „python -m print_tuner_pi schreiben an“", "sicherung": []}
    gesichert: list[str] = []
    zeit = time.strftime("%Y%m%d-%H%M%S")
    try:
        liste = pruefen(auftrag, lesen)
        if not liste:
            return {"ok": True, "text": "Die Änderung stand schon in der Config – Klipper neu starten (RESTART), falls noch nicht geschehen",
                    "sicherung": []}
        for pfad, alt, _ in liste:
            ziel = f"{SICHERUNG}/{zeit}/{pfad}"
            hochladen(moonraker, ziel, alt)
            gesichert.append(ziel)
    except Abgelehnt as e:
        return {"ok": False, "text": str(e), "sicherung": []}
    except OSError as e:
        return {"ok": False, "text": f"Sicherung fehlgeschlagen ({type(e).__name__}), nichts geändert", "sicherung": gesichert}
    for i, (pfad, _, neu) in enumerate(liste):
        grund = _sicher_schreiben(moonraker, pfad, neu, lesen)
        if grund is None:
            continue
        # ganz oder gar nicht: alles bis hierher (auch die halb geschriebene Datei) bekommt den alten Inhalt zurück
        offen = [p for p, alt, _ in liste[:i + 1] if _sicher_schreiben(moonraker, p, alt, lesen)]
        if offen:
            return {"ok": False, "sicherung": gesichert,
                    "text": f"{pfad}: {grund}. Klipper nicht neu starten: {', '.join(offen)} ließ sich nicht zurücksetzen. "
                            f"Der alte Stand liegt in {', '.join(z for z in gesichert if any(z.endswith('/' + p) for p in offen))}"}
        return {"ok": False, "text": f"{pfad}: {grund}. Alle Dateien sind auf den alten Stand zurückgesetzt", "sicherung": gesichert}
    return {"ok": True, "text": f"{len(liste)} Datei(en) geschrieben, Sicherung in {SICHERUNG}/{zeit} – Klipper neu starten (RESTART)",
            "sicherung": gesichert}


def lesen_ueber(mr_get):
    return lambda p: mr_get("/server/files/config/" + urllib.parse.quote(p), roh=True).decode("utf-8")
