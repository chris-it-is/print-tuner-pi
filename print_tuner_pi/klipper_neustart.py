"""Klipper neu starten (ab 1.29.0) – nur nach Bestätigung in Print Tuner und Freigabe auf dem Pi.

Eine geschriebene Config wirkt erst, wenn Klipper sie lädt. Bisher musste der Nutzer dafür in Mainsail auf RESTART
tippen. Hat er den Neustart in Print Tuner bestätigt, macht ihn das Plugin und meldet, ob Klipper wieder läuft:

- nur mit der Freigabe auf dem Pi (`python -m print_tuner_pi schreiben an`), dieselbe wie fürs Schreiben der Config,
- nie während eines Drucks, einer Pause oder solange Klipper etwas ausführt (Homing, Messung, Makro), nie während
  Mainsail etwas aktualisiert und nie, wenn Klipper sich selbst abgeschaltet hat (dort muss zuerst die Ursache weg),
- zwei Arten: RESTART liest nur die Config neu, der Python-Prozess von Klipper bleibt derselbe. Neue oder geänderte
  Module einer Erweiterung lädt erst ein Neustart des Dienstes. Deshalb startet das Plugin den Dienst neu, wenn Print
  Tuner es verlangt (dienst) oder Klipper gar nicht läuft (error, disconnected), sonst genügt RESTART,
- danach wartet es, bis Klipper bereit ist oder sagt, was fehlt. Mehr als warten tut es nicht: Es sendet keinen G-Code,
- aktion „zurueck“: vorher kommen Dateien aus einer Sicherung zurück, die das Plugin selbst angelegt hat – nur, wenn in
  der Config noch genau das steht, was es damals geschrieben hat, und mit neuer Sicherung (schreiben.py),
- aktion „firmware“ (ab 1.32.0): FIRMWARE_RESTART, aber nur nach einem Not-Aus, den jemand in Print Tuner oder Mainsail
  gedrückt hat. Alles andere, was Klipper abschaltet, bleibt so, bis die Ursache weg ist.
"""
from __future__ import annotations

import re
import time

from . import schreiben
from .http import HttpFehler

WARTEN_S = 90      # so lange darf Klipper für den Start brauchen (viele Platinen, langsamer Pi)
RUHE_S = 3         # so lange gilt die alte Antwort noch nicht als Ergebnis des Neustarts
MELDUNG_MAX = 300
NOT_AUS = "webhooks request"   # Klippers Meldung nach Moonrakers Not-Aus: „Shutdown due to webhooks request“
_SICHERUNG = re.compile(rf"^{schreiben.SICHERUNG}/\d{{8}}-\d{{6}}/(.+)$")
_DIENST = re.compile(r"^klipper(?:[-_][A-Za-z0-9_-]{1,40})?$")


class Abgelehnt(Exception):
    """Nichts getan; grund ist eine feste Kennung, aus der Print Tuner den Satz macht."""

    def __init__(self, grund: str, text: str):
        super().__init__(text)
        self.grund = grund


def zustand(get) -> tuple[str, str]:
    """(klippy_state, Klippers Meldung). Antwortet Moonraker nicht: („“, „“)."""
    try:
        s = str(get("/server/info")["result"].get("klippy_state") or "")
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return "", ""
    try:
        i = get("/printer/info")["result"]
        return str(i.get("state") or s), str(i.get("state_message") or "").strip()[:MELDUNG_MAX]
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return s, ""


def _beschaeftigt(get) -> bool:
    """Führt Klipper gerade etwas aus? idle_timeout meldet dann „Printing“, auch bei Homing und Makros."""
    try:
        q = get("/printer/objects/query?idle_timeout=state")["result"]["status"]
        return q.get("idle_timeout", {}).get("state") == "Printing"
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def _update_laeuft(get) -> bool:
    try:
        return bool(get("/machine/update/status")["result"].get("busy"))
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def geladen(get) -> dict | None:
    """Die Config, mit der Klipper läuft: {Abschnitt: {Option: Wert}}. None, wenn Klipper sie nicht nennt (er steht oder
    konnte die Datei gar nicht lesen)."""
    try:
        c = get("/printer/objects/query?configfile=config")["result"]["status"]["configfile"]["config"]
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    if not isinstance(c, dict) or not c:
        return None
    return {str(a): {str(o): str(w) for o, w in x.items()} for a, x in c.items() if isinstance(x, dict)}


def _dienst(get) -> str | None:
    """Name des Klipper-Dienstes; None, wenn Moonraker keine Dienste steuern kann (dann bleibt nur RESTART)."""
    try:
        s = get("/machine/system_info")["result"]["system_info"]
        name = str((s.get("instance_ids") or {}).get("klipper") or "klipper").removesuffix(".service")
        return name if _DIENST.match(name) and name in (s.get("available_services") or []) else None
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return None


