"""Aufruf: python -m print_tuner_pi <befehl>

  koppeln --server URL --code CODE   mit Print Tuner koppeln (Code aus der Oberfläche, 15 Minuten gültig)
  laufen                             Dienst (systemd)
  einmal                             Stand und Config einmal senden (Test nach der Installation)
  menue --config DIR [--entfernen]   Eintrag im Mainsail-Menü anlegen oder entfernen
  schreiben an|aus|zeigen            ausführen lassen, was du in Print Tuner bestätigst: Config ändern, Klipper neu starten,
                                     Tests am Drucker (Freigabe nur hier)
  aktualisieren an|aus|zeigen|jetzt  automatische Updates von Print Tuner erlauben (Freigabe nur hier) bzw. jetzt prüfen
  dienste                            Moonraker die Dienste des Plugins zeigen (install.sh): Er startet dafür einmal neu, nie im Druck
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import subprocess
import sys
from pathlib import Path

from . import VERSION, aktualisieren, mainsail, selbst_update, zugang
from .agent import Agent
from .http import HttpFehler, anfrage


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="print_tuner_pi")
    ap.add_argument("--moonraker", default="http://127.0.0.1:7125")
    sub = ap.add_subparsers(dest="befehl", required=True)
    k = sub.add_parser("koppeln")
    k.add_argument("--server", required=True)
    k.add_argument("--code", required=True)
    sub.add_parser("laufen")
    sub.add_parser("einmal")
    m = sub.add_parser("menue")
    m.add_argument("--config", type=Path, required=True)
    m.add_argument("--entfernen", action="store_true")
    s = sub.add_parser("schreiben")
    s.add_argument("wahl", choices=("an", "aus", "zeigen"))
    u = sub.add_parser("aktualisieren")
    u.add_argument("wahl", choices=("an", "aus", "zeigen", "jetzt"))
    sub.add_parser("dienste")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    if a.befehl == "koppeln":
        server = a.server.rstrip("/")
        try:
            agent_info = Agent(a.moonraker, {"server": server, "token": ""}).info()
            r = anfrage(server + "/api/pi/v1/koppeln", {"code": a.code.strip().upper(), "info": agent_info})
        except HttpFehler as e:
            print(f"✗ Koppeln fehlgeschlagen: {e}")
            return 1
        # neu koppeln (z. B. beim Aktualisieren) behält die Freigabe zum Schreiben, aber nur beim selben Server
        vorher = zugang.lesen() or {}
        zugang.schreiben({"server": server, "token": r["token"], "drucker_id": r["drucker_id"],
                          "schreiben": bool(vorher.get("schreiben")) and vorher.get("server") == server,
                          "auto_update": bool(vorher.get("auto_update")) and vorher.get("server") == server})
        print(f"✓ Gekoppelt mit „{r['drucker']}“ (Drucker {r['drucker_id']})")
        return 0
    if a.befehl == "dienste":
        mr = a.moonraker.rstrip("/")
        print("✓", selbst_update.moonraker_zeigen(lambda p: anfrage(mr + p, timeout=15), lambda p, d, t: anfrage(mr + p, d, timeout=t)))
        return 0
    if a.befehl == "menue":
        z = zugang.lesen() or {}
        if a.entfernen:
            print("✓", mainsail.entfernen(a.config))
        else:
            print("✓", mainsail.eintragen(a.config, f"{z.get('server', '')}/drucker/{z.get('drucker_id', '')}"))
        return 0
    if a.befehl == "schreiben":
        z = zugang.lesen()
        if not z:
            print("✗ Nicht gekoppelt")
            return 1
        if a.wahl != "zeigen":
            z["schreiben"] = a.wahl == "an"
            zugang.schreiben(z)
        print("✓ Was du in Print Tuner bestätigst (Config ändern, Klipper neu starten, Tests am Drucker):",
              "erlaubt" if z.get("schreiben") else "nicht erlaubt")
        return 0
    if a.befehl == "aktualisieren":
        z = zugang.lesen()
        if not z:
            print("✗ Nicht gekoppelt")
            return 1
        if a.wahl == "jetzt":
            try:
                print("✓", aktualisieren.jetzt(a.moonraker))
            except (OSError, ValueError, HttpFehler, subprocess.SubprocessError) as e:
                print(f"✗ Update fehlgeschlagen, die alte Fassung läuft weiter: {e}")
                aktualisieren.merken(False, aktualisieren.fehler_art(e))
                return 1
            aktualisieren.merken(True)
            return 0
        if a.wahl != "zeigen":
            z["auto_update"] = a.wahl == "an"
            zugang.schreiben(z)
        print("✓ Automatische Updates von Print Tuner:", "an" if z.get("auto_update") else "aus")
        return 0
    agent = Agent(a.moonraker)
    if a.befehl == "einmal":
        try:
            agent.stand_melden()
            r = agent.config_senden("installation")
        except HttpFehler as e:
            if e.status == 429:  # der gerade gestartete Dienst hat die Config eben schon geschickt
                print("✓ Config ist schon unterwegs – der Dienst hat sie gerade gesendet")
                return 0
            print(f"✗ {e}")
            return 1
        except OSError as e:
            print(f"✗ {e}")
            return 1
        z = (r or {}).get("zusammenfassung", {})
        print(f"✓ Config an Print Tuner gesendet: {z.get('fehler', 0)} Fehler, {z.get('warnung', 0)} Warnungen, {z.get('hinweis', 0)} Hinweise")
        return 0
    print(f"print-tuner-pi {VERSION} startet")
    asyncio.run(agent.laufen())
    return 0


if __name__ == "__main__":
    sys.exit(main())
