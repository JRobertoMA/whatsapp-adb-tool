#!/usr/bin/env python3
"""Interfaz web (Flask + Bootstrap por CDN) para el pipeline de android/:
listar chats con estadísticas, elegir qué multimedia traer de uno, importar
backups oficiales (.txt o .zip), explorar los resultados, y correr los
scripts de android/ como jobs en background sin tocarlos.

Uso:
    export WEB_USER=... WEB_PASSWORD=...
    python3 app.py                 # sirve en 0.0.0.0:8081 (accesible en LAN)

Variables de entorno opcionales (todas con default relativo a android/):
    MSGSTORE_DB, WA_DB, MEDIA_CATALOG_DB, EXPORTS_DIR, BACKUPS_DIR,
    ZIP_UPLOADS_DIR, ZIP_EXPORTS_DIR, JOBS_DIR, STATE_FILE, MAX_UPLOAD_MB,
    WEB_HOST, WEB_PORT
"""
import datetime
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import subprocess
import sys
import threading
import time
import unicodedata
import zipfile
from collections import Counter

from flask import (
    Flask, Response, abort, flash, jsonify, redirect, render_template, request, send_file,
    session, url_for,
)
from werkzeug.exceptions import RequestEntityTooLarge
from werkzeug.security import safe_join

import stats
from jobs import JobManager

ANDROID_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _env_path(name, default):
    return os.environ.get(name, os.path.join(ANDROID_DIR, default))


MSGSTORE = _env_path("MSGSTORE_DB", "msgstore.db")
WA_DB = _env_path("WA_DB", "wa.db")
MEDIA_CATALOG_DB = _env_path("MEDIA_CATALOG_DB", "media_catalog.db")
EXPORTS_DIR = _env_path("EXPORTS_DIR", "exports")
BACKUPS_DIR = _env_path("BACKUPS_DIR", "backups")
ZIP_UPLOADS_DIR = _env_path("ZIP_UPLOADS_DIR", "zip_uploads")
ZIP_EXPORTS_DIR = _env_path("ZIP_EXPORTS_DIR", "zip_exports")
JOBS_DIR = _env_path("JOBS_DIR", "web_jobs")
STATE_FILE = _env_path("STATE_FILE", "web_state.json")
MAX_UPLOAD_MB = int(os.environ.get("MAX_UPLOAD_MB", "4096"))

QUERY_CHAT_SCRIPT = os.path.join(ANDROID_DIR, "query_chat.py")
MATCH_MEDIA_SCRIPT = os.path.join(ANDROID_DIR, "match_media.py")
BUILD_CATALOG_SCRIPT = os.path.join(ANDROID_DIR, "build_media_catalog.py")
PARSE_BACKUP_SCRIPT = os.path.join(ANDROID_DIR, "parse_whatsapp_backup.py")
ORGANIZE_ZIP_SCRIPT = os.path.join(ANDROID_DIR, "organize_zip_backup.py")
EXTRACT_SCRIPT = os.path.join(ANDROID_DIR, "extract_msgstore.sh")

# Raíces que el explorador de resultados puede mostrar. Nada fuera de estas
# carpetas se sirve por la web (en particular, nunca msgstore.db ni wa.db).
RESULT_ROOTS = {"exports": EXPORTS_DIR, "zip_exports": ZIP_EXPORTS_DIR}

WEB_USER = os.environ.get("WEB_USER")
WEB_PASSWORD = os.environ.get("WEB_PASSWORD")

IMAGE_EXT = {"jpg", "jpeg", "png", "webp", "gif", "was"}
VIDEO_EXT = {"mp4", "3gp", "mov", "webm"}
AUDIO_EXT = {"opus", "ogg", "mp3", "m4a", "aac", "amr"}
# El navegador necesita el tipo correcto para mostrar la miniatura o el
# reproductor. ".was" es un sticker webp con otra extensión (ver
# parse_whatsapp_backup.py) y ".opus" no siempre lo conoce `mimetypes`.
FORCED_MIMETYPES = {"was": "image/webp", "opus": "audio/ogg", "webp": "image/webp"}
FILES_PER_PAGE = 100


# --- Estado persistente (roles de teléfono y clave de sesión) -------------

_state_lock = threading.Lock()


def _load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _save_state(state):
    with _state_lock:
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f, indent=2)
        os.replace(tmp, STATE_FILE)


_state = _load_state()
if not _state.get("secret_key"):
    # Clave estable entre reinicios: si cambiara en cada arranque, cualquier
    # formulario abierto antes del reinicio fallaría la validación CSRF.
    _state["secret_key"] = secrets.token_hex(32)
    _save_state(_state)

