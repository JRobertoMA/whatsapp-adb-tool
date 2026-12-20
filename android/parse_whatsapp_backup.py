#!/usr/bin/env python3
"""Parsea un backup oficial de WhatsApp (Ajustes > Chats > Historial de
chats > Exportar chat > "sin multimedia") y lo importa a media_catalog.db
en una tabla `backup_messages`.

El backup solo trae el *nombre* de cada adjunto, no un hash — la única
forma de recuperar el archivo real es buscar ese nombre por coincidencia
exacta contra lo que build_media_catalog.py --scan-device ya catalogó del
dispositivo (tabla `files`, columna `remote_path`). Por eso este script
necesita que el catálogo ya exista y esté razonablemente actualizado; no
toca `adb` ni pide ningún dispositivo conectado.

Uso:
    python3 parse_whatsapp_backup.py "Chat de WhatsApp con Ana.txt" \
        --me "Beto" --chat-row-id 42 --db media_catalog.db

    # o dejando que infiera "tú" (el remitente que no es el contacto):
    python3 parse_whatsapp_backup.py "Chat de WhatsApp con Ana.txt" \
        --chat-name Ana --chat-row-id 42 --db media_catalog.db

    # generar un media_index.json (mismo formato que query_chat.py) con lo
    # que el backup ya resolvió, para pasárselo a match_media.py:
    python3 parse_whatsapp_backup.py --export-media-index --chat-row-id 42 \
        --db media_catalog.db --out media_index.json
"""
import argparse
import datetime
import json
import os
import re
import sqlite3

# Encabezado de cada mensaje: "23/02/24 21:50 - ". Según el teléfono y su
# configuración también aparece como "23/2/2024, 9:50 p. m. - ": coma tras la
# fecha, año de 4 dígitos, día/mes/hora de un dígito y reloj de 12 horas. Los
# espacios alrededor de "p. m." a veces son \u00a0 o \u202f (espacio fino), no
# espacios normales. El orden siempre se toma como día/mes (exports en español).
_SP = "[ \u00a0\u202f]"
LINE_RE = re.compile(
    rf"^(\d{{1,2}})/(\d{{1,2}})/(\d{{4}}|\d{{2}}),?{_SP}(\d{{1,2}}):(\d{{2}})"
    rf"(?:{_SP}*([ap])\.?{_SP}?m\.?)?{_SP}-{_SP}(.*)$",
    re.IGNORECASE,
)
SENDER_RE = re.compile(r"^([^:]*?): (.*)$")
ATTACHMENT_RE = re.compile(r"^‎?(.+) \(archivo adjunto\)$")
DELETED_RE = re.compile(r"^(Se eliminó este mensaje\.|Eliminaste este mensaje\.)$")
EDITED_SUFFIX = "<Se editó este mensaje.>"
MEDIA_OMITTED = "<Multimedia omitido>"

