#!/usr/bin/env python3
"""Exporta texto y metadatos de multimedia de un chat de WhatsApp desde
msgstore.db (extraído con extract_msgstore.sh), filtrando por fecha y,
opcionalmente, por categoría de multimedia.

Uso:
    python3 query_chat.py --contact Ana --since 2026-05-01 --wa-db wa.db \
        --msgstore msgstore.db --out export_ana

    python3 query_chat.py --chat-row-id 42 --since 2026-05-01 --until 2026-06-01 \
        --categories imagenes,videos --msgstore msgstore.db --out export_ana
"""
import argparse
import base64
import datetime
import json
import os
import sqlite3

from media_kind import classify


def load_contact_names(wa_db_path):
    if not wa_db_path:
        return {}
    wa = sqlite3.connect(wa_db_path)
    names = dict(wa.execute("SELECT jid, display_name FROM wa_contacts"))
    wa.close()
    return names


def resolve_chat_row_id(msgstore, wa_db_path, contact_query):
    contact_names = load_contact_names(wa_db_path)
    matches = [
        (jid, name) for jid, name in contact_names.items()
        if contact_query.lower() in (name or "").lower()
    ]
    if not matches:
        raise SystemExit(f"No se encontró ningún contacto que coincida con {contact_query!r}")
    if len(matches) > 1:
        names = ", ".join(f"{name} ({jid})" for jid, name in matches)
        print(f"Aviso: múltiples coincidencias ({names}), usando la primera", flush=True)
    jid, display_name = matches[0]

    cur = msgstore.cursor()
    cur.execute("SELECT _id FROM jid WHERE raw_string = ?", (jid,))
    row = cur.fetchone()
    if not row:
        raise SystemExit(f"jid {jid} no encontrado en msgstore.db")
    cur.execute("SELECT _id FROM chat WHERE jid_row_id = ?", (row[0],))
    chat_row = cur.fetchone()
    if not chat_row:
        raise SystemExit(f"No hay chat para el contacto {display_name!r}")
    return chat_row[0], display_name


def resolve_chat_label(msgstore, chat_row_id, contact_names):
    """Nombre "lindo" del chat (grupo o contacto) a partir de wa_db, para
    usar como --wa-db opcional en modo --chat-row-id (sin esto, cae a
    "chat_<id>")."""
    row = msgstore.execute("SELECT jid_row_id FROM chat WHERE _id = ?", (chat_row_id,)).fetchone()
    if not row:
        return None
    jid_row = msgstore.execute("SELECT raw_string FROM jid WHERE _id = ?", (row[0],)).fetchone()
    if not jid_row:
        return None
    return contact_names.get(jid_row[0], jid_row[0])


def resolve_sender(from_me, sender_jid_row_id, jid_lookup, contact_names, default_other):
    """Nombre del remitente de un mensaje puntual. "Yo" si lo mandé yo; si
    no, intenta resolver sender_jid_row_id (relevante en grupos, donde cada
    mensaje trae quién lo mandó) y si no hay nada útil ahí (el caso típico
    en chats 1 a 1, donde sender_jid_row_id casi siempre viene vacío) cae al
    contacto del chat."""
    if from_me:
        return "Yo"
    if sender_jid_row_id:
        raw_jid = jid_lookup.get(sender_jid_row_id)
        if raw_jid:
            return contact_names.get(raw_jid, raw_jid)
    return default_other


