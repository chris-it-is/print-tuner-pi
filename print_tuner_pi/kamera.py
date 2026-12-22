"""Kamerabilder (ab 1.20.0, App 0.8.28) – Standbild der Webcam, die Moonraker kennt (z. B. über Crowsnest).

Die Kamera kommt aus Moonrakers Webcam-Liste (GET /server/webcams/list, nur lesend;
https://moonraker.readthedocs.io/en/latest/web_api/#list-webcams): die erste eingeschaltete mit snapshot_url. Eine
relative Adresse (etwa /webcam/?action=snapshot) gilt wie in Mainsail und Fluidd für den Webserver auf demselben Rechner
(Port 80); eine vollständige http(s)-Adresse wird so genutzt. Das Plugin holt nur das eine Standbild, kein Video,
und nur, wenn Print Tuner das für diesen Drucker eingeschaltet hat.
"""
from __future__ import annotations

import base64
import time
import urllib.parse
import urllib.request

MAX_BILD = 2_500_000
LISTE_S = 600            # Webcam-Liste so lange merken
TIMEOUT_S = 10
MIME = ("image/jpeg", "image/png", "image/webp")


def _mime(daten: bytes) -> str | None:
    if daten[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if daten[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if daten[:4] == b"RIFF" and daten[8:12] == b"WEBP":
        return "image/webp"
    return None


def waehlen(antwort) -> dict | None:
    """Aus der Antwort von /server/webcams/list die erste eingeschaltete Kamera mit Standbild-Adresse."""
    r = antwort.get("result", antwort) if isinstance(antwort, dict) else {}
    for w in (r.get("webcams") or []) if isinstance(r, dict) else []:
        if not isinstance(w, dict) or w.get("enabled") is False:
            continue
        url = str(w.get("snapshot_url") or "").strip()
        if url:
            return {"name": str(w.get("name") or "Kamera")[:60], "snapshot_url": url[:500]}
    return None


def adresse(moonraker: str, snapshot_url: str) -> str | None:
    """Vollständige Adresse des Standbilds; relative Angaben auf demselben Rechner über Port 80."""
    u = snapshot_url.strip()
    if u.startswith(("http://", "https://")):
        return u
    if u.startswith("//") or "://" in u:
        return None   # andere Schemata (rtsp, file …) nicht
    host = urllib.parse.urlsplit(moonraker).hostname or "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    return f"http://{host}/{u.lstrip('/')}"


def holen(url: str) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": "print-tuner-pi"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:
        daten = r.read(MAX_BILD + 1)
    if len(daten) > MAX_BILD:
        raise ValueError(f"Bild größer als {MAX_BILD // 1_000_000} MB")
    m = _mime(daten)
    if not m:
        raise ValueError("Die Kamera liefert kein JPEG, PNG oder WebP")
    return daten, m


class Kamera:
    """Merkt sich die Kamera aus Moonrakers Liste und holt bei Bedarf ein Standbild."""

    def __init__(self, moonraker: str):
        self.mr = moonraker
        self._gefunden: tuple[float, dict | None] = (0.0, None)

    def finden(self, mr_get, frisch: bool = False) -> dict | None:
        t, k = self._gefunden
        if frisch or time.time() - t > LISTE_S:
            try:
                k = waehlen(mr_get("/server/webcams/list"))
            except Exception:  # noqa: BLE001 – älteres Moonraker ohne Webcam-Liste o. ä.
                k = None
            self._gefunden = (time.time(), k)
        return k

    def bild(self, mr_get, anlass: str, job: dict | None = None) -> dict | None:
        """→ Daten für POST /api/pi/v1/kamera, oder None ohne Kamera."""
        k = self.finden(mr_get, frisch=anlass == "angefordert")
        if not k:
            return None
        url = adresse(self.mr, k["snapshot_url"])
        if not url:
            return None
        daten, _ = holen(url)
        job = job or {}
        return {"anlass": anlass, "kamera": k["name"], "job_id": str(job.get("job_id") or "")[:40],
                "datei": str(job.get("filename") or "")[:200], "daten": base64.b64encode(daten).decode()}
