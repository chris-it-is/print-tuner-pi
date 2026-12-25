"""Selbst-Update anstoßen, einen ausgebliebenen Neustart nachholen und sagen, woran es hängt (ab 1.34.0).

Print Tuner nennt im Lebenszeichen die Plugin-Version, die es mitbringt. Ist sie neuer und sind Updates auf dem Pi freigegeben
(`aktualisieren an`), gibt es zwei Wege. Beide gehen über Moonraker, weil der laufende Dienst seine Dateien nicht ändern darf:

1. dienst: der eigene Update-Dienst (aktualisieren.py). Moonraker startet aber nur Dienste, die systemd schon geladen hatte, als
   Moonraker gestartet ist (moonraker/components/machine.py, ListUnits). Einen Dienst, den nichts einschaltet und kein anderer
   nennt, lädt systemd nicht. Bis 1.33.0 nannte ihn nichts, deshalb kam auf einem echten Pi nie ein Update zustande, und das
   stand nur im Journal. Ab 1.34.0 nennt ihn der Hauptdienst (install.sh, Before=).
2. moonraker: Moonrakers Update Manager mit dem Eintrag in moonraker.conf, über den auch Mainsail aktualisiert. Nur wenn Moonraker
   ihn so geladen hat, wie die Vorlage ihn vorsieht (ohne persistent_files löscht er die Python-Umgebung des Plugins), und nur,
   wenn auf GitHub genau die Version liegt, die Print Tuner mitbringt. Immer mit name=: Ohne ihn aktualisiert Moonraker ALLES,
   auch Klipper und das System.

Nie während eines Drucks oder Tests, höchstens ein Versuch je Stunde. Geht es nicht, nennt das Lebenszeichen den Grund als Kürzel
(app/plugin_update.py macht daraus einen Satz mit dem nächsten Schritt); vorher wusste es nur das Journal auf dem Pi.
"""
from __future__ import annotations

import json
import logging
import os
import signal
import threading
import time
from pathlib import Path

from . import VERSION, aktualisieren, moonraker_eintrag
from .http import HttpFehler

log = logging.getLogger("print-tuner-pi")
NAME = moonraker_eintrag.NAME
STUNDE_S = 3600
BALD_S = 600             # Moonraker ist beschäftigt oder die Version liegt noch nicht auf GitHub: so bald noch einmal
WEG_S = 600              # so oft nachsehen, welchen Weg es gibt (und nach jeder neuen Verbindung zu Moonraker)
LAEUFT_S = 20 * 60       # so lange darf ein Versuch dauern: Python-Pakete auf einem langsamen Pi
NEUSTART_NACH_S = 180    # so lange liegt eine andere Version da, bevor sich das Plugin neu startet (Moonraker lädt nach dem Entpacken noch Python-Pakete)
WEGE = ("dienst", "moonraker")
UNLESBAR = (OSError, KeyError, TypeError, ValueError, AttributeError, moonraker_eintrag.Abgelehnt)


def dienste(mr_get) -> list[str]:
    return mr_get("/machine/system_info")["result"]["system_info"].get("available_services") or []


def _version(v) -> str:
    return str(v or "").lstrip("v")