# Basado en los prefijos/extensiones que WhatsApp genera. ".was" es un caso
# real (no un typo): algunos stickers quedan guardados en el dispositivo con
# esa extensión en vez de ".webp".
EXT_CATEGORY = {
    "webp": "stickers", "was": "stickers",
    "jpg": "imagenes", "jpeg": "imagenes", "png": "imagenes",
    "mp4": "videos",
    "opus": "notas_voz",
    "mp3": "audio", "m4a": "audio", "aac": "audio",
    "pdf": "documentos", "doc": "documentos", "docx": "documentos",
    "xls": "documentos", "xlsx": "documentos", "vcf": "documentos",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS backup_messages (
    chat_row_id INTEGER NOT NULL,
    chat_name TEXT NOT NULL,
    sender TEXT,
    datetime TEXT NOT NULL,
    from_me INTEGER NOT NULL DEFAULT -1,
    text TEXT NOT NULL DEFAULT '',
    attachment_filename TEXT NOT NULL DEFAULT '',
    occurrence INTEGER NOT NULL DEFAULT 0,
    attachment_category TEXT,
    is_deleted INTEGER NOT NULL DEFAULT 0,
    is_edited INTEGER NOT NULL DEFAULT 0,
    media_omitted INTEGER NOT NULL DEFAULT 0,
    source_file TEXT NOT NULL,
    resolved_hash TEXT,
    resolved_path TEXT,
    ambiguous INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (chat_row_id, datetime, from_me, text, attachment_filename, occurrence)
);
CREATE INDEX IF NOT EXISTS idx_backup_chat ON backup_messages(chat_row_id);
"""


CATALOG_MISSING = (
    "{db} no tiene el catálogo de archivos del teléfono principal (tabla `files`). "
    "Primero escanea el teléfono principal: build_media_catalog.py --scan-device, "
    "o en la interfaz web, Catálogo → Escanear el teléfono principal."
)


def _has_table(con, name):
    return con.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone() is not None


def open_catalog(db_path):
    """Abre el catálogo solo si ya tiene la tabla `files`. Sin esta
    comprobación, sqlite3.connect creaba un media_catalog.db con solo
    backup_messages, y desde ahí todo lo que daba por hecho la tabla `files`
    (match_media.py --catalog, la página Catálogo) fallaba."""
    if not os.path.isfile(db_path):
        raise SystemExit(CATALOG_MISSING.format(db=db_path))
    con = sqlite3.connect(db_path)
    if not _has_table(con, "files"):
        con.close()
        raise SystemExit(CATALOG_MISSING.format(db=db_path))
    return con


def ensure_sender_column(con):
    """Bases importadas antes de que existiera `sender`: se agrega la columna
    (queda NULL en las filas viejas hasta que se re-importe el backup)."""
    cols = {row[1] for row in con.execute("PRAGMA table_info(backup_messages)")}
    if "sender" not in cols:
        con.execute("ALTER TABLE backup_messages ADD COLUMN sender TEXT")


def _header_datetime(day, month, year, hour, minute, ampm):
    year = int(year)
    if year < 100:
        year += 2000
    hour = int(hour)
    if ampm:
        if hour == 12:
            hour = 0
        if ampm.lower() == "p":
            hour += 12
    return datetime.datetime(year, int(month), int(day), hour, int(minute))


def classify_by_extension(filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return EXT_CATEGORY.get(ext, "documentos")


def parse_backup(path):
    """Devuelve una lista de mensajes (dicts, sin from_me todavía — eso se
    resuelve aparte con resolve_me()/apply_from_me(), porque para inferir
    "tú" automáticamente hace falta ver primero todos los remitentes).
    Las líneas de continuación (mensajes multilínea) se anexan al mensaje
    anterior con salto de línea."""
    messages = []
    current = None

    # utf-8-sig: algunos exports empiezan con BOM, y sin quitarlo la primera
    # línea no coincide con LINE_RE.
    with open(path, encoding="utf-8-sig") as f:
        for raw_line in f:
            line = raw_line.rstrip("\r\n")
            m = LINE_RE.match(line)
            dt = None
            if m:
                try:
                    dt = _header_datetime(*m.groups()[:6])
                except ValueError:
                    dt = None  # parece encabezado pero no es una fecha real
            if dt is not None:
                if current is not None:
                    messages.append(current)
                rest = m.group(7)
                sm = SENDER_RE.match(rest)
                sender, text = sm.groups() if sm else (None, rest)
                current = {
                    "datetime": dt.isoformat(),
                    "sender": sender,
                    "from_me": None,
                    "text": text,
                    "attachment_filename": None,
                    "attachment_category": None,
                    "is_deleted": False,
                    "is_edited": False,
                    "media_omitted": False,
                }
            elif current is not None:
                current["text"] = f"{current['text']}\n{line}" if current["text"] else line

        if current is not None:
            messages.append(current)

    if not messages:
        raise SystemExit(
            f"No se reconoció ningún mensaje en {path}. Cada mensaje debe empezar como "
            f"'23/02/24 21:50 - Nombre: texto' (también se aceptan '23/2/2024, 9:50 p. m. - ')."
        )

    for msg in messages:
        text = msg["text"] or ""
        if text.endswith(EDITED_SUFFIX):
            msg["is_edited"] = True
            text = text[: -len(EDITED_SUFFIX)].rstrip()
            msg["text"] = text
        if DELETED_RE.match(text):
            msg["is_deleted"] = True
        # La foto/video enviado con texto (o un medio omitido con caption)
        # queda como la línea del marcador seguida de una línea de
        # continuación con el caption — el marcador solo puede estar en la
        # primera línea, nunca en el resto.
        first_line = text.split("\n", 1)[0]
        if first_line == MEDIA_OMITTED:
            msg["media_omitted"] = True
        am = ATTACHMENT_RE.match(first_line)
        if am:
            filename = am.group(1)
            msg["attachment_filename"] = filename
            msg["attachment_category"] = classify_by_extension(filename)

    return messages


def resolve_me(messages, me=None, chat_name=None):
    """Devuelve el remitente ("tú") a usar para calcular from_me. Si no se
    da --me explícito, se infiere como el único remitente distinto de
    --chat-name (falla si hay ambigüedad, p. ej. un chat grupal con más de
    dos remitentes)."""
    if me:
        return me
    if not chat_name:
        raise SystemExit("Especifica --me o --chat-name")
    senders = {m["sender"] for m in messages if m["sender"]}
    others = senders - {chat_name}
    if len(others) == 1:
        return next(iter(others))
    raise SystemExit(
        f"No se pudo inferir automáticamente quién eres: remitentes distintos de "
        f"{chat_name!r} son {sorted(others)} — pasa --me explícito."
    )


def apply_from_me(messages, me):
    for msg in messages:
        msg["from_me"] = 1 if msg["sender"] == me else (0 if msg["sender"] is not None else None)


def load_file_index(con):
    """{basename: {hash: remote_path}} a partir de la tabla `files` del
    catálogo (build_media_catalog.py --scan-device)."""
    index = {}
    for hash_, remote_path in con.execute("SELECT hash, remote_path FROM files"):
        index.setdefault(os.path.basename(remote_path), {})[hash_] = remote_path
    return index


def resolve_attachment(index, filename):
    """(hash, remote_path, ambiguo) — ambiguo=True si el nombre coincide con
    más de un contenido distinto en el catálogo (no se resuelve a ciegas)."""
    entry = index.get(filename)
    if not entry:
        return None, None, False
    if len(entry) == 1:
        (hash_, remote_path), = entry.items()
        return hash_, remote_path, False
    return None, None, True


def import_backup(db_path, txt_path, chat_row_id, me=None, chat_name_hint=None):
    con = open_catalog(db_path)  # antes de parsear: falla rápido y sin crear nada
    messages = parse_backup(txt_path)
    me = resolve_me(messages, me=me, chat_name=chat_name_hint)
    apply_from_me(messages, me)
    chat_name = next(
        (m["sender"] for m in messages if m["sender"] and m["sender"] != me),
        chat_name_hint or f"chat_{chat_row_id}",
    )

    con.executescript(SCHEMA)
    ensure_sender_column(con)
    file_index = load_file_index(con)

    # El export de WhatsApp solo tiene precisión de minuto: si el mismo
    # remitente reenvía el mismo archivo dos veces en el mismo minuto (pasa
    # seguido con stickers), (datetime, from_me, text, attachment_filename)
    # no alcanza para distinguirlos. `occurrence` desempata por orden de
    # aparición en el archivo — repetible entre corridas (mismo archivo,
    # mismo orden), así que re-importar sigue sin duplicar filas.
    seen = {}
    rows = []
    resolved = ambiguous = 0
    for m in messages:
        resolved_hash = resolved_path = None
        is_ambiguous = False
        if m["attachment_filename"]:
            resolved_hash, resolved_path, is_ambiguous = resolve_attachment(
                file_index, m["attachment_filename"]
            )
            if resolved_hash:
                resolved += 1
            if is_ambiguous:
                ambiguous += 1
        key = (m["datetime"], m["from_me"], m["text"] or "", m["attachment_filename"] or "")
        occurrence = seen.get(key, 0)
        seen[key] = occurrence + 1
        rows.append((
            chat_row_id, chat_name, m["sender"], m["datetime"],
            -1 if m["from_me"] is None else m["from_me"],
            m["text"] or "", m["attachment_filename"] or "", occurrence, m["attachment_category"],
            int(m["is_deleted"]), int(m["is_edited"]), int(m["media_omitted"]),
            os.path.basename(txt_path), resolved_hash, resolved_path, int(is_ambiguous),
        ))

    con.executemany(
        """
        INSERT OR REPLACE INTO backup_messages
            (chat_row_id, chat_name, sender, datetime, from_me, text, attachment_filename, occurrence,
             attachment_category, is_deleted, is_edited, media_omitted, source_file,
             resolved_hash, resolved_path, ambiguous)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    con.commit()
    con.close()

    total_attachments = sum(1 for m in messages if m["attachment_filename"])
    deleted = sum(1 for m in messages if m["is_deleted"])
    edited = sum(1 for m in messages if m["is_edited"])
    omitted = sum(1 for m in messages if m["media_omitted"])
    sin_encontrar = total_attachments - resolved - ambiguous

    print(f"{len(messages)} mensajes parseados de {txt_path}")
    print(f"{deleted} eliminados, {edited} editados, {omitted} con multimedia omitida al exportar")
    print(
        f"{total_attachments} adjuntos referenciados: {resolved} resueltos contra el catálogo, "
        f"{ambiguous} ambiguos (mismo nombre, contenido distinto), {sin_encontrar} sin encontrar"
    )
    print(f"Guardado en backup_messages ({db_path}), chat_row_id={chat_row_id}, chat_name={chat_name!r}")


def export_media_index(db_path, chat_row_id, out_path):
    """Genera un media_index.json (mismo formato que query_chat.py) a partir
    de lo que ya se importó en backup_messages y resolvió contra el
    catálogo — listo para pasárselo a match_media.py --catalog, que
    lo resuelve directo sin ruta-directa/escaneo-de-stickers/fallback."""
    if not os.path.isfile(db_path):
        raise SystemExit(f"No existe {db_path}: importa primero el backup .txt de este chat.")
    con = sqlite3.connect(db_path)
    if not _has_table(con, "backup_messages"):
        con.close()
        raise SystemExit(f"{db_path} no tiene backups importados: importa primero el .txt de este chat.")
    ensure_sender_column(con)
    rows = con.execute(
        """
        SELECT datetime, from_me, COALESCE(sender, chat_name), attachment_filename,
               attachment_category, resolved_hash
        FROM backup_messages
        WHERE chat_row_id = ? AND attachment_filename != '' AND resolved_hash IS NOT NULL
        """,
        (chat_row_id,),
    ).fetchall()
    con.close()

    entries = [
        {
            "message_id": None,
            "timestamp": None,
            "datetime": dt,
            # Remitente de cada mensaje (en grupos, cada participante). Filas
            # importadas antes de que existiera `sender` caen al chat_name.
            "sender": "Yo" if from_me == 1 else sender,
            "file_hash_b64": None,
            "file_hash_hex": resolved_hash,
            "enc_file_hash_b64": None,
            "file_length": None,
            "mime_type": None,
            "media_name": filename,
            "file_path": None,
            "category": category,
        }
        for dt, from_me, sender, filename, category, resolved_hash in rows
    ]
    with open(out_path, "w") as f:
        json.dump(entries, f, ensure_ascii=False, indent=2)
    print(f"{len(entries)} adjuntos del backup con hash resuelto -> {out_path}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument(
        "backup_txt", nargs="?",
        help="Archivo .txt exportado desde WhatsApp (Exportar chat) — no hace falta con --export-media-index",
    )
    parser.add_argument("--me", help="Nombre/emoji exacto con el que aparecen tus propios mensajes en el export")
    parser.add_argument(
        "--chat-name",
        help="Nombre del contacto/chat — alternativa a --me: infiere 'tú' como el remitente que no sea este nombre",
    )
    parser.add_argument("--chat-row-id", type=int, required=True, help="chat_row_id en msgstore.db para este chat")
    parser.add_argument("--db", default="media_catalog.db", help="catálogo SQLite (backup_messages / files)")
    parser.add_argument(
        "--export-media-index", action="store_true",
        help="en vez de importar, genera un media_index.json desde backup_messages ya importado (requiere --out)",
    )
    parser.add_argument("--out", help="archivo de salida para --export-media-index")
    args = parser.parse_args()

    if args.export_media_index:
        if not args.out:
            parser.error("--export-media-index requiere --out")
        export_media_index(args.db, args.chat_row_id, args.out)
        return

    if not args.backup_txt:
        parser.error("Falta el archivo .txt a importar")
    if not args.me and not args.chat_name:
        parser.error("Especifica --me o --chat-name")

    import_backup(args.db, args.backup_txt, args.chat_row_id, me=args.me, chat_name_hint=args.chat_name)


if __name__ == "__main__":
    main()
