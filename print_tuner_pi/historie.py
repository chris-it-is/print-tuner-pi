"""Druckhistorie (ab Plugin 1.9.0, App 0.7.57) – nur lesend über Moonraker (/server/history/list).

Print Tuner sagt in der Antwort auf /stand, ab wann es Aufträge braucht („historie_seit“, Unix-Zeit des Starts);
das Plugin schickt beim nächsten Lebenszeichen bis zu MAX_AUFTRAEGE Aufträge ab dort, älteste zuerst. So holt ein
neu gekoppelter Drucker die ganze Historie in Etappen nach. Mitgeschickt werden nur die Felder, die Print Tuner nutzt
(keine Vorschaubilder, kein Benutzername).

Ab 1.27.0 kommen die letzten Aufträge nach Moonrakers Nummer dazu: Ging die Uhr am Pi beim Start eines Drucks nach (kein Netz
nach dem Einschalten), liegt sein Start vor „historie_seit“ und er käme sonst nie an.

Ab 1.38.0 steht bei den neuesten Aufträgen, mit welchem Prozess-Preset gedruckt wurde. Moonraker kennt es nicht, OrcaSlicer schreibt es ans Ende der
Druckdatei. Gelesen wird nur dieses Ende und nur, solange die Datei noch dieselbe ist wie beim Druck (Moonrakers „exists“).
"""
from __future__ import annotations

import re
import urllib.parse

MAX_AUFTRAEGE = 50
LETZTE = 5
ENDE = 64 * 1024                                 # OrcaSlicers Einstellungen sind die letzten gut 30 kB, der Prozess steht etwa 9 kB vor dem Schluss
_PROZESS = re.compile(rb"^; print_settings_id = (.*?)\r?$", re.M)
META = ("filament_type", "filament_name", "filament_weights", "filament_weight_total", "filament_total", "referenced_tools",
        "nozzle_diameter", "layer_height", "estimated_time", "slicer", "slicer_version")


def _r(antwort):
    return antwort.get("result", antwort) if isinstance(antwort, dict) else antwort


def kuerzen(job: dict) -> dict:
    meta = job.get("metadata") or {}
    out = {k: job.get(k) for k in ("job_id", "filename", "status", "start_time", "end_time", "print_duration", "total_duration",
                                    "filament_used")}
    out["filename"] = str(out.get("filename") or "")[:200]
    out["metadata"] = {k: meta[k] for k in META if k in meta}
    spulen = [a.get("value") for a in job.get("auxiliary_data") or [] if isinstance(a, dict)
              and a.get("provider") == "spoolman" and a.get("name") == "spool_ids"]
    if spulen and isinstance(spulen[0], list):
        out["spulen"] = [s for s in spulen[0] if isinstance(s, int)][:20]
    return out


def _holen(get, **frage) -> list[dict]:
    jobs = _r(get(f"/server/history/list?{urllib.parse.urlencode(frage)}")).get("jobs") or []
    return [j for j in jobs if isinstance(j, dict) and j.get("job_id")]


def kennung(job: dict) -> tuple:
    return job.get("job_id"), job.get("start_time"), job.get("status"), job.get("end_time")


def _prozess(ende, datei: str) -> str:
    funde = _PROZESS.findall(ende("/server/files/gcodes/" + urllib.parse.quote(datei), ENDE))
    return funde[-1].decode("utf-8", "replace").strip()[:200] if funde else ""


def mit_prozess(jobs: list[dict], ende, gemerkt: dict) -> list[dict]:
    """Zu den neuesten Aufträgen das Prozess-Preset. gemerkt: schon gelesene, damit ein laufender Druck nicht jede Minute von vorn gelesen wird."""
    aus = [kuerzen(j) for j in jobs]
    for j, a in sorted(zip(jobs, aus), key=lambda x: x[0].get("start_time") or 0, reverse=True)[:LETZTE]:
        k = j.get("job_id"), j.get("start_time")
        if k not in gemerkt and j.get("exists") and a["filename"].lower().endswith((".gcode", ".gco", ".g")):
            try:
                gemerkt[k] = _prozess(ende, str(j["filename"]))
            except Exception:  # noqa: BLE001 – ohne den Prozess kommt der Auftrag trotzdem, und Moonraker wird hier nicht weiter gefragt
                break
        if gemerkt.get(k):
            a["prozess"] = gemerkt[k]
    while len(gemerkt) > 50:
        del gemerkt[next(iter(gemerkt))]
    return aus


def lesen(get, seit: float, bekannt=(), ende=None, gemerkt: dict | None = None) -> list[dict]:
    """Aufträge ab seit. bekannt: Kennungen der letzten Aufträge, die Print Tuner schon hat (sie kommen nicht noch einmal). ende(pfad, bytes) liest das
    Ende einer Datei."""
    jobs = _holen(get, since=max(0.0, float(seit)), order="asc", limit=MAX_AUFTRAEGE)
    if len(jobs) < MAX_AUFTRAEGE:   # erst wenn der Rückstand aufgeholt ist, sonst übersprängen sie, was dazwischen liegt
        da = {j["job_id"] for j in jobs}
        jobs += [j for j in reversed(_holen(get, order="desc", limit=LETZTE)) if j["job_id"] not in da and kennung(j) not in bekannt]
        if ende:
            return mit_prozess(jobs, ende, {} if gemerkt is None else gemerkt)
    return [kuerzen(j) for j in jobs]
