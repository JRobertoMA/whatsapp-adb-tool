#!/usr/bin/env python3
"""Cataloga en SQLite toda la multimedia relacionada con WhatsApp: tanto lo
que hay físicamente en el teléfono principal como lo que
msgstore.db (extraído del teléfono compañero) registra en TODOS los
chats — no solo el que se esté exportando con query_chat.py.

A diferencia de match_media.py (que resuelve un chat a la vez, bajando
los archivos), este script solo indexa: qué hay, dónde, y a qué mensaje
corresponde. Une ambas fuentes por SHA-256 (`files.hash` = archivos reales
del teléfono principal, `media_refs.file_hash_hex` = lo que msgstore.db dice que debería
existir), lo que permite:
- Detectar duplicados (mismo hash en más de una fila de `files` = copias
  físicas repetidas; mismo hash en más de una fila de `media_refs` =
  contenido reenviado en varios mensajes/chats).
- Detectar huérfanos en ambas direcciones (archivo real sin mensaje que lo
  referencie — esperable para fotos de perfil, estados, wallpapers; o
  mensaje que referencia un archivo que el teléfono principal nunca descargó).
- Acelerar futuras exportaciones: una vez escaneado el teléfono principal completo,
  match_media.py puede resolver un hash contra `files` directo
  (`--catalog`), sin ruta-directa/escaneo-de-stickers/fallback-por-fecha.

Uso:
    python3 build_media_catalog.py --db media_catalog.db --scan-device
    python3 build_media_catalog.py --db media_catalog.db \
        --scan-msgstore msgstore.db --wa-db wa.db
    python3 build_media_catalog.py --db media_catalog.db --report

Los dos escaneos son independientes y re-corribles (actualizan en vez de
duplicar): se puede refrescar solo el que haga falta.
"""
import argparse
import base64
import datetime
import sqlite3
import sys

from adb_utils import remote_scan
from media_kind import classify, classify_folder

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    hash TEXT NOT NULL,
    remote_path TEXT NOT NULL,
    size INTEGER,
    mtime INTEGER,
    root_folder TEXT,
    category TEXT,
    PRIMARY KEY (hash, remote_path)
);
CREATE INDEX IF NOT EXISTS idx_files_hash ON files(hash);
CREATE INDEX IF NOT EXISTS idx_files_category ON files(category);

CREATE TABLE IF NOT EXISTS media_refs (
    message_id INTEGER PRIMARY KEY,
    chat_row_id INTEGER,
    chat_jid TEXT,
    chat_name TEXT,
    from_me INTEGER,
    timestamp INTEGER,
    datetime TEXT,
    mime_type TEXT,
    file_path TEXT,
    file_hash_hex TEXT,
    category TEXT
);
CREATE INDEX IF NOT EXISTS idx_refs_hash ON media_refs(file_hash_hex);
CREATE INDEX IF NOT EXISTS idx_refs_chat ON media_refs(chat_row_id);
"""


def human_size(n):
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}PB"


def scan_device(con, whatsapp_root):
    media_root = f"{whatsapp_root}/Media"
    prefix = media_root + "/"
    print(f"Escaneando {media_root} en el dispositivo (hash + tamaño, sin traer archivos)...", file=sys.stderr)
    stats = {}
    scanned = remote_scan(media_root, stats=stats)
    if not scanned:
        # Mejor fallar que dejar el trabajo como "listo" con un catálogo vacío.
        raise SystemExit(
            f"El escaneo de {media_root} no encontró ningún archivo. Revisa que el teléfono "
            "principal esté conectado y desbloqueado, y que la ruta de WhatsApp sea la correcta "
            "(--whatsapp-root)."
        )
    print(f"{len(scanned)} archivos encontrados, guardando en el catálogo...", file=sys.stderr)

    rows = []
    for remote_path, info in scanned.items():
        rel = remote_path[len(prefix):] if remote_path.startswith(prefix) else remote_path
        root_folder = rel.split("/", 1)[0]
        category = classify_folder(root_folder)
        rows.append((info["hash"], remote_path, info["size"], info["mtime"], root_folder, category))

    # Re-escanear reemplaza lo que había bajo esta Media/: sin esto, archivos
    # borrados o movidos se quedaban en el catálogo y match_media.py --catalog
    # podía intentar bajar una ruta que ya no existe. Se compara el prefijo
    # con substr (no LIKE, donde "_" y "%" son comodines).
    prefix_sql = "substr(remote_path, 1, ?) = ?"
    prefix_args = (len(prefix), prefix)
    complete = stats.get("listed") == stats.get("hashed")
    with con:
        old = set(con.execute(f"SELECT hash, remote_path FROM files WHERE {prefix_sql}", prefix_args))
        if complete:
            con.execute(f"DELETE FROM files WHERE {prefix_sql}", prefix_args)
        con.executemany(
            "INSERT OR REPLACE INTO files (hash, remote_path, size, mtime, root_folder, category) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
    stale = len(old - {(r[0], r[1]) for r in rows})
    print(f"{len(rows)} archivos guardados en 'files'")
    if complete:
        print(f"{stale} entradas viejas eliminadas (archivos que ya no están en el teléfono o cambiaron)")
    else:
        print(
            f"Aviso: {stats['listed'] - stats['hashed']} archivos listados no se pudieron hashear; "
            f"no se eliminó nada del catálogo ({stale} entradas podrían estar desactualizadas). "
            "Vuelve a escanear para limpiarlo.",
            file=sys.stderr,
        )


def scan_msgstore(con, msgstore_path, wa_db_path):
    contact_names = {}
    if wa_db_path:
        wa = sqlite3.connect(wa_db_path)
        for jid, name in wa.execute("SELECT jid, display_name FROM wa_contacts"):
            contact_names[jid] = name
        wa.close()

    msg = sqlite3.connect(msgstore_path)
    cur = msg.execute(
        """
        SELECT m._id, m.chat_row_id, c.subject, j.raw_string, m.from_me,
               m.timestamp, mm.mime_type, mm.file_path, mm.file_hash
        FROM message m
        JOIN message_media mm ON mm.message_row_id = m._id
        JOIN chat c ON c._id = m.chat_row_id
        JOIN jid j ON j._id = c.jid_row_id
        """
    )

    rows = []
    for msg_id, chat_row_id, subject, raw_jid, from_me, ts, mime_type, file_path, file_hash_b64 in cur:
        file_hash_hex = base64.b64decode(file_hash_b64).hex() if file_hash_b64 else None
        chat_name = subject or contact_names.get(raw_jid) or raw_jid
        dt = datetime.datetime.fromtimestamp(ts / 1000).isoformat() if ts else None
        category = classify(mime_type, file_path)
        rows.append((
            msg_id, chat_row_id, raw_jid, chat_name, from_me, ts, dt,
            mime_type, file_path, file_hash_hex, category,
        ))
    msg.close()

    con.executemany(
        """
        INSERT OR REPLACE INTO media_refs
            (message_id, chat_row_id, chat_jid, chat_name, from_me, timestamp,
             datetime, mime_type, file_path, file_hash_hex, category)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    con.commit()
    print(f"{len(rows)} referencias de multimedia guardadas en 'media_refs' "
          f"({len(set(r[1] for r in rows))} chats)")


