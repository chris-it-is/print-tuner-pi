"""Druckhistorie (ab Plugin 1.9.0, App 0.7.57) – nur lesend über Moonraker (/server/history/list).

Print Tuner sagt in der Antwort auf /stand, ab wann es Aufträge braucht („historie_seit“, Unix-Zeit des Starts);
das Plugin schickt beim nächsten Lebenszeichen bis zu MAX_AUFTRAEGE Aufträge ab dort, älteste zuerst. So holt ein
neu gekoppelter Drucker die ganze Historie in Etappen nach. Mitgeschickt werden nur die Felder, die Print Tuner nutzt
(keine Vorschaubilder, kein Benutzername).
"""
from __future__ import annotations

import urllib.parse

MAX_AUFTRAEGE = 50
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


def lesen(get, seit: float) -> list[dict]:
    q = urllib.parse.urlencode({"since": max(0.0, float(seit)), "order": "asc", "limit": MAX_AUFTRAEGE})
    jobs = _r(get(f"/server/history/list?{q}")).get("jobs") or []
    return [kuerzen(j) for j in jobs if isinstance(j, dict) and j.get("job_id")]
