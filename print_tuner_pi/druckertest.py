"""Tests am Drucker (ab 1.32.0): eine feste Liste, nur nach Bestätigung in Print Tuner und Freigabe auf dem Pi.

Bis 0.9.33 musste man die Befehle zum Prüfen (Input Shaper messen, Motor kurz bewegen, Lüfter einschalten …) selbst in die Konsole
von Mainsail kopieren. Jetzt startet sie das Plugin und meldet jede Sekunde, was Klipper dazu sagt.

- Print Tuner schickt nur den Namen des Tests und des Teils (etwa motor und stepper_x). Welcher G-Code daraus wird, steht hier. Die
  Namen müssen in Klippers geladener Config vorkommen. Heizungen, Kopfwechsel, PID und Mesh gehören nicht zur Liste.
- Nur mit der Freigabe auf dem Pi (`python -m print_tuner_pi schreiben an`), nie während eines Drucks, einer Pause, eines Updates oder
  solange Klipper etwas ausführt.
- Not-Aus: Klipper kann einen laufenden Befehl nicht abbrechen. Das geht nur mit dem Not-Aus von Moonraker, danach steht Klipper, bis
  man ihn neu startet. Tests, die nichts bewegen, enden ohne ihn.
- Was ein Test verstellt (Lüfter, LED), stellt er danach zurück. Bricht Klipper eine Messung ab, bleiben Beschleunigung und Input
  Shaper verstellt (resonance_tester.py); das meldet das Plugin, Abhilfe ist ein Neustart von Klipper.
- „anregen“ (ab 1.36.0) lässt den Print Head mit einer festen Frequenz schwingen, während jemand nacheinander Teile anfasst. Darum nur mit kalten
  Heizungen, zuerst die Fahrt zum Messpunkt und erst dann der Ton, in Stücken von STUECK_S: So endet er auf Wunsch von selbst, ohne Not-Aus, und
  spätestens nach ANREGEN_S. Was der Sensor dabei misst, liest schwingung.py live mit.
"""
from __future__ import annotations

import re
import threading
import time
import urllib.parse
from typing import NamedTuple

from . import klipper_neustart, schwingung
from .http import HttpFehler
from .klipper_neustart import Abgelehnt

TAKT_S = 1.0          # so oft gehen Klippers Zeilen an Print Tuner; die Antwort sagt, ob der Test enden soll
MAX_ZEILEN = 400      # so viele Zeilen bleiben für das Ergebnis; das Ende zählt
ZEILE_MAX = 300
HOMING_S = 300        # so lange darf G28 dauern
RECHNEN_S = 900       # Auswerten einer Messung auf einem langsamen Pi
LUEFTER_S, LED_S = 5, 10
ENDSTOPP_S = 180      # so lange zeigt der Endstop-Test, was die Schalter melden
NOT_AUS_VERSUCHE = 5
ANREGEN_S = 180       # so lange hält der Ton höchstens an
STUECK_S = 8          # so lang ist ein Stück davon; erst danach kann er enden
SPANNE_HZ = 0.25      # um so viel wandert die Frequenz je Stück nach oben und unten, ganz fest kann Klipper sie nicht halten
KALT = 50             # °C; darüber fasst niemand den Drucker an

_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.\- ]{0,59}$")
_MOTOR = re.compile(r"^(?:stepper_[a-z0-9_]{1,20}|extruder\d{0,2})$")
_TREIBER = re.compile(r"^tmc\d{4} ")
_ANREGEN = re.compile(r"^([xyab]) (\d{2,3}(?:\.\d)?)$")
VON_HZ, BIS_HZ = 20, 200
# Bei CoreXY zieht schräg nach hinten rechts nur Riemen B (stepper_x), schräg nach vorn rechts nur Riemen A (stepper_y), wie bei Shake&Tune
RICHTUNG = {"x": "X", "y": "Y", "a": "1,-1", "b": "1,1"}
_LAUFEND = re.compile(r"Testing frequency:? [\d.]+ Hz")   # eine Zeile je Hertz: nur für den Fortschritt, nicht fürs Ergebnis
LIMITS = ("max_velocity", "max_accel", "minimum_cruise_ratio", "square_corner_velocity")


