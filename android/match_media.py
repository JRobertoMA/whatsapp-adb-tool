#!/usr/bin/env python3
"""Recupera la multimedia real de un chat (a partir de media_index.json,
generado por query_chat.py desde el msgstore.db del teléfono compañero) desde el
teléfono principal, verificando cada archivo por su hash SHA-256
— no por nombre, que no es único por chat (el contador de WhatsApp se
comparte entre todos los chats del mismo día).

Guarda cada archivo una sola vez por contenido (SHA-256), organizado como
`--out/<remitente>/<categoría>/archivo` (categoría: imagenes/, videos/,
gifs/, stickers/, notas_voz/, audio/, documentos/ — ver media_kind.py). El
remitente sale del campo "sender" de cada entrada de media_index.json
("Yo" o el nombre resuelto del contacto/participante). Los stickers, y
cualquier archivo que hayan mandado más de un remitente distinto (mismo
hash, más de un dueño), van a `--out/Compartido/<categoría>/` en vez de
"pertenecerle" a alguien — evita el dilema de duplicar o hardlinkear
contenido reenviado por varias personas.

Muchos mensajes pueden compartir el mismo archivo físico (el caso más común
son los stickers, reenviados decenas de veces en una conversación): en vez
de bajarlo y guardarlo una vez por mensaje, se baja una sola vez y todas las
entradas de media_index.json que comparten ese hash quedan registradas
apuntando al mismo archivo en media_resultado.json. Esto también evita
duplicar contenido en disco al volver a correr el script sobre un --out ya
poblado (antes de pedir nada por adb, se revisa qué hashes ya están
guardados) — y si ese archivo ya estaba guardado con la estructura vieja
(solo por categoría, de una corrida anterior a esta funcionalidad), se
reubica a su carpeta de remitente/categoría sin volver a descargarlo.

Si se pasa `--catalog media_catalog.db` (generado por build_media_catalog.py
con `--scan-device`), se consulta primero ahí: si el hash ya está resuelto
en el catálogo (de un escaneo general del teléfono principal), se hace un `adb pull`
directo a esa ruta sin pasar por ninguna de las fases de abajo.

Estrategia en tres fases, por cada archivo único (no por mensaje):
1. Ruta directa: `message_media.file_path` (ej. "Media/WhatsApp
   Video/Private/VID-20260515-WA0054.mp4") es la ruta real del archivo
   relativa a la carpeta WhatsApp/ de la app — reconstruirla y pedirla con
   `adb pull` directo es exacto y rápido (probado: recupera ~99.7% de los
   casos que tienen file_path). Como varios mensajes pueden compartir un
   mismo archivo (mismo hash) y solo el mensaje que originalmente lo
   descargó suele tener file_path (los reenvíos posteriores del mismo
   sticker no vuelven a escribirlo), se usa el file_path de cualquier
   mensaje del grupo que lo tenga, no solo el primero.
2. Escaneo de stickers por hash: los stickers reenviados llevan en el
   nombre la fecha en que se descargaron *la primera vez*, no la del
   mensaje que los reenvía — buscarlos por la fecha del mensaje (fase 3)
   casi nunca los encuentra. En cambio, se calcula el SHA-256 de todos los
   archivos de "WhatsApp Stickers" directamente en el dispositivo
   (`adb shell sha256sum`, sin traer los archivos solo para hashearlos) y
   se compara contra lo que falte.
3. Fallback por fecha+hash: para el resto (no stickers) que no tenga
   file_path o donde la ruta directa falla (ej. el archivo fue
   borrado/movido), se escanea por fecha embebida en el nombre
   (`*-YYYYMMDD-*`) y se verifica cada candidato por hash. Es más lento y
   en la práctica encontró menos casos reales que la ruta directa, así que
   solo corre sobre lo que quede pendiente.

Requiere el teléfono principal conectado por ADB (no necesita root: los archivos de
multimedia viven en almacenamiento compartido, accesibles con adb pull
normal).

Uso:
    python3 match_media.py --media-index export_ana/media_index.json \
        --out export_ana/media
"""
import argparse
import json
import os
import re
import shlex
import shutil
import sqlite3
import sys
import tempfile
from collections import defaultdict

