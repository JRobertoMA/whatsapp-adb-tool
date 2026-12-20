"""Utilidades chicas para hablar con un dispositivo por ADB, compartidas
entre match_media.py y build_media_catalog.py."""
import hashlib
import shlex
import subprocess
import sys


def adb(*args):
    return subprocess.run(["adb", *args], capture_output=True, text=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def remote_scan(remote_dir, chunk_size=300, stats=None):
    """Escanea remote_dir en el propio dispositivo (sin traer los archivos):
    tamaño/mtime (adb shell find -printf, un solo pull) y hash SHA-256, en
    lotes de `chunk_size` rutas por invocación de `sha256sum` — pasar las
    ~30 000 rutas de una sola vez a `find -exec sha256sum {} +` falla con
    "Argument list too long" en árboles grandes (probado con toybox find en
    Android); en lotes chicos no hay problema.

    Devuelve {remote_path: {"hash": ..., "size": ..., "mtime": ...}} (solo
    los archivos que se lograron hashear). Si se pasa `stats` (un dict), se
    llena con "listed" (archivos que listó find) y "hashed" (los que además
    se lograron hashear), para que quien llama sepa si el escaneo fue
    completo.
    """
    # adb shell junta todo en un solo string para el shell remoto: la ruta se
    # escapa con shlex.quote para que espacios o comillas no rompan (ni
    # inyecten nada en) el comando.
    stat_res = adb("shell", f"find {shlex.quote(remote_dir)} -type f -printf '%s|%T@|%p\\n'")
    entries = {}
    if stats is not None:
        stats.update(listed=0, hashed=0)
    if stat_res.returncode != 0:
        errors = [line for line in (stat_res.stderr or "").splitlines() if line.strip()]
        if not stat_res.stdout.strip():
            detail = errors[0] if errors else f"código {stat_res.returncode}"
            print(f"Error: no se pudo listar {remote_dir} ({detail}).", file=sys.stderr)
            return entries
        # find sale con 1 si una sola subcarpeta no se puede leer, pero igual
        # lista todo lo demás: descartarlo dejaba el escaneo vacío sin avisar.
        print(
            f"Aviso: find no pudo leer parte de {remote_dir} ({len(errors)} errores; "
            f"primero: {errors[0] if errors else '?'}). Se usa lo que sí listó.",
            file=sys.stderr,
        )

    paths = []
    for line in stat_res.stdout.splitlines():
        parts = line.split("|", 2)
        if len(parts) != 3:
            continue
        size_s, mtime_s, path = parts
        try:
            entries[path] = {"hash": None, "size": int(size_s), "mtime": int(float(mtime_s))}
        except ValueError:
            continue
        paths.append(path)

    for i in range(0, len(paths), chunk_size):
        chunk = paths[i:i + chunk_size]
        quoted = " ".join(shlex.quote(p) for p in chunk)
        res = adb("shell", f"sha256sum {quoted}")
        for line in res.stdout.splitlines():
            digest, sep, path = line.partition("  ")
            if sep and len(digest) == 64 and path in entries:
                entries[path]["hash"] = digest

    result = {path: info for path, info in entries.items() if info["hash"]}
    if stats is not None:
        stats.update(listed=len(paths), hashed=len(result))
    return result
