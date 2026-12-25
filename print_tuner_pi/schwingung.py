"""Schwingung live mitlesen (ab 1.36.0), solange Print Tuner eine Frequenz anregt (druckertest.py, Test „anregen“).

Klipper gibt die Messwerte des Beschleunigungssensors laufend an jeden weiter, der sie abonniert (API-Server, Endpunkt adxl345/dump_adxl345 und seine
Geschwister), Moonraker reicht sie unter /klippysocket durch. Daraus rechnet das Plugin viermal je Sekunde, wie stark die eine Frequenz gerade schwingt.
Hält jemand das Teil fest, das brummt, sinkt der Wert.

- Nur Zuhören: Der Sensor misst dabei ohnehin für Klipper, geschlossen wird mit der Verbindung.
- Klappt es nicht (alter Moonraker, anderer Sensor), geht die Suche ohne Zahl weiter, dann hört man selbst hin.
"""
from __future__ import annotations

import json
import logging
import math
import threading

from websockets.exceptions import WebSocketException
from websockets.sync.client import connect

log = logging.getLogger("print-tuner")
# Abschnitt in der Config → Endpunkt; lis3dh benutzt in Klipper den Code des LIS2DW
ENDPUNKTE = {"adxl345": "adxl345/dump_adxl345", "lis2dw": "lis2dw/dump_lis2dw", "lis3dh": "lis2dw/dump_lis2dw", "mpu9250": "mpu9250/dump_mpu9250",
             "icm20948": "icm20948/dump_icm20948", "bmi160": "bmi160/dump_bmi160"}
FENSTER_S = 0.25      # ein Wert je Viertelsekunde
BEHALTEN = 24         # so viele gehen bei jeder Meldung mit: Fällt eine aus, holt die nächste sie nach


def staerke(werte: list, hz: float) -> float:
    """Wie stark hz in diesen Messwerten [(Zeit, x, y, z)] steckt: Amplitude in mm/s², über alle drei Achsen, also egal, wie der Sensor eingebaut ist."""
    n = len(werte)
    if n < 8:
        return 0.0
    t0, dauer = werte[0][0], (werte[-1][0] - werte[0][0]) * n / (n - 1)
    mitte = [sum(w[i] for w in werte) / n for i in (1, 2, 3)]
    c, s, summe = [0.0] * 3, [0.0] * 3, 0.0
    for t, *a in werte:
        ph = 2 * math.pi * (t - t0)
        w = 0.5 - 0.5 * math.cos(ph / dauer)
        co, si = w * math.cos(ph * hz), w * math.sin(ph * hz)
        summe += w
        for i in range(3):
            c[i] += (a[i] - mitte[i]) * co
            s[i] += (a[i] - mitte[i]) * si
    return 2 * math.sqrt(sum(x * x + y * y for x, y in zip(c, s))) / summe


def endpunkt(chip: str) -> str | None:
    """Zu „lis2dw“ oder „adxl345 hotend“ (accel_chip) der Name, unter dem Klipper die Messwerte herausgibt."""
    return ENDPUNKTE.get(chip.split()[0].lower()) if chip.split() else None


class Mitleser(threading.Thread):
    """Liest mit, bis stopp() kommt. pegel() ist für die Meldung an Print Tuner: {ab, werte}, ab = Nummer des ersten Werts."""

    def __init__(self, moonraker: str, chip: str, hz: float):
        super().__init__(daemon=True)
        self.url = moonraker.replace("http", "ws", 1) + "/klippysocket"
        self.chip, self.hz = chip, hz
        self._ende = threading.Event()
        self._sperre = threading.Lock()
        self._werte: list[float] = []
        self._zahl = 0
        self.fehler = ""

    def run(self) -> None:
        try:
            with connect(self.url, max_size=8 * 1024 * 1024, open_timeout=5, close_timeout=2) as ws:
                ws.send(json.dumps({"id": 1, "method": endpunkt(self.chip), "params": {"sensor": self.chip.split()[-1], "response_template": {}}}))
                puffer: list = []
                while not self._ende.is_set():
                    try:
                        m = json.loads(ws.recv(timeout=1))
                    except TimeoutError:
                        continue
                    if "error" in m:
                        self.fehler = str(m["error"])[:200]
                        return
                    puffer = self._rechnen(puffer + ((m.get("params") or {}).get("data") or []))
        except (OSError, ValueError, TypeError, WebSocketException) as e:
            self.fehler = f"{type(e).__name__}: {e}"[:200]
        finally:
            if self.fehler:
                log.info("Schwingung live: %s", self.fehler)

    def _rechnen(self, puffer: list) -> list:
        while puffer and puffer[-1][0] - puffer[0][0] >= FENSTER_S:
            n = next(i for i, w in enumerate(puffer) if w[0] - puffer[0][0] >= FENSTER_S)
            wert = round(staerke(puffer[:n], self.hz), 1)
            with self._sperre:
                self._werte = (self._werte + [wert])[-BEHALTEN:]
                self._zahl += 1
            puffer = puffer[n:]
        return puffer

    def pegel(self) -> dict | None:
        with self._sperre:
            return {"ab": self._zahl - len(self._werte), "werte": list(self._werte)} if self._werte else None

    def stopp(self) -> None:
        self._ende.set()