# Qué serial de "adb devices" es cada rol. Se guarda en STATE_FILE para que
# sobreviva a un reinicio del servidor.
# Nombres de cada rol para mostrar en la interfaz.
ROLE_LABELS = {"companion": "teléfono compañero", "primary": "teléfono principal"}
# Estados guardados antes de que los roles tuvieran nombres genéricos.
_LEGACY_ROLE_KEYS = {"moto": "companion", "pixel": "primary"}
_saved_roles = {_LEGACY_ROLE_KEYS.get(k, k): v for k, v in _state.get("roles", {}).items()}
DEVICE_ROLES = {"companion": None, "primary": None,
                **{k: v for k, v in _saved_roles.items() if k in ("companion", "primary")}}

app = Flask(__name__)
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or _state["secret_key"]
app.config["MAX_CONTENT_LENGTH"] = MAX_UPLOAD_MB * 1024 * 1024

job_manager = JobManager(JOBS_DIR)


# --- Utilidades ------------------------------------------------------------

def _human_size(n):
    if not n:
        return "0 B"
    if abs(n) < 1024:
        return f"{int(n)} B"  # "177 B", no "177.0 B"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def _fecha(value):
    """"2024-02-23T21:50:00" o "2024-02-23 21:50" -> "23/02/2024 21:50"."""
    if not value:
        return "—"
    try:
        return datetime.datetime.fromisoformat(str(value)).strftime("%d/%m/%Y %H:%M")
    except ValueError:
        return value


def _categoria(value):
    return stats.CATEGORY_LABELS.get(value, value)


app.jinja_env.filters["human_size"] = _human_size
app.jinja_env.filters["fecha"] = _fecha
app.jinja_env.filters["categoria"] = _categoria
app.jinja_env.filters["numero"] = lambda n: f"{n:,}" if isinstance(n, int) else n


def _plural(n, singular, plural=None):
    """`{{ n | plural("archivo") }}` -> "1 archivo", "2 archivos", "1,284 archivos"."""
    word = singular if n == 1 else (plural or singular + "s")
    return f"{n:,} {word}" if isinstance(n, int) else f"{n} {word}"


app.jinja_env.filters["plural"] = _plural


def _jid_label(jid):
    """Lo que distingue a dos chats con el mismo nombre: el número de un
    contacto ("+5215599998888"), o "grupo"."""
    user, _, server = (jid or "").partition("@")
    if server == "g.us":
        return "grupo"
    if server == "s.whatsapp.net" and user.isdigit():
        return "+" + user
    return jid or ""


def _slugify(name):
    """Nombre de carpeta: ASCII sin acentos ("Wiśniewska" -> "wisniewska").
    Los nombres sin letras latinas ("王秀英") quedan como "chat": por eso las
    carpetas de exportación llevan además el chat_row_id (ver _export_prefix)."""
    folded = unicodedata.normalize("NFKD", name or "").encode("ascii", "ignore").decode()
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", folded).strip("_").lower()[:60].strip("_")
    return slug or "chat"


def _legacy_slug(name):
    """El _slugify() de antes de agregar el chat_row_id a las carpetas, para
    seguir reconociendo exportaciones viejas."""
    slug = re.sub(r"[^a-zA-Z0-9]+", "_", name or "chat").strip("_").lower()
    return slug or "chat"


def _export_prefix(name, chat_row_id):
    """`<slug>_c<chat_row_id>`: único por chat aunque dos chats compartan slug."""
    return f"{_slugify(name)}_c{chat_row_id}"


def _timestamp():
    return datetime.datetime.now().strftime("%Y%m%d_%H%M%S")


_devices_cache = {"at": 0.0, "devices": []}


def list_devices(max_age=10):
    """`adb devices -l` parseado. Se cachea unos segundos porque la navbar lo
    consulta en cada página para marcar teléfonos desconectados."""
    if time.monotonic() - _devices_cache["at"] < max_age:
        return _devices_cache["devices"]
    try:
        res = subprocess.run(["adb", "devices", "-l"], capture_output=True, text=True, timeout=10)
        lines = res.stdout.splitlines()[1:]
    except (OSError, subprocess.TimeoutExpired):
        lines = []
    devices = []
    for line in lines:
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        model = next((p.split(":", 1)[1] for p in parts if p.startswith("model:")), "?")
        devices.append({"serial": parts[0], "model": model})
    _devices_cache.update(at=time.monotonic(), devices=devices)
    return devices


