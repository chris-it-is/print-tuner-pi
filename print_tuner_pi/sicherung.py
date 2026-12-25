"""Alte Sicherungen aufräumen (ab 1.33.0): Die neuesten 20 bleiben, ältere löscht das Plugin. Entscheidung von Chris am 25.12.2026.

Vor jeder Änderung an der Config legt das Plugin einen Ordner config/print_tuner_sicherung/<Zeit>/ an (schreiben.py, moonraker_eintrag.py).
Bis 1.32.0 wurde nie einer gelöscht. Aufgeräumt wird
- erst, wenn eine Änderung geklappt hat und ihre eigene Sicherung daliegt. Ging etwas schief, bleibt alles, wie es ist,
- nur, was so heißt, wie das Plugin seine Ordner nennt (20261225-083340). Alles andere im Ordner rührt es nicht an,
- nie die Sicherung von eben, auch wenn die Uhr des Pi nachging und sie dem Namen nach die älteste wäre: Aus ihr kommt der Rückweg
  (klipper_neustart.py).
Klappt das Löschen nicht, bleiben die Ordner bis zur nächsten Änderung. Am Ergebnis der Änderung ändert das nichts.
"""
from __future__ import annotations

import logging
import re

from .http import HttpFehler
from .schreiben import SICHERUNG

log = logging.getLogger("print-tuner-pi")
BEHALTEN = 20
_ORDNER = re.compile(r"\d{8}-\d{6}", re.A)


def aufraeumen(get, loeschen, ergebnis: dict) -> int:
    """Nach einer Änderung: ergebnis ist das von schreiben, moonraker_eintrag oder klipper_neustart, get(pfad) fragt Moonraker,
    loeschen(pfad) schickt DELETE. → Zahl der gelöschten Ordner."""
    neu = {p.split("/")[1] for p in ergebnis.get("sicherung") or [] if p.startswith(SICHERUNG + "/") and p.count("/") >= 2}
    if not ergebnis.get("ok") or not neu:
        return 0
    weg = 0
    try:
        eintraege = get(f"/server/files/directory?path=config/{SICHERUNG}")["result"]["dirs"]
        namen = {str(d.get("dirname")) for d in eintraege}
        if neu - namen:
            return 0   # Moonraker nennt nicht einmal die Sicherung von eben: Dann stimmt die Liste nicht
        alte = sorted((n for n in namen - neu if _ORDNER.fullmatch(n)), reverse=True)[BEHALTEN - len(neu):]
        for name in alte:
            loeschen(f"/server/files/directory?path=config/{SICHERUNG}/{name}&force=true")
            weg += 1
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError) as e:
        log.warning("Alte Sicherungen aufräumen: %s. Der Rest bleibt bis zur nächsten Änderung", e)
    if weg:
        log.info("%d alte Sicherung(en) gelöscht, die neuesten %d bleiben", weg, BEHALTEN)
    return weg