from adb_utils import adb, remote_scan, sha256_file
from media_kind import classify

SHARED_OWNER = "Compartido"
UNKNOWN_OWNER = "Desconocido"


def sanitize_name(name):
    # Neutraliza separadores de ruta y caracteres de control para que un
    # nombre de contacto no rompa la estructura de carpetas.
    # "." y ".." no llevan separadores pero, usados como carpeta, apuntan a
    # la carpeta actual o a la de arriba.
    cleaned = re.sub(r"[\\/\x00-\x1f]", "_", name).strip()
    if cleaned in ("", ".", ".."):
        return UNKNOWN_OWNER
    return cleaned


def group_owner(entries):
    """Carpeta "dueña" del archivo: el remitente, si todas las entradas del
    grupo coinciden en uno solo; SHARED_OWNER si es un sticker o si más de
    un remitente distinto mandó el mismo contenido (no tiene un único
    dueño); UNKNOWN_OWNER si no hay info de remitente (media_index.json
    generado antes de esta función)."""
    category = group_category(entries)
    senders = {e["sender"] for e in entries if e.get("sender")}
    if category == "stickers" or len(senders) > 1:
        return SHARED_OWNER
    if len(senders) == 1:
        return next(iter(senders))
    return UNKNOWN_OWNER


def dest_path(out_dir, filename):
    # Evita pisar un archivo si dos entradas terminaran con el mismo nombre
    # (no debería pasar, el contador de WhatsApp es único, pero por si acaso).
    os.makedirs(out_dir, exist_ok=True)
    dest = os.path.join(out_dir, filename)
    if not os.path.exists(dest):
        return dest
    stem, ext = os.path.splitext(filename)
    n = 2
    while os.path.exists(os.path.join(out_dir, f"{stem}_{n}{ext}")):
        n += 1
    return os.path.join(out_dir, f"{stem}_{n}{ext}")


def group_category(entries):
    first = entries[0]
    return first.get("category") or classify(first.get("mime_type"), first.get("file_path"))


def group_file_path(entries):
    # Un archivo compartido por varios mensajes (mismo hash) suele tener
    # file_path solo en el mensaje que lo descargó por primera vez — los
    # reenvíos posteriores no lo repiten. Se usa el primero que sí lo tenga.
    for e in entries:
        if e.get("file_path"):
            return e["file_path"]
    return None


def scan_existing(out_dir):
    """Hashea lo que ya haya en --out (de corridas previas) para no volver a
    pedirlo por adb. Devuelve {hash: ruta_relativa_a_out_dir}."""
    resolved = {}
    if not os.path.isdir(out_dir):
        return resolved
    for root, _dirs, files in os.walk(out_dir):
        for name in files:
            full = os.path.join(root, name)
            resolved[sha256_file(full)] = os.path.relpath(full, out_dir)
    return resolved


