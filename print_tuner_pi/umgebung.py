"""Rechner, installierte Erweiterungen und Webcams über Moonraker – nur lesend.

- /machine/system_info: Pi-Modell, Arbeitsspeicher, Betriebssystem
- /machine/update/status: Einträge des Update Managers (Name, Typ, Version; ab 1.19.0 Zahl der Commits bis zum Update und
  das Datum des ältesten davon) – ohne Commit-Texte oder URLs
- /server/webcams/list: Name und Dienst der Webcams – ohne Stream-Adressen
- ab 1.15.0: Klipper-Module in ~/klipper/klippy/extras und Moonraker-Komponenten in ~/moonraker/moonraker/components,
  die Verknüpfungen sind (so installieren Erweiterungen wie Shake&Tune, TMC Autotune, LED Effect, Timelapse) – nur Name
  und Ordner des Ziels, nie Inhalte; der Ordner gehört zum Nutzer, den Klipper benutzt
"""
from __future__ import annotations

import os
from pathlib import Path

MAX = 40


def _r(antwort):
    return antwort.get("result", antwort) if isinstance(antwort, dict) else antwort


def _t(wert, laenge: int) -> str:
    return str(wert if wert is not None else "")[:laenge]


def module(home: Path | None = None) -> list[dict]:
    """Verknüpfte (= nachinstallierte) Module: [{ort: klipper|moonraker, name, ziel}] – ziel ist der Ordner des Projekts."""
    home = home or Path.home()
    out = []
    for ort, ordner in (("klipper", home / "klipper" / "klippy" / "extras"), ("moonraker", home / "moonraker" / "moonraker" / "components")):
        try:
            eintraege = sorted(os.scandir(ordner), key=lambda e: e.name)
        except OSError:
            continue
        for e in eintraege:
            if not e.is_symlink() or e.name.startswith((".", "__")):
                continue
            try:
                ziel = os.readlink(e.path)
            except OSError:
                ziel = ""
            # nur der Projektordner (z. B. klippain_shaketune), nie der ganze Pfad mit Nutzername
            z = Path(ziel)
            if z.is_absolute():
                try:
                    projekt = z.relative_to(home).parts[0]
                except (ValueError, IndexError):
                    projekt = ""
            else:
                projekt = next((t for t in z.parts if t not in ("..", ".")), "")
            out.append({"ort": ort, "name": _t(e.name.removesuffix(".py"), 60), "ziel": _t(projekt, 60)})
            if len(out) >= MAX:
                return out
    return out


def lesen(get, home: Path | None = None) -> dict:
    out: dict = {"rechner": {}, "erweiterungen": [], "webcams": [], "module": []}
    try:
        out["module"] = module(home)
    except Exception:  # noqa: BLE001 – nie den Bericht scheitern lassen
        pass
    try:
        s = _r(get("/machine/system_info")).get("system_info", {})
        cpu, dist = s.get("cpu_info") or {}, s.get("distribution") or {}
        out["rechner"] = {"modell": _t(cpu.get("model") or cpu.get("hardware_desc"), 100),
                          "prozessor": _t(cpu.get("processor"), 40), "kerne": _t(cpu.get("cpu_count"), 4),
                          "speicher": _t(f"{cpu.get('total_memory', '')} {cpu.get('memory_units', '')}".strip(), 30),
                          "system": _t(f"{dist.get('name', '')} {dist.get('version', '')}".strip(), 100)}
    except Exception:  # noqa: BLE001 – ältere Moonraker / nicht erreichbar
        pass
    try:
        info = _r(get("/machine/update/status")).get("version_info", {})
        for name, e in list(info.items())[:MAX]:
            if not name or name == "system" or not isinstance(e, dict):
                continue
            eintrag = {"name": _t(name, 60), "typ": _t(e.get("configured_type"), 20),
                       "version": _t(e.get("version"), 60), "neu": _t(e.get("remote_version"), 60)}
            # ab 1.23.0: ob Moonraker den Eintrag für gültig hält (Print Tuner zeigt damit, ob Mainsail das Plugin
            # aktualisieren kann) – nur true/false, keine Warnungstexte
            if isinstance(e.get("is_valid"), bool):
                eintrag["gueltig"] = e["is_valid"]
            # ab 1.19.0: wie viele Commits ein Update bringt und das Datum des ältesten davon (Print Tuner ordnet damit
            # die Klipper-Änderungen ein: was kommt mit dem Update). Nur Zahl und Datum, keine Commit-Texte.
            hinter = e.get("commits_behind_count")
            if isinstance(hinter, int) and not isinstance(hinter, bool) and hinter >= 0:
                eintrag["hinter"] = hinter
                daten = [int(c["date"]) for c in e.get("commits_behind") or []
                         if isinstance(c, dict) and str(c.get("date", "")).isdigit()]
                if daten:
                    eintrag["neu_ab"] = min(daten)
                    eintrag["gelistet"] = len(daten)
            out["erweiterungen"].append(eintrag)
    except Exception:  # noqa: BLE001
        pass
    try:
        for w in _r(get("/server/webcams/list")).get("webcams", [])[:MAX]:
            if not w.get("name"):
                continue  # ohne Namen nicht zuordenbar – würde den ganzen Bericht ungültig machen
            out["webcams"].append({"name": _t(w.get("name"), 60), "dienst": _t(w.get("service"), 40),
                                   "aktiv": bool(w.get("enabled", True))})
    except Exception:  # noqa: BLE001
        pass
    return out
