#!/usr/bin/env python3
"""Organiza la multimedia dentro de un backup .zip oficial de WhatsApp
(Ajustes > Chats > Historial de chats > Exportar chat > CON multimedia).

Pensado para conversaciones que ya no existen en ningún teléfono (el chat
se vació/borró): no hay msgstore.db con esos mensajes, no hay teléfono principal al que
pedirle nada por adb, y no aplica media_catalog.db porque no hay ningún
dispositivo real de donde recuperar contenido hoy. La diferencia con
parse_whatsapp_backup.py es justamente esa — ahí el .txt solo trae el
*nombre* de cada adjunto y hay que resolverlo contra el catálogo del teléfono principal;
acá el .zip ya trae los archivos reales adentro, así que alcanza con
extraerlos, hashearlos y organizarlos.

No reimplementa nada que ya exista: el .txt se parsea con las mismas
funciones que usa parse_whatsapp_backup.py, y la carpeta "dueña" de cada
archivo (Remitente/Categoría/, o Compartido/ para stickers y contenido que
mandó más de un remitente) se decide con las mismas funciones que ya usa
match_media.py — ninguno de los dos se modifica.

Uso:
    python3 organize_zip_backup.py "Chat de WhatsApp con Ana.zip" \
        --chat-name Ana --out export_ana_zip

    # o con --me en vez de --chat-name (igual que parse_whatsapp_backup.py)
    python3 organize_zip_backup.py "Chat de WhatsApp con Ana.zip" \
        --me "Beto" --out export_ana_zip
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import zipfile
from collections import defaultdict

from adb_utils import sha256_file
from match_media import dest_path, group_category, group_owner, sanitize_name
from parse_whatsapp_backup import apply_from_me, parse_backup, resolve_me


def check_space(zf, extract_dir, out_dir):
    """Aborta antes de extraer si el contenido descomprimido no cabe. Un zip
    malformado o malicioso (zip bomb) puede declarar muchos GB a partir de
    unos pocos MB, y extraerlo a ciegas llenaría el disco."""
    needed = sum(info.file_size for info in zf.infolist())
    free = shutil.disk_usage(extract_dir).free
    # Los archivos se extraen a la carpeta temporal y después se mueven a
    # --out; si están en discos distintos, hace falta espacio en los dos.
    os.makedirs(out_dir, exist_ok=True)
    if os.stat(extract_dir).st_dev != os.stat(out_dir).st_dev:
        free = min(free, shutil.disk_usage(out_dir).free)
    if needed > free:
        raise SystemExit(
            f"El zip ocupa {needed / 1024**3:.1f} GB descomprimido y solo hay "
            f"{free / 1024**3:.1f} GB libres. Libera espacio o usa otra carpeta de salida."
        )


def find_chat_txt(extract_dir):
    candidates = []
    for root, _dirs, files in os.walk(extract_dir):
        for name in files:
            if name.lower().endswith(".txt"):
                candidates.append(os.path.join(root, name))
    if not candidates:
        raise SystemExit("No se encontró ningún .txt dentro del zip")
    if len(candidates) > 1:
        print(
            f"Aviso: {len(candidates)} archivos .txt en el zip, uso el primero: {candidates[0]}",
            file=sys.stderr,
        )
    return candidates[0]


def find_media_file(extract_dir, filename):
    """Busca un adjunto dentro de lo extraído del zip, y solo ahí.

    El nombre viene del .txt, que es contenido no confiable: un .txt
    manipulado podría mencionar "/etc/passwd" o "../../.ssh/id_rsa", y
    unirlo a extract_dir sin validar haría que el script tomara (y moviera
    a la carpeta de resultados) un archivo cualquiera del servidor. Por eso
    solo se aceptan nombres simples, sin separadores de ruta, y el
    resultado se confirma dentro de extract_dir.

    El export de WhatsApp con multimedia suele ser plano (.txt + archivos
    al mismo nivel), pero por si acaso busca el nombre en todo el árbol
    extraído."""
    if (not filename or filename != os.path.basename(filename) or "\\" in filename
            or filename in (".", "..") or "\x00" in filename):
        return None
    root_real = os.path.realpath(extract_dir)
    candidates = [os.path.join(extract_dir, filename)]
    for root, _dirs, files in os.walk(extract_dir):
        if filename in files:
            candidates.append(os.path.join(root, filename))
    for path in candidates:
        real = os.path.realpath(path)
        # realpath también descarta symlinks dentro del zip que apunten afuera
        if os.path.isfile(real) and os.path.commonpath([real, root_real]) == root_real:
            return real
    return None


def organize(zip_path, out_dir, me=None, chat_name=None):
    os.makedirs(out_dir, exist_ok=True)

    with tempfile.TemporaryDirectory() as extract_dir:
        with zipfile.ZipFile(zip_path) as zf:
            check_space(zf, extract_dir, out_dir)
            zf.extractall(extract_dir)

        txt_path = find_chat_txt(extract_dir)
        messages = parse_backup(txt_path)
        resolved_me = resolve_me(messages, me=me, chat_name=chat_name)
        apply_from_me(messages, resolved_me)
        default_other = chat_name or next(
            (m["sender"] for m in messages if m["sender"] and m["sender"] != resolved_me),
            "Contacto",
        )

        chat_json = [
            {"datetime": m["datetime"], "from_me": bool(m["from_me"]), "text": m["text"]}
            for m in messages
        ]
        with open(os.path.join(out_dir, "chat.json"), "w") as f:
            json.dump(chat_json, f, ensure_ascii=False, indent=2)
        with open(os.path.join(out_dir, "chat.txt"), "w") as f:
            for m, raw in zip(chat_json, messages):
                who = "Yo" if m["from_me"] else (raw["sender"] or default_other)
                f.write(f"[{m['datetime']}] {who}: {m['text'] or ''}\n")

        attachments = [m for m in messages if m["attachment_filename"]]
        groups = defaultdict(list)
        missing = []
        for m in attachments:
            local_path = find_media_file(extract_dir, m["attachment_filename"])
            if not local_path:
                missing.append(m)
                continue
            digest = sha256_file(local_path)
            groups[digest].append({
                "datetime": m["datetime"],
                "sender": "Yo" if m["from_me"] else m["sender"],
                "category": m["attachment_category"],
                "media_name": m["attachment_filename"],
                "_local_path": local_path,
                "_hash": digest,
            })

        media_out = os.path.join(out_dir, "media")
        result = []
        for digest, entries in groups.items():
            owner = sanitize_name(group_owner(entries))
            category = group_category(entries)
            src = entries[0]["_local_path"]
            dest = dest_path(os.path.join(media_out, owner, category), os.path.basename(src))
            shutil.move(src, dest)
            saved_as = os.path.relpath(dest, media_out)
            for e in entries:
                result.append({
                    "datetime": e["datetime"],
                    "sender": e["sender"],
                    "category": category,
                    "owner": owner,
                    "media_name": e["media_name"],
                    "file_hash_hex": digest,
                    "saved_as": saved_as,
                })

        with open(os.path.join(out_dir, "media_resultado.json"), "w") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)

        if missing:
            missing_out = [
                {"datetime": m["datetime"], "sender": m["sender"],
                 "category": m["attachment_category"], "media_name": m["attachment_filename"]}
                for m in missing
            ]
            with open(os.path.join(out_dir, "media_faltante.json"), "w") as f:
                json.dump(missing_out, f, ensure_ascii=False, indent=2)

    unique = len(groups)
    total_refs = len(attachments)
    found_refs = total_refs - len(missing)
    print(f"{len(messages)} mensajes -> {out_dir}/chat.txt, chat.json")
    print(
        f"{total_refs} referencias de multimedia, {unique} archivos únicos "
        f"({found_refs - unique} duplicados evitados), {len(missing)} sin encontrar en el zip"
    )
    print(f"Multimedia organizada en {media_out}/<remitente>/<categoría>/")
    print(f"Detalle en {out_dir}/media_resultado.json", end="")
    print(f", faltantes en {out_dir}/media_faltante.json" if missing else "")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("zip_path", help="Backup .zip exportado desde WhatsApp (con multimedia)")
    parser.add_argument("--me", help="Nombre/emoji exacto con el que aparecen tus propios mensajes")
    parser.add_argument("--chat-name", help="Nombre del contacto/chat — alternativa a --me")
    parser.add_argument(
        "--out",
        help="carpeta de salida (default: nombre del zip sin extensión)",
    )
    args = parser.parse_args()

    if not args.me and not args.chat_name:
        parser.error("Especifica --me o --chat-name")

    out_dir = args.out or os.path.splitext(os.path.basename(args.zip_path))[0]
    organize(args.zip_path, out_dir, me=args.me, chat_name=args.chat_name)


if __name__ == "__main__":
    main()