class Schritt(NamedTuple):
    phase: str            # homing, messen, an, zurueck …: Print Tuner macht daraus den Satz
    gcode: str
    grenze: float = 30    # so lange darf Klipper dafür brauchen
    danach: float = 0     # so lange bleibt es so, bevor es weitergeht


class Plan(NamedTuple):
    schritte: tuple[Schritt, ...]
    homing: bool = False                    # der Test bewegt den Kopf und braucht die Referenzfahrt
    zurueck: tuple[Schritt, ...] = ()       # stellt den Zustand von vorher wieder her, auch wenn etwas schiefging


def _objekt(get, name: str) -> dict:
    """Stand eines Klipper-Objekts, {} wenn es ihn nicht gibt."""
    try:
        q = get("/printer/objects/query?" + urllib.parse.quote(name))["result"]["status"].get(name)
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return {}
    return q if isinstance(q, dict) else {}


def _einstellungen(get) -> dict:
    """Klippers geladene Config: {abschnitt (klein geschrieben): {option: wert}}."""
    e = _objekt(get, "configfile").get("settings")
    return e if isinstance(e, dict) else {}


def _zahl(x, sonst: float) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return sonst


def _messdauer(einst: dict) -> float:
    """So lange schwingt der Kopf in beiden Richtungen, an allen Messpunkten."""
    r = einst.get("resonance_tester") or {}
    je = (_zahl(r.get("max_freq"), 133.33) - _zahl(r.get("min_freq"), 5)) / max(_zahl(r.get("hz_per_sec"), 1), 0.1)
    punkte = r.get("probe_points")
    return max(je, 10) * 2 * max(len(punkte) if isinstance(punkte, list) else 1, 1)


def _fehlt(was: str) -> Abgelehnt:
    return Abgelehnt("fehlt", f"In der geladenen Config steht kein [{was}]")


def _shaper(ziel: str, einst: dict, get) -> Plan:
    if "resonance_tester" not in einst:
        raise _fehlt("resonance_tester")
    return Plan((Schritt("messen", "SHAPER_CALIBRATE", 2 * _messdauer(einst) + RECHNEN_S),), homing=True)


def _shaketune(befehl: str):
    def plan(ziel: str, einst: dict, get) -> Plan:
        for a in ("shaketune", "resonance_tester"):
            if a not in einst:
                raise _fehlt(a)
        punkte = einst["resonance_tester"].get("probe_points")
        if isinstance(punkte, list) and len(punkte) != 1:
            raise Abgelehnt("messpunkte", "Shake&Tune misst nur an einem Punkt")
        return Plan((Schritt("messen", befehl, 2 * _messdauer(einst) + RECHNEN_S),), homing=True)
    return plan


def _autotune(ziel: str, einst: dict, get) -> Plan:
    if not _NAME.match(ziel) or not any(_TREIBER.match(a) and a.split(" ", 1)[1] == ziel.lower() for a in einst):
        raise _fehlt(f"tmc… {ziel}")
    return Plan((Schritt("lesen", f'DUMP_TMC STEPPER="{ziel}"', 60),))


def _timelapse(ziel: str, einst: dict, get) -> Plan:
    m = _objekt(get, "gcode_macro TIMELAPSE_TAKE_FRAME")
    if not m:
        raise _fehlt("gcode_macro TIMELAPSE_TAKE_FRAME")
    if (m.get("park") or {}).get("enable") if isinstance(m.get("park"), dict) else False:
        raise Abgelehnt("parken", "Im Timelapse-Plugin ist das Parken an, dann fährt der Kopf")
    return Plan((Schritt("messen", "TIMELAPSE_TAKE_FRAME", 60, 5),))