def _start_job(title, commands, lock_key=None, extra_env=None, result_path=None, back=None):
    """Lanza un job y redirige a su página. Si el teléfono ya está ocupado
    con otro job, avisa y vuelve a `back` en vez de lanzar dos a la vez."""
    job_id = job_manager.start(
        title, commands, cwd=ANDROID_DIR, extra_env=extra_env,
        result_path=result_path, lock_key=lock_key,
    )
    if job_id is None:
        flash("Ya hay una tarea corriendo con ese teléfono. Espera a que termine; "
              "puedes seguirla en Tareas.", "warning")
        return redirect(back or url_for("jobs_list"))
    return redirect(url_for("job_view", job_id=job_id))


def _require_role(role, back):
    serial = DEVICE_ROLES.get(role)
    if not serial:
        flash(f"Primero asigna cuál es el {ROLE_LABELS[role]} en Dispositivos.", "warning")
        return None, redirect(back)
    return serial, None


def result_url(path):
    """URL del explorador para una ruta de resultado, o None si la ruta no
    está dentro de ninguna raíz explorable."""
    if not path:
        return None
    for raiz, base in RESULT_ROOTS.items():
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(base))
        if not rel.startswith(".."):
            return url_for("resultados", raiz=raiz, subruta="" if rel == "." else rel)
    return None


def _catalog_ready(path):
    """True si el catálogo existe y ya tiene el escaneo del teléfono
    principal (tabla `files`). Solo que exista el archivo no basta: una
    versión vieja de parse_whatsapp_backup.py podía crearlo sin esa tabla, y
    entonces --catalog y la página Catálogo fallaban."""
    if not os.path.isfile(path):
        return False
    con = sqlite3.connect(path)
    try:
        return con.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
        ).fetchone() is not None
    finally:
        con.close()


# --- Lecturas de resultados ya generados -----------------------------------

def catalog_report(db_path):
    con = sqlite3.connect(db_path)
    by_category = con.execute(
        "SELECT category, COUNT(*), SUM(size) FROM files GROUP BY category ORDER BY SUM(size) DESC"
    ).fetchall()
    refs_by_category = con.execute(
        "SELECT category, COUNT(*) FROM media_refs GROUP BY category ORDER BY COUNT(*) DESC"
    ).fetchall()
    dup_files = con.execute(
        "SELECT COUNT(*), SUM(cnt - 1) FROM (SELECT hash, COUNT(*) cnt FROM files GROUP BY hash HAVING cnt > 1)"
    ).fetchone()
    dup_refs = con.execute(
        """SELECT COUNT(*), SUM(cnt - 1) FROM (
               SELECT file_hash_hex, COUNT(*) cnt FROM media_refs
               WHERE file_hash_hex IS NOT NULL GROUP BY file_hash_hex HAVING cnt > 1
           )"""
    ).fetchone()
    orphans = con.execute(
        """SELECT COUNT(*), SUM(size) FROM files
           WHERE hash NOT IN (SELECT file_hash_hex FROM media_refs WHERE file_hash_hex IS NOT NULL)"""
    ).fetchone()
    missing = con.execute(
        """SELECT COUNT(*) FROM media_refs
           WHERE file_hash_hex IS NOT NULL AND file_hash_hex NOT IN (SELECT hash FROM files)"""
    ).fetchone()[0]
    con.close()
    return {
        "by_category": [{"category": c, "count": n, "size": s} for c, n, s in by_category],
        "refs_by_category": [{"category": c, "count": n} for c, n in refs_by_category],
        "dup_files": {"groups": dup_files[0] or 0, "extra_copies": dup_files[1] or 0},
        "dup_refs": {"groups": dup_refs[0] or 0, "resends": dup_refs[1] or 0},
        "orphans": {"count": orphans[0] or 0, "size": orphans[1] or 0},
        "missing": missing,
    }


def backup_summary(db_path, chat_row_id):
    """Resumen de lo que ya se importó de backup_messages para un chat, o
    None si todavía no se importó ningún backup (o no existe el catálogo)."""
    if not os.path.exists(db_path):
        return None
    con = sqlite3.connect(db_path)
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "backup_messages" not in tables:
        con.close()
        return None
    row = con.execute(
        """
        SELECT COUNT(*), MIN(datetime), MAX(datetime),
               SUM(is_deleted), SUM(is_edited),
               SUM(CASE WHEN attachment_filename != '' THEN 1 ELSE 0 END),
               SUM(CASE WHEN attachment_filename != '' AND resolved_hash IS NOT NULL THEN 1 ELSE 0 END),
               SUM(ambiguous)
        FROM backup_messages WHERE chat_row_id = ?
        """,
        (chat_row_id,),
    ).fetchone()
    con.close()
    count = row[0] if row else 0
    if not count:
        return None
    _, first_dt, last_dt, deleted, edited, attachments, resolved, ambiguous = row
    return {
        "count": count, "first_datetime": first_dt, "last_datetime": last_dt,
        "deleted": deleted or 0, "edited": edited or 0,
        "attachments": attachments or 0, "resolved": resolved or 0, "ambiguous": ambiguous or 0,
    }


