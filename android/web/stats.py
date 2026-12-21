"""Consultas de solo lectura sobre msgstore.db/wa.db para la interfaz web:
lista de chats, detalle/estadísticas de un chat, y fecha de última
sincronización. Todo calculado en vivo (sin depender de media_catalog.db,
que puede no existir o estar desactualizado)."""
import datetime
import os
import sqlite3
import sys
from collections import Counter

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from media_kind import classify

# Debe coincidir con las categorías que puede devolver media_kind.classify()
# (no se modifica media_kind.py para agregar esto ahí).
CATEGORIES = ["imagenes", "videos", "gifs", "stickers", "notas_voz", "audio", "documentos"]

# Nombres para mostrar en la interfaz. Incluye también las categorías por
# carpeta física que usa el catálogo (media_kind.classify_folder).
CATEGORY_LABELS = {
    "imagenes": "Imágenes",
    "videos": "Videos",
    "gifs": "GIFs",
    "stickers": "Stickers",
    "notas_voz": "Notas de voz",
    "audio": "Audio",
    "documentos": "Documentos",
    "notas_video": "Notas de video",
    "fotos_perfil": "Fotos de perfil",
    "estados": "Estados",
    "otros": "Otros",
}


def _fmt_ts(ts):
    if not ts:
        return None
    return datetime.datetime.fromtimestamp(ts / 1000).isoformat(sep=" ", timespec="minutes")


def _contact_names(wa_db_path):
    if not wa_db_path or not os.path.exists(wa_db_path):
        return {}
    wa = sqlite3.connect(wa_db_path)
    names = dict(wa.execute("SELECT jid, display_name FROM wa_contacts"))
    wa.close()
    return names


def last_sync(msgstore_path):
    """Fecha de la última vez que se extrajo msgstore.db del teléfono compañero (mtime del
    archivo) — no hay una columna que lo diga, es lo mejor disponible."""
    if not os.path.exists(msgstore_path):
        return None
    mtime = os.path.getmtime(msgstore_path)
    return datetime.datetime.fromtimestamp(mtime).isoformat(sep=" ", timespec="minutes")


def list_chats(msgstore_path, wa_db_path=None):
    """Un renglón por chat con al menos un mensaje, con conteos y fecha del
    último mensaje — una sola query agregada, no N+1."""
    # sqlite3.connect crearía un msgstore.db vacío, y desde ahí la web lo
    # trataría como existente y fallaría con "no such table: chat".
    if not os.path.isfile(msgstore_path):
        return []
    con = sqlite3.connect(msgstore_path)
    contact_names = _contact_names(wa_db_path)

    rows = con.execute(
        """
        SELECT c._id, c.subject, j.raw_string,
               COUNT(m._id) AS msg_count,
               SUM(CASE WHEN mm.message_row_id IS NOT NULL THEN 1 ELSE 0 END) AS media_count,
               MAX(m.timestamp) AS last_ts
        FROM chat c
        JOIN jid j ON j._id = c.jid_row_id
        JOIN message m ON m.chat_row_id = c._id
        LEFT JOIN message_media mm ON mm.message_row_id = m._id
        GROUP BY c._id
        ORDER BY last_ts DESC
        """
    ).fetchall()
    con.close()

    chats = []
    for chat_row_id, subject, raw_jid, msg_count, media_count, last_ts in rows:
        chats.append({
            "chat_row_id": chat_row_id,
            "name": subject or contact_names.get(raw_jid) or raw_jid,
            "jid": raw_jid,
            "message_count": msg_count,
            "media_count": media_count or 0,
            "last_message_datetime": _fmt_ts(last_ts),
        })
    return chats


def chat_detail(msgstore_path, wa_db_path, chat_row_id):
    """Nombre, conteos, rango de fechas y desglose de multimedia por
    categoría (vía media_kind.classify) para un chat puntual. None si el chat
    no existe o todavía no hay msgstore.db (la ruta responde 404)."""
    if not os.path.isfile(msgstore_path):
        return None
    con = sqlite3.connect(msgstore_path)
    contact_names = _contact_names(wa_db_path)

    chat_row = con.execute(
        "SELECT c.subject, j.raw_string FROM chat c JOIN jid j ON j._id = c.jid_row_id WHERE c._id = ?",
        (chat_row_id,),
    ).fetchone()
    if not chat_row:
        con.close()
        return None
    subject, raw_jid = chat_row

    msg_count, first_ts, last_ts = con.execute(
        "SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM message WHERE chat_row_id = ?",
        (chat_row_id,),
    ).fetchone()

    media_rows = con.execute(
        """
        SELECT mm.mime_type, mm.file_path FROM message_media mm
        JOIN message m ON m._id = mm.message_row_id
        WHERE m.chat_row_id = ?
        """,
        (chat_row_id,),
    ).fetchall()
    con.close()

    categories = Counter(classify(mime, path) for mime, path in media_rows)

    return {
        "chat_row_id": chat_row_id,
        "name": subject or contact_names.get(raw_jid) or raw_jid,
        "message_count": msg_count,
        "media_count": len(media_rows),
        "categories": dict(categories),
        "first_message_datetime": _fmt_ts(first_ts),
        "last_message_datetime": _fmt_ts(last_ts),
    }
