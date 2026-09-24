#!/usr/bin/env bash
# Extrae msgstore.db (mensajes, sin cifrar) y wa.db (contactos) desde un
# Android rooteado vinculado como dispositivo compañero de WhatsApp
# (Ajustes > Dispositivos vinculados > Vincular un dispositivo).
#
# Requiere: adb conectado a un dispositivo con acceso root (su), con
# WhatsApp ya vinculado y con la sincronización de historial completada.
# Con varios teléfonos conectados, elige cuál con ANDROID_SERIAL=<serial>.
set -euo pipefail

OUT_DIR="${1:-.}"
mkdir -p "$OUT_DIR"

SRC=/data/data/com.whatsapp/databases
# Área intermedia privada: /data/local/tmp no es accesible para otras apps
# (a diferencia de /sdcard, que cualquier app con permiso de almacenamiento
# puede leer). La carpeta y los archivos quedan a nombre del usuario `shell`
# de adb con permisos 700/600, así solo adb puede traerlos.
STAGE="/data/local/tmp/wa_extract_$$"

cleanup() {
    adb shell "su -c 'rm -rf $STAGE'" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Se detiene la app para congelar el estado: msgstore.db usa WAL, y copiar
# los archivos mientras WhatsApp sigue escribiendo produce una base
# corrupta ("database disk image is malformed").
adb shell "su -c 'am force-stop com.whatsapp'"
sleep 1

adb shell "su -c 'mkdir -m 700 $STAGE && chown shell:shell $STAGE'"

# msgstore.db es obligatorio; el resto es opcional: el WAL/SHM pueden no
# existir si WhatsApp ya consolidó la base, y wa.db solo aporta nombres.
REQUIRED="msgstore.db"
OPTIONAL="msgstore.db-wal msgstore.db-shm wa.db"

copy_and_pull() {
    local f="$1"
    adb shell "su -c 'cp $SRC/$f $STAGE/$f && chown shell:shell $STAGE/$f && chmod 600 $STAGE/$f'" >/dev/null 2>&1 \
        && adb pull "$STAGE/$f" "$OUT_DIR/" >/dev/null 2>&1
}

for f in $REQUIRED; do
    if ! copy_and_pull "$f"; then
        echo "ERROR: no se pudo copiar $f. Revisa que el teléfono tenga root y WhatsApp vinculado." >&2
        exit 1
    fi
done

pulled="$REQUIRED"
for f in $OPTIONAL; do
    if copy_and_pull "$f"; then
        pulled="$pulled $f"
    else
        echo "Aviso: no se copió $f (puede no existir)." >&2
    fi
done

echo "Extraído en $OUT_DIR/: $pulled"