def _summarize_resultado(folder_path, raiz):
    result_file = os.path.join(folder_path, "media_resultado.json")
    if not os.path.exists(result_file):
        return None
    with open(result_file) as f:
        data = json.load(f)
    # Varios mensajes pueden compartir un mismo archivo físico (saved_as) —
    # contar por referencia inflaría "Compartido" con cada reenvío en vez
    # de reflejar cuántos archivos únicos hay realmente.
    owner_by_file = {}
    for e in data:
        saved_as = e.get("saved_as")
        if saved_as and saved_as not in owner_by_file:
            owner_by_file[saved_as] = e.get("owner")
    counts = Counter(owner_by_file.values())
    if not counts:
        return None
    total = sum(counts.values())
    folder = os.path.basename(folder_path)
    owners = [
        {
            "owner": owner,
            "count": count,
            "pct": round(count * 100 / total, 1),
            "url": url_for("resultados", raiz=raiz, subruta=f"{folder}/media/{owner}") if owner else None,
        }
        for owner, count in counts.most_common()
    ]
    return {
        "folder": folder, "owners": owners, "total": total,
        "url": url_for("resultados", raiz=raiz, subruta=folder),
    }


def export_owner_breakdown(exports_dir, chat_name, chat_row_id):
    """Desglose por remitente de la última exportación normal y de la última
    histórica (backup) de un chat. Empareja el nombre de carpeta exacto
    (`<slug>_c<id>_<fecha>` o `<slug>_c<id>_backup_<fecha>`) para que "ana" no
    se confunda con "ana_maria" ni con otro chat que también se llame "Ana".
    Las carpetas de antes del chat_row_id (`<slug>_<fecha>`) se siguen
    reconociendo, salvo las del slug genérico "chat", que no se sabe de qué
    chat son."""
    if not os.path.isdir(exports_dir):
        return None
    stamp = r"_(backup_)?(\d{8}_\d{6})$"
    patterns = [re.compile("^" + re.escape(_export_prefix(chat_name, chat_row_id)) + stamp)]
    legacy = _legacy_slug(chat_name)
    if legacy != "chat":
        patterns.append(re.compile("^" + re.escape(legacy) + stamp))
    normal, backup = [], []
    for d in os.listdir(exports_dir):
        m = next((m for m in (p.match(d) for p in patterns) if m), None)
        if m and os.path.isdir(os.path.join(exports_dir, d)):
            (backup if m.group(1) else normal).append((m.group(2), d))
    # Por fecha, no por nombre: las carpetas viejas y las nuevas no ordenan
    # igual alfabéticamente.
    normal = [d for _, d in sorted(normal)]
    backup = [d for _, d in sorted(backup)]
    result = {
        "normal": _summarize_resultado(os.path.join(exports_dir, normal[-1]), "exports") if normal else None,
        "backup": _summarize_resultado(os.path.join(exports_dir, backup[-1]), "exports") if backup else None,
    }
    return result if (result["normal"] or result["backup"]) else None


def list_zip_exports(exports_dir):
    """Zips ya organizados con organize_zip_backup.py. No dependen de ningún
    chat_row_id (son chats que ya no existen en msgstore.db)."""
    if not os.path.isdir(exports_dir):
        return []
    result = []
    for name in sorted(os.listdir(exports_dir), reverse=True):
        folder = os.path.join(exports_dir, name)
        if not os.path.isdir(folder):
            continue
        chat_json_path = os.path.join(folder, "chat.json")
        if not os.path.exists(chat_json_path):
            continue  # organización que falló antes de parsear el .txt
        with open(chat_json_path) as f:
            message_count = len(json.load(f))
        result.append({
            "folder": name,
            "message_count": message_count,
            "summary": _summarize_resultado(folder, "zip_exports"),
            "url": url_for("resultados", raiz="zip_exports", subruta=name),
        })
    return result


# --- Seguridad: autenticación y CSRF ---------------------------------------

def _same(a, b):
    return hmac.compare_digest((a or "").encode(), (b or "").encode())


def csrf_token():
    token = session.get("csrf")
    if not token:
        token = secrets.token_hex(16)
        session["csrf"] = token
    return token


