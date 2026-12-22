"""Eintrag „Print Tuner“ im Mainsail-Menü (config/.theme/navi.json) – vorhandene Einträge bleiben erhalten."""
from __future__ import annotations

import json
from pathlib import Path

TITEL = "Print Tuner"
# Material Design Icon „tune-variant“ (Pfad)
ICON = "M8,13C6.14,13 4.59,14.28 4.14,16H2V18H4.14C4.59,19.72 6.14,21 8,21C10.21,21 12,19.21 12,17C12,14.79 10.21,13 8,13M8,19A2,2 0 0,1 6,17A2,2 0 0,1 8,15A2,2 0 0,1 10,17A2,2 0 0,1 8,19M19.86,6C19.41,4.28 17.86,3 16,3C13.79,3 12,4.79 12,7C12,9.21 13.79,11 16,11C17.86,11 19.41,9.72 19.86,8H22V6H19.86M16,9A2,2 0 0,1 14,7A2,2 0 0,1 16,5A2,2 0 0,1 18,7A2,2 0 0,1 16,9M2,8H10V6H2V8M22,16H14V18H22V16Z"


def eintragen(config_dir: Path, url: str) -> str:
    datei = config_dir / ".theme" / "navi.json"
    eintraege = []
    if datei.is_file():
        try:
            eintraege = json.loads(datei.read_text(encoding="utf-8"))
            if not isinstance(eintraege, list):
                return "navi.json hat ein unbekanntes Format – Menüeintrag übersprungen"
        except (ValueError, OSError):
            return "navi.json ist nicht lesbar – Menüeintrag übersprungen"
    neu = {"title": TITEL, "href": url, "target": "_self", "position": 85, "icon": ICON}
    eintraege = [e for e in eintraege if not (isinstance(e, dict) and e.get("title") == TITEL)] + [neu]
    datei.parent.mkdir(parents=True, exist_ok=True)
    datei.write_text(json.dumps(eintraege, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return f"Menüeintrag in {datei}"


def entfernen(config_dir: Path) -> str:
    datei = config_dir / ".theme" / "navi.json"
    if not datei.is_file():
        return "kein Menüeintrag vorhanden"
    try:
        eintraege = json.loads(datei.read_text(encoding="utf-8"))
    except ValueError:
        return "navi.json nicht lesbar – bitte von Hand prüfen"
    rest = [e for e in eintraege if not (isinstance(e, dict) and e.get("title") == TITEL)]
    if rest:
        datei.write_text(json.dumps(rest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    else:
        datei.unlink()
    return "Menüeintrag entfernt"
