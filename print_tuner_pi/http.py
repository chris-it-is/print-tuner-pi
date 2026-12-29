"""Kleiner HTTP-Helfer (nur Standardbibliothek) für Print Tuner und Moonraker."""
from __future__ import annotations

import http.client
import json
import urllib.error
import urllib.request


MAX_ANFRAGE = 4 * 1024 * 1024 - 64 * 1024  # Grenze des Servers (4 MB) mit Luft


class HalbeAntwort(ConnectionError):
    """Die Verbindung riss mitten in der Antwort ab, oder es antwortete etwas anderes (Anmeldeseite eines Routers). Ein OSError
    wie jeder andere Netzfehler: warten und noch einmal. Vorher beendete sich das Plugin daran."""


class HttpFehler(Exception):
    """fremd (ab 1.33.0): Die Antwort ist kein JSON. Sie kommt dann nicht von Print Tuner oder Moonraker, sondern von dem, was davor steht."""
    def __init__(self, status: int, text: str, fremd: bool = False):
        super().__init__(f"{status}: {text}")
        self.status, self.fremd = status, fremd


def anfrage(url: str, daten: dict | None = None, token: str | None = None, timeout: float = 30, roh: bool = False,
            grenze: int = MAX_ANFRAGE, methode: str | None = None, ende: int | None = None):
    """GET, mit daten POST; methode für alles andere (DELETE bei Moonraker, ab 1.33.0). ende (ab 1.38.0): nur so viele Bytes vom Ende der Datei. Kennt
    der Server das nicht, kommen ebenso viele vom Anfang, nie die ganze Datei."""
    kopf = {"User-Agent": "print-tuner-pi"}
    body = None
    if daten is not None:
        body = json.dumps(daten, ensure_ascii=False).encode()
        if len(body) > grenze:
            raise HttpFehler(413, f"Anfrage zu groß ({len(body) // 1024} kB, höchstens {grenze // 1024} kB)")
        kopf["Content-Type"] = "application/json"
    if token:
        kopf["Authorization"] = f"Bearer {token}"
    if ende:
        kopf["Range"] = f"bytes=-{ende}"
    req = urllib.request.Request(url, data=body, headers=kopf, method=methode or ("POST" if body is not None else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            inhalt = r.read(ende)
    except urllib.error.HTTPError as e:
        fremd = False
        try:   # Print Tuner nennt den Grund unter „detail“, Moonraker unter „error.message“ (ab 1.32.0)
            antwort = json.loads(e.read())
            detail = antwort.get("detail") or (antwort.get("error") or {}).get("message") or ""
        except Exception:
            detail, fremd = e.reason, True
        raise HttpFehler(e.code, str(detail), fremd) from None
    except http.client.HTTPException as e:
        raise HalbeAntwort(f"Antwort unvollständig ({type(e).__name__})") from None
    try:
        return inhalt if roh else json.loads(inhalt or b"null")
    except ValueError:
        raise HalbeAntwort("Antwort ist kein JSON") from None
