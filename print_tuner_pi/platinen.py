"""Steuerplatinen (MCUs) und angeschlossene Geräte über Moonraker auslesen – nur lesend.

- Klipper-Statusobjekte `mcu` und `mcu <name>`: Firmware-Stand, Chip, Takt, Build-Einstellungen (mcu_kconfig),
  Verbindungsstatistik (klipper3d.org/Status_Reference.html#mcu)
- Moonraker /machine/peripherals/usb und /serial: was am Pi steckt, auch Platinen im Flash-Modus
"""
from __future__ import annotations

FELDER = ["mcu_version", "mcu_build_versions", "mcu_constants", "mcu_kconfig", "last_stats"]
STATISTIK = ("bytes_retransmit", "bytes_invalid", "retransmit_seq", "srtt", "rttvar", "freq", "mcu_awake",
             "mcu_task_avg", "mcu_task_stddev")
MAX_MCUS, MAX_GERAETE = 20, 64


def _r(antwort):
    """Moonraker antwortet per HTTP mit {"result": …}."""
    return antwort.get("result", antwort) if isinstance(antwort, dict) else antwort


def _t(wert, laenge: int) -> str:
    return str(wert if wert is not None else "")[:laenge]


def mcus(get, post) -> list[dict]:
    objekte = _r(get("/printer/objects/list")).get("objects", [])
    namen = [o for o in objekte if o == "mcu" or o.startswith("mcu ")][:MAX_MCUS]
    if not namen:
        return []
    status = _r(post("/printer/objects/query", {"objects": {n: FELDER for n in namen}})).get("status", {})
    out = []
    for n in namen:
        s = status.get(n) or {}
        k = s.get("mcu_constants") or {}
        st = s.get("last_stats") or {}
        takt = k.get("CLOCK_FREQ")
        out.append({
            "name": n[4:] if n != "mcu" else "mcu",
            "chip": _t(k.get("MCU"), 40),
            "takt": int(takt) if isinstance(takt, (int, float)) else None,
            "version": _t(s.get("mcu_version"), 100),
            "build": _t(s.get("mcu_build_versions"), 300),
            "kconfig": _t(s.get("mcu_kconfig"), 8000) or None,
            "statistik": {x: st[x] for x in STATISTIK if isinstance(st.get(x), (int, float))},
        })
    return out


def geraete(get) -> dict:
    """USB- und serielle Geräte. Ältere Moonraker ohne diese Endpunkte → leere Listen."""
    usb, seriell = [], []
    try:
        for g in _r(get("/machine/peripherals/usb")).get("usb_devices", [])[:MAX_GERAETE]:
            usb.append({"vendor_id": _t(g.get("vendor_id"), 8), "product_id": _t(g.get("product_id"), 8),
                        "hersteller": _t(g.get("manufacturer"), 100), "produkt": _t(g.get("product"), 100),
                        "seriennummer": _t(g.get("serial"), 100), "ort": _t(g.get("usb_location"), 40),
                        "klasse": _t(g.get("class"), 40), "beschreibung": _t(g.get("description"), 100)})
    except Exception:  # noqa: BLE001 – Endpunkt fehlt oder Moonraker zu alt
        pass
    try:
        for g in _r(get("/machine/peripherals/serial")).get("serial_devices", [])[:MAX_GERAETE]:
            seriell.append({"pfad_id": _t(g.get("path_by_id"), 200), "pfad": _t(g.get("device_path"), 100),
                            "typ": _t(g.get("device_type"), 20), "ort": _t(g.get("usb_location"), 40)})
    except Exception:  # noqa: BLE001
        pass
    video = {}
    try:   # Moonraker /machine/peripherals/video: v4l2_devices (USB/CSI über V4L2) und libcamera_devices (Pi-Kameras)
        r = _r(get("/machine/peripherals/video"))
        video = {"v4l2": [{"name": _t(g.get("camera_name") or g.get("device_name"), 100), "pfad": _t(g.get("device_path"), 100),
                           "usb": _t(g.get("usb_location"), 40), "treiber": _t(g.get("driver_name"), 40)}
                          for g in (r.get("v4l2_devices") or [])[:MAX_GERAETE]],
                 "libcamera": [{"id": _t(g.get("libcamera_id"), 100), "modell": _t(g.get("model"), 60)}
                               for g in (r.get("libcamera_devices") or [])[:MAX_GERAETE]]}
    except Exception:  # noqa: BLE001 – Moonraker vor Video-Peripherie
        pass
    return {"usb": usb, "seriell": seriell, **({"video": video} if video else {})}


def lesen(get, post) -> dict:
    """Ab 1.30.0 kommen die Geräte am USB auch dann, wenn Klipper gerade nicht antwortet: Eine Platine, die im Bootloader auf
    Klipper wartet, sieht Print Tuner nur dort."""
    g = geraete(get)
    try:
        return {"mcus": mcus(get, post), **g}
    except Exception:  # noqa: BLE001 – Klipper gerade nicht bereit
        if not (g["usb"] or g["seriell"]):      # dann fehlt Moonraker selbst: beim nächsten Mal
            raise
        return {"mcus": [], **g}