def report(con):
    print("== Archivos reales en el teléfono principal, por categoría ==")
    for category, count, total in con.execute(
        "SELECT category, COUNT(*), SUM(size) FROM files GROUP BY category ORDER BY SUM(size) DESC"
    ):
        print(f"  {category:12s} {count:6d} archivos  {human_size(total)}")

    print("\n== Referencias de mensajes (msgstore.db), por categoría ==")
    for category, count in con.execute(
        "SELECT category, COUNT(*) FROM media_refs GROUP BY category ORDER BY COUNT(*) DESC"
    ):
        print(f"  {category:12s} {count:6d} referencias")

    dup_files = con.execute(
        "SELECT COUNT(*), SUM(cnt - 1) FROM (SELECT hash, COUNT(*) cnt FROM files GROUP BY hash HAVING cnt > 1)"
    ).fetchone()
    print(f"\nArchivos físicos duplicados (mismo contenido, más de una copia en disco): "
          f"{dup_files[0] or 0} hashes, {dup_files[1] or 0} copias de más")

    dup_refs = con.execute(
        """SELECT COUNT(*), SUM(cnt - 1) FROM (
               SELECT file_hash_hex, COUNT(*) cnt FROM media_refs
               WHERE file_hash_hex IS NOT NULL GROUP BY file_hash_hex HAVING cnt > 1
           )"""
    ).fetchone()
    print(f"Contenido reenviado (mismo hash en varios mensajes/chats): "
          f"{dup_refs[0] or 0} hashes, {dup_refs[1] or 0} reenvíos")

    orphans = con.execute(
        """SELECT COUNT(*), SUM(size) FROM files
           WHERE hash NOT IN (SELECT file_hash_hex FROM media_refs WHERE file_hash_hex IS NOT NULL)"""
    ).fetchone()
    print(f"\nArchivos en el teléfono principal sin mensaje que los referencie (huérfanos): "
          f"{orphans[0] or 0} archivos, {human_size(orphans[1])}")

    missing = con.execute(
        """SELECT COUNT(*) FROM media_refs
           WHERE file_hash_hex IS NOT NULL AND file_hash_hex NOT IN (SELECT hash FROM files)"""
    ).fetchone()[0]
    print(f"Mensajes cuyo archivo el teléfono principal nunca descargó: {missing}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="media_catalog.db", help="archivo SQLite del catálogo")
    parser.add_argument("--scan-device", action="store_true", help="escanea Media/ en el teléfono principal por ADB")
    parser.add_argument(
        "--whatsapp-root",
        default="/sdcard/Android/media/com.whatsapp/WhatsApp",
        help="carpeta raíz de WhatsApp en el teléfono principal",
    )
    parser.add_argument("--scan-msgstore", metavar="msgstore.db", help="indexa TODOS los chats de este msgstore.db")
    parser.add_argument("--wa-db", help="wa.db (contactos), opcional, para chat_name en chats 1 a 1")
    parser.add_argument("--report", action="store_true", help="imprime un resumen del catálogo ya construido")
    args = parser.parse_args()

    if not (args.scan_device or args.scan_msgstore or args.report):
        parser.error("nada que hacer: pasa --scan-device, --scan-msgstore y/o --report")

    con = sqlite3.connect(args.db)
    con.executescript(SCHEMA)

    if args.scan_device:
        scan_device(con, args.whatsapp_root)
    if args.scan_msgstore:
        scan_msgstore(con, args.scan_msgstore, args.wa_db)
    if args.report:
        report(con)

    con.close()


if __name__ == "__main__":
    main()
