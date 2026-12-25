"""Automatische Updates (ab 1.14.0) – nur nach Freigabe auf dem Pi.

Freigabe: `python -m print_tuner_pi aktualisieren an` (Feld „auto_update“ in zugang.json; ein Server allein kann sie
nicht setzen, wie beim Schreiben der Config). Dann gilt:

1. Print Tuner nennt im Lebenszeichen die Plugin-Version, die es mitbringt (plugin_aktuell).
2. Ist sie neuer, startet der Dienst über Moonraker den Update-Dienst print-tuner-pi-update (steht in moonraker.asvc).
   Der laufende Dienst selbst darf seine Dateien nicht ändern (systemd: ProtectHome=read-only). Kann Moonraker den
   Update-Dienst nicht starten, geht es ab 1.34.0 über seinen Update Manager (selbst_update.py).
3. Der Update-Dienst (`aktualisieren jetzt`) lädt das Paket von dem Print Tuner, mit dem das Plugin gekoppelt ist,
   prüft Version und Inhalt, holt zuerst die Python-Pakete (pip mit Prüfsummen), probiert die neue Fassung aus und
   tauscht erst dann den Ordner print_tuner_pi. Geht etwas schief, läuft die alte Fassung unverändert weiter (ab 1.24.0).
   Danach startet print-tuner-pi über Moonraker neu; klappt das nicht, bemerkt der laufende Dienst die neue Version und
   startet sich selbst neu (ab 1.34.0). Zugang, Freigaben und die Config bleiben unberührt.
   Während eines Drucks passiert nichts, und zwei Updates laufen nie nebeneinander (ab 1.34.0).
   Ab 1.23.0 kommt release_info.json mit (nur wenn der Server einen GitHub-Spiegel hat): Dann zeigt Mainsail die neue
   Version auch im Update Manager richtig an.
"""
from __future__ import annotations

import errno
import fcntl
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from contextlib import contextmanager
from pathlib import Path

from . import VERSION, zugang
from .http import HttpFehler, anfrage

log = logging.getLogger("print-tuner-pi")
DIENST = "print-tuner-pi-update"
HAUPTDIENST = "print-tuner-pi"
MAX_PAKET = 8 * 1024 * 1024
ERGEBNIS = "update_ergebnis.json"      # ab 1.34.0: was der Update-Dienst zuletzt gemeldet hat; der Hauptdienst liest es
SPERRE = "update.sperre"
SPERRE_S = 600                         # so lange wartet ein Update auf ein anderes (Python-Pakete auf einem langsamen Pi)
ZIEL = Path(__file__).resolve().parent.parent      # ~/print-tuner-pi


def _tupel(v: str | None) -> tuple[int, ...] | None:
    if not v or not re.fullmatch(r"\d{1,4}(\.\d{1,4}){0,3}", v):
        return None
    return tuple(int(x) for x in v.split("."))


def neuer(angeboten: str | None, eigen: str = VERSION) -> bool:
    a, e = _tupel(angeboten), _tupel(eigen)
    return bool(a and e and a > e)


def _sicher(m: tarfile.TarInfo) -> bool:
    teile = Path(m.name).parts
    return (m.isfile() or m.isdir()) and len(teile) >= 1 and teile[0] == "print-tuner-pi" and ".." not in teile \
        and not Path(m.name).is_absolute()


