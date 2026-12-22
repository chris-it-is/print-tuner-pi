"""Spoolman über Moonraker (ab Plugin 1.11.0, App 0.7.60) – nur lesend.

- Moonraker `[spoolman]`: /server/spoolman/status (verbunden, aktive Spule); fehlt der Abschnitt, antwortet Moonraker 404
  und das Plugin schickt nichts.
- Spulen über Moonrakers Proxy (/server/spoolman/proxy, GET /v1/spool, Antwort Version 2) – Moonraker spricht mit
  Spoolman, das Plugin braucht keine eigene Adresse.
- Spule je Print Head: Mainsail-Konvention `variable_spool_id` in den Makros T0, T1 … (SET_ACTIVE_SPOOL im Wechsel-Makro).
Mitgeschickt werden nur die Felder, die Print Tuner nutzt (ab 1.22.0 auch Preis und Startgewicht für die Filamentkosten;
Kommentare nie).
"""
from __future__ import annotations

import re
import urllib.parse

from .http import HttpFehler

MAX_SPULEN = 500
_T = re.compile(r"^gcode_macro (T\d{1,2})$")
FILAMENT = ("id", "name", "material", "color_hex", "multi_color_hexes", "diameter", "density", "weight", "extruder_temp",
            "bed_temp", "article_number", "price")   # price ab 1.22.0 (Strom und Kosten, App 0.8.56)


def _r(a):
    return a.get("result", a) if isinstance(a, dict) else a


def spule(s: dict) -> dict:
    f = s.get("filament") or {}
    out = {k: s.get(k) for k in ("id", "remaining_weight", "used_weight", "remaining_length", "location", "archived", "last_used", "first_used",
                                 "price", "initial_weight")}   # price und initial_weight ab 1.22.0: Filamentkosten je Druck
    out["filament"] = {k: f.get(k) for k in FILAMENT if f.get(k) is not None}
    if isinstance(f.get("vendor"), dict) and f["vendor"].get("name"):
        out["filament"]["vendor"] = str(f["vendor"]["name"])[:100]
    for k in ("name", "material", "location"):
        if isinstance(out.get(k), str):
            out[k] = out[k][:100]
        if isinstance(out["filament"].get(k), str):
            out["filament"][k] = out["filament"][k][:100]
    return out


def je_werkzeug(get) -> dict[str, int | None]:
    """{"T0": 3, "T1": None, …} aus den Makros mit variable_spool_id."""
    objekte = _r(get("/printer/objects/list")).get("objects") or []
    makros = [o for o in objekte if _T.match(o)]
    if not makros:
        return {}
    q = "&".join(urllib.parse.quote(m) + "=spool_id" for m in makros)
    status = _r(get(f"/printer/objects/query?{q}")).get("status") or {}
    out = {}
    for m in makros:
        if "spool_id" in (status.get(m) or {}):
            v = status[m]["spool_id"]
            out[_T.match(m)[1]] = int(v) if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()) else None
    return out


def lesen(get, post) -> dict | None:
    try:
        st = _r(get("/server/spoolman/status"))
    except HttpFehler as e:
        if e.status in (404, 400):
            return None   # kein [spoolman] in moonraker.conf
        raise
    out = {"verbunden": bool(st.get("spoolman_connected")), "aktiv": st.get("spool_id"), "werkzeuge": {}, "spulen": []}
    try:
        out["werkzeuge"] = je_werkzeug(get)
    except Exception:  # noqa: BLE001 – Klipper gerade nicht bereit
        pass
    if out["verbunden"]:
        a = _r(post("/server/spoolman/proxy", {"use_v2_response": True, "request_method": "GET", "path": "/v1/spool",
                                               "query": "allow_archived=false"}))
        liste = a.get("response") if isinstance(a, dict) else None
        if isinstance(liste, list):
            out["spulen"] = [spule(s) for s in liste[:MAX_SPULEN] if isinstance(s, dict) and isinstance(s.get("id"), int)]
        elif isinstance(a, dict) and a.get("error"):
            out["fehler"] = str((a["error"] or {}).get("message") or "")[:200]
    return out