@app.before_request
def require_auth_and_csrf():
    auth = request.authorization
    if not (WEB_USER and WEB_PASSWORD and auth
            and _same(auth.username, WEB_USER) and _same(auth.password, WEB_PASSWORD)):
        return Response(
            "Autenticación requerida", 401, {"WWW-Authenticate": 'Basic realm="whatsapp-export"'}
        )
    if request.method == "POST":
        # Basic Auth hace que el navegador mande la contraseña solo, así que
        # sin este token cualquier página abierta podría disparar un POST.
        sent = request.form.get("csrf_token", "")
        expected = session.get("csrf", "")
        if not expected or not _same(sent, expected):
            return Response(
                "La sesión expiró o el formulario no es válido. Recarga la página e inténtalo de nuevo.",
                400,
            )


@app.errorhandler(RequestEntityTooLarge)
def too_large(_e):
    flash(f"El archivo supera el límite de {MAX_UPLOAD_MB} MB (se ajusta con MAX_UPLOAD_MB).", "danger")
    fallback = url_for("zips") if request.path.startswith("/zips") else url_for("chats")
    m = re.match(r"^/chats/(\d+)/", request.path)
    if m:
        fallback = url_for("chat_detail_view", chat_row_id=int(m.group(1)))
    return redirect(request.referrer or fallback)


@app.context_processor
def inject_globals():
    connected = {d["serial"] for d in list_devices()}
    device_status = {
        role: (None if not serial else ("ok" if serial in connected else "desconectado"))
        for role, serial in DEVICE_ROLES.items()
    }
    return {
        "device_roles": DEVICE_ROLES,
        "device_status": device_status,
        "role_labels": ROLE_LABELS,
        "csrf_token": csrf_token,
        "category_labels": stats.CATEGORY_LABELS,
    }


# --- Rutas -----------------------------------------------------------------

@app.route("/")
def index():
    return redirect(url_for("chats"))


@app.route("/dispositivos", methods=["GET", "POST"])
def dispositivos():
    if request.method == "POST":
        DEVICE_ROLES["companion"] = request.form.get("companion") or None
        DEVICE_ROLES["primary"] = request.form.get("primary") or None
        _state["roles"] = dict(DEVICE_ROLES)
        _save_state(_state)
        flash("Dispositivos asignados.", "success")
        return redirect(url_for("dispositivos"))
    return render_template("dispositivos.html", devices=list_devices(max_age=0))


@app.route("/chats")
def chats():
    if not os.path.exists(MSGSTORE):
        flash(f"No se encontró {MSGSTORE}. Corre extract_msgstore.sh primero.", "warning")
        chat_list = []
    else:
        chat_list = stats.list_chats(MSGSTORE, WA_DB)
    # Dos chats con el mismo nombre (dos "Ana") no se distinguen en la lista:
    # solo a esos se les muestra el número debajo.
    repeated = Counter(c["name"].casefold() for c in chat_list)
    for c in chat_list:
        c["homonym_label"] = _jid_label(c["jid"]) if repeated[c["name"].casefold()] > 1 else None
    return render_template("chats.html", chats=chat_list, last_sync=stats.last_sync(MSGSTORE))


@app.route("/sincronizar", methods=["POST"])
def sincronizar():
    companion_serial, fail = _require_role("companion", url_for("chats"))
    if fail:
        return fail
    return _start_job(
        "Sincronizar msgstore.db desde el teléfono compañero",
        # El script siempre escribe msgstore.db y wa.db en la carpeta que se
        # le pasa: la de MSGSTORE_DB, para que la web lea lo que acaba de
        # sincronizar (ver el aviso de arranque en __main__).
        [["bash", EXTRACT_SCRIPT, os.path.dirname(os.path.abspath(MSGSTORE))]],
        lock_key=companion_serial, extra_env={"ANDROID_SERIAL": companion_serial},
        back=url_for("chats"),
    )


@app.route("/chats/<int:chat_row_id>")
def chat_detail_view(chat_row_id):
    detail = stats.chat_detail(MSGSTORE, WA_DB, chat_row_id)
    if detail is None:
        abort(404)
    return render_template(
        "chat_detail.html", chat=detail, categories=stats.CATEGORIES,
        catalog_exists=_catalog_ready(MEDIA_CATALOG_DB),
        backup=backup_summary(MEDIA_CATALOG_DB, chat_row_id),
        export_breakdown=export_owner_breakdown(EXPORTS_DIR, detail["name"], chat_row_id),
        export_prefix=_export_prefix(detail["name"], chat_row_id),
    )


