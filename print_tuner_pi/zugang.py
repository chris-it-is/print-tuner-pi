"""Zugangsdaten des Plugins – bewusst NICHT im Config-Ordner (den zeigt Mainsail im Dateimanager an)."""
from __future__ import annotations

import json
import os
from pathlib import Path


def pfad() -> Path:
    return Path(os.environ.get("PRINT_TUNER_PI_ZUGANG", Path.home() / ".config" / "print-tuner-pi" / "zugang.json"))


def lesen() -> dict | None:
    try:
        return json.loads(pfad().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def schreiben(daten: dict) -> None:
    p = pfad()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(p.parent, 0o700)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # falls eine alte .tmp-Datei mit anderen Rechten existierte
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(daten, f)
        f.flush()
        os.fsync(f.fileno())   # ab 1.27.0: nach einem Stromausfall sonst leer, und das Plugin müsste neu gekoppelt werden
    os.replace(tmp, p)