class SelbstUpdate:
    def __init__(self, ziel: Path = aktualisieren.ZIEL):
        self.ziel = ziel
        self.weg = ""       # dienst | moonraker, sonst woran es fehlt: kein_weg | eintrag | ungueltig ("" = noch nicht nachgesehen)
        self.grund = ""     # "" | druck | laeuft | beschaeftigt | spiegel | moonraker | neustart | gescheitert
        self.detail = ""    # spiegel: Version auf GitHub, neustart: Version auf der Platte, gescheitert: Art des Fehlers
        self._angeboten: str | None = None
        self._weg_um = self._ab = float("-inf")
        self._seit = 0.0                      # Beginn des laufenden Versuchs
        self._ergebnis_vorher: dict | None = None
        self._anders_seit: float | None = None
        self._moonraker_zeigt = ""            # Version, die Moonraker für die installierte hält
        self._angeglichen = False

    def info(self) -> dict[str, str]:
        """Fürs Lebenszeichen, nur was gesetzt ist."""
        return {k: v for k, v in (("update_weg", self.weg), ("update", self.grund), ("update_detail", self.detail)) if v}

    def weg_neu(self) -> None:
        """Moonraker ist neu verbunden: Er kennt jetzt vielleicht andere Dienste oder einen anderen Eintrag."""
        self._weg_um = float("-inf")

    def pruefen(self, angeboten: str | None, freigegeben: bool, beschaeftigt, mr_get, mr_post) -> bool:
        """Nach jedem Lebenszeichen. mr_post(pfad, daten, timeout). → True: Der Stand ist ein anderer, gleich noch einmal melden."""
        vorher = self.info()
        if not self._neustart_nachholen(beschaeftigt, mr_get):
            if freigegeben:
                self._weg_ansehen(mr_get)
                self._angleichen(beschaeftigt, mr_post)
            else:
                self.weg = ""
            self._aktualisieren(angeboten, freigegeben, beschaeftigt, mr_get, mr_post)
        return self.info() != vorher

    def _setze(self, grund: str, detail: str = "") -> None:
        self.grund, self.detail = grund, detail

    # ---------- Neustart nachholen ----------

    def _neustart_nachholen(self, beschaeftigt, mr_get) -> bool:
        """Im Ordner liegt eine andere Version, als gerade läuft: Der Neustart nach dem Update kam nicht zustande (Moonraker kennt
        den Dienst nicht, war gerade weg). Bis 1.33.0 blieb das Plugin dann bis zum nächsten Einschalten auf der alten Version
        stehen, und jeder weitere Versuch hieß „Schon aktuell“."""
        da = aktualisieren.auf_platte(self.ziel)
        if not da or da == VERSION:
            if self.grund == "neustart":
                self._setze("")
            self._anders_seit = None
            return False
        t = time.monotonic()
        if self._anders_seit is None:
            self._anders_seit = t
        self._setze("neustart", da)
        # ohne systemd startete niemand das Plugin wieder
        if (t - self._anders_seit >= NEUSTART_NACH_S and os.environ.get("INVOCATION_ID") and not beschaeftigt()
                and not aktualisieren.moonraker_aktualisiert(mr_get)):
            log.info("Version %s liegt schon auf dem Pi, starte neu", da)
            os.kill(os.getpid(), signal.SIGTERM)   # der Dienst hat Restart=always
        return True

    # ---------- Welcher Weg? ----------

    def _weg_ansehen(self, mr_get) -> None:
        if time.monotonic() - self._weg_um < WEG_S:
            return
        self._weg_um = time.monotonic()
        try:
            if aktualisieren.DIENST in dienste(mr_get):
                self.weg = "dienst"
                self._eintrag(mr_get)   # nur für _angleichen
                return
            self.weg = self._eintrag_pruefen(mr_get)
        except (HttpFehler, *UNLESBAR) as e:
            log.debug("Update-Weg nicht feststellbar: %s", e)
            self._weg_um = float("-inf")   # Moonraker antwortet gerade nicht: beim nächsten Lebenszeichen wieder

    def _eintrag(self, mr_get) -> dict | None:
        """Was Moonrakers Update Manager über dieses Plugin weiß. None: Er kennt es nicht."""
        try:
            e = (mr_get("/machine/update/status")["result"].get("version_info") or {}).get(NAME)
        except HttpFehler as f:
            if f.status != 404:   # 404: Moonraker läuft ohne [update_manager]
                raise
            e = None
        self._moonraker_zeigt = _version(e.get("version")) if isinstance(e, dict) else ""
        return e if isinstance(e, dict) else None

    def _eintrag_pruefen(self, mr_get) -> str:
        e = self._eintrag(mr_get)
        if e is None:
            return "kein_weg"
        repo = moonraker_eintrag.eigener_spiegel(self.ziel)
        if e.get("is_valid") is False or not repo:
            return "ungueltig"
        return "moonraker" if moonraker_eintrag.geladen_passt(mr_get, repo, self.ziel) else "eintrag"

    def _angleichen(self, beschaeftigt, mr_post) -> None:
        """Nach einem Update über den eigenen Dienst hält Moonraker noch die alte Version für installiert, und Mainsail bietet sie
        weiter an. Einmal nachsehen lassen, dann stimmt es."""
        if self._angeglichen or self._moonraker_zeigt in ("", "?", VERSION) or beschaeftigt():
            return
        self._angeglichen = True
        try:
            mr_post(f"/machine/update/refresh?name={NAME}", {}, 60)
        except (HttpFehler, OSError) as e:
            log.debug("Moonraker hat nicht nachgesehen: %s", e)

    # ---------- Update ----------

    def _aktualisieren(self, angeboten: str | None, freigegeben: bool, beschaeftigt, mr_get, mr_post) -> None:
        if not freigegeben or not aktualisieren.neuer(angeboten, VERSION):
            self._setze("")
            return
        if angeboten != self._angeboten:   # eine neue Version: gleich versuchen, auch wenn der letzte Versuch an einer älteren hing
            self._angeboten, self._ab = angeboten, float("-inf")
        if self.grund == "laeuft":
            self._nachsehen()
            return
        if time.monotonic() < self._ab:
            return
        if beschaeftigt():   # ab 1.24.0: erst nach dem Druck, sonst gehen Mesh und Log dieses Drucks verloren
            if self.weg in WEGE:
                self._setze("druck")
            return
        if self.weg == "dienst":
            self._ueber_dienst(mr_get, mr_post)
        elif self.weg == "moonraker":
            self._ueber_moonraker(angeboten, mr_get, mr_post)
        else:
            self._setze("")   # der Grund steht schon in weg

    def _pause(self, sekunden: float, grund: str, detail: str = "") -> None:
        self._ab = time.monotonic() + sekunden
        self._setze(grund, detail)

    def _ueber_dienst(self, mr_get, mr_post) -> None:
        if aktualisieren.moonraker_aktualisiert(mr_get):
            self._pause(BALD_S, "beschaeftigt")
            return
        self._ergebnis_vorher = self._ergebnis()
        try:
            mr_post(f"/machine/services/start?service={aktualisieren.DIENST}", {}, 15)
        except (HttpFehler, OSError) as e:
            log.warning("Update-Dienst nicht startbar (%s)", e)
            self.weg_neu()
            self._pause(BALD_S, "moonraker")
            return
        self._los()

    def _los(self) -> None:
        log.info("Update auf %s angestoßen (%s)", self._angeboten, self.weg)
        self._seit = time.monotonic()
        self._pause(STUNDE_S, "laeuft")

    def _ueber_moonraker(self, angeboten: str, mr_get, mr_post) -> None:
        try:
            s = mr_get("/machine/update/status")["result"]
            if s.get("busy"):
                self._pause(BALD_S, "beschaeftigt")
                return
            if _version(s["version_info"][NAME].get("remote_version")) != angeboten:
                s = mr_post(f"/machine/update/refresh?name={NAME}", {}, 60)["result"]
            da = _version(s["version_info"][NAME].get("remote_version"))
        except (HttpFehler, *UNLESBAR) as e:
            log.warning("Moonraker hat nicht nach dem Update gesehen (%s)", e)
            self.weg_neu()
            self._pause(BALD_S, "beschaeftigt" if isinstance(e, HttpFehler) and e.status == 503 else "moonraker")
            return
        if da != angeboten:
            self._pause(BALD_S, "spiegel", da if aktualisieren._tupel(da) else "")
            return
        self._los()
        # Moonraker antwortet erst, wenn alles fertig ist, das dauert Minuten: nebenher, damit sich das Plugin weiter meldet
        threading.Thread(target=self._moonraker_update, args=(mr_post,), daemon=True, name="update").start()

    def _moonraker_update(self, mr_post) -> None:
        try:
            try:
                mr_post(f"/machine/update/client?name={NAME}", {}, LAEUFT_S)
            except HttpFehler as e:
                if e.status != 404:
                    raise
                mr_post(f"/machine/update/upgrade?name={NAME}", {}, LAEUFT_S)   # so heißt es in neueren Moonraker
        except (HttpFehler, OSError) as e:
            log.warning("Moonraker hat das Update nicht ausgeführt (%s)", e)
            if isinstance(e, HttpFehler) and e.status == 503:
                self._pause(BALD_S, "beschaeftigt")
            else:
                self._setze("gescheitert", "moonraker")

    def _ergebnis(self) -> dict | None:
        """Was der Update-Dienst zuletzt gemeldet hat (aktualisieren.merken)."""
        try:
            e = json.loads((self.ziel / aktualisieren.ERGEBNIS).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return e if isinstance(e, dict) else None

    def _nachsehen(self) -> None:
        e = self._ergebnis() if self.weg == "dienst" else None
        if e and e != self._ergebnis_vorher:
            if e.get("ok"):   # fertig, aber es liegt noch dieselbe Version da: Es kam etwas dazwischen (Druck, Moonraker), bald wieder
                self._pause(BALD_S, "")
            else:
                self._setze("gescheitert", str(e.get("art") or "unbekannt"))
        elif time.monotonic() - self._seit > LAEUFT_S:
            self._setze("gescheitert", "unbekannt")


def moonraker_zeigen(mr_get, mr_post, schlafen=time.sleep) -> str:
    """Nach der Installation (install.sh): Moonraker liest moonraker.asvc und die Liste der Dienste nur bei seinem Start. Kennt er die
    beiden Dienste noch nicht, startet er einmal neu, aber nie während eines Drucks. Klipper läuft dabei weiter."""
    soll = {aktualisieren.HAUPTDIENST, aktualisieren.DIENST}
    spaeter = "Moonraker kennt den Update-Dienst erst nach seinem nächsten Neustart"
    try:
        if soll <= set(dienste(mr_get)):
            return "Moonraker kennt die Dienste des Plugins"
        if aktualisieren.druckt(mr_get):
            return spaeter + ". Gerade läuft ein Druck, deshalb bleibt er jetzt an"
        mr_post("/server/restart", {}, 15)
    except (HttpFehler, *UNLESBAR):
        return spaeter
    for _ in range(30):
        schlafen(2)
        try:
            if soll <= set(dienste(mr_get)):
                return "Moonraker neu gestartet, er kennt die Dienste des Plugins jetzt"
        except (HttpFehler, *UNLESBAR):
            continue
    return spaeter