@app.route("/chats/<int:chat_row_id>/exportar", methods=["POST"])
def exportar(chat_row_id):
    detail = stats.chat_detail(MSGSTORE, WA_DB, chat_row_id)
    if detail is None:
        abort(404)
    back = url_for("chat_detail_view", chat_row_id=chat_row_id)
    primary_serial, fail = _require_role("primary", back)
    if fail:
        return fail

    since = request.form.get("since") or None
    until = request.form.get("until") or None
    selected = request.form.getlist("categories")
    if not selected:
        flash("Marca al menos una categoría para exportar.", "warning")
        return redirect(back)
    categories = None if set(selected) == set(stats.CATEGORIES) else selected

    out_dir = os.path.join(EXPORTS_DIR, f"{_export_prefix(detail['name'], chat_row_id)}_{_timestamp()}")

    cmd_query = [
        sys.executable, QUERY_CHAT_SCRIPT,
        "--chat-row-id", str(chat_row_id),
        "--msgstore", MSGSTORE,
        "--out", out_dir,
    ]
    if os.path.exists(WA_DB):
        # Sin wa.db, query_chat.py no puede resolver el nombre del contacto
        # y la carpeta del remitente queda como "chat_<id>".
        cmd_query += ["--wa-db", WA_DB]
    if since:
        cmd_query += ["--since", since]
    if until:
        cmd_query += ["--until", until]
    if categories:
        cmd_query += ["--categories", ",".join(categories)]

    cmd_match = [
        sys.executable, MATCH_MEDIA_SCRIPT,
        "--media-index", os.path.join(out_dir, "media_index.json"),
        "--out", os.path.join(out_dir, "media"),
    ]
    if _catalog_ready(MEDIA_CATALOG_DB):
        cmd_match += ["--catalog", MEDIA_CATALOG_DB]

    return _start_job(
        f"Exportar multimedia de {detail['name']}", [cmd_query, cmd_match],
        lock_key=primary_serial, extra_env={"ANDROID_SERIAL": primary_serial},
        result_path=out_dir, back=back,
    )


@app.route("/chats/<int:chat_row_id>/importar-backup", methods=["POST"])
def importar_backup(chat_row_id):
    detail = stats.chat_detail(MSGSTORE, WA_DB, chat_row_id)
    if detail is None:
        abort(404)
    back = url_for("chat_detail_view", chat_row_id=chat_row_id)

    file = request.files.get("backup_txt")
    if not file or not file.filename:
        flash("Sube un archivo .txt exportado de WhatsApp (Ajustes → Chats → Exportar chat).", "warning")
        return redirect(back)
    if not file.filename.lower().endswith(".txt"):
        flash("El backup debe ser el archivo .txt que genera WhatsApp al exportar sin multimedia.", "warning")
        return redirect(back)

    os.makedirs(BACKUPS_DIR, exist_ok=True)
    saved_path = os.path.join(BACKUPS_DIR, f"{_export_prefix(detail['name'], chat_row_id)}_{_timestamp()}.txt")
    file.save(saved_path)

    me = request.form.get("me") or None
    cmd = [
        sys.executable, PARSE_BACKUP_SCRIPT, saved_path,
        "--chat-row-id", str(chat_row_id), "--db", MEDIA_CATALOG_DB,
    ]
    cmd += ["--me", me] if me else ["--chat-name", detail["name"]]

    return _start_job(f"Importar backup de {detail['name']}", [cmd], back=back)


@app.route("/chats/<int:chat_row_id>/exportar-backup", methods=["POST"])
def exportar_backup(chat_row_id):
    detail = stats.chat_detail(MSGSTORE, WA_DB, chat_row_id)
    if detail is None:
        abort(404)
    back = url_for("chat_detail_view", chat_row_id=chat_row_id)
    if backup_summary(MEDIA_CATALOG_DB, chat_row_id) is None:
        flash("Todavía no importas ningún backup para este chat.", "warning")
        return redirect(back)
    primary_serial, fail = _require_role("primary", back)
    if fail:
        return fail

    out_dir = os.path.join(EXPORTS_DIR, f"{_export_prefix(detail['name'], chat_row_id)}_backup_{_timestamp()}")
    os.makedirs(out_dir, exist_ok=True)
    media_index_path = os.path.join(out_dir, "media_index.json")

    cmd_export_index = [
        sys.executable, PARSE_BACKUP_SCRIPT, "--export-media-index",
        "--chat-row-id", str(chat_row_id), "--db", MEDIA_CATALOG_DB, "--out", media_index_path,
    ]
    cmd_match = [
        sys.executable, MATCH_MEDIA_SCRIPT,
        "--media-index", media_index_path, "--out", os.path.join(out_dir, "media"),
        "--catalog", MEDIA_CATALOG_DB,
    ]
    return _start_job(
        f"Exportar multimedia histórica de {detail['name']}", [cmd_export_index, cmd_match],
        lock_key=primary_serial, extra_env={"ANDROID_SERIAL": primary_serial},
        result_path=out_dir, back=back,
    )