def try_catalog_lookup(groups, catalog_db, out_dir, tmp_dir, resolved):
    """Si build_media_catalog.py ya escaneó el teléfono principal completo, la ruta real
    de cada hash ya se conoce de antemano — se pide directo, sin adivinar
    nada (ni ruta-directa de msgstore, ni escaneo de stickers, ni fallback
    por fecha)."""
    if not os.path.isfile(catalog_db):
        print(f"Aviso: no existe {catalog_db}; se omite la búsqueda en el catálogo.", file=sys.stderr)
        return 0, groups
    con = sqlite3.connect(catalog_db)
    if con.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'").fetchone() is None:
        # Catálogo sin escaneo del teléfono (p. ej. creado por una versión
        # vieja de parse_whatsapp_backup.py): se sigue con las demás fases.
        con.close()
        print(f"Aviso: {catalog_db} no tiene escaneo del teléfono principal (tabla files); "
              "se omite la búsqueda en el catálogo.", file=sys.stderr)
        return 0, groups
    matched = 0
    remaining = {}
    total = len(groups)
    for i, (digest, entries) in enumerate(groups.items(), 1):
        # Esta fase puede pedir miles de archivos sin otra salida; sin esto
        # el log (y la barra de la interfaz web) parecen colgados.
        if i == 1 or i % 100 == 0 or i == total:
            print(f"[catálogo {i}/{total}]", file=sys.stderr, flush=True)
        row = con.execute("SELECT remote_path FROM files WHERE hash = ? LIMIT 1", (digest,)).fetchone()
        if row is None:
            remaining[digest] = entries
            continue
        remote_path = row[0]
        local_tmp = os.path.join(tmp_dir, f"cat_{digest[:16]}")
        res = adb("pull", remote_path, local_tmp)
        if res.returncode != 0 or not os.path.exists(local_tmp) or sha256_file(local_tmp) != digest:
            if os.path.exists(local_tmp):
                os.remove(local_tmp)
            remaining[digest] = entries
            continue
        category = group_category(entries)
        owner = sanitize_name(group_owner(entries))
        dest = dest_path(os.path.join(out_dir, owner, category), os.path.basename(remote_path))
        shutil.move(local_tmp, dest)
        resolved[digest] = os.path.relpath(dest, out_dir)
        matched += 1
    con.close()
    return matched, remaining


def try_direct_paths(groups, whatsapp_root, out_dir, tmp_dir, resolved):
    matched = 0
    remaining = {}
    with_path = {h: e for h, e in groups.items() if group_file_path(e)}
    without_path = {h: e for h, e in groups.items() if not group_file_path(e)}

    for i, (digest, entries) in enumerate(with_path.items(), 1):
        file_path = group_file_path(entries)
        remote = f"{whatsapp_root}/{file_path}"
        local_tmp = os.path.join(tmp_dir, f"direct_{i}")
        print(f"[ruta directa {i}/{len(with_path)}] {file_path}", file=sys.stderr)
        res = adb("pull", remote, local_tmp)
        if res.returncode != 0 or not os.path.exists(local_tmp):
            remaining[digest] = entries
            continue
        if sha256_file(local_tmp) == digest:
            category = group_category(entries)
            owner = sanitize_name(group_owner(entries))
            dest = dest_path(os.path.join(out_dir, owner, category), os.path.basename(file_path))
            shutil.move(local_tmp, dest)
            resolved[digest] = os.path.relpath(dest, out_dir)
            matched += 1
        else:
            os.remove(local_tmp)
            remaining[digest] = entries

    remaining.update(without_path)
    return matched, remaining


def try_sticker_hash_scan(groups, whatsapp_root, out_dir, tmp_dir, resolved):
    pending = {h: e for h, e in groups.items() if group_category(e) == "stickers"}
    if not pending:
        return 0, groups

    remote_dir = f"{whatsapp_root}/Media/WhatsApp Stickers"
    print(f"Escaneando stickers del dispositivo por hash ({len(pending)} pendientes)...", file=sys.stderr)
    device_hashes = {info["hash"]: path for path, info in remote_scan(remote_dir).items()}
    print(f"{len(device_hashes)} stickers encontrados en el dispositivo", file=sys.stderr)

    matched = 0
    for digest, entries in pending.items():
        remote_path = device_hashes.get(digest)
        if not remote_path:
            continue
        local_tmp = os.path.join(tmp_dir, f"stk_{digest[:16]}")
        res = adb("pull", remote_path, local_tmp)
        if res.returncode != 0 or not os.path.exists(local_tmp):
            continue
        if sha256_file(local_tmp) != digest:
            os.remove(local_tmp)
            continue
        # Los stickers siempre son SHARED_OWNER (ver group_owner) — no hace
        # falta recalcularlo por entrada, ya se sabe la categoría acá.
        dest = dest_path(os.path.join(out_dir, SHARED_OWNER, "stickers"), os.path.basename(remote_path))
        shutil.move(local_tmp, dest)
        resolved[digest] = os.path.relpath(dest, out_dir)
        groups.pop(digest)
        matched += 1

    return matched, groups


