"""Utilidades chicas para hablar con un dispositivo por ADB, compartidas
entre match_media.py y build_media_catalog.py."""
import hashlib
import shlex
import subprocess


def adb(*args):
    return subprocess.run(["adb", *args], capture_output=True, text=True)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def remote_scan(remote_dir, chunk_size=300):
    """Escanea remote_dir en el propio dispositivo (sin traer los archivos):
    tamaño/mtime (adb shell find -printf, un solo pull) y hash SHA-256, en
    lotes de `chunk_size` rutas por invocación de `sha256sum` — pasar las
    ~30 000 rutas de una sola vez a `find -exec sha256sum {} +` falla con
    "Argument list too long" en árboles grandes (probado con toybox find en
    Android); en lotes chicos no hay problema.

    Devuelve {remote_path: {"hash": ..., "size": ..., "mtime": ...}} (solo
    los archivos que se lograron hashear).
    """
    # adb shell junta todo en un solo string para el shell remoto: la ruta se
    # escapa con shlex.quote para que espacios o comillas no rompan (ni
    # inyecten nada en) el comando.
    stat_res = adb("shell", f"find {shlex.quote(remote_dir)} -type f -printf '%s|%T@|%p\\n'")
    entries = {}
    if stat_res.returncode != 0:
        return entries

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

    return {path: info for path, info in entries.items() if info["hash"]}
