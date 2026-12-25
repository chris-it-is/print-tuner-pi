"""Update-Eintrag des Plugins in moonraker.conf (ab 1.26.0) – nur nach Bestätigung in Print Tuner und Freigabe auf dem Pi.

Mit dem Abschnitt [update_manager print-tuner-pi] aktualisiert Mainsail das Plugin wie Klipper. Bisher kopierte der Nutzer
ihn von Hand. Jetzt trägt ihn das Plugin ein, wenn der Nutzer das in Print Tuner bestätigt hat:

- nur mit der Freigabe auf dem Pi (`python -m print_tuner_pi schreiben an`); ein Server allein kann nichts schreiben,
- Print Tuner schickt nur den Namen des GitHub-Spiegels. Den Abschnitt baut das Plugin selbst aus einer festen Vorlage
  und nur, wenn der Spiegel zu seiner eigenen Versionsdatei (release_info.json) passt. Etwas anderes als diesen einen
  Abschnitt schreibt es nie in moonraker.conf,
- moonraker.conf verlässt den Pi dabei nicht: gelesen und geändert wird sie hier, an Print Tuner geht nur das Ergebnis,
- nie während eines Drucks oder während Mainsail etwas aktualisiert,
- vorher eine Sicherung in config/print_tuner_sicherung/<Zeit>/, danach zurücklesen,
- dann startet Moonraker neu (Klipper läuft weiter). Nimmt Moonraker die Datei nicht an (es lädt dann seine letzte
  funktionierende Fassung), kommt der alte Inhalt zurück. Startet Moonraker gar nicht mehr, setzt das Plugin die Datei
  direkt auf der Platte zurück (es läuft auf demselben Rechner); systemd startet Moonraker dann wieder.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path

from .http import HttpFehler

NAME = "print-tuner-pi"
ABSCHNITT = f"update_manager {NAME}"
KOMMENTAR = "# Von Print Tuner eingetragen: Mainsail aktualisiert damit das Pi-Plugin"
SICHERUNG = "print_tuner_sicherung"
MAX_DATEI = 200_000
WARTEN_S = 60          # so lange darf Moonraker für den Neustart brauchen
STAENDE = ("fehlt", "gleich", "anders", "woanders", "unbekannt")
_REPO = re.compile(r"^[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}$")
_KOPF = re.compile(r"^\[\s*([^\]]+?)\s*\]")
# ohne diese Zeilen aktualisiert Mainsail falsch oder gar nicht; channel und refresh_interval darf jeder ändern
WICHTIG = ("type", "repo", "path", "virtualenv", "requirements", "managed_services", "persistent_files")


class Abgelehnt(Exception):
    pass


def block(repo: str) -> str:
    """Der Abschnitt, Zeile für Zeile wie app/mainsail_updates.block (ein Test vergleicht beide)."""
    return "\n".join([
        f"[{ABSCHNITT}]",
        "type: zip",
        "channel: stable",
        f"repo: {repo}",
        f"path: ~/{NAME}",
        f"virtualenv: ~/{NAME}/venv",
        "requirements: requirements.txt",
        f"managed_services: {NAME}",
        # ohne diese Zeile löscht das erste Update über Mainsail die Python-Umgebung des Plugins
        "persistent_files:",
        "  venv",
    ]) + "\n"


def eigener_spiegel(ordner: Path | None = None) -> str | None:
    """owner/repo aus der Versionsdatei, die mit dem Plugin kam (None: ohne sie hält Moonraker den Eintrag für ungültig)."""
    try:
        r = json.loads(((ordner or Path(__file__).resolve().parent.parent) / "release_info.json").read_text(encoding="utf-8"))
        repo = f"{r['project_owner']}/{r['project_name']}"
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return repo if _REPO.match(repo) else None


def bereiche(text: str) -> list[tuple[int, int]]:
    """Zeilenbereiche [von, bis) aller Abschnitte [update_manager print-tuner-pi] (Kopfzeile bis vor den nächsten Abschnitt)."""
    zeilen, out, start = text.splitlines(), [], None
    for i, z in enumerate(zeilen):
        m = _KOPF.match(z)   # eingerückt wäre es die Fortsetzung eines Werts, kein neuer Abschnitt
        if not m:
            continue
        if start is not None:
            out.append((start, i))
            start = None
        if " ".join(m.group(1).split()) == ABSCHNITT:
            start = i
    if start is not None:
        out.append((start, len(zeilen)))
    return out


def werte(abschnitt: str) -> dict[str, str]:
    """Optionen eines Abschnitts wie Moonraker sie liest: mehrzeilige Werte zusammengezogen, Kommentare weg."""
    out: dict[str, str] = {}
    name = None
    for z in abschnitt.splitlines()[1:]:
        z = re.split(r"(?:^|\s)[#;]", z, maxsplit=1)[0].rstrip()
        if not z.strip():
            continue
        if z[:1].isspace():
            if name:
                out[name] = " ".join(f"{out[name]} {z}".split())
            continue
        k, _, v = re.split(r"\s*([:=])\s*", z, maxsplit=1) if re.search(r"[:=]", z) else (z, "", "")
        name = k.strip().lower()
        out[name] = " ".join(v.split())
    return out


def _optionen(zeilen: list[str]) -> list[tuple[str, list[str]]]:
    """Zeilen eines Abschnitts (ohne Kopf) je Option. Fortsetzungen, Kommentare und Leerzeilen hängen an der Option davor
    (Name '' für alles vor der ersten)."""
    out: list[tuple[str, list[str]]] = [("", [])]
    for z in zeilen:
        ohne = re.split(r"(?:^|\s)[#;]", z, maxsplit=1)[0].rstrip()
        if ohne.strip() and not z[:1].isspace():
            out.append((re.split(r"\s*[:=]", ohne, maxsplit=1)[0].strip().lower(), [z]))
        else:
            out[-1][1].append(z)
    return out


def zusammenfuehren(vorhanden: list[str], repo: str) -> list[str]:
    """Neuer Abschnitt an der Stelle des alten: die wichtigen Zeilen aus der Vorlage, alles andere (channel,
    refresh_interval, eigene Kommentare) bleibt, wie der Nutzer es geschrieben hat."""
    soll = block(repo).splitlines()
    alt = _optionen(vorhanden[1:])
    eigen = {name: zeilen for name, zeilen in alt if name and name not in WICHTIG}
    out = [soll[0], *alt[0][1]]
    for name, zeilen in _optionen(soll[1:])[1:]:
        out += zeilen if name in WICHTIG else eigen.pop(name, zeilen)
    for zeilen in eigen.values():
        out += zeilen
    while out and not out[-1].strip():
        out.pop()
    return out


def abweichend(vorhanden: str, repo: str) -> list[str]:
    """Namen der wichtigen Zeilen, die im vorhandenen Abschnitt fehlen oder anders sind (keine Werte)."""
    ist, soll = werte(vorhanden), werte(block(repo))
    return [k for k in WICHTIG if ist.get(k) != soll[k]]


def _config(get) -> dict:
    try:
        cfg = get("/server/config")["result"]
    except (HttpFehler, OSError, KeyError, TypeError, ValueError):
        raise Abgelehnt("Moonraker gibt seine Config gerade nicht heraus. Später noch einmal versuchen") from None
    if not isinstance(cfg, dict):
        raise Abgelehnt("Moonraker gibt seine Config gerade nicht heraus. Später noch einmal versuchen")
    return cfg


def _dateien(cfg: dict) -> list[dict]:
    return [f for f in cfg.get("files") or [] if isinstance(f, dict)]


def _hauptdatei(cfg: dict) -> str:
    dateien = _dateien(cfg)
    name = str(dateien[0].get("filename") or "") if dateien else ""
    if name.endswith(".bkp"):
        raise Abgelehnt("moonraker.conf hat gerade einen Fehler, Moonraker läuft mit seiner letzten funktionierenden Fassung. "
                        "Erst den Fehler in Mainsail beheben")
    if not name or name.startswith(("/", ".")) or ".." in name.split("/") or "\\" in name:
        raise Abgelehnt("Moonrakers Config liegt nicht im Config-Ordner. Den Eintrag bitte von Hand setzen")
    return name


def _woanders(cfg: dict) -> str | None:
    """Eingebundene Datei, in der der Abschnitt steht (dort ändert das Plugin nichts)."""
    return next((str(f.get("filename")) for f in _dateien(cfg)[1:] if ABSCHNITT in (f.get("sections") or [])), None)


def _in_hauptdatei(cfg: dict) -> bool:
    d = _dateien(cfg)
    return bool(d) and ABSCHNITT in (d[0].get("sections") or [])


def _lesen(get, pfad: str) -> str:
    try:
        roh = get("/server/files/config/" + pfad, roh=True)
    except (HttpFehler, OSError):
        raise Abgelehnt(f"{pfad} lässt sich gerade nicht lesen. Später noch einmal versuchen") from None
    if len(roh) > MAX_DATEI:
        raise Abgelehnt(f"{pfad} ist ungewöhnlich groß. Den Eintrag bitte von Hand setzen")
    try:
        return roh.decode("utf-8")
    except UnicodeDecodeError:
        raise Abgelehnt(f"{pfad} enthält Zeichen, die kein UTF-8 sind. Bitte in Mainsail neu speichern") from None


def stand(get, ordner: Path | None = None) -> dict:
    """Für das Lebenszeichen: steht der Eintrag in moonraker.conf (fehlt | gleich | anders | woanders | unbekannt), welche
    wichtigen Zeilen weichen ab, und hat das Plugin seine Versionsdatei. Nur diese Angaben verlassen den Pi, nie der
    Inhalt der Datei."""
    repo = eigener_spiegel(ordner)
    out: dict = {"stand": "unbekannt", "versionsdatei": repo is not None, "abweichend": []}
    try:
        cfg = _config(get)
        text = _lesen(get, _hauptdatei(cfg))
    except Abgelehnt:
        return out
    b = bereiche(text)
    if not b and _in_hauptdatei(cfg):
        return out   # Moonraker liest ihn dort, das Plugin findet ihn nicht (ungewohnte Schreibweise): nichts behaupten
    if not b:
        out["stand"] = "woanders" if _woanders(cfg) else "fehlt"
    elif len(b) > 1 or not repo:
        out["stand"] = "anders"
    else:
        out["abweichend"] = abweichend("\n".join(text.splitlines()[b[0][0]:b[0][1]]), repo)
        out["stand"] = "anders" if out["abweichend"] else "gleich"
    return out


def geladen_passt(get, repo: str, ordner: Path) -> bool:
    """Ab 1.34.0: Benutzt Moonraker den Abschnitt so, wie ihn die Vorlage vorsieht, und für diesen Ordner? Es zählt, was Moonraker
    geladen hat, nicht was inzwischen in der Datei steht: Ohne persistent_files löscht ein Update die Python-Umgebung."""
    orig = _config(get).get("orig")
    if not isinstance(orig, dict) or not orig:
        return stand(get, ordner)["stand"] == "gleich"   # sehr altes Moonraker nennt den geladenen Stand nicht
    a = orig.get(ABSCHNITT)
    ist = {str(k).lower(): " ".join(str(v).split()) for k, v in a.items()} if isinstance(a, dict) else {}
    soll = werte(block(repo))
    return all(ist.get(k) == soll[k] for k in WICHTIG) and Path(soll["path"]).expanduser().resolve() == ordner.resolve()


def neuer_text(text: str, repo: str) -> str | None:
    """moonraker.conf mit dem Eintrag: angehängt oder an der Stelle des alten. None: steht schon richtig da."""
    b = bereiche(text)
    if len(b) > 1:
        raise Abgelehnt("Der Eintrag steht mehrfach in moonraker.conf. Bitte in Mainsail aufräumen, dann noch einmal wählen")
    nl = "\r\n" if "\r\n" in text else "\n"
    if not b:
        return text.rstrip("\r\n") + (nl * 2 if text.strip() else "") + nl.join([KOMMENTAR, *block(repo).splitlines()]) + nl
    zeilen = text.splitlines()
    von, bis = b[0]
    if not abweichend("\n".join(zeilen[von:bis]), repo):
        return None
    while bis > von + 1 and (not zeilen[bis - 1].strip() or zeilen[bis - 1].startswith(("#", ";"))):
        bis -= 1   # Leerzeilen und Kommentare vor dem nächsten Abschnitt gehören zu ihm
    rest = zeilen[bis:]
    neu = zusammenfuehren(zeilen[von:bis], repo)
    return nl.join(zeilen[:von] + neu + ([""] if rest and rest[0].strip() else []) + rest) + nl


def gelesen(text: str) -> dict[str, dict[str, str]] | None:
    """moonraker.conf lesen, wie Moonraker es tut (confighelper._parse_file): {Abschnitt: {Option: Wert}}.
    None, wenn ein Abschnitt oder eine Option doppelt steht – damit startet Moonraker nicht."""
    out: dict[str, dict[str, str]] = {}
    abschnitt = name = None
    einzug = -1
    for z in text.splitlines():
        if not z.strip() or z.lstrip()[0] in "#;":
            continue
        z = z.expandtabs(4)
        m = re.search(r" +[#;]", z)
        if m:
            z = z[:m.start()]
        z = re.sub(r" \\(#|;)", r" \1", z)
        ein = len(z) - len(z.lstrip())
        if einzug != -1 and ein > einzug:
            if abschnitt is not None and name is not None:
                out[abschnitt][name] += "\n" + z
            continue
        k = re.match(r"\s*\[([^]]+)\]", z)
        if k:
            einzug, name = -1, None
            if k.group(1).startswith("include "):
                continue   # die eingebundene Datei liest Moonraker selbst, der Abschnitt davor gilt weiter
            abschnitt = k.group(1)
            if abschnitt in out:
                return None
            out[abschnitt] = {}
            continue
        einzug = ein
        teile = re.split(r"[:=]", z, maxsplit=1)
        name = teile[0].strip().lower()
        if abschnitt is None:
            abschnitt = "DEFAULT"
            out.setdefault(abschnitt, {})
        if name in out[abschnitt]:
            return None
        out[abschnitt][name] = teile[1] if len(teile) > 1 else ""
    return out


def _ungeladen(cfg: dict, get, haupt: str, text: str) -> None:
    """Ein Neustart lädt alles, was in moonraker.conf und den eingebundenen Dateien steht – auch Änderungen von Hand, die
    Moonraker noch nie gesehen hat. Mit einem Fehler darin startet Moonraker gar nicht mehr (es fällt entgegen seiner Doku
    nicht auf die letzte funktionierende Fassung zurück, im Simulator mit v0.11 geprüft). Deshalb: Stimmen die Dateien
    außerhalb des eigenen Abschnitts nicht mit dem überein, was Moonraker geladen hat, fasst das Plugin nichts an."""
    dateien: dict[str, tuple[dict, set]] = {}
    for f in _dateien(cfg):
        name = str(f.get("filename") or "")
        if name != haupt and (not name or name.startswith("/") or ".." in name.split("/")):
            continue   # liegt außerhalb des Config-Ordners, dort liest das Plugin nicht
        inhalt = gelesen(text if name == haupt else _lesen(get, name))
        if inhalt is None:
            raise Abgelehnt(f"In {name} steht ein Abschnitt oder eine Option doppelt. Damit startet Moonraker nicht mehr. "
                            "Erst in Mainsail beheben, dann noch einmal wählen")
        dateien[name] = (inhalt, set(f.get("sections") or []))
    orig = cfg.get("orig")
    if not isinstance(orig, dict) or not orig:
        return   # sehr altes Moonraker nennt den geladenen Stand nicht
    kurz = lambda d: {str(k).lower(): " ".join(str(v).split()) for k, v in d.items()}   # noqa: E731
    # steht dieselbe Option in mehreren Dateien, gilt bei Moonraker die zuletzt gelesene: die lässt sich hier nicht zuordnen
    oft: dict[tuple[str, str], int] = {}
    for inhalt, _ in dateien.values():
        for abschnitt, optionen in inhalt.items():
            for k in optionen:
                oft[(abschnitt, k)] = oft.get((abschnitt, k), 0) + 1
    for name, (inhalt, da) in dateien.items():
        eigen = {ABSCHNITT, "DEFAULT"} if name == haupt else {"DEFAULT"}
        anders = sorted((set(inhalt) ^ da) - eigen)
        for abschnitt, optionen in inhalt.items():
            if abschnitt in eigen or abschnitt not in da:
                continue
            geladen = kurz(orig[abschnitt]) if isinstance(orig.get(abschnitt), dict) else {}
            if any(oft[(abschnitt, k)] == 1 and geladen.get(k.lower()) != v for k, v in kurz(optionen).items()):
                anders.append(abschnitt)
        if anders:
            raise Abgelehnt(f"{name} wurde geändert, seit Moonraker zuletzt gestartet ist (Abschnitt [{anders[0][:60]}]). "
                            "Moonraker erst in Mainsail neu starten. Läuft es danach, hier noch einmal wählen")


def _geladen(get, haupt: str) -> tuple[bool, str]:
    """Ob Moonraker den Abschnitt aus der echten Datei geladen hat; sonst seine Meldung dazu (erste Zeile)."""
    try:
        cfg = _config(get)
    except Abgelehnt:
        return False, ""
    if any(f.get("filename") == haupt and ABSCHNITT in (f.get("sections") or []) for f in _dateien(cfg)):
        return True, ""
    try:
        warnungen = get("/server/info")["result"].get("warnings") or []
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        warnungen = []
    return False, next((str(w).splitlines()[0][:200] for w in warnungen if "config" in str(w).lower() and str(w).strip()), "")


def _warten(get, schlafen) -> bool:
    """Warten, bis Moonraker (wieder) antwortet."""
    ende = time.monotonic() + WARTEN_S
    while True:
        try:
            get("/server/info")
            return True
        except (HttpFehler, OSError, ValueError):
            if time.monotonic() >= ende:
                return False
            schlafen(2)


def _neu_starten(get, post, schlafen) -> bool:
    """Moonraker neu starten und warten, bis es wieder antwortet."""
    try:
        post("/server/restart", {})
    except (HttpFehler, OSError, ValueError):
        pass   # die Antwort geht beim Neustart oft verloren
    schlafen(2)
    return _warten(get, schlafen)


def _platte(get) -> dict[str, str]:
    """Wo Config- und Log-Ordner auf der Platte liegen – für den Fall, dass Moonraker nach dem Neustart nicht mehr antwortet."""
    try:
        return {str(r["name"]): str(r["path"]) for r in get("/server/files/roots")["result"] if r.get("name") in ("config", "logs") and r.get("path")}
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return {}


def _log_ende(logs: str | None) -> int:
    try:
        return (Path(logs) / "moonraker.log").stat().st_size if logs else 0
    except OSError:
        return 0


def _grund(logs: str | None, ab: int) -> str:
    """Warum Moonraker nicht startet: seine letzte Fehlerzeile zur Config aus moonraker.log, nur was seit dem Neustart dazukam."""
    if not logs:
        return ""
    try:
        with (Path(logs) / "moonraker.log").open("rb") as f:
            f.seek(0, 2)
            ende = f.tell()
            f.seek(ab if ab <= ende else 0)
            text = f.read(400_000).decode("utf-8", "replace")
    except OSError:
        return ""
    treffer = re.findall(r"ConfigError: (.+)", text)
    return " ".join(treffer[-1].split())[:200] if treffer else ""


def _direkt_zurueck(ordner: str | None, haupt: str, neu: str, alt: str) -> bool:
    """Moonraker antwortet nicht mehr: die Datei auf der Platte zurücksetzen. Nur wenn dort genau das steht, was das
    Plugin eben geschrieben hat – sonst hat inzwischen jemand anderes sie geändert."""
    if not ordner:
        return False
    try:
        p = Path(ordner) / haupt
        if p.is_symlink() or not p.is_file() or p.read_bytes().decode("utf-8") != neu:
            return False
        p.write_bytes(alt.encode("utf-8"))
        return p.read_bytes().decode("utf-8") == alt
    except (OSError, ValueError):
        return False


def _update_laeuft(get) -> bool:
    try:
        return bool(get("/machine/update/status")["result"].get("busy"))
    except (HttpFehler, OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def _zurueck(get, hochladen, haupt: str, alt: str) -> bool:
    try:
        hochladen(haupt, alt)
        return _lesen(get, haupt) == alt
    except Exception:  # noqa: BLE001 – was auch immer: dann nennt das Ergebnis die Sicherung
        return False


def _pruefen(auftrag: dict, cfg: dict, haupt: str, ordner: Path | None) -> str:
    """Darf der Abschnitt hinein? → Name des Spiegels."""
    repo, eigen = str(auftrag.get("repo") or ""), eigener_spiegel(ordner)
    if not eigen:
        raise Abgelehnt("Dem Plugin fehlt die Versionsdatei. In Print Tuner einmal „Neu installieren“, dann noch einmal wählen")
    if not _REPO.match(repo) or repo != eigen:
        raise Abgelehnt("Print Tuner nennt eine andere Quelle für Updates, als dieses Plugin kennt. Erst das Plugin aktualisieren")
    if "update_manager" not in (cfg.get("config") or {}):
        raise Abgelehnt("In moonraker.conf fehlt der Abschnitt [update_manager]. Ohne ihn aktualisiert Mainsail gar nichts")
    wo = _woanders(cfg)
    if wo:
        raise Abgelehnt(f"Der Eintrag steht in {wo} und nicht in {haupt}. Dort ändert Print Tuner nichts, bitte von Hand anpassen")
    return repo


def unerwartet(e: Exception) -> dict:
    """Ergebnis, wenn das Plugin selbst stolpert: Print Tuner bekommt in jedem Fall eine Antwort."""
    return {"ok": False, "sicherung": [], "geschrieben": False, "neustart": False,
            "text": f"Unerwarteter Fehler im Plugin ({type(e).__name__}). In Mainsail nachsehen, ob moonraker.conf stimmt"}


def ausfuehren(auftrag: dict, get, post, hochladen, erlaubt: bool, druckt, schlafen=None, ordner: Path | None = None) -> dict:
    """Auftrag von Print Tuner: aktion „eintragen“ (schreiben, dann Moonraker neu starten) oder „neustart“ (nur neu
    starten). hochladen(pfad, inhalt) schreibt in den Config-Ordner. → {ok, text, sicherung, geschrieben, neustart}."""
    aus = {"ok": False, "text": "", "sicherung": [], "geschrieben": False, "neustart": False}
    aktion = auftrag.get("aktion")
    schlafen = schlafen or time.sleep
    if not erlaubt:
        return aus | {"text": "Auf dem Pi ist das Schreiben nicht erlaubt. Dort einmal „python -m print_tuner_pi schreiben an“ ausführen"}
    if aktion not in ("eintragen", "neustart"):
        return aus | {"text": "Diesen Auftrag kennt das Plugin noch nicht. Erst das Plugin aktualisieren"}
    if druckt():
        return aus | {"text": "Der Drucker druckt gerade. Nach dem Druck noch einmal wählen, vorher ändert Print Tuner nichts"}
    if _update_laeuft(get):
        return aus | {"text": "Mainsail aktualisiert gerade etwas. Danach noch einmal wählen, vorher ändert Print Tuner nichts"}
    alt = ziel = neu = None
    try:
        cfg = _config(get)
        haupt = _hauptdatei(cfg)
        if aktion == "eintragen":
            repo = _pruefen(auftrag, cfg, haupt, ordner)
        alt = _lesen(get, haupt)
        _ungeladen(cfg, get, haupt, alt)
        if aktion == "eintragen":
            if not bereiche(alt) and _in_hauptdatei(cfg):
                raise Abgelehnt("Der Eintrag steht in einer Schreibweise in moonraker.conf, die Print Tuner nicht sicher ändern kann. Bitte von Hand anpassen")
            neu = neuer_text(alt, repo)
            if neu is None and _geladen(get, haupt)[0]:
                return aus | {"ok": True, "text": "Der Eintrag steht schon richtig in moonraker.conf, und Mainsail kennt das Plugin. Nichts geändert"}
    except Abgelehnt as e:
        return aus | {"text": str(e)}
    platte = _platte(get)
    marke = _log_ende(platte.get("logs"))
    if aktion == "eintragen" and neu is not None:
        ziel = f"{SICHERUNG}/{time.strftime('%Y%m%d-%H%M%S')}/{haupt}"
        try:
            hochladen(ziel, alt)
            gesichert = _lesen(get, ziel) == alt
        except Exception:  # noqa: BLE001 – ohne Sicherung wird nichts geändert
            gesichert = False
        if not gesichert:
            return aus | {"text": "Die Sicherung von moonraker.conf ließ sich nicht anlegen. Nichts geändert"}
        aus["sicherung"] = [ziel]
        try:
            hochladen(haupt, neu)
            stimmt = _lesen(get, haupt) == neu
        except Exception:  # noqa: BLE001
            stimmt = False
        if not stimmt:
            if _zurueck(get, hochladen, haupt, alt):
                return aus | {"text": "moonraker.conf ließ sich nicht schreiben. Die Datei ist wieder wie vorher"}
            return aus | {"geschrieben": True, "text": f"moonraker.conf ließ sich nicht vollständig schreiben. Der alte Stand liegt in {ziel}"}
        aus["geschrieben"] = True
    if not _neu_starten(get, post, schlafen):
        meldung = _grund(platte.get("logs"), marke)
        if not ziel:
            return aus | {"text": f"Moonraker antwortet nach dem Neustart nicht ({meldung}). Auf dem Pi nachsehen: sudo systemctl status moonraker" if meldung
                                  else "Moonraker antwortet nach dem Neustart nicht. Auf dem Pi nachsehen: sudo systemctl status moonraker"}
        # Moonraker startet mit der geänderten Datei nicht mehr: direkt auf der Platte zurücksetzen, systemd startet es dann wieder
        if not _direkt_zurueck(platte.get("config"), haupt, neu, alt):
            return aus | {"text": f"Moonraker startet mit der geänderten moonraker.conf nicht mehr. Auf dem Pi die Sicherung {ziel} zurückkopieren und Moonraker neu starten"}
        aus["geschrieben"] = False
        if _warten(get, schlafen):
            return aus | {"text": f"Moonraker ist mit der geänderten moonraker.conf nicht mehr gestartet ({meldung}). Die Datei ist wieder wie vorher, Moonraker läuft wieder" if meldung
                                  else "Moonraker ist mit der geänderten moonraker.conf nicht mehr gestartet. Die Datei ist wieder wie vorher, Moonraker läuft wieder"}
        meldung = _grund(platte.get("logs"), marke)
        return aus | {"text": f"Moonraker startet nicht mehr, auch nicht mit der alten moonraker.conf ({meldung}). Die Datei ist wieder wie vor dem Eintragen. "
                              "Auf dem Pi nachsehen: sudo systemctl status moonraker" if meldung
                              else "Moonraker startet nicht mehr, auch nicht mit der alten moonraker.conf. Die Datei ist wieder wie vor dem Eintragen. "
                                   "Auf dem Pi nachsehen: sudo systemctl status moonraker"}
    aus["neustart"] = True
    da, meldung = _geladen(get, haupt)
    if da and ziel:
        return aus | {"ok": True, "text": f"Eingetragen und Moonraker neu gestartet: Mainsail zeigt das Plugin jetzt im Update Manager. Sicherung in {ziel}"}
    if da:
        return aus | {"ok": True, "text": "Moonraker ist neu gestartet: Mainsail zeigt das Plugin jetzt im Update Manager"}
    if not ziel:
        return aus | {"text": f"Moonraker kennt den Eintrag auch nach dem Neustart nicht ({meldung})" if meldung
                              else "Moonraker kennt den Eintrag auch nach dem Neustart nicht. In Mainsail unter Maschine nachsehen"}
    # Moonraker läuft mit seiner letzten funktionierenden Fassung weiter: alten Inhalt zurück und noch einmal starten
    if _zurueck(get, hochladen, haupt, alt) and _neu_starten(get, post, schlafen):
        return aus | {"geschrieben": False,
                      "text": f"Moonraker hat die geänderte moonraker.conf nicht angenommen ({meldung}). Die Datei ist wieder wie vorher" if meldung
                              else "Moonraker hat die geänderte moonraker.conf nicht angenommen. Die Datei ist wieder wie vorher"}
    return aus | {"text": f"Moonraker hat die geänderte moonraker.conf nicht angenommen. Der alte Stand liegt in {ziel}"}
