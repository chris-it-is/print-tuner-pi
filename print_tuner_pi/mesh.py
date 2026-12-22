"""Mesh und Z-Korrektur je Druck (ab 1.17.0, App 0.8.20) – nur lesend über Moonrakers Objekt-Abfrage.

Während eines Drucks schaut das Plugin alle MESH_S Sekunden auf print_stats. Sobald der Druck wirklich läuft
(print_duration > 0, also nach dem Startablauf mit dem Mesh), merkt es sich das aktive Mesh (bed_mesh: probed_matrix,
mesh_min/max, profile_name), die Z-Verschiebung (gcode_move.homing_origin) und den aktiven Print Head
(toolhead.extruder). Nach dem Druck kommt die Z-Verschiebung noch einmal dazu: der Unterschied ist, was beim Druck von
Hand nachgestellt wurde (Babystepping), solange derselbe Print Head aktiv ist – Tool-Offsets heben sich so auf.
Quelle der Felder: https://moonraker.readthedocs.io/en/latest/printer_objects/#bed_mesh
"""
from __future__ import annotations

import time

MAX_PUNKTE = 50 * 50
ABFRAGE = ("/printer/objects/query?print_stats=state,print_duration,filename"
           "&bed_mesh=profile_name,mesh_min,mesh_max,probed_matrix&gcode_move=homing_origin&toolhead=extruder")


def _r(antwort) -> dict:
    a = antwort.get("result", antwort) if isinstance(antwort, dict) else {}
    return a.get("status", a) if isinstance(a, dict) else {}


def _zahlen(matrix) -> list[list[float]] | None:
    if not isinstance(matrix, list) or not matrix or not all(isinstance(z, list) and z for z in matrix):
        return None
    try:
        m = [[round(float(v), 4) for v in z] for z in matrix]
    except (TypeError, ValueError):
        return None
    if len({len(z) for z in m}) != 1 or len(m) * len(m[0]) > MAX_PUNKTE or len(m) * len(m[0]) < 4:
        return None
    return m


def _z(status: dict) -> float | None:
    try:
        return round(float((status.get("gcode_move") or {}).get("homing_origin")[2]), 4)
    except (TypeError, ValueError, IndexError):
        return None


def _paar(v) -> list[float] | None:
    try:
        return [round(float(v[0]), 2), round(float(v[1]), 2)]
    except (TypeError, ValueError, IndexError):
        return None


class Beobachter:
    """Merkt sich je Druck den ersten Stand nach dem Startablauf; ende() liefert, was gesendet wird."""

    def __init__(self):
        self.start: dict | None = None

    def schauen(self, get) -> None:
        s = _r(get(ABFRAGE))
        ps = s.get("print_stats") or {}
        if ps.get("state") != "printing":
            if ps.get("state") in ("standby",):
                self.start = None
            return
        try:
            laeuft = float(ps.get("print_duration") or 0) > 0
        except (TypeError, ValueError):
            laeuft = False
        datei = str(ps.get("filename") or "")[:200]
        if not laeuft or (self.start and self.start["datei"] == datei):
            return
        bm = s.get("bed_mesh") or {}
        self.start = {"datei": datei, "zeit": round(time.time()), "matrix": _zahlen(bm.get("probed_matrix")),
                      "profil": str(bm.get("profile_name") or "")[:60], "min": _paar(bm.get("mesh_min")),
                      "max": _paar(bm.get("mesh_max")), "z_start": _z(s),
                      "kopf_start": str((s.get("toolhead") or {}).get("extruder") or "")[:30]}

    def ende(self, get) -> dict | None:
        """Nach dem Druck: Stand für Print Tuner (oder None, wenn kein Druck beobachtet wurde)."""
        st, self.start = self.start, None
        if not st:
            return None
        try:
            s = _r(get(ABFRAGE))
        except Exception:  # noqa: BLE001 – Klipper weg: ohne Endwert senden
            s = {}
        st.update(z_ende=_z(s), kopf_ende=str((s.get("toolhead") or {}).get("extruder") or "")[:30])
        return st
