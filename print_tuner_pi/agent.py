"""Der laufende Dienst: Moonraker beobachten, Stand und Config an Print Tuner melden. Von selbst liest er nur; geschrieben, neu
gestartet und getestet wird nur, was jemand in Print Tuner bestätigt und auf dem Pi freigegeben hat.

- meldet sich bei Moonraker als „agent“ (server.connection.identify, Typ agent)
- bei jeder Änderung im Config-Ordner (notify_filelist_changed, root „config“) nach kurzer Ruhe die Config senden
- jede Minute Stand und Versionen melden; fordert Print Tuner die Config an, wird sie gesendet
- Input-Shaper-Messungen (SHAPER_CALIBRATE, TEST_RESONANCES): Klippers Konsolenzeilen (notify_gcode_response) und die
  CSV aus /tmp an Print Tuner (shaper.py)
- ab 1.35.0: Bilder und Konsolenzeilen von Shake&Tune, auch wenn der Test aus Mainsail kam (shaketune.py)
- Spoolman über Moonrakers [spoolman] (spoolman.py): Spulen, aktive Spule, Spule je Print Head – bei Änderung, sonst alle
  10 Minuten
- klippy.log (komprimiert, das Ende, mit dem Log vom Vortag) auf Anforderung und nach jedem Shutdown von Klipper
  (notify_klippy_shutdown); dazu das Ende von moonraker.log, das Kernel-Log (USB, CAN, Unterspannung) und den Zustand
  des Pi aus Moonraker (Drosselung, CPU-Temperatur)
- ab 1.32.0: in Print Tuner bestätigte Tests am Drucker (druckertest.py), nur mit der Freigabe auf dem Pi („schreiben an“)
- ab 1.20.0: Standbild der Kamera aus Moonrakers Webcam-Liste bei Druckende, Abbruch, Klipper-Fehler und auf Anfrage
  (kamera.py), nur wenn Print Tuner es für den Drucker eingeschaltet hat
- bricht Moonraker weg, wird mit wachsender Pause neu verbunden; ist nur Print Tuner kurz weg (Update, zu viele
  Anfragen), bleibt die Verbindung zu Moonraker stehen und das Plugin sendet Wartendes später nach (ab 1.24.0)
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import hashlib
import itertools
import json
import logging
import platform
import re
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import websockets

from . import VERSION, aktualisieren, dateien, druckertest, gcode, historie, kamera, klipper_neustart, live, mesh, messwerte, moonraker_eintrag, platinen, schreiben, schwingung, selbst_update, shaketune, shaper, sicherung, spoolman, umgebung, zugang
from .http import MAX_ANFRAGE, HttpFehler, anfrage

log = logging.getLogger("print-tuner-pi")
RUHE_S = 5          # nach einer Änderung so lange warten (Editor speichert oft mehrfach)
INTERVALL_S = 60
PLATINEN_S = 600   # Platinen ohne Änderung höchstens alle 10 Minuten mitschicken (Statistik)
LOG_MAX = 16 * 1024 * 1024   # so viel vom Ende des klippy.log (das Neueste zählt)
LOG_PFADE = ("/server/files/logs/klippy.log", "/server/files/klippy.log")   # neuer und älterer Pfad in Moonraker
ABBRUCH_S = 5      # nach einem Shutdown kurz warten, bis Klipper alles ins Log geschrieben hat
MESH_S = 20        # ab 1.17.0: während eines Drucks so oft nachsehen, ob der Startablauf (mit Mesh) vorbei ist
DRUCKENDE_S = 60   # ab 1.13.0: nach dem Ende eines Drucks warten (Endablauf, Abkühlen), dann klippy.log schicken
WARTEN_S = 45      # ab 1.14.0: lange Anfrage an Print Tuner (kommt sofort zurück, wenn Print Tuner etwas will)
LIVE_S = 2         # ab 1.14.0: Live-Log – so oft neue Zeilen holen, solange die Log-Ansicht offen ist
LIVE_PRUEFEN_S = 20   # ohne neue Zeilen spätestens so oft fragen, ob die Ansicht noch offen ist
LIVE_ANFANG = 16 * 1024   # beim Start des Live-Logs so viel vom Ende mitschicken (Zusammenhang)
LIVE_MAX = 256 * 1024     # je Sendung höchstens so viel (sonst das Neueste)
ENDE_BYTES = 512 * 1024   # ab 1.31.0: so viel vom Ende des Logs zeigt, warum ein Druck abbrach (Endablauf mit Fahrten, je Sekunde eine Zeile)
NEU_S = 10         # ab 1.24.0: erste Pause, wenn Print Tuner gerade nicht antwortet (danach verdoppelt, höchstens 5 Minuten)
ENDGUELTIG = (400, 404, 405, 409, 413, 415, 422)   # Antworten, bei denen dieselben Daten auch später nicht angenommen werden
SOFORT_RUHE_S = 1  # mehrere Ereignisse kurz hintereinander = ein Lebenszeichen
GRENZE_KLIPPY, GRENZE_MOONRAKER, GRENZE_KERNEL = 3 * 1024 * 1024, 300 * 1024, 300 * 1024   # zusammen unter 4 MB
_ROTIERT = re.compile(r"^klippy\.log\.\d{4}-\d{2}-\d{2}$")
KERNEL_BEFEHLE = (["journalctl", "-k", "--since", "-3 days", "--no-pager", "-o", "short-iso", "-n", "20000"],
                  ["dmesg", "--time-format", "iso"])


def kernel_log() -> bytes:
    """Kernel-Meldungen der letzten Tage (journalctl braucht die Gruppe adm/systemd-journal, sonst dmesg)."""
    for befehl in KERNEL_BEFEHLE:
        try:
            r = subprocess.run(befehl, capture_output=True, timeout=15, check=False)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if r.returncode == 0 and r.stdout.strip() and b"No journal files" not in r.stdout[:200]:
            return r.stdout
    return b""


def geraet(wurzel: Path = Path("/")) -> str:
    """Kennung dieses Geräts (ab 1.27.0): Damit merkt Print Tuner, wenn eine kopierte SD-Karte in zwei Geräten steckt. Nur ein
    Hash der Seriennummer, ohne eine der Netzwerkkarte; beides liegt nicht auf der Karte."""
    for muster in ("sys/firmware/devicetree/base/serial-number", "sys/class/net/e*/address", "sys/class/net/w*/address"):
        for p in sorted(wurzel.glob(muster)):
            try:
                nummer = p.read_text(encoding="ascii", errors="ignore").strip("\0 \n")
            except OSError:
                continue
            if nummer.strip("0:"):
                return hashlib.sha256(f"print-tuner-pi {nummer}".encode()).hexdigest()[:12]
    return ""


def bereich(url: str, ab: int, timeout: float = 15) -> tuple[bytes, int]:
    """Ab Byte ab (negativ = so viele vom Ende) per HTTP-Range. Moonraker liefert Dateien mit Range-Unterstützung
    (206 + Content-Range); kommt doch die ganze Datei (200), wird sie hier zugeschnitten. → (Bytes, Dateigröße)."""
    kopf = {"User-Agent": "print-tuner-pi", "Range": f"bytes={ab}-" if ab >= 0 else f"bytes={ab}"}
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=kopf), timeout=timeout) as r:
            inhalt = r.read(LOG_MAX)
            m = re.search(r"/(\d+)$", r.headers.get("Content-Range") or "")
            if r.status == 206 and m:
                return inhalt, int(m.group(1))
            return (inhalt[ab:] if ab >= 0 else inhalt[ab:]), len(inhalt)
    except urllib.error.HTTPError as e:
        if e.code == 416:   # nichts Neues (ab = Dateigröße) oder Datei kleiner geworden
            m = re.search(r"/(\d+)$", e.headers.get("Content-Range") or "")
            return b"", int(m.group(1)) if m else 0
        raise HttpFehler(403 if e.code == 401 else e.code, str(e.reason)) from None   # 401 von Moonraker: siehe Agent._mr


def _ab_zeile(inhalt: bytes, abgeschnitten: bool) -> str:
    text = inhalt.decode("utf-8", "replace")
    return text.split("\n", 1)[1] if abgeschnitten and "\n" in text else text


def log_packen(roh: bytes, grenze: int = MAX_ANFRAGE - 4096) -> str:
    """Ende des Logs gzip+base64; passt es nicht in eine Anfrage, wird weiter vom Anfang gekürzt."""
    stueck = roh[-LOG_MAX:]
    while True:
        b64 = base64.b64encode(gzip.compress(stueck, 6)).decode()
        if len(b64) <= grenze or len(stueck) < 64 * 1024:
            return b64
        stueck = stueck[len(stueck) // 2:]


class Agent:
    def __init__(self, moonraker: str = "http://127.0.0.1:7125", zugangsdaten: dict | None = None):
        self.mr = moonraker.rstrip("/")
        self.z = zugangsdaten or zugang.lesen()
        if not self.z:
            raise SystemExit("Nicht gekoppelt – zuerst „python -m print_tuner_pi koppeln …“")
        self._ids = itertools.count(1)
        self._aenderung = asyncio.Event()
        self.gesendet = 0  # für Tests
        self._platinen: tuple[str, float] = ("", 0.0)  # (Prüfsumme, Zeitpunkt) des zuletzt gesendeten Stands
        self._abbruch = asyncio.Event()
        self._druckende = asyncio.Event()
        self._mesh = mesh.Beobachter()      # ab 1.17.0: Mesh und Z-Korrektur je Druck
        self._kamera = kamera.Kamera(self.mr)   # ab 1.20.0: Standbild der Webcam aus Moonrakers Liste
        self._kamera_an = False               # schaltet Print Tuner in der Antwort auf /stand ein
        self._live_namen: list[str] = []  # Heizungen und Sensoren aus Klipper, alle 10 Minuten neu
        self._live_seit = 0.0
        self._historie_seit: float | None = None  # ab wann Print Tuner Druckaufträge haben will (aus /stand)
        self._historie_bekannt: list = []        # Kennungen der letzten geschickten Aufträge
        self._prozesse: dict = {}                # ab 1.38.0: (Auftrag, Start) → Prozess-Preset laut Druckdatei
        self._spoolman: tuple[str, float] = ("", 0.0)  # (Kennung, Zeitpunkt) des zuletzt gesendeten Spoolman-Stands
        self._shaper = shaper.Sammler()
        self._messwerte = messwerte.Messwerte()
        self._messungen: list[dict] = []   # fertige Input-Shaper-Messungen, die noch zu senden sind
        self._messung = asyncio.Event()
        self._shaketune = asyncio.Event()   # ab 1.35.0: Shake&Tune hat ein neues Bild, oder nachsehen, welche schon daliegen
        self._jetzt = asyncio.Event()       # ab 1.14.0: Lebenszeichen sofort (Ereignis oder Print Tuner will etwas)
        self._live_an = asyncio.Event()     # Log-Ansicht in Print Tuner offen
        self._log_pos: int | None = None    # Live-Log: bis hierher gesendet
        self._aktuell: str | None = None    # Plugin-Version, die Print Tuner mitbringt (für automatische Updates)
        self._update = selbst_update.SelbstUpdate()   # ab 1.34.0: zwei Wege, und der Grund, wenn keiner geht
        self._mesh_offen: dict | None = None   # Mesh des letzten Drucks, das Print Tuner noch nicht hat
        self._abgebrochen: tuple = ((), "")    # ab 1.31.0: (Druck, Klippers Meldung) des letzten abgebrochenen Drucks
        self._klippy_bereit: float | None = None     # ab 1.32.0: wann Klipper zuletzt bereit wurde (Moonraker meldet es)
        self._test: druckertest.Lauf | None = None   # ab 1.32.0: der Test, der gerade am Drucker läuft
        self._test_task: asyncio.Task | None = None
        # Eigene Threads: Der Not-Aus darf nicht warten, bis eine lange Anfrage oder ein Upload einen frei macht
        self._test_threads = ThreadPoolExecutor(2, thread_name_prefix="test")

    # ---------- Moonraker ----------

    def _mr(self, *a, **k):
        """Moonraker fragen. 401 heißt hier „Moonraker verlangt eine Anmeldung“, nicht „neu koppeln“ (das gilt nur für 401
        von Print Tuner und beendet das Plugin); deshalb kommt es als 403 weiter (ab 1.24.0)."""
        try:
            return anfrage(*a, **k)
        except HttpFehler as e:
            if e.status != 401:
                raise
            raise HttpFehler(403, "Moonraker verlangt eine Anmeldung. In moonraker.conf fehlt unter [authorization] "
                                  "trusted_clients der Eintrag 127.0.0.1") from None

    def mr_get(self, pfad: str, roh: bool = False):
        return self._mr(self.mr + pfad, timeout=15, roh=roh)

    def mr_ende(self, pfad: str, anzahl: int) -> bytes:
        return self._mr(self.mr + pfad, timeout=15, roh=True, ende=anzahl)

    def mr_post(self, pfad: str, daten: dict, timeout: float = 15):
        return self._mr(self.mr + pfad, daten, timeout=timeout)

    def mr_loeschen(self, pfad: str):
        return self._mr(self.mr + pfad, timeout=15, methode="DELETE")

    def info(self) -> dict:
        z = zugang.lesen() or self.z   # Freigaben frisch von der Platte: „schreiben an“ gilt ohne Neustart (ab 1.24.0)
        i = {"plugin_version": VERSION, "hostname": socket.gethostname(), "python": platform.python_version(),
             "schreiben_erlaubt": bool(z.get("schreiben")), "auto_update": bool(z.get("auto_update")),
             "geraet": geraet(), **self._update.info()}
        try:
            s = self.mr_get("/server/info")["result"]
            i.update(moonraker_version=s.get("moonraker_version"), klippy_state=s.get("klippy_state"))
            p = self.mr_get("/printer/info")["result"]
            i["klipper_version"] = p.get("software_version")
            if self._klippy_bereit is not None:   # ab 1.32.0: Print Tuner sieht damit auch einen schnellen RESTART in Mainsail
                i["klippy_alter_s"] = int(time.monotonic() - self._klippy_bereit)
            if p.get("state") not in (None, "ready"):   # ab 1.27.0: warum Klipper steht, in seinen Worten
                i["klippy_meldung"] = str(p.get("state_message") or "").strip()[:300]
        except Exception as e:  # Klipper aus o. ä. – trotzdem melden
            zu = isinstance(e, HttpFehler) and e.status == 403
            i.setdefault("klippy_state", f"nicht erreichbar ({'Moonraker verlangt eine Anmeldung' if zu else type(e).__name__})")
            if zu:
                log.warning("%s", e)
        try:  # ab 1.20.0: welche Kamera Moonraker kennt (nur der Name)
            k = self._kamera.finden(self.mr_get)
            i["kamera"] = k["name"] if k else ""
        except Exception:  # noqa: BLE001
            pass
        try:  # druckt er gerade? (verschwindet das Plugin mitten im Druck, zeigt Print Tuner das gelb)
            q = self.mr_get("/printer/objects/query?print_stats=state")["result"]["status"]
            i["druck_status"] = q.get("print_stats", {}).get("state")
        except Exception:  # noqa: BLE001 – ohne Klipper kein Druckstatus
            pass
        return i

    def config_lesen(self) -> tuple[dict[str, str], str]:
        liste = self.mr_get("/server/files/list?root=config")["result"]
        inhalt = dateien.sammeln(liste, lambda p: self.mr_get("/server/files/config/" + urllib.parse.quote(p), roh=True)
                                 .decode("utf-8", "replace"))
        return inhalt, "printer.cfg"

    # ---------- Print Tuner ----------

    def _server(self, pfad: str, daten: dict | None = None, **k) -> dict:
        """Print Tuner fragen. Bei einem Update ist die App einige Sekunden weg, und der Proxy davor antwortet selbst, ohne JSON (gemessen: 502,
        dann 421 oder 404). Das heißt „gleich noch einmal“ und nicht „gibt es nicht“ (ENDGUELTIG): Nach einem 404 wartete das Plugin bis
        1.32.0 fünf Minuten mit der Sofort-Verbindung oder warf weg, was es gerade senden wollte."""
        try:
            return anfrage(self.z["server"].rstrip("/") + "/api/pi/v1" + pfad, daten, token=self.z["token"], **k)
        except HttpFehler as e:
            if e.fremd and e.status in (404, 405, 421):
                raise HttpFehler(503, "Print Tuner ist gerade nicht da, vermutlich läuft ein Update") from None
            raise

    def pt(self, pfad: str, daten: dict, timeout: float = 30) -> dict:
        return self._server(pfad, daten, timeout=timeout)

    def pt_get(self, pfad: str, timeout: float = 30) -> dict:
        return self._server(pfad, timeout=timeout)

    def log_neu(self) -> tuple[str, bool]:
        """Neue Bytes von klippy.log seit dem letzten Aufruf (HTTP-Range über Moonraker). → (Text, neu begonnen)."""
        fehler: Exception | None = None
        for p in LOG_PFADE:
            try:
                if self._log_pos is None:
                    inhalt, gesamt = bereich(self.mr + p, -LIVE_ANFANG)
                    self._log_pos = gesamt
                    return _ab_zeile(inhalt, gesamt > len(inhalt)), False
                inhalt, gesamt = bereich(self.mr + p, self._log_pos)
                neu = gesamt < self._log_pos   # rotiert oder neu angelegt
                if neu:
                    inhalt, gesamt = bereich(self.mr + p, 0)
                self._log_pos = gesamt
                return inhalt[-LIVE_MAX:].decode("utf-8", "replace"), neu
            except HttpFehler as e:
                fehler = e
        raise fehler or RuntimeError("klippy.log nicht gefunden")

    def abbruch_grund(self, druck: dict) -> str:
        """Ab 1.31.0: woran ein abgebrochener Druck scheiterte (live.abbruch_grund), leer, wenn ihn jemand abbrach. Je Druck einmal nachgesehen."""
        kennung = (druck["datei"], druck["gesamt_s"])
        for versuch in range(2 if self._abgebrochen[0] != kennung else 0):
            if versuch:
                time.sleep(1)        # der Rest von CANCEL_PRINT läuft noch, erst danach schreibt Klipper die Zeile
            text = live.abbruch_grund(self.log_ende(), self.mr_get("/server/gcode_store?count=200")["result"]["gcode_store"])
            if text is not None:
                self._abgebrochen = (kennung, text)
                break
        return self._abgebrochen[1] if self._abgebrochen[0] == kennung else ""

    def log_ende(self) -> str:
        for p in LOG_PFADE:
            try:
                return bereich(self.mr + p, -ENDE_BYTES)[0].decode("utf-8", "replace")
            except HttpFehler:
                continue
        return ""

    def update_pruefen(self) -> bool:
        """Automatisches Update (ab 1.14.0), nur mit Freigabe auf dem Pi (aktualisieren an): Print Tuner bringt eine neuere Version
        mit. Wie es angestoßen wird und was dem Nutzer gesagt wird, steht in selbst_update.py. → True: gleich noch einmal melden."""
        return self._update.pruefen(self._aktuell, bool((zugang.lesen() or {}).get("auto_update")),
                                    lambda: self._druckt() or self._test_laeuft(), self.mr_get, self.mr_post)

    def _druckt(self) -> bool:
        return aktualisieren.druckt(self.mr_get)

    def config_senden(self, anlass: str) -> dict | None:
        inhalt, haupt = self.config_lesen()
        if not inhalt:
            log.warning("Keine printer.cfg im Config-Ordner gefunden")
            return None
        daten = {"dateien": inhalt, "haupt": haupt, "anlass": anlass, "geraet": geraet()}
        geladen = klipper_neustart.geladen(self.mr_get)   # ab 1.29.0: womit Klipper läuft, damit auffällt, wenn ein Neustart fehlt
        if geladen:
            daten["geladen"] = geladen
        try:
            r = self.pt("/config", daten)
        except HttpFehler as e:
            if not geladen or e.status not in (413, 422):
                raise
            del daten["geladen"]   # zu groß oder ungewohnt: die Config selbst soll trotzdem ankommen
            r = self.pt("/config", daten)
        self.gesendet += 1
        log.info("Config gesendet (%s): %s", anlass, "neuer Stand gespeichert" if r.get("gespeichert") else "unverändert")
        return r

    def config_schreiben(self) -> dict | None:
        """Bestätigte Config-Änderung holen, prüfen, sichern, schreiben und das Ergebnis melden (ab 1.12.0)."""
        try:
            auftrag = self._server("/config-auftrag")
        except HttpFehler as e:
            if e.status == 404:
                return None
            raise
        erlaubt = bool((zugang.lesen() or {}).get("schreiben"))   # Freigabe jedes Mal frisch von der Platte
        erg = schreiben.ausfuehren(self.mr, auftrag, schreiben.lesen_ueber(self.mr_get), erlaubt)
        erg["text"] = erg["text"][:600]
        self.pt(f"/config-auftrag/{int(auftrag['id'])}", erg)
        log.info("Config-Änderung %s: %s", "geschrieben" if erg["ok"] else "nicht geschrieben", erg["text"])
        sicherung.aufraeumen(self.mr_get, self.mr_loeschen, erg)   # ab 1.33.0, erst nach der Meldung: Das Ergebnis steht fest
        if erg["ok"]:
            self.config_senden("vorschlag")
        return erg

    def mainsail_eintragen(self) -> dict | None:
        """Ab 1.26.0: den in Print Tuner bestätigten Update-Eintrag in moonraker.conf setzen (moonraker_eintrag.py) und das
        Ergebnis melden. moonraker.conf selbst geht dabei nie an Print Tuner."""
        try:
            auftrag = self._server("/mainsail-auftrag")
        except HttpFehler as e:
            if e.status == 404:
                return None
            raise
        erlaubt = bool((zugang.lesen() or {}).get("schreiben"))   # Freigabe jedes Mal frisch von der Platte
        try:
            erg = moonraker_eintrag.ausfuehren(auftrag, self.mr_get, self.mr_post,
                                               lambda pfad, inhalt: schreiben.hochladen(self.mr, pfad, inhalt), erlaubt, self._druckt)
        except Exception as e:  # noqa: BLE001 – Print Tuner soll in jedem Fall ein Ergebnis bekommen
            log.exception("Update-Eintrag: unerwarteter Fehler")
            erg = moonraker_eintrag.unerwartet(e)
        erg["text"] = erg["text"][:600]
        self.pt(f"/mainsail-auftrag/{int(auftrag['id'])}", erg)
        log.info("Update-Eintrag in moonraker.conf: %s", erg["text"])
        sicherung.aufraeumen(self.mr_get, self.mr_loeschen, erg)
        return erg

    def klipper_starten(self) -> dict | None:
        """Ab 1.29.0: den in Print Tuner bestätigten Neustart von Klipper ausführen (klipper_neustart.py) und das Ergebnis
        melden. Danach gehen Config und klippy.log gleich an Print Tuner, damit dort der neue Stand steht."""
        try:
            auftrag = self._server("/klipper-auftrag")
        except HttpFehler as e:
            if e.status == 404:
                return None
            raise
        erlaubt = bool((zugang.lesen() or {}).get("schreiben"))   # Freigabe jedes Mal frisch von der Platte
        lesen = schreiben.lesen_ueber(self.mr_get)
        try:
            erg = klipper_neustart.ausfuehren(auftrag, self.mr_get, self.mr_post,
                                              lambda a: schreiben.ausfuehren(self.mr, a, lesen, erlaubt), lesen, erlaubt, self._druckt)
        except Exception as e:  # noqa: BLE001 – Print Tuner soll in jedem Fall ein Ergebnis bekommen
            log.exception("Neustart von Klipper: unerwarteter Fehler")
            erg = klipper_neustart.unerwartet(e)
        erg["text"] = erg["text"][:600]
        self.pt(f"/klipper-auftrag/{int(auftrag['id'])}", erg)
        log.info("Neustart von Klipper: %s", erg["text"])
        sicherung.aufraeumen(self.mr_get, self.mr_loeschen, erg)
        if erg["methode"]:
            self._aenderung.set()
            self.log_senden("neustart")
        return erg

    def _test_laeuft(self) -> bool:
        return self._test_task is not None and not self._test_task.done()

    async def _testen(self) -> None:
        """Ab 1.32.0: den in Print Tuner bestätigten Test fahren (druckertest.py) und das Ergebnis melden. Läuft neben den Schleifen:
        Reißt die Verbindung zu Moonraker ab, geht der Test weiter, und sein Ergebnis kommt an, sobald Print Tuner antwortet."""
        try:
            try:
                auftrag = await asyncio.to_thread(self.pt_get, "/test-auftrag")
            except HttpFehler as e:
                if e.status == 404:   # zurückgezogen oder verfallen
                    return
                raise
            erlaubt = bool((zugang.lesen() or {}).get("schreiben"))   # Freigabe jedes Mal frisch von der Platte
            adresse = f"/test-auftrag/{int(auftrag['id'])}"
            lauf = self._test = druckertest.Lauf(
                auftrag, self.mr_get, self.mr_post,
                lambda gcode, grenze: self._mr(self.mr + "/printer/gcode/script", {"script": gcode}, timeout=grenze + 30),
                lambda stand: self.pt(adresse + "/live", stand, timeout=5), erlaubt, self._druckt,
                mitlesen=lambda chip, hz: schwingung.Mitleser(self.mr, chip, hz))
            log.info("Test %s %s beginnt", auftrag.get("test"), auftrag.get("ziel") or "")
            try:
                erg = await asyncio.get_running_loop().run_in_executor(self._test_threads, lauf.ausfuehren)
            except Exception as e:  # noqa: BLE001 – Print Tuner soll in jedem Fall ein Ergebnis bekommen
                log.exception("Test am Drucker: unerwarteter Fehler")
                erg = druckertest.unerwartet(e)
            log.info("Test %s: %s", auftrag.get("test"), erg["text"])
            await self._nachsenden("Ergebnis des Tests", self.pt, adresse, erg)
        except (HttpFehler, OSError, KeyError, TypeError, ValueError) as e:
            log.warning("Test am Drucker: %s", e)
        finally:
            self._test = None
            self._jetzt.set()   # gleich neu melden, dabei holt das Plugin auch nach, was solange warten musste

    def log_lesen(self) -> bytes:
        fehler: Exception | None = None
        for p in LOG_PFADE:
            try:
                aktuell = self.mr_get(p, roh=True)
                break
            except HttpFehler as e:
                fehler = e
        else:
            raise fehler or RuntimeError("klippy.log nicht gefunden")
        # Klipper rotiert täglich (klippy.log.JJJJ-MM-TT): das jüngste ältere Log davor hängen
        try:
            namen = sorted(f["path"] for f in self.mr_get("/server/files/list?root=logs")["result"] if _ROTIERT.match(f.get("path", "")))
            if namen and len(aktuell) < LOG_MAX:
                return self.mr_get("/server/files/logs/" + urllib.parse.quote(namen[-1]), roh=True)[-(LOG_MAX - len(aktuell)):] + aktuell
        except Exception as e:  # noqa: BLE001 – ohne älteres Log weiter
            log.debug("Ältere klippy.log nicht lesbar: %s", e)
        return aktuell

    def weitere_lesen(self) -> dict:
        """moonraker.log, Kernel-Log und Zustand des Pi – jedes einzeln optional."""
        daten: dict = {}
        try:
            daten["moonraker_gz"] = log_packen(self.mr_get("/server/files/logs/moonraker.log", roh=True), GRENZE_MOONRAKER)
        except Exception as e:  # noqa: BLE001
            log.debug("moonraker.log nicht lesbar: %s", e)
        k = kernel_log()
        if k:
            daten["kernel_gz"] = log_packen(k, GRENZE_KERNEL)
        try:
            p = self.mr_get("/machine/proc_stats")["result"]
            daten["system"] = {"throttled_state": p.get("throttled_state") or {}, "cpu_temp": p.get("cpu_temp")}
        except Exception as e:  # noqa: BLE001
            log.debug("proc_stats nicht lesbar: %s", e)
        return daten

    def gcode_senden(self, auftrag: dict) -> dict | None:
        """Ab 1.16.0: Dateiliste oder eine Datei an Print Tuner (nur lesen über Moonraker)."""
        name = str((auftrag or {}).get("datei") or "")
        try:
            dateien = gcode.liste(self.mr_get)
            r = self.pt("/gcode-liste", {"dateien": dateien})
            if not name:
                return r
            f = next((x for x in dateien if x["name"] == name), None)
            if not f:
                log.warning("G-Code %s nicht mehr auf dem Drucker", name)
                return None
            laden = lambda pfad, roh=False: anfrage(self.mr + pfad, timeout=180, roh=roh)   # noqa: E731 – große Dateien
            daten = {**gcode.packen(laden, name, f["groesse"]), "geaendert": f["geaendert"]}
            r = self._server("/gcode", daten, timeout=300, grenze=gcode.MAX_GEPACKT + 64 * 1024)
            log.info("G-Code %s zur Analyse gesendet", name)
            return r
        except (ValueError, HttpFehler, OSError) as e:
            log.warning("G-Code nicht gesendet: %s", e)
            return None

    def log_senden(self, anlass: str) -> dict | None:
        try:
            roh = self.log_lesen()
        except Exception as e:  # noqa: BLE001
            log.warning("klippy.log nicht lesbar: %s", e)
            return None
        r = self.pt(f"/klippy-log?anlass={urllib.parse.quote(anlass)}", {"gz": log_packen(roh, GRENZE_KLIPPY), **self.weitere_lesen()})
        log.info("klippy.log gesendet (%s, %d kB)", anlass, len(roh) // 1024)
        return r

    def kamera_senden(self, anlass: str, job: dict | None = None) -> dict | None:
        """Ab 1.20.0: ein Standbild an Print Tuner (druckende, abbruch, fehler, angefordert); Fehler nur ins Log."""
        if not self._kamera_an:
            return None
        try:
            daten = self._kamera.bild(self.mr_get, anlass, job)
            if not daten:
                return None
            r = self.pt("/kamera", daten)
            log.info("Kamerabild gesendet (%s, %d kB)", anlass, len(daten["daten"]) * 3 // 4 // 1024)
            return r
        except HttpFehler as e:
            if e.status == 401:
                raise
            log.warning("Kamerabild nicht gesendet (%s)", e)
        except (OSError, ValueError) as e:
            log.warning("Kamerabild nicht geholt (%s)", e)
        return None

    def mesh_senden(self) -> dict | None:
        """Ab 1.17.0: Mesh, Z-Verschiebung am Anfang und Ende und aktiver Print Head des gerade beendeten Drucks."""
        st = self._mesh_offen = self._mesh.ende(self.mr_get) or self._mesh_offen
        if not st:
            return None
        r = self.pt("/mesh", st)
        self._mesh_offen = None
        log.info("Mesh des Drucks gesendet (%s)", "mit Mesh" if st.get("matrix") else "ohne Mesh")
        return r

    def messungen_senden(self) -> int:
        """Wartende Input-Shaper-Messungen senden; schlägt eine fehl, bleibt sie für den nächsten Versuch."""
        n = 0
        while self._messungen:
            m = self._messungen[0]
            if "achse" not in m:
                m = self._messungen[0] = shaper.vorbereiten(m, self.mr_get)
            try:
                self.pt("/input-shaper", m)
            except HttpFehler as e:
                if e.status not in (400, 404, 413, 422):   # Server ohne Endpunkt oder Daten abgelehnt: verwerfen
                    raise
                log.warning("Print Tuner nimmt die Input-Shaper-Messung nicht an (%s)", e)
            self._messungen.pop(0)
            n += 1
            log.info("Input-Shaper-Messung gesendet (%s, Achse %s%s)", m["art"], m.get("achse"),
                     "" if m.get("csv_gz") else ", ohne CSV")
        return n

    def shaketune_senden(self) -> int:
        """Ab 1.35.0: Bilder von Shake&Tune, die Print Tuner noch nicht hat, mit den Zahlen von der Konsole."""
        n = shaketune.senden(self.mr_get, self.pt)
        if n:
            log.info("Shake&Tune: %d Bild%s gesendet", n, "" if n == 1 else "er")
        return n

    def stand_melden(self) -> dict:
        daten: dict = {"info": self.info()}
        try:  # Live-Stand für die Übersicht; Objektliste nur neu holen, wenn sie fehlt (z. B. nach Klipper-Neustart leer)
            if not self._live_namen or time.monotonic() - self._live_seit > 600:
                self._live_namen, self._live_seit = live.objekte(self.mr_get), time.monotonic()
            daten["live"] = live.lesen(self.mr_get, self._live_namen)
        except Exception as e:  # noqa: BLE001
            self._live_namen = []
            log.debug("Live-Stand nicht lesbar: %s", e)
        if (druck := daten.get("live", {}).get("druck") or {}).get("status") == "cancelled":
            try:
                if text := self.abbruch_grund(druck):
                    druck["meldung"] = text
            except Exception as e:  # noqa: BLE001 – ohne Log oder Konsole bleibt es bei „abgebrochen“
                log.debug("Grund des Abbruchs nicht lesbar: %s", e)
        try:
            p = platinen.lesen(self.mr_get, self.mr_post)
            p["umgebung"] = umgebung.lesen(self.mr_get)
            ohne_statistik = json.dumps([{k: v for k, v in m.items() if k != "statistik"} for m in p["mcus"]]
                                        + [p["usb"], p["seriell"], p["umgebung"]], sort_keys=True)
            if ohne_statistik != self._platinen[0] or time.monotonic() - self._platinen[1] > PLATINEN_S:
                daten["platinen"] = p
        except Exception as e:  # noqa: BLE001 – Klipper gerade nicht bereit: Platinen beim nächsten Mal
            log.debug("Platinen nicht lesbar: %s", e)
        try:
            sp = spoolman.lesen(self.mr_get, self.mr_post)
            if sp is not None:   # Gewichte ändern sich beim Drucken laufend: sofort nur bei neuer Zuordnung, sonst alle 10 Minuten
                kennung = json.dumps([sp["verbunden"], sp["aktiv"], sp["werkzeuge"], sorted(x["id"] for x in sp["spulen"])], sort_keys=True)
                if kennung != self._spoolman[0] or time.monotonic() - self._spoolman[1] > PLATINEN_S:
                    daten["spoolman"] = sp
        except Exception as e:  # noqa: BLE001
            log.debug("Spoolman nicht lesbar: %s", e)
        try:
            if (g := self._messwerte.lesen(self.mr_get)) is not None:   # ab 1.37.0: gemessen, aber noch nicht gespeichert (SAVE_CONFIG)
                daten["gemessen"] = g
        except Exception as e:  # noqa: BLE001 – Klipper gerade nicht bereit
            log.debug("Offene Messwerte nicht lesbar: %s", e)
        if self._historie_seit is not None:   # Print Tuner will Aufträge ab diesem Start (Antwort aufs letzte Lebenszeichen)
            try:
                daten["historie"] = historie.lesen(self.mr_get, self._historie_seit, self._historie_bekannt, self.mr_ende, self._prozesse)
            except Exception as e:  # noqa: BLE001 – ohne [history] in Moonraker: nichts schicken
                log.debug("Druckhistorie nicht lesbar: %s", e)
        r = self.pt("/stand", daten)
        seit = r.get("historie_seit")
        self._historie_seit = float(seit) if isinstance(seit, (int, float)) else None
        if daten.get("historie"):   # angekommen: die letzten Aufträge nicht bei jedem Lebenszeichen noch einmal schicken
            self._historie_bekannt = (self._historie_bekannt + [historie.kennung(j) for j in daten["historie"]])[-50:]
        if "platinen" in daten:
            self._platinen = (ohne_statistik, time.monotonic())
        if "spoolman" in daten:
            self._spoolman = (kennung, time.monotonic())
        return r

    # ---------- Schleifen ----------

    async def _moonraker(self):
        url = self.mr.replace("http", "ws", 1) + "/websocket"
        async with websockets.connect(url, max_size=8 * 1024 * 1024) as ws:
            await ws.send(json.dumps({"jsonrpc": "2.0", "method": "server.connection.identify", "id": next(self._ids),
                                      "params": {"client_name": "print-tuner", "version": VERSION, "type": "agent",
                                                 "url": self.z["server"]}}))
            await self._druckstatus_abonnieren(ws)
            log.info("Bei Moonraker als Agent angemeldet")
            self._update.weg_neu()
            self._shaketune.set()     # was gemessen wurde, während das Plugin aus war (nach dem ersten Update auf 1.35.0: alles, was daliegt)
            async for nachricht in ws:
                try:
                    m = json.loads(nachricht)
                except ValueError:
                    continue
                if m.get("method") == "notify_filelist_changed":
                    item = (m.get("params") or [{}])[0].get("item", {})
                    if item.get("root") == "config":
                        self._aenderung.set()
                        if shaketune.ist_bild(item.get("path")):
                            self._shaketune.set()
                elif m.get("method") == "notify_klippy_ready":
                    self._klippy_bereit = time.monotonic()
                    self._aenderung.set()  # nach Neustart von Klipper (z. B. SAVE_CONFIG) neu einlesen
                    self._jetzt.set()
                    await self._druckstatus_abonnieren(ws)   # Abos enden mit Klipper
                elif m.get("method") == "notify_status_update":
                    if ((m.get("params") or [{}])[0] or {}).get("print_stats", {}).get("state"):
                        self._jetzt.set()  # ab 1.24.0: Pause und Fortsetzen sofort
                elif m.get("method") == "notify_klippy_disconnected":
                    self._jetzt.set()      # ab 1.14.0: Klipper weg – sofort melden
                elif m.get("method") == "notify_timelapse_event":
                    if self._test:
                        self._test.ereignis(m.get("params"))
                elif m.get("method") == "notify_gcode_response":
                    if self._test:   # ab 1.32.0: was Klipper zu dem Test sagt, den Print Tuner gestartet hat
                        self._test.zeilen(m.get("params"))
                    if shaketune.fertig(m.get("params")):   # ab 1.35.0: gilt auch, wenn der Ordner der Ergebnisse ein Link ist
                        self._shaketune.set()
                    if messwerte.angekuendigt(m.get("params")):   # ab 1.37.0: PID, Z-Offset … sofort melden
                        self._jetzt.set()
                    fertig = self._shaper.zeilen(m.get("params"))
                    if fertig:
                        self._messungen = (self._messungen + fertig)[-shaper.MAX_WARTEND:]
                        self._messung.set()
                elif m.get("method") == "notify_active_spool_set":
                    self._spoolman = ("", 0.0)   # neue aktive Spule beim nächsten Lebenszeichen mitschicken
                elif m.get("method") == "notify_history_changed":
                    # ab 1.13.0: Druck zu Ende (fertig, abgebrochen, Fehler) → Log für den Druckablauf in Print Tuner
                    p0 = (m.get("params") or [{}])[0] or {}
                    aktion = p0.get("action")
                    if aktion == "finished":
                        self._druckende.set()
                        # ab 1.20.0: gleich ein Standbild (completed = fertig, sonst abgebrochen/Fehler)
                        job = p0.get("job") if isinstance(p0.get("job"), dict) else {}
                        asyncio.ensure_future(asyncio.to_thread(
                            self.kamera_senden, "druckende" if job.get("status") == "completed" else "abbruch", job))
                    if aktion in ("added", "finished"):
                        self._jetzt.set()  # ab 1.14.0: Druckbeginn und -ende sofort
                elif m.get("method") == "notify_klippy_shutdown":
                    self._abbruch.set()   # Log mit dem Grund des Abbruchs schicken
                    asyncio.ensure_future(asyncio.to_thread(self.kamera_senden, "fehler"))   # ab 1.20.0
                    self._jetzt.set()
                elif m.get("error") and m.get("id") == 1:
                    raise RuntimeError(f"Moonraker lehnt die Anmeldung ab: {m['error'].get('message')}")

    async def _druckstatus_abonnieren(self, ws):
        """Ab 1.24.0: nur der Druckzustand (printing, paused …); Moonraker meldet ihn einzeln, wenn er wechselt."""
        await ws.send(json.dumps({"jsonrpc": "2.0", "method": "printer.objects.subscribe", "id": next(self._ids),
                                  "params": {"objects": {"print_stats": ["state"]}}}))

    async def _nachsenden(self, was: str, fn, *args):
        """Ab 1.24.0: senden, bis es klappt. Kurze Aussetzer (429, 5xx, Netz weg) warten mit wachsender Pause; lehnt Print
        Tuner die Daten ab, ist Schluss damit; ein ungültiger Zugang (401) beendet die Schleifen wie bisher."""
        pause = NEU_S
        while True:
            try:
                return await asyncio.to_thread(fn, *args)
            except HttpFehler as e:
                if e.status == 401:
                    raise
                if e.status in ENDGUELTIG:
                    log.warning("%s nicht angenommen (%s)", was, e)
                    return None
                grund = e
            except OSError as e:
                grund = e
            log.warning("%s nicht gesendet (%s), neuer Versuch in %d s", was, grund, pause)
            await asyncio.sleep(pause)
            pause = min(pause * 2, 300)

    async def _einmal(self, was: str, fn, *args):
        """Ab 1.24.0: Bitte von Print Tuner erfüllen; klappt es nicht, fragt Print Tuner beim nächsten Lebenszeichen wieder."""
        try:
            return await asyncio.to_thread(fn, *args)
        except HttpFehler as e:
            if e.status == 401:
                raise
            log.warning("%s: %s", was, e)
        except OSError as e:
            log.warning("%s: %s", was, e)
        return None

    async def _aenderungen(self):
        while True:
            await self._aenderung.wait()
            await asyncio.sleep(RUHE_S)
            self._aenderung.clear()
            await self._nachsenden("Config", self.config_senden, "aenderung")

    async def _abbrueche(self):
        while True:
            await self._abbruch.wait()
            await asyncio.sleep(ABBRUCH_S)
            self._abbruch.clear()
            await self._nachsenden("klippy.log", self.log_senden, "abbruch")

    async def _drucke(self):
        while True:
            await self._druckende.wait()
            await asyncio.sleep(DRUCKENDE_S)
            self._druckende.clear()
            await self._nachsenden("Mesh des Drucks", self.mesh_senden)
            await self._nachsenden("klippy.log nach dem Druck", self.log_senden, "druckende")

    async def _mesh_schauen(self):
        """Ab 1.17.0: während eines Drucks das Mesh nach dem Startablauf merken (nur lesen)."""
        while True:
            try:
                await asyncio.to_thread(self._mesh.schauen, self.mr_get)
            except Exception as e:  # noqa: BLE001 – Klipper aus o. ä.
                log.debug("Mesh nicht gelesen: %s", e)
            await asyncio.sleep(MESH_S)

    async def _shaper_senden(self):
        while True:
            try:
                await asyncio.wait_for(self._messung.wait(), INTERVALL_S)
            except asyncio.TimeoutError:
                pass
            self._messung.clear()
            if self._messungen:
                try:
                    await asyncio.to_thread(self.messungen_senden)
                except HttpFehler as e:
                    if e.status == 401:
                        raise
                    log.warning("Input-Shaper-Messung nicht gesendet (%s) – neuer Versuch in einer Minute", e)
                except OSError as e:
                    log.warning("Input-Shaper-Messung nicht gesendet (%s) – neuer Versuch in einer Minute", e)

    async def _shaketune_schauen(self):
        while True:
            await self._shaketune.wait()
            await asyncio.sleep(RUHE_S)       # erst kommt das Bild, dann die letzte Zeile der Konsole
            self._shaketune.clear()
            await self._nachsenden("Ergebnis von Shake&Tune", self.shaketune_senden)

    async def _melden(self):
        pause = NEU_S
        while True:
            self._jetzt.clear()
            r = await self._einmal("Lebenszeichen nicht gesendet", self.stand_melden)
            if r is None:   # Print Tuner antwortet gerade nicht: warten, aber mit Moonraker verbunden bleiben
                try:
                    await asyncio.wait_for(self._jetzt.wait(), pause)
                    await asyncio.sleep(NEU_S)
                except asyncio.TimeoutError:
                    pass
                pause = min(pause * 2, 300)
                continue
            pause = NEU_S
            if r.get("log_live"):
                self._live_an.set()
            self._kamera_an = bool(r.get("kamera"))
            if r.get("kamera_anfordern"):
                await asyncio.to_thread(self.kamera_senden, "angefordert")
            if r.get("config_anfordern"):
                await self._einmal("Config nicht gesendet", self.config_senden, "angefordert")
            if r.get("log_anfordern"):
                await self._einmal("klippy.log nicht gesendet", self.log_senden, "angefordert")
            if not self._test_laeuft():   # sonst nach dem Test: Der holt am Ende ein neues Lebenszeichen und damit alles nach
                if r.get("config_schreiben"):
                    await self._einmal("Config-Änderung", self.config_schreiben)
                if r.get("mainsail_auftrag"):   # ab 1.26.0
                    await self._einmal("Update-Eintrag", self.mainsail_eintragen)
                    self._jetzt.set()   # gleich neu melden: Print Tuner sieht dann, was Moonraker jetzt kennt
                if r.get("klipper_auftrag"):   # ab 1.29.0
                    await self._einmal("Neustart von Klipper", self.klipper_starten)
                    self._jetzt.set()   # gleich neu melden: Print Tuner sieht dann, ob Klipper läuft
                if r.get("test_auftrag"):   # ab 1.32.0
                    self._test_task = asyncio.ensure_future(self._testen())
            if isinstance(r.get("gcode"), dict):
                await asyncio.to_thread(self.gcode_senden, r["gcode"])
            self._aktuell = r.get("plugin_aktuell")
            if await asyncio.to_thread(self.update_pruefen):
                self._jetzt.set()
            try:   # ab 1.14.0: früher, wenn etwas passiert (Ereignis von Moonraker oder Print Tuner will etwas)
                await asyncio.wait_for(self._jetzt.wait(), int(r.get("intervall_s") or INTERVALL_S))
                await asyncio.sleep(SOFORT_RUHE_S)
            except asyncio.TimeoutError:
                pass

    async def _warten(self):
        """Lange Anfrage an Print Tuner (ab 1.14.0): kommt zurück, sobald Print Tuner etwas will."""
        weg = False
        while True:
            try:
                r = await asyncio.to_thread(self.pt_get, f"/warten?s={WARTEN_S}", WARTEN_S + 15)
            except HttpFehler as e:
                if e.status == 401:
                    raise
                weg = e.status not in (404, 405)
                await asyncio.sleep(10 if weg else 300)   # 404/405: älterer Server ohne /warten
                continue
            except OSError:
                weg = True
                await asyncio.sleep(10)
                continue
            if weg:   # Print Tuner ist wieder da: gleich melden, nicht erst nach der langen Pause
                weg = False
                self._jetzt.set()
            if r.get("log_live"):
                self._live_an.set()
            if r.get("test_halt") and self._test:   # ab 1.32.0: Not-Aus, ohne auf das nächste Lebenszeichen zu warten
                self._test_threads.submit(self._test.halten, int(r["test_halt"]))
            if r.get("etwas"):
                self._jetzt.set()

    async def _live_log(self):
        """Solange in Print Tuner die Log-Ansicht offen ist: alle LIVE_S Sekunden die neuen Zeilen von klippy.log."""
        while True:
            await self._live_an.wait()
            self._log_pos = None
            still = 0.0
            while True:
                try:
                    text, neu = await asyncio.to_thread(self.log_neu)
                    if text or still >= LIVE_PRUEFEN_S:
                        r = await asyncio.to_thread(self.pt, "/klippy-log/live", {"text": text, "neu_begonnen": neu})
                        still = 0.0
                        if not r.get("live"):
                            break
                    else:
                        still += LIVE_S
                except HttpFehler as e:
                    if e.status == 401:
                        raise
                    log.warning("Live-Log: %s", e)
                    break
                except OSError as e:
                    log.warning("Live-Log: %s", e)
                    break
                await asyncio.sleep(LIVE_S)
            self._live_an.clear()

    async def _schleifen(self):
        """Die Schleifen zusammen; endet eine mit Fehler, werden die anderen beendet (keine doppelten Verbindungen)."""
        tasks = [asyncio.ensure_future(c) for c in (self._moonraker(), self._aenderungen(), self._melden(), self._abbrueche(),
                                                         self._shaper_senden(), self._drucke(), self._warten(), self._live_log(),
                                                         self._mesh_schauen(), self._shaketune_schauen())]
        try:
            fertig, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for t in fertig:
                t.result()  # Fehler weiterreichen
            raise RuntimeError("Verbindung zu Moonraker beendet")
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def laufen(self):
        pause = 5
        while True:
            beginn = time.monotonic()
            try:
                try:
                    await asyncio.to_thread(self.config_senden, "start")
                except HttpFehler as e:
                    if e.status == 401:
                        raise
                    # ab 1.24.0: Eine abgelehnte Config hält das Plugin nicht mehr auf, es meldet sich trotzdem
                    log.warning("Config beim Start nicht gesendet (%s)", e)
                    if e.status not in ENDGUELTIG:
                        self._aenderung.set()
                except OSError as e:
                    log.warning("Config beim Start nicht gesendet (%s)", e)
                    self._aenderung.set()
                await self._schleifen()
            except HttpFehler as e:
                if e.status == 401:
                    neu = zugang.lesen()  # neu gekoppelt (z. B. „Plugin aktualisieren“)? dann gleich mit dem neuen Zugang
                    if neu and neu.get("token") != self.z.get("token"):
                        log.info("Neuer Zugang gefunden – verbinde neu")
                        self.z, pause = neu, 1
                        await asyncio.sleep(1)
                        continue
                    log.error("Print Tuner kennt dieses Plugin nicht mehr – neu koppeln. Warte 10 Minuten.")
                    pause = 600
                else:
                    log.warning("Print Tuner: %s", e)
            except (OSError, websockets.WebSocketException, RuntimeError) as e:
                log.warning("Verbindung unterbrochen: %s", e)
            if time.monotonic() - beginn > 120 and pause != 600:
                pause = 5   # lief eine Weile: gleich wieder verbinden
            await asyncio.sleep(pause)
            pause = min(pause * 2, 300)