def _zurueck(auftrag: dict, lesen) -> dict:
    """Auftrag fürs Schreiben aus der Sicherung bauen: je Datei die Prüfsumme des Geschriebenen und der alte Inhalt."""
    liste = auftrag.get("dateien")
    if not isinstance(liste, list) or not liste:
        raise Abgelehnt("sicherung", "Zu dieser Änderung gibt es keine Sicherung")
    out = []
    for f in liste:
        pfad, von = str(f.get("pfad") or ""), str(f.get("sicherung") or "")
        m = _SICHERUNG.match(von)
        if not m or m.group(1) != pfad or ".." in von.split("/"):
            raise Abgelehnt("sicherung", "Die Sicherung passt nicht zu dieser Datei")
        try:
            out.append({"pfad": pfad, "alt_sha": f.get("sha"), "neu": lesen(von)})
        except (HttpFehler, OSError, UnicodeDecodeError):
            raise Abgelehnt("sicherung", f"Die Sicherung {von} lässt sich nicht lesen") from None
    return {"dateien": out}


def _neu_starten(get, post, dienst: bool, firmware: bool = False) -> str:
    """Neustart auslösen; → „dienst“, „restart“ oder „firmware“."""
    name = _dienst(get) if dienst else None
    if name:
        try:
            post("/machine/services/restart?service=" + name, {})
            return "dienst"
        except HttpFehler:
            pass   # Moonraker darf den Dienst nicht steuern: dann RESTART
        except OSError:
            return "dienst"   # nur die Antwort ging verloren
    try:
        post("/printer/firmware_restart" if firmware else "/printer/restart", {})
    except HttpFehler as e:
        if e.status != 503:   # 503: Klipper war beim Antworten schon weg
            raise Abgelehnt("neustart", f"Moonraker hat den Neustart abgelehnt ({e.status})") from None
    except OSError:
        pass
    return "firmware" if firmware else "restart"


def _warten(get, schlafen, uhr) -> tuple[str, str]:
    """Warten, bis Klipper bereit ist oder steht; sonst der letzte Zustand nach WARTEN_S."""
    beginn = uhr()
    schlafen(RUHE_S)
    while True:
        z, m = zustand(get)
        if z in ("ready", "error", "shutdown") or uhr() - beginn >= WARTEN_S:
            return z, m
        schlafen(1)


def ausfuehren(auftrag: dict, get, post, schreibe, lesen, erlaubt: bool, druckt, schlafen=None, uhr=None) -> dict:
    """Bestätigten Auftrag ausführen. schreibe(auftrag) → Ergebnis von schreiben.ausfuehren.
    → {ok, grund, text, zustand, meldung, methode, geschrieben, sicherung}; grund ist „“ bei Erfolg."""
    schlafen, uhr = schlafen or time.sleep, uhr or time.monotonic
    aus = {"ok": False, "grund": "", "text": "", "zustand": "", "meldung": "", "methode": "", "geschrieben": False, "sicherung": []}
    aktion = auftrag.get("aktion")
    try:
        if not erlaubt:
            raise Abgelehnt("nicht_freigegeben", "Auf dem Pi ist das Schreiben nicht erlaubt")
        if aktion not in ("neustart", "zurueck", "firmware"):
            raise Abgelehnt("unbekannt", "Diesen Auftrag kennt das Plugin noch nicht")
        if druckt():
            raise Abgelehnt("druckt", "Der Drucker druckt gerade")
        z, m = zustand(get)
        if z != "shutdown" and _beschaeftigt(get):   # nach einem Not-Aus mitten im Befehl bleibt idle_timeout für immer auf „Printing“
            raise Abgelehnt("beschaeftigt", "Klipper führt gerade etwas aus")
        if _update_laeuft(get):
            raise Abgelehnt("update", "Mainsail aktualisiert gerade etwas")
        aus.update(zustand=z, meldung=m if z != "ready" else "")
        if not z:
            raise Abgelehnt("moonraker", "Moonraker antwortet nicht")
        if z == "shutdown" and not (aktion == "firmware" and NOT_AUS in m):
            raise Abgelehnt("shutdown", "Klipper hat sich abgeschaltet")
        if z == "ready" and aktion == "firmware":   # inzwischen hat ihn jemand anders gestartet
            return aus | {"ok": True, "text": "Klipper läuft schon wieder"}
        if aktion == "zurueck":
            r = schreibe(_zurueck(auftrag, lesen))
            aus["sicherung"] = r.get("sicherung") or []
            if not r.get("ok"):
                raise Abgelehnt("schreiben", str(r.get("text") or ""))
            aus["geschrieben"] = True
        firmware = z == "shutdown"
        aus["methode"] = _neu_starten(get, post, not firmware and (bool(auftrag.get("dienst")) or z in ("error", "disconnected")), firmware)
    except Abgelehnt as e:
        return aus | {"grund": e.grund, "text": str(e)}
    z, m = _warten(get, schlafen, uhr)
    aus.update(zustand=z, meldung=m if z != "ready" else "")
    if z == "ready":
        return aus | {"ok": True, "text": "Klipper läuft wieder"}
    if z in ("error", "shutdown"):
        return aus | {"grund": "start", "text": "Klipper startet nicht"}
    return aus | {"grund": "zeit", "text": f"Klipper ist nach {WARTEN_S} Sekunden noch nicht bereit"}


def unerwartet(e: Exception) -> dict:
    """Ergebnis, wenn das Plugin selbst stolpert: Print Tuner bekommt in jedem Fall eine Antwort."""
    return {"ok": False, "grund": "plugin", "text": f"Unerwarteter Fehler im Plugin ({type(e).__name__})", "zustand": "", "meldung": "",
            "methode": "", "geschrieben": False, "sicherung": []}