@app.route("/jobs")
def jobs_list():
    return render_template("jobs.html", jobs=job_manager.all())


@app.route("/jobs/<job_id>")
def job_view(job_id):
    job = job_manager.get(job_id)
    if job is None:
        abort(404)
    return render_template("job.html", job=job)


@app.route("/jobs/<job_id>/log")
def job_log(job_id):
    job = job_manager.get(job_id)
    if job is None:
        abort(404)
    since = request.args.get("since", default=0, type=int)
    lines, next_offset, status = job.read_since(since)
    return jsonify({
        "status": status,
        "lines": lines,
        "next": next_offset,
        "result_path": job.result_path if status == "done" else None,
        "result_url": result_url(job.result_path) if status == "done" else None,
        "error": job.last_error() if status in ("error", "interrumpido") else None,
    })


@app.route("/catalogo")
def catalogo():
    exists = _catalog_ready(MEDIA_CATALOG_DB)
    return render_template(
        "catalogo.html",
        exists=exists,
        report=catalog_report(MEDIA_CATALOG_DB) if exists else None,
        last_scan=(
            datetime.datetime.fromtimestamp(os.path.getmtime(MEDIA_CATALOG_DB)).isoformat(timespec="minutes")
            if exists else None
        ),
    )


@app.route("/catalogo/actualizar", methods=["POST"])
def catalogo_actualizar():
    back = url_for("catalogo")
    if request.form.get("modo") == "device":
        primary_serial, fail = _require_role("primary", back)
        if fail:
            return fail
        return _start_job(
            "Escanear el teléfono principal para el catálogo",
            [[sys.executable, BUILD_CATALOG_SCRIPT, "--db", MEDIA_CATALOG_DB, "--scan-device"]],
            lock_key=primary_serial, extra_env={"ANDROID_SERIAL": primary_serial},
            result_path=MEDIA_CATALOG_DB, back=back,
        )
    return _start_job(
        "Actualizar referencias del catálogo",
        [[sys.executable, BUILD_CATALOG_SCRIPT, "--db", MEDIA_CATALOG_DB,
          "--scan-msgstore", MSGSTORE, "--wa-db", WA_DB]],
        result_path=MEDIA_CATALOG_DB, back=back,
    )


@app.route("/zips")
def zips():
    return render_template("zips.html", organized=list_zip_exports(ZIP_EXPORTS_DIR))


@app.route("/zips/organizar", methods=["POST"])
def organizar_zip():
    back = url_for("zips")
    file = request.files.get("zip_file")
    if not file or not file.filename:
        flash("Sube un archivo .zip exportado de WhatsApp (con multimedia).", "warning")
        return redirect(back)
    if not file.filename.lower().endswith(".zip"):
        flash("El archivo debe ser el .zip que genera WhatsApp al exportar con multimedia.", "warning")
        return redirect(back)

    chat_name = request.form.get("chat_name") or None
    me = request.form.get("me") or None
    if not chat_name and not me:
        flash("Escribe el nombre del contacto o chat. Si la detección automática falla, "
              "escribe también tu nombre o emoji.", "warning")
        return redirect(back)

    os.makedirs(ZIP_UPLOADS_DIR, exist_ok=True)
    slug = _slugify(chat_name or me)
    stamp = _timestamp()
    saved_zip = os.path.join(ZIP_UPLOADS_DIR, f"{slug}_{stamp}.zip")
    file.save(saved_zip)
    if not zipfile.is_zipfile(saved_zip):
        os.remove(saved_zip)
        flash("El archivo no es un .zip válido.", "danger")
        return redirect(back)

    out_dir = os.path.join(ZIP_EXPORTS_DIR, f"{slug}_{stamp}")
    cmd = [sys.executable, ORGANIZE_ZIP_SCRIPT, saved_zip, "--out", out_dir]
    cmd += ["--chat-name", chat_name] if chat_name else ["--me", me]
    return _start_job(f"Organizar backup .zip de {chat_name or me}", [cmd], result_path=out_dir, back=back)


def _file_kind(name):
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if ext in IMAGE_EXT:
        return "imagen"
    if ext in VIDEO_EXT:
        return "video"
    if ext in AUDIO_EXT:
        return "audio"
    return "archivo"


