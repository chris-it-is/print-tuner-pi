"""Druckhistorie (ab Plugin 1.9.0, App 0.7.57) – nur lesend über Moonraker (/server/history/list).

Print Tuner sagt in der Antwort auf /stand, ab wann es Aufträge braucht („historie_seit“, Unix-Zeit des Starts);
das Plugin schickt beim nächsten Lebenszeichen bis zu MAX_AUFTRAEGE Aufträge ab dort, älteste zuerst. So holt ein
neu gekoppelter Drucker die ganze Historie in Etappen nach. Mitgeschickt werden nur die Felder, die Print Tuner nutzt
(keine Vorschaubilder, kein Benutzername).

Ab 1.27.0 kommen die letzten Aufträge nach Moonrakers Nummer dazu: Ging die Uhr am Pi beim Start eines Drucks nach (kein Netz
nach dem Einschalten), liegt sein Start vor „historie_seit“ und er käme sonst nie an.
"""
from __future__ import annotations

import urllib.parse

MAX_AUFTRAEGE = 50
LETZTE = 5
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


def lesen(get, seit: float, bekannt=()) -> list[dict]:
    """Aufträge ab seit. bekannt: Kennungen der letzten Aufträge, die Print Tuner schon hat (sie kommen nicht noch einmal)."""
    jobs = _holen(get, since=max(0.0, float(seit)), order="asc", limit=MAX_AUFTRAEGE)
    if len(jobs) < MAX_AUFTRAEGE:   # erst wenn der Rückstand aufgeholt ist, sonst übersprängen sie, was dazwischen liegt
        da = {j["job_id"] for j in jobs}
        jobs += [j for j in reversed(_holen(get, order="desc", limit=LETZTE)) if j["job_id"] not in da and kennung(j) not in bekannt]
    return [kuerzen(j) for j in jobs]