def paket_pruefen(roh: bytes) -> tuple[tarfile.TarFile, str]:
    """→ (Archiv, Version im Paket). Nur reguläre Dateien unter print-tuner-pi/, keine Links, kein ../."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(roh), mode="r:gz")
        mitglieder = tar.getmembers()
    except (tarfile.TarError, EOFError, zlib.error) as e:   # abgerissener Download
        raise ValueError(f"Paket unvollständig angekommen ({type(e).__name__}), {VERSION} läuft weiter") from None
    if not mitglieder or not all(_sicher(m) for m in mitglieder):
        raise ValueError("Paket enthält unerwartete Einträge")
    init = tar.extractfile("print-tuner-pi/print_tuner_pi/__init__.py")
    m = re.search(r'^VERSION = "([^"]+)"', init.read().decode("utf-8") if init else "", re.M)
    if not m:
        raise ValueError("Paket ohne Version")
    return tar, m.group(1)


class StartetNicht(ValueError):
    pass


def auf_platte(ziel: Path = ZIEL) -> str | None:
    """Die Version, die im Plugin-Ordner liegt (nicht die, die gerade läuft)."""
    try:
        m = re.search(r'^VERSION = "([^"]+)"', (ziel / "print_tuner_pi" / "__init__.py").read_text(encoding="utf-8"), re.M)
    except (OSError, ValueError):
        return None   # mitten im Tausch
    return m.group(1) if m else None


@contextmanager
def _allein(ziel: Path):
    """Nur ein Update zur Zeit: Der Update-Dienst und „Jetzt aktualisieren“ (per SSH) tauschen denselben Ordner."""
    with open(ziel / SPERRE, "a", encoding="utf-8") as f:
        ende = time.monotonic() + SPERRE_S
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= ende:
                    raise ValueError("Ein anderes Update des Plugins läuft noch") from None
                time.sleep(1)
        yield


def druckt(mr_get) -> bool:
    try:
        q = mr_get("/printer/objects/query?print_stats=state")["result"]["status"]
        return q.get("print_stats", {}).get("state") in ("printing", "paused")
    except Exception:  # noqa: BLE001 – Klipper oder Moonraker aus: dann druckt er auch nicht
        return False


def moonraker_aktualisiert(mr_get) -> bool:
    """Moonrakers Update Manager installiert gerade etwas, vielleicht dieses Plugin: dann nicht denselben Ordner tauschen."""
    try:
        return bool(mr_get("/machine/update/status")["result"].get("busy"))
    except Exception:  # noqa: BLE001 – kein Update Manager oder Moonraker aus
        return False


def fehler_art(e: Exception) -> str:
    """Kürzel fürs Lebenszeichen (app/plugin_update.py kennt den Satz dazu)."""
    if isinstance(e, subprocess.SubprocessError):
        return "pakete"
    if isinstance(e, StartetNicht):
        return "startet_nicht"
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
        return "platz"
    if isinstance(e, ValueError):
        return "paket"
    if isinstance(e, (HttpFehler, urllib.error.URLError, ConnectionError, TimeoutError)):
        return "netz"
    return "unbekannt"


def merken(ok: bool, art: str = "", ziel: Path = ZIEL) -> None:
    """Ergebnis für den Hauptdienst ablegen: Er hat den Update-Dienst nur angestoßen und erführe sonst nie, dass es nicht ging."""
    try:
        (ziel / ERGEBNIS).write_text(json.dumps({"zeit": round(time.time(), 3), "ok": ok, "art": art}), encoding="utf-8")
    except OSError as e:
        log.debug("Ergebnis nicht abgelegt: %s", e)


def jetzt(moonraker: str = "http://127.0.0.1:7125", ziel: Path = ZIEL, neu_starten: bool = True) -> str:
    z = zugang.lesen() or {}
    if not z.get("auto_update"):
        return "Automatische Updates sind nicht freigegeben (aktualisieren an)"
    if not z.get("server"):
        return "Nicht gekoppelt"
    if neu_starten:
        def mr_get(pfad: str):
            return anfrage(moonraker + pfad, timeout=10)
        if druckt(mr_get):
            return "Gerade läuft ein Druck, das Update kommt danach"
        if moonraker_aktualisiert(mr_get):
            return "Moonraker aktualisiert gerade selbst etwas, das Update des Plugins kommt danach"
    with _allein(ziel):
        return _holen_und_tauschen(z["server"], moonraker, ziel, neu_starten)


def _holen_und_tauschen(server: str, moonraker: str, ziel: Path, neu_starten: bool) -> str:
    vorher = auf_platte(ziel) or VERSION   # nicht VERSION: Ein anderes Update kann gerade erst fertig geworden sein
    with urllib.request.urlopen(urllib.request.Request(server.rstrip("/") + "/api/pi/v1/paket.tar.gz",
                                                       headers={"User-Agent": "print-tuner-pi"}), timeout=60) as r:
        roh = r.read(MAX_PAKET + 1)
    if len(roh) > MAX_PAKET:
        raise ValueError("Paket zu groß")
    tar, version = paket_pruefen(roh)
    if not neuer(version, vorher):
        return f"Schon aktuell ({vorher})"
    with tempfile.TemporaryDirectory() as tmp:
        tar.extractall(tmp, filter="data") if sys.version_info >= (3, 12) else tar.extractall(tmp)  # noqa: S202 – geprüft
        quelle = Path(tmp) / "print-tuner-pi"
        alt_req = (ziel / "requirements.txt").read_text(encoding="utf-8") if (ziel / "requirements.txt").exists() else ""
        neu_req = (quelle / "requirements.txt").read_text(encoding="utf-8") if (quelle / "requirements.txt").exists() else ""
        # erst alles Nötige bereitlegen und ausprobieren, dann tauschen: Bis dahin ist am laufenden Plugin nichts geändert
        if neu_req and neu_req != alt_req:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--no-cache-dir", "--disable-pip-version-check", "--require-hashes",
                            "-r", str(quelle / "requirements.txt")], check=True, timeout=600)
        probe = subprocess.run([sys.executable, "-B", "-c", "import print_tuner_pi.agent as a; a.Agent"], cwd=quelle, capture_output=True,
                               text=True, timeout=60, env={**os.environ, "PYTHONPATH": str(quelle)}, check=False)
        if probe.returncode:
            raise StartetNicht(f"Version {version} startet nicht ({(probe.stderr.strip().splitlines() or ['ohne Meldung'])[-1][:200]}), "
                               f"{vorher} läuft weiter")
        ersatz, alt = ziel / "print_tuner_pi.neu", ziel / "print_tuner_pi.alt"
        for ordner in (ersatz, alt):
            shutil.rmtree(ordner, ignore_errors=True)
        try:
            shutil.copytree(quelle / "print_tuner_pi", ersatz)
            os.sync()   # ab 1.27.0: erst auf der SD-Karte, dann tauschen; sonst sind die Dateien nach einem Stromausfall leer
            (ziel / "print_tuner_pi").rename(alt)
            ersatz.rename(ziel / "print_tuner_pi")
        except OSError:
            if alt.exists() and not (ziel / "print_tuner_pi").exists():
                alt.rename(ziel / "print_tuner_pi")
            raise
        finally:
            shutil.rmtree(ersatz, ignore_errors=True)
        shutil.rmtree(alt, ignore_errors=True)
        for name in ("requirements.txt", "CHANGELOG.json", "README.md", "LICENSE", "install.sh", "release_info.json"):
            if (quelle / name).exists():
                shutil.copy2(quelle / name, ziel / name)
        os.sync()
    fertig = f"Aktualisiert: {vorher} → {version}"
    if neu_starten:
        try:
            anfrage(moonraker + f"/machine/services/restart?service={HAUPTDIENST}", {}, timeout=30)
        except (HttpFehler, OSError) as e:   # ab 1.34.0 kein Fehlschlag: Die neue Fassung liegt da, der Hauptdienst startet sich selbst neu
            log.warning("Neustart über Moonraker nicht möglich (%s)", e)
            fertig += ". Das Plugin startet sich in den nächsten Minuten selbst neu"
    return fertig