def export_chat(msgstore_path, chat_row_id, out_dir, label, since=None, until_exclusive=None,
                categories=None, wa_db_path=None):
    """`since` es el primer instante incluido; `until_exclusive`, el primer
    instante que ya NO entra (main() le suma un día a --until para que la
    fecha "hasta" incluya el día completo)."""
    con = sqlite3.connect(msgstore_path)
    cur = con.cursor()
    jid_lookup = dict(con.execute("SELECT _id, raw_string FROM jid"))
    contact_names = load_contact_names(wa_db_path)

    conditions = ["m.chat_row_id = ?"]
    params = [chat_row_id]
    if since is not None:
        conditions.append("m.timestamp >= ?")
        params.append(int(since.timestamp() * 1000))
    if until_exclusive is not None:
        conditions.append("m.timestamp < ?")
        params.append(int(until_exclusive.timestamp() * 1000))
    where = " AND ".join(conditions)

    cur.execute(
        f"""
        SELECT m._id, m.timestamp, m.from_me, m.sender_jid_row_id, m.text_data
        FROM message m
        WHERE {where}
        ORDER BY m.timestamp
        """,
        params,
    )
    messages = cur.fetchall()

    cur.execute(
        f"""
        SELECT m._id, m.timestamp, m.from_me, m.sender_jid_row_id, mm.file_hash, mm.enc_file_hash,
               mm.file_length, mm.mime_type, mm.media_name, mm.file_path
        FROM message m
        JOIN message_media mm ON mm.message_row_id = m._id
        WHERE {where}
        ORDER BY m.timestamp
        """,
        params,
    )
    media_rows = cur.fetchall()

    os.makedirs(out_dir, exist_ok=True)

    chat_json = [
        {
            "id": msg_id,
            "timestamp": ts,
            "datetime": datetime.datetime.fromtimestamp(ts / 1000).isoformat(),
            "from_me": bool(from_me),
            # En grupos, el remitente real de cada mensaje (no el nombre del
            # grupo); misma resolución que el "sender" de media_index.json.
            "sender": resolve_sender(from_me, sender_jid_row_id, jid_lookup, contact_names, label),
            "text": text,
        }
        for msg_id, ts, from_me, sender_jid_row_id, text in messages
    ]
    with open(os.path.join(out_dir, "chat.json"), "w") as f:
        json.dump(chat_json, f, ensure_ascii=False, indent=2)

    with open(os.path.join(out_dir, "chat.txt"), "w") as f:
        for m in chat_json:
            f.write(f"[{m['datetime']}] {m['sender']}: {m['text'] or ''}\n")

    media_index = [
        {
            "message_id": msg_id,
            "timestamp": ts,
            "datetime": datetime.datetime.fromtimestamp(ts / 1000).isoformat(),
            "sender": resolve_sender(from_me, sender_jid_row_id, jid_lookup, contact_names, label),
            "file_hash_b64": file_hash,
            "file_hash_hex": base64.b64decode(file_hash).hex() if file_hash else None,
            "enc_file_hash_b64": enc_file_hash,
            "file_length": file_length,
            "mime_type": mime_type,
            "media_name": media_name,
            "file_path": file_path,
            "category": classify(mime_type, file_path),
        }
        for msg_id, ts, from_me, sender_jid_row_id, file_hash, enc_file_hash, file_length, mime_type, media_name, file_path
        in media_rows
    ]
    if categories:
        media_index = [e for e in media_index if e["category"] in categories]
    with open(os.path.join(out_dir, "media_index.json"), "w") as f:
        json.dump(media_index, f, ensure_ascii=False, indent=2)

    print(f"{len(chat_json)} mensajes de texto -> {out_dir}/chat.txt, chat.json")
    print(f"{len(media_index)} referencias de multimedia -> {out_dir}/media_index.json")
    print("(media_index.json trae file_hash_hex: usar para cruzar con archivos reales del teléfono principal)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--msgstore", default="msgstore.db")
    parser.add_argument(
        "--wa-db",
        help="wa.db extraído junto con msgstore.db (necesario con --contact; opcional con "
             "--chat-row-id, mejora los nombres de remitente en media_index.json para grupos)",
    )
    parser.add_argument("--contact", help="Nombre de contacto a buscar (parcial, case-insensitive)")
    parser.add_argument("--chat-row-id", type=int, help="chat_row_id directo, si ya se conoce")
    parser.add_argument("--since", help="Fecha mínima YYYY-MM-DD, incluida (opcional, por defecto sin límite)")
    parser.add_argument(
        "--until", help="Fecha máxima YYYY-MM-DD, incluida completa (opcional, por defecto sin límite)",
    )
    parser.add_argument(
        "--categories",
        help="Lista separada por comas (imagenes,videos,gifs,stickers,notas_voz,audio,documentos) "
             "para filtrar media_index.json; por defecto trae todas",
    )
    parser.add_argument("--out", default="export")
    args = parser.parse_args()

    if not args.contact and args.chat_row_id is None:
        raise SystemExit("Especifica --contact (con --wa-db) o --chat-row-id")

    # Sin esta comprobación, sqlite3.connect crearía un msgstore.db vacío.
    if not os.path.isfile(args.msgstore):
        raise SystemExit(f"No existe {args.msgstore}. Corre extract_msgstore.sh primero.")

    since = datetime.datetime.strptime(args.since, "%Y-%m-%d") if args.since else None
    # "Hasta 2026-05-31" debe incluir todo el 31: el límite real es el 1 de
    # junio a las 00:00, excluido.
    until_exclusive = (
        datetime.datetime.strptime(args.until, "%Y-%m-%d") + datetime.timedelta(days=1)
        if args.until else None
    )
    categories = {c.strip() for c in args.categories.split(",") if c.strip()} if args.categories else None

    if args.chat_row_id is not None:
        chat_row_id = args.chat_row_id
        label = f"chat_{chat_row_id}"
        if args.wa_db:
            con = sqlite3.connect(args.msgstore)
            label = resolve_chat_label(con, chat_row_id, load_contact_names(args.wa_db)) or label
    else:
        if not args.wa_db:
            raise SystemExit("--contact requiere --wa-db")
        con = sqlite3.connect(args.msgstore)
        chat_row_id, label = resolve_chat_row_id(con, args.wa_db, args.contact)

    export_chat(
        args.msgstore, chat_row_id, args.out, label,
        since=since, until_exclusive=until_exclusive, categories=categories, wa_db_path=args.wa_db,
    )