@app.route("/resultados/<raiz>/", defaults={"subruta": ""})
@app.route("/resultados/<raiz>/<path:subruta>")
def resultados(raiz, subruta):
    base = RESULT_ROOTS.get(raiz)
    if base is None or not os.path.isdir(base):
        abort(404)
    full = safe_join(base, subruta) if subruta else base
    if full is None or not os.path.exists(full):
        abort(404)

    if os.path.isfile(full):
        name = os.path.basename(full)
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        # Los archivos exportados vienen de los chats: cualquier contacto puede
        # mandar un documento "factura.html" o un .svg con un script. Servido en
        # línea desde este mismo origen, ese script correría con la sesión de
        # Basic Auth abierta. Por eso solo imágenes, videos y audios (por
        # extensión, con su tipo forzado) se muestran en el navegador; todo lo
        # demás se descarga. nosniff evita que el navegador reinterprete el
        # tipo, y "sandbox" deja sin permisos a cualquier cosa que se abra.
        inline = _file_kind(name) != "archivo" and not request.args.get("descargar")
        if inline:
            mimetype = FORCED_MIMETYPES.get(ext) or mimetypes.guess_type(name)[0]
        else:
            mimetype = "application/octet-stream"
        resp = send_file(full, mimetype=mimetype, as_attachment=not inline, download_name=name)
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Content-Security-Policy"] = "sandbox"
        return resp

    dirs, files = [], []
    for entry in sorted(os.scandir(full), key=lambda e: e.name.lower()):
        rel = f"{subruta}/{entry.name}" if subruta else entry.name
        if entry.is_dir():
            count = size = 0
            for root, _d, names in os.walk(entry.path):
                for n in names:
                    count += 1
                    size += os.path.getsize(os.path.join(root, n))
            dirs.append({"name": entry.name, "rel": rel, "count": count, "size": size})
        elif entry.is_file():
            files.append({
                "name": entry.name, "rel": rel,
                "size": entry.stat().st_size, "kind": _file_kind(entry.name),
            })

    page = max(1, request.args.get("pagina", default=1, type=int))
    pages = max(1, (len(files) + FILES_PER_PAGE - 1) // FILES_PER_PAGE)
    page = min(page, pages)
    shown = files[(page - 1) * FILES_PER_PAGE: page * FILES_PER_PAGE]

    crumbs = [{"name": "exports" if raiz == "exports" else "zip_exports", "rel": ""}]
    acc = ""
    for part in [p for p in subruta.split("/") if p]:
        acc = f"{acc}/{part}" if acc else part
        crumbs.append({"name": part, "rel": acc})

    return render_template(
        "explorar.html", raiz=raiz, subruta=subruta, crumbs=crumbs,
        dirs=dirs, files=shown, total_files=len(files), page=page, pages=pages,
    )


if __name__ == "__main__":
    if not WEB_USER or not WEB_PASSWORD:
        raise SystemExit(
            "Define WEB_USER y WEB_PASSWORD (variables de entorno) antes de levantar la interfaz. "
            "Queda accesible en la LAN y expone datos personales de WhatsApp."
        )
    for d in (EXPORTS_DIR, BACKUPS_DIR, ZIP_UPLOADS_DIR, ZIP_EXPORTS_DIR):
        os.makedirs(d, exist_ok=True)
    msgstore_dir = os.path.dirname(os.path.abspath(MSGSTORE))
    if (os.path.basename(MSGSTORE) != "msgstore.db" or os.path.basename(WA_DB) != "wa.db"
            or os.path.dirname(os.path.abspath(WA_DB)) != msgstore_dir):
        print(
            f"Aviso: \"Sincronizar\" siempre escribe msgstore.db y wa.db en {msgstore_dir}/.\n"
            f"Con MSGSTORE_DB={MSGSTORE} y WA_DB={WA_DB}, la web no leería lo que sincroniza.\n"
            "Usa esos nombres en la misma carpeta, o sincroniza a mano con extract_msgstore.sh.",
            file=sys.stderr,
        )
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", "8081"))
    if host not in ("127.0.0.1", "localhost", "::1"):
        print(
            "Aviso: la interfaz escucha en la red por HTTP sin cifrar. La contraseña de Basic Auth\n"
            "viaja en texto plano y cualquiera en tu red podría leerla. Úsala solo en una red de\n"
            "confianza, o ponle HTTPS delante con un proxy (Caddy, nginx). Para uso solo local:\n"
            "WEB_HOST=127.0.0.1",
            file=sys.stderr,
        )
    app.run(host=host, port=port, threaded=True)