def find_candidates(media_root, dates):
    # Se arma un único string de shell (en vez de pasar "(" ")" como args
    # sueltos) porque adb reenvía la lista de args unida por espacios al
    # shell remoto, y los paréntesis sueltos rompen el parseo ahí.
    # Las fechas vienen de media_index.json: solo se aceptan AAAAMMDD, y la
    # ruta se escapa, para que nada de ese archivo termine ejecutándose en
    # el shell del teléfono.
    safe_dates = sorted(d for d in dates if len(d) == 8 and d.isdigit())
    if not safe_dates:
        return []
    clauses = " -o ".join(f"-iname {shlex.quote(f'*-{d}-*')}" for d in safe_dates)
    cmd_str = f"find {shlex.quote(media_root)} -type f \\( {clauses} \\)"

    res = adb("shell", cmd_str)
    if res.returncode != 0:
        print(res.stderr, file=sys.stderr)
        return []
    return [line for line in res.stdout.splitlines() if line.strip()]


def try_date_scan(groups, media_root, out_dir, tmp_dir, resolved):
    if not groups:
        return 0, groups

    dates = {
        entry["datetime"][:10].replace("-", "")
        for entries in groups.values()
        for entry in entries
    }
    candidates = find_candidates(media_root, dates)
    print(f"{len(candidates)} candidatos por fecha para los {len(groups)} archivos restantes", file=sys.stderr)

    matched = 0
    for i, remote_path in enumerate(candidates, 1):
        print(f"[fallback por fecha {i}/{len(candidates)}] {remote_path}", file=sys.stderr)
        local_tmp = os.path.join(tmp_dir, f"cand_{i}")
        res = adb("pull", remote_path, local_tmp)
        if res.returncode != 0 or not os.path.exists(local_tmp):
            continue
        digest = sha256_file(local_tmp)
        entries = groups.pop(digest, None)
        if entries is not None:
            category = group_category(entries)
            owner = sanitize_name(group_owner(entries))
            dest = dest_path(os.path.join(out_dir, owner, category), os.path.basename(remote_path))
            shutil.move(local_tmp, dest)
            resolved[digest] = os.path.relpath(dest, out_dir)
            matched += 1
        else:
            os.remove(local_tmp)

    return matched, groups


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--media-index", required=True, help="media_index.json generado por query_chat.py")
    parser.add_argument("--out", required=True, help="carpeta donde copiar la multimedia encontrada (se organiza en subcarpetas por categoría)")
    parser.add_argument(
        "--whatsapp-root",
        default="/sdcard/Android/media/com.whatsapp/WhatsApp",
        help="carpeta raíz de WhatsApp en el teléfono principal (file_path es relativo a esta)",
    )
    parser.add_argument(
        "--skip-date-fallback",
        action="store_true",
        help="no correr el escaneo por fecha para lo que no se encuentre por ruta directa",
    )
    parser.add_argument(
        "--catalog",
        help="media_catalog.db (de build_media_catalog.py --scan-device): "
             "resuelve hashes ya conocidos sin ruta-directa/escaneo/fallback",
    )
    args = parser.parse_args()

    with open(args.media_index) as f:
        entries = json.load(f)

    groups = defaultdict(list)
    for e in entries:
        h = e.get("file_hash_hex")
        if h:
            groups[h].append(e)
    groups = dict(groups)
    # Copia completa e inmutable de hash -> entradas: las fases de abajo van
    # vaciando `groups` a medida que resuelven cosas, pero el paso de
    # reconciliación al final necesita poder consultar remitente/categoría
    # de *cualquier* hash resuelto, incluyendo los que ya estaban en disco.
    all_groups = dict(groups)

    if not groups:
        print("No hay hashes en media_index.json para buscar")
        return

    total_refs = sum(len(v) for v in groups.values())
    total_unique = len(groups)
    print(f"{total_refs} referencias de multimedia, {total_unique} archivos únicos por contenido "
          f"({total_refs - total_unique} duplicados evitados)")

    resolved = scan_existing(args.out)
    already_present = [h for h in groups if h in resolved]
    for h in already_present:
        groups.pop(h)
    if already_present:
        print(f"Ya en disco (de una corrida anterior): {len(already_present)}")

    os.makedirs(args.out, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp_dir:
        catalog_matched = 0
        if args.catalog and groups:
            catalog_matched, groups = try_catalog_lookup(groups, args.catalog, args.out, tmp_dir, resolved)
            print(f"Catálogo: {catalog_matched} encontrados, {len(groups)} restantes")

        direct_matched, groups = try_direct_paths(groups, args.whatsapp_root, args.out, tmp_dir, resolved)
        print(f"Ruta directa: {direct_matched} encontrados, {len(groups)} restantes")

        sticker_matched, groups = try_sticker_hash_scan(groups, args.whatsapp_root, args.out, tmp_dir, resolved)
        if sticker_matched:
            print(f"Escaneo de stickers por hash: {sticker_matched} encontrados, {len(groups)} restantes")

        fallback_matched = 0
        if groups and not args.skip_date_fallback:
            fallback_matched, groups = try_date_scan(
                groups, f"{args.whatsapp_root}/Media", args.out, tmp_dir, resolved
            )
            print(f"Fallback por fecha: {fallback_matched} encontrados")

    matched = len(already_present) + catalog_matched + direct_matched + sticker_matched + fallback_matched
    print(f"\nTotal: {matched}/{total_unique} archivos únicos encontrados y copiados a {args.out}/")
    print(f"{len(groups)} sin coincidencia (multimedia que ni el teléfono principal descargó)")

    # Reconciliación: todo lo resuelto (recién bajado, o ya encontrado en
    # --out de una corrida anterior a esta funcionalidad) debe terminar en
    # su carpeta remitente/categoría — mueve en el filesystem local lo que
    # no esté ya ahí, sin volver a pedirle nada al teléfono principal.
    reorganized = 0
    for digest, rel_path in list(resolved.items()):
        group_entries = all_groups.get(digest)
        if not group_entries:
            continue
        owner = sanitize_name(group_owner(group_entries))
        category = group_category(group_entries)
        correct_dir = os.path.join(owner, category)
        if os.path.dirname(rel_path) == correct_dir:
            continue
        current_path = os.path.join(args.out, rel_path)
        if not os.path.exists(current_path):
            continue
        dest = dest_path(os.path.join(args.out, correct_dir), os.path.basename(rel_path))
        shutil.move(current_path, dest)
        resolved[digest] = os.path.relpath(dest, args.out)
        reorganized += 1
    if reorganized:
        print(f"Reorganizados {reorganized} archivos a su carpeta de remitente/categoría")
        for root, dirs, _files in os.walk(args.out, topdown=False):
            for d in dirs:
                try:
                    os.rmdir(os.path.join(root, d))
                except OSError:
                    pass  # no estaba vacía, se deja como está

    out_parent = os.path.dirname(args.out.rstrip("/")) or "."

    result = []
    for e in entries:
        h = e.get("file_hash_hex")
        category = e.get("category") or classify(e.get("mime_type"), e.get("file_path"))
        owner = sanitize_name(group_owner(all_groups[h])) if h in all_groups else None
        result.append({**e, "category": category, "owner": owner, "saved_as": resolved.get(h)})
    result_path = os.path.join(out_parent, "media_resultado.json")
    with open(result_path, "w") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print(f"Detalle completo (incluye qué archivo comparte cada mensaje) en {result_path}")

    if groups:
        missing = [entry for entries in groups.values() for entry in entries]
        missing_path = os.path.join(out_parent, "media_faltante.json")
        with open(missing_path, "w") as f:
            json.dump(missing, f, ensure_ascii=False, indent=2)
        print(f"Detalle de lo faltante en {missing_path}")


if __name__ == "__main__":
    main()