def _led(ziel: str, einst: dict, get) -> Plan:
    if not _NAME.match(ziel) or f"led_effect {ziel}".lower() not in einst:
        raise _fehlt(f"led_effect {ziel}")
    lief = bool(_objekt(get, f"led_effect {ziel}").get("enabled"))
    return Plan((Schritt("an", f'SET_LED_EFFECT EFFECT="{ziel}"', 20, LED_S),),
                zurueck=() if lief else (Schritt("zurueck", f'SET_LED_EFFECT EFFECT="{ziel}" STOP=1', 20),))


def _motor(ziel: str, einst: dict, get) -> Plan:
    if not _MOTOR.match(ziel) or ziel not in einst:
        raise _fehlt(ziel or "stepper_…")
    # Treiben zwei Motoren dieselbe Achse an (stepper_x und stepper_x1), hielte der andere dagegen. Er wird vorher stromlos, die nächste Fahrt schaltet
    # ihn wieder ein. Bei Z nicht: Dort trägt jeder Motor seine Ecke
    achse = re.match(r"stepper_[xy](?=\d*$)", ziel)
    andere = sorted(a for a in einst if achse and a != ziel and re.fullmatch(achse[0] + r"\d*", a))
    return Plan((Schritt("bewegen", "".join(f"SET_STEPPER_ENABLE STEPPER={a} ENABLE=0\n" for a in andere) + f"STEPPER_BUZZ STEPPER={ziel}\nM400", 90),))


def _luefter(ziel: str, einst: dict, get) -> Plan:
    art, _, name = ziel.partition(" ")
    if art not in ("fan", "fan_generic") or bool(name) != (art == "fan_generic") or name and not _NAME.match(name) or ziel.lower() not in einst:
        raise _fehlt(ziel or "fan")
    grenze = _zahl(einst[ziel.lower()].get("max_power"), 1) or 1
    vorher = min(max(_zahl(_objekt(get, ziel).get("speed"), 0) / grenze, 0), 1)   # Klipper meldet den Wert schon mal max_power
    if art == "fan":
        an, aus = "M106 S255", f"M106 S{vorher * 255:.1f}"
    else:
        an, aus = f'SET_FAN_SPEED FAN="{name}" SPEED=1', f'SET_FAN_SPEED FAN="{name}" SPEED={vorher:.3f}'
    return Plan((Schritt("an", an, 20, LUEFTER_S),), zurueck=(Schritt("zurueck", aus, 20),))


def _endstopps(ziel: str, einst: dict, get) -> Plan:
    return Plan(())   # fragt nur die Schalter ab, siehe Lauf._schalter


def _warm(get) -> tuple[str, float] | None:
    """Die erste Heizung, die noch heiß ist oder gerade heizt: (Abschnitt, °C)."""
    namen = _objekt(get, "heaters").get("available_heaters")
    for n in namen if isinstance(namen, list) else ():
        o = _objekt(get, str(n))
        if _zahl(o.get("target"), 0) > 0 or _zahl(o.get("temperature"), 0) >= KALT:
            return str(n), round(_zahl(o.get("temperature"), 0))
    return None


def anregen_gcode(ziel: str, einst: dict, dauer: float) -> str:
    """Klippers eigener Befehl zum Schwingen, ohne die langsame Fahrt hin und her (SWEEPING_PERIOD, vor Klipper 0.13 unbekannt und dann ohne Wirkung).
    raw_data spart die Auswertung danach; mit immer demselben Namen überschreibt jedes Stück die Datei des vorigen."""
    achse, hz = _ANREGEN.match(ziel).groups()
    punkte = (einst.get("resonance_tester") or {}).get("probe_points")
    punkt = f" POINT={','.join(f'{float(x):g}' for x in punkte[0])}" if isinstance(punkte, list) and punkte else ""
    return (f"TEST_RESONANCES AXIS={RICHTUNG[achse]} FREQ_START={float(hz) - SPANNE_HZ:g} FREQ_END={float(hz) + SPANNE_HZ:g} HZ_PER_SEC={2 * SPANNE_HZ / dauer:g} "
            f"SWEEPING_PERIOD=0{punkt} OUTPUT=raw_data NAME=print_tuner")


