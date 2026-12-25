#!/usr/bin/env bash
# print-tuner-pi installieren (oder mit --entfernen deinstallieren). Läuft als der Nutzer, unter dem Klipper läuft.
#
#   curl -fsSL __PRINT_TUNER_URL__/api/pi/v1/install.sh | bash -s -- <KOPPLUNGSCODE>
#   curl -fsSL __PRINT_TUNER_URL__/api/pi/v1/install.sh | bash -s -- --entfernen
#
# Was passiert (jede Zeile „▶“ ist ein Schritt – Print Tuner zeigt sie später live an):
#   Plugin nach ~/print-tuner-pi, eigene Python-Umgebung, mit Print Tuner koppeln (Token nur in ~/.config, nicht im
#   Config-Ordner), systemd-Dienst print-tuner-pi, Eintrag in moonraker.asvc, Menüeintrag in Mainsail. Kennt Moonraker den
#   Dienst noch nicht, startet er am Ende einmal neu (nie während eines Drucks, Klipper läuft weiter).
#   Die Klipper-Config wird nur gelesen, nie geändert.
# shellcheck disable=SC1111
set -euo pipefail

{ # Ab 1.27.0 liest bash das ganze Skript, bevor es etwas tut: Reißt „curl … | bash“ mittendrin ab, passiert nichts Halbes

URL="__PRINT_TUNER_URL__"
ZIEL="$HOME/print-tuner-pi"
DIENST="print-tuner-pi"
DATA="${PRINTER_DATA:-$HOME/printer_data}"

schritt() { echo "▶ $*"; }
ok()      { echo "✓ $*"; }
fail()    { echo "✗ $*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || fail "Bitte nicht als root ausführen, sondern als der Nutzer, unter dem Klipper läuft"
[ -d "$DATA/config" ] || fail "Kein Klipper-Datenordner unter $DATA (andere Lage: PRINTER_DATA=/pfad setzen)"
command -v python3 >/dev/null || fail "python3 fehlt"
python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || fail "Python 3.9 oder neuer nötig"
command -v sudo >/dev/null || fail "sudo fehlt (für den systemd-Dienst nötig)"
# landet in der systemd-Unit – dort trennen Leerzeichen und % hat eine Bedeutung
[[ "$ZIEL" =~ ^[A-Za-z0-9/_.-]+$ ]] || fail "Ungewöhnlicher Pfad $ZIEL – Home-Ordner mit Leerzeichen oder Sonderzeichen wird nicht unterstützt"
NUTZER="$(id -un)"

if [ "${1:-}" = "--entfernen" ]; then
  schritt "Dienst stoppen und entfernen"
  sudo systemctl disable --now "$DIENST" 2>/dev/null || true
  sudo rm -f "/etc/systemd/system/$DIENST.service" "/etc/systemd/system/$DIENST-update.service" && sudo systemctl daemon-reload
  schritt "Menüeintrag und moonraker.asvc"
  [ -x "$ZIEL/venv/bin/python" ] && (cd "$ZIEL" && venv/bin/python -m print_tuner_pi menue --config "$DATA/config" --entfernen) || true
  [ -f "$DATA/moonraker.asvc" ] && sed -i "/^$DIENST\$/d; /^$DIENST-update\$/d" "$DATA/moonraker.asvc" || true
  schritt "Dateien entfernen"
  rm -rf "$ZIEL" "$HOME/.config/print-tuner-pi"
  ok "print-tuner-pi entfernt – in Print Tuner beim Drucker im Reiter „Plugin“ noch „Trennen“ wählen"
  exit 0
fi

CODE="${1:-}"
[ -n "$CODE" ] || fail "Kopplungscode fehlt (in Print Tuner beim Drucker im Reiter „Plugin“ erzeugen)"

schritt "Plugin von Print Tuner laden"
TMP="$(mktemp -d)"; trap 'rm -rf "$TMP"' EXIT
curl -fsSL "$URL/api/pi/v1/paket.tar.gz" -o "$TMP/paket.tar.gz" || fail "Print Tuner unter $URL nicht erreichbar"
tar -xzf "$TMP/paket.tar.gz" -C "$TMP"
ok "Plugin geladen"

# Ab 1.24.0: erst die Pakete, dann die Dateien. Klappt das Laden nicht (kein Internet), läuft ein vorhandenes Plugin
# unverändert weiter, statt nach dem nächsten Neustart mit neuen Dateien und alten Paketen zu scheitern.
schritt "Python-Umgebung einrichten"
mkdir -p "$ZIEL"
[ -x "$ZIEL/venv/bin/python" ] || python3 -m venv "$ZIEL/venv" || fail "python3-venv fehlt (sudo apt install python3-venv)"
"$ZIEL/venv/bin/pip" install -q --disable-pip-version-check --require-hashes -r "$TMP/print-tuner-pi/requirements.txt" \
  || fail "Python-Pakete ließen sich nicht laden (Internet am Pi?). Ein schon installiertes Plugin läuft unverändert weiter"
(cd "$TMP/print-tuner-pi" && "$ZIEL/venv/bin/python" -B -c 'import print_tuner_pi.agent') \
  || fail "Diese Plugin-Version startet auf dem Pi nicht. Ein schon installiertes Plugin läuft unverändert weiter"
ok "Python-Umgebung bereit"

schritt "Plugin nach $ZIEL kopieren"
# Ab 1.27.0: erst fertig auf der SD-Karte, dann tauschen. Ein Abriss oder Stromausfall mittendrin ließ sonst ein halbes Plugin zurück
rm -rf "$ZIEL/print_tuner_pi.neu"
mv "$TMP/print-tuner-pi/print_tuner_pi" "$TMP/neu"
cp -a "$TMP/neu" "$ZIEL/print_tuner_pi.neu"
cp -a "$TMP/print-tuner-pi/." "$ZIEL/"
sync
rm -rf "$ZIEL/print_tuner_pi"
mv "$ZIEL/print_tuner_pi.neu" "$ZIEL/print_tuner_pi"
sync
ok "Plugin in $ZIEL"

schritt "Mit Print Tuner koppeln"
(cd "$ZIEL" && venv/bin/python -m print_tuner_pi koppeln --server "$URL" --code "$CODE") || fail "Koppeln fehlgeschlagen"

schritt "systemd-Dienst einrichten"
sudo tee "/etc/systemd/system/$DIENST.service" >/dev/null <<EOF
[Unit]
Description=Print Tuner – Verbindung zu Klipper/Moonraker (nur lesend)
After=network-online.target moonraker.service
# ab Plugin 1.34.0: Nur weil er hier steht, lädt systemd den Update-Dienst. Moonraker startet keinen, den systemd nicht geladen hat
Before=$DIENST-update.service
Wants=network-online.target

[Service]
User=$NUTZER
WorkingDirectory=$ZIEL
ExecStart=$ZIEL/venv/bin/python -m print_tuner_pi laufen
Restart=always
RestartSec=10
# nur lesen: kein Schreiben ins System oder ins Home, keine Rechteausweitung
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
# Klipper schreibt Input-Shaper-Messungen nach /tmp: das echte /tmp sehen, aber nur lesen
PrivateTmp=false
ReadOnlyPaths=/tmp
PrivateDevices=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX AF_NETLINK

[Install]
WantedBy=multi-user.target
EOF
# ab Plugin 1.14.0: Update-Dienst – tut nur etwas nach Freigabe auf dem Pi (python -m print_tuner_pi aktualisieren an).
# Der Hauptdienst startet ihn über Moonraker, wenn Print Tuner eine neuere Version mitbringt; er darf nur $ZIEL ändern.
sudo tee "/etc/systemd/system/$DIENST-update.service" >/dev/null <<EOF
[Unit]
Description=Print Tuner – Plugin aktualisieren (nur nach Freigabe auf dem Pi)
After=network-online.target

[Service]
Type=oneshot
User=$NUTZER
WorkingDirectory=$ZIEL
ExecStart=$ZIEL/venv/bin/python -m print_tuner_pi aktualisieren jetzt
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=$ZIEL
PrivateTmp=true
PrivateDevices=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
EOF
sudo systemctl daemon-reload
sudo systemctl enable "$DIENST" >/dev/null 2>&1
# immer neu starten: bei einer Aktualisierung liefe sonst der alte Code mit dem alten (jetzt ungültigen) Zugang weiter
sudo systemctl restart "$DIENST"
ok "Dienst $DIENST läuft"

schritt "Moonraker darf den Dienst verwalten (moonraker.asvc)"
touch "$DATA/moonraker.asvc"
grep -qx "$DIENST" "$DATA/moonraker.asvc" || echo "$DIENST" >> "$DATA/moonraker.asvc"
grep -qx "$DIENST-update" "$DATA/moonraker.asvc" || echo "$DIENST-update" >> "$DATA/moonraker.asvc"
ok "moonraker.asvc"

schritt "Menüeintrag in Mainsail"
(cd "$ZIEL" && venv/bin/python -m print_tuner_pi menue --config "$DATA/config")

schritt "Erste Übertragung"
(cd "$ZIEL" && venv/bin/python -m print_tuner_pi einmal) || echo "⚠️ Erste Übertragung nicht geklappt – der Dienst versucht es weiter"

schritt "Moonraker den Update-Dienst zeigen"
(cd "$ZIEL" && venv/bin/python -m print_tuner_pi dienste) || true

ok "Fertig. Mainsail neu laden – im Menü steht jetzt „Print Tuner“."
exit 0
}
