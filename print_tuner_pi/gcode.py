"""G-Code-Dateien (ab Plugin 1.16.0, App 0.8.18) – nur lesend über Moonrakers Datei-API.

Print Tuner sagt in der Antwort auf /stand, was es braucht ({"datei": ""} = Liste, {"datei": name} = diese Datei).
- Liste: /server/files/list?root=gcodes (Name, Größe, Änderungszeit), für die neuesten MAX_META Dateien dazu die
  Slicer-Metadaten aus /server/files/metadata (ohne Vorschaubilder).
- Datei: /server/files/gcodes/<name>, gzip-gepackt; größer als MAX_DATEI wird nicht geschickt.
Am Drucker wird nichts geändert, gelöscht oder gestartet.
"""
from __future__ import annotations

import base64
import gzip
import urllib.parse

MAX_DATEIEN = 200
MAX_META = 30
MAX_DATEI = 200 * 1024 * 1024
MAX_GEPACKT = 30 * 1024 * 1024 - 64 * 1024     # base64-Text, Grenze des Servers mit Luft
META = ("slicer", "slicer_version", "estimated_time", "filament_type", "filament_name", "filament_weight_total", "layer_height",
        "nozzle_diameter", "object_height", "first_layer_height")


def _r(antwort):
    return antwort.get("result", antwort) if isinstance(antwort, dict) else antwort


def liste(get) -> list[dict]:
    dateien = [f for f in _r(get("/server/files/list?root=gcodes")) or [] if isinstance(f, dict) and f.get("path")]
    dateien.sort(key=lambda f: -(f.get("modified") or 0))
    out = []
    for i, f in enumerate(dateien[:MAX_DATEIEN]):
        e = {"name": str(f["path"])[:200], "groesse": int(f.get("size") or 0), "geaendert": f.get("modified"), "meta": {}}
        if i < MAX_META:
            try:
                m = _r(get("/server/files/metadata?" + urllib.parse.urlencode({"filename": f["path"]}))) or {}
                e["meta"] = {k: m[k] for k in META if k in m}
            except Exception:  # noqa: BLE001 – ohne Metadaten trotzdem in die Liste
                pass
        out.append(e)
    return out


def packen(get, name: str, groesse: int | None = None) -> dict:
    """Die Datei für Print Tuner; ValueError, wenn sie zu groß ist."""
    if groesse is not None and groesse > MAX_DATEI:
        raise ValueError(f"{name}: größer als {MAX_DATEI // 1024 // 1024} MB")
    roh = get("/server/files/gcodes/" + urllib.parse.quote(name), roh=True)
    if len(roh) > MAX_DATEI:
        raise ValueError(f"{name}: größer als {MAX_DATEI // 1024 // 1024} MB")
    gz = base64.b64encode(gzip.compress(roh, 6)).decode()
    if len(gz) > MAX_GEPACKT:
        raise ValueError(f"{name}: gepackt größer als {MAX_GEPACKT // 1024 // 1024} MB")
    return {"name": name[:200], "gz": gz}