def _anregen(ziel: str, einst: dict, get) -> Plan:
    if "resonance_tester" not in einst:
        raise _fehlt("resonance_tester")
    m = _ANREGEN.match(ziel)
    if not m or not VON_HZ <= float(m[2]) <= BIS_HZ or m[1] in "ab" and (einst.get("printer") or {}).get("kinematics") not in ("corexy", "limited_corexy"):
        raise Abgelehnt("unbekannt", "Diese Schwingung kennt das Plugin nicht")
    # Das erste Stück ist ganz kurz, es bringt den Kopf zum Messpunkt. Den Ton danach fährt Lauf._schwingen
    return Plan((Schritt("hin", anregen_gcode(ziel, einst, 2 * SPANNE_HZ / 2), 90),), homing=True)


TESTS = {"shaper": _shaper, "shaketune_shaper": _shaketune("AXES_SHAPER_CALIBRATION"), "shaketune_riemen": _shaketune("COMPARE_BELTS_RESPONSES"),
         "autotune": _autotune, "timelapse": _timelapse, "led": _led, "endstopps": _endstopps, "motor": _motor, "luefter": _luefter, "anregen": _anregen}


class Lauf:
    """Ein Test von der Prüfung bis zum Ergebnis. ausfuehren() läuft in einem eigenen Thread, zeilen(), ereignis() und halten() rufen
    die anderen Schleifen des Plugins."""

    def __init__(self, auftrag: dict, get, post, skript, melden, erlaubt: bool, druckt, schlafen=None, uhr=None, mitlesen=None):
        """skript(gcode, grenze) führt G-Code aus und kehrt zurück, wenn Klipper fertig ist. melden(stand) schickt den Zwischenstand
        an Print Tuner und bringt die Antwort: {halt, beenden}. mitlesen(chip, hz) liest den Beschleunigungssensor live mit (schwingung.Mitleser)."""
        self.id = int(auftrag["id"])
        self.auftrag, self.get, self.post, self.skript, self._senden = auftrag, get, post, skript, melden
        self.erlaubt, self.druckt = erlaubt, druckt
        self.schlafen, self.uhr = schlafen or time.sleep, uhr or time.monotonic
        self.mitlesen, self._mitleser = mitlesen, None
        self.phase = "pruefen"
        self.daten: dict = {}
        self._sperre = threading.Lock()
        self._alle: list[str] = []
        self._neu: list[str] = []
        self._halt = threading.Event()
        self._beenden = threading.Event()

    # ---------- von außen ----------

    def zeilen(self, params) -> None:
        """Klippers Konsole (notify_gcode_response). „// “ steht vor jeder Auskunft und sagt nichts, „!! “ vor einem Fehler bleibt stehen."""
        for teil in params if isinstance(params, list) else ():
            for z in str(teil).splitlines():
                z = z.strip().removeprefix("//").strip()
                if not z:
                    continue
                with self._sperre:
                    self._neu = (self._neu + [z[:ZEILE_MAX]])[-MAX_ZEILEN:]
                    if not _LAUFEND.search(z):
                        self._alle = (self._alle + [z[:ZEILE_MAX]])[-MAX_ZEILEN:]

    def ereignis(self, params) -> None:
        """Moonraker meldet ein Bild des Timelapse-Plugins (notify_timelapse_event)."""
        p = params[0] if isinstance(params, list) and params and isinstance(params[0], dict) else {}
        if self.auftrag.get("test") == "timelapse" and p.get("action") == "newframe":
            self.daten["bild"] = {"ok": str(p.get("status")) == "success", "datei": str(p.get("framefile") or "")[:120]}

    def halten(self, nr: int | None = None) -> bool:
        """Not-Aus: sofort, aus jedem Thread. Moonraker reicht ihn an einem laufenden Befehl vorbei an Klipper weiter."""
        if nr is not None and nr != self.id or self._halt.is_set():
            return False
        self._halt.set()
        for i in range(NOT_AUS_VERSUCHE):
            try:
                self.post("/printer/emergency_stop", {})
                return True
            except HttpFehler as e:
                if e.status == 503:   # Klipper steht schon
                    return True
            except OSError:
                pass
            if i + 1 < NOT_AUS_VERSUCHE:
                self.schlafen(0.5)
        self.daten["not_aus_fehler"] = True
        return False

    # ---------- Ablauf ----------

    def _melden(self) -> None:
        with self._sperre:
            neu, self._neu = self._neu, []
        pegel = self._mitleser.pegel() if self._mitleser else None
        if self._mitleser and self._mitleser.fehler:
            self.daten["sensor"] = "fehlt"
        try:
            r = self._senden({"zeilen": neu, "phase": self.phase, "daten": {**self.daten, **({"pegel": pegel} if pegel else {})}}) or {}
        except (HttpFehler, OSError):   # Print Tuner gerade weg: der Test läuft weiter, die Zeilen kommen beim nächsten Mal mit
            with self._sperre:
                self._neu = (neu + self._neu)[-MAX_ZEILEN:]
            return
        if r.get("halt"):
            self.halten()
        elif r.get("beenden"):
            self._beenden.set()

    def _angehalten(self) -> None:
        if self._halt.is_set():
            raise Abgelehnt("angehalten", "Mit Not-Aus angehalten")

    def _pruefen(self) -> Plan:
        if not self.erlaubt:
            raise Abgelehnt("nicht_freigegeben", "Auf dem Pi ist das Starten nicht erlaubt")
        test, ziel = str(self.auftrag.get("test") or ""), str(self.auftrag.get("ziel") or "")
        if test not in TESTS:
            raise Abgelehnt("unbekannt", "Diesen Test kennt das Plugin noch nicht")
        if self.druckt():
            raise Abgelehnt("druckt", "Der Drucker druckt gerade")
        z, m = klipper_neustart.zustand(self.get)
        if not z:
            raise Abgelehnt("moonraker", "Moonraker antwortet nicht")
        if z != "ready":
            self.daten["meldung"] = m
            raise Abgelehnt("klipper_steht", "Klipper ist nicht bereit")
        if klipper_neustart._beschaeftigt(self.get):
            raise Abgelehnt("beschaeftigt", "Klipper führt gerade etwas aus")
        if klipper_neustart._update_laeuft(self.get):
            raise Abgelehnt("update", "Mainsail aktualisiert gerade etwas")
        einst = _einstellungen(self.get)
        if not einst:
            raise Abgelehnt("moonraker", "Klipper nennt seine Config nicht")
        dock = str(self.auftrag.get("dock") or "")
        im_dock = bool(dock and _NAME.match(dock) and _objekt(self.get, f"gcode_button {dock}").get("state") == "PRESSED")
        if im_dock and test != "anregen":
            raise Abgelehnt("kopf", "Der Print Head mit dem Sensor steckt im Dock")
        plan = TESTS[test](ziel, einst, self.get)
        if test == "anregen":     # das geht auch mit einem anderen Print Head, dann ohne Messwert
            self._kalt()
            self._einst = einst
            self.daten.update(sensor="dock" if im_dock else "da", kopf=str(_objekt(self.get, "toolhead").get("extruder") or ""))
        return plan

    def _kalt(self) -> None:
        if w := _warm(self.get):
            self.daten["heiss"] = {"teil": w[0], "grad": w[1]}
            raise Abgelehnt("heiss", f"{w[0]} hat {w[1]:.0f} °C oder heizt")

    def _limits(self) -> dict:
        t = _objekt(self.get, "toolhead")
        return {k: t[k] for k in LIMITS if isinstance(t.get(k), (int, float))}

    def _schritt(self, s: Schritt, anhalten: bool = True, takt: float | None = None) -> None:
        """Einen Befehl ausführen und dabei jede Sekunde melden. anhalten=False: Zurückstellen, das läuft auch nach „Beenden“ ganz."""
        self.phase = s.phase
        fehler: list[Exception] = []

        def los():
            try:
                self.skript(s.gcode, s.grenze)
            except (HttpFehler, OSError) as e:
                fehler.append(e)
        t = threading.Thread(target=los, daemon=True)
        beginn = self.uhr()
        t.start()
        while True:
            t.join(takt or TAKT_S)
            self._melden()
            self._angehalten()
            if not t.is_alive():
                break
            if self.uhr() - beginn > s.grenze:
                raise Abgelehnt("zeit", f"Klipper ist nach {s.grenze / 60:.0f} Minuten nicht fertig")
        if fehler:
            self._gescheitert(fehler[0])
        ende = self.uhr() + s.danach
        while (rest := ende - self.uhr()) > 0 and not (anhalten and self._beenden.is_set()):
            self.schlafen(min(rest, TAKT_S))
            self._melden()
            self._angehalten()

    def _gescheitert(self, e: Exception) -> None:
        z, m = klipper_neustart.zustand(self.get)
        if z == "shutdown":
            self.daten["meldung"] = m
            raise Abgelehnt("shutdown", "Klipper hat sich während des Tests abgeschaltet")
        if isinstance(e, HttpFehler) and e.status == 400:
            self.daten["meldung"] = self._klippers_fehler(str(e).split(": ", 1)[-1].strip())[:ZEILE_MAX]
            raise Abgelehnt("klipper", "Klipper hat den Test mit einem Fehler beendet")
        raise Abgelehnt("moonraker", "Die Verbindung zu Moonraker brach während des Tests ab")

    def _klippers_fehler(self, text: str) -> str:
        """Hat Klippers Fehler mehrere Zeilen, steht in Moonrakers Antwort nur „Unknown“ (sein Webserver Tornado lässt dort keinen Umbruch
        zu, gesehen mit 6.5.8). Auf der Konsole steht er mit „!! “, manchmal einen Augenblick später."""
        if text not in ("", "Unknown"):
            return text
        for i in range(5):
            if i:
                self.schlafen(0.4)
            with self._sperre:
                if zeilen := [z for z in self._alle if z.startswith("!!")]:
                    return zeilen[-1][2:].strip()
        return ""

    def _schalter(self) -> None:
        """Endstops: jede Sekunde ansehen, was sie melden, bis jeder einmal frei und einmal gedrückt war oder der Nutzer fertig ist. Auf die in
        ohne (Z über die Probe) wartet niemand: Da gibt es keinen Schalter zum Drücken."""
        self.phase = "schauen"
        ohne = {str(n) for n in self.auftrag.get("ohne") or () if isinstance(n, str)} if isinstance(self.auftrag.get("ohne"), list) else set()
        gesehen: dict[str, set] = {}
        ende = self.uhr() + ENDSTOPP_S
        while self.uhr() < ende and not self._beenden.is_set():
            try:
                jetzt = self.get("/printer/query_endstops/status")["result"]
            except (HttpFehler, OSError, KeyError, TypeError) as e:
                self._gescheitert(e if isinstance(e, HttpFehler) else OSError())
            for n, w in jetzt.items() if isinstance(jetzt, dict) else ():
                gesehen.setdefault(str(n)[:60], set()).add(str(w) == "TRIGGERED")
            self.daten["schalter"] = {n: {"jetzt": str(jetzt.get(n)) == "TRIGGERED", "gesehen": sorted(g)} for n, g in list(gesehen.items())[:40]}
            self._melden()
            self._angehalten()
            if gesehen and all(len(g) == 2 for n, g in gesehen.items() if n.removeprefix("stepper_") not in ohne):
                return
            self.schlafen(TAKT_S)

    def _schwingen(self) -> None:
        """Der Ton in Stücken, bis jemand „Fertig“ sagt oder die Zeit um ist. Zweimal je Sekunde melden: Der Balken soll dem Anfassen folgen."""
        ziel = str(self.auftrag["ziel"])
        achse, hz = _ANREGEN.match(ziel).groups()
        r = self._einst["resonance_tester"]
        chip = str(r.get("accel_chip") or r.get(f"accel_chip_{'y' if achse == 'y' else 'x'}") or "")
        if self.daten["sensor"] == "da":
            if self.mitlesen and schwingung.endpunkt(chip):
                self._mitleser = self.mitlesen(chip, float(hz))
                self._mitleser.start()
            else:
                self.daten["sensor"] = "fehlt"
        beginn = self.uhr()
        try:
            while not self._beenden.is_set() and self.uhr() - beginn < ANREGEN_S:
                self._kalt()
                self._schritt(Schritt("schwingen", anregen_gcode(ziel, self._einst, STUECK_S), STUECK_S + 60), takt=TAKT_S / 2)
        finally:
            self.daten["dauer"] = round(self.uhr() - beginn)
            if self._mitleser:
                self._mitleser.stopp()
                self._mitleser = None

    def ausfuehren(self) -> dict:
        """→ {ok, grund, text, phase, zeilen, daten}; grund ist „“, wenn Klipper den Test ohne Fehler beendet hat. Ob das Ergebnis gut
        ist, beurteilt Print Tuner an den Zeilen."""
        vorher: dict = {}
        plan = None
        try:
            plan = self._pruefen()
            self._angehalten()
            if plan.homing:
                vorher = self._limits()
                if not {"x", "y", "z"} <= set(str(_objekt(self.get, "toolhead").get("homed_axes") or "")):
                    self._schritt(Schritt("homing", "G28", HOMING_S))
            for s in plan.schritte:
                self._schritt(s)
            if self.auftrag.get("test") == "endstopps":
                self._schalter()
            if self.auftrag.get("test") == "anregen":
                self._schwingen()
            if self.auftrag.get("test") == "luefter":
                o = _objekt(self.get, str(self.auftrag["ziel"]))
                self.daten.update(speed=o.get("speed"), rpm=o.get("rpm"))
            grund, text = "", "Fertig"
        except Abgelehnt as e:
            grund, text = e.grund, str(e)
        phase = self.phase
        if plan and grund not in ("angehalten", "shutdown", "moonraker", "zeit"):
            for s in plan.zurueck:
                try:
                    self._schritt(s, anhalten=False)
                except Abgelehnt as e:
                    grund, text = grund or e.grund, text if grund else str(e)
        if vorher and grund not in ("angehalten", "shutdown", "moonraker", "zeit"):
            nachher = self._limits()
            if nachher and nachher != vorher:
                self.daten["limits"] = {"vorher": vorher, "nachher": nachher}
        if vorher and grund:   # mitten in der Messung ist auch der Input Shaper aus, das zeigt Klipper nirgends
            self.daten["abgebrochen"] = phase
        with self._sperre:
            zeilen = list(self._alle)
        return {"ok": not grund, "grund": grund, "text": text, "phase": phase, "zeilen": zeilen, "daten": self.daten}


def unerwartet(e: Exception) -> dict:
    """Ergebnis, wenn das Plugin selbst stolpert: Print Tuner bekommt in jedem Fall eine Antwort."""
    return {"ok": False, "grund": "plugin", "text": f"Unerwarteter Fehler im Plugin ({type(e).__name__})", "phase": "", "zeilen": [], "daten": {}}
