"""Corre los scripts existentes de android/ (query_chat.py,
match_media.py, build_media_catalog.py, extract_msgstore.sh, etc.)
como subprocesos en background, sin modificarlos ni importar sus funciones.

Se usa subprocess.Popen (no import + redirección de sys.stdout) a propósito:
redirigir stdout/stderr globalmente para capturar el progreso rompería con
jobs concurrentes en un Flask threaded — cada subproceso, en cambio, ya trae
su propio stdout/stderr aislado por el sistema operativo.

Cada job se guarda en disco (`<id>.json` con los metadatos, `<id>.log` con
la salida), así que el historial sobrevive a un reinicio del servidor. Los
jobs que estaban corriendo cuando el servidor se cayó quedan como
"interrumpido".
"""
import datetime
import json
import os
import subprocess
import threading
import uuid

ACTIVE = ("pending", "running")


def _now():
    return datetime.datetime.now().isoformat(timespec="seconds")


class Job:
    def __init__(self, jobs_dir, job_id, title, commands, cwd, extra_env=None,
                 result_path=None, lock_key=None, status="pending", created=None, finished=None):
        self.id = job_id
        self.title = title
        self.commands = commands
        self.cwd = cwd
        self.extra_env = extra_env or {}
        self.result_path = result_path
        self.lock_key = lock_key
        self.status = status  # pending | running | done | error | interrumpido
        self.created = created or _now()
        self.finished = finished
        self.meta_path = os.path.join(jobs_dir, f"{job_id}.json")
        self.log_path = os.path.join(jobs_dir, f"{job_id}.log")
        self._lines = None  # se carga del .log recién cuando alguien lo pide
        self._lock = threading.Lock()

    def save_meta(self):
        meta = {
            "id": self.id, "title": self.title, "commands": self.commands, "cwd": self.cwd,
            "result_path": self.result_path, "lock_key": self.lock_key, "status": self.status,
            "created": self.created, "finished": self.finished,
        }
        tmp = self.meta_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.meta_path)

    def _ensure_loaded(self):
        if self._lines is None:
            if os.path.exists(self.log_path):
                with open(self.log_path, encoding="utf-8", errors="replace") as f:
                    self._lines = [line.rstrip("\n") for line in f]
            else:
                self._lines = []

    def append(self, line):
        with self._lock:
            self._ensure_loaded()
            self._lines.append(line)
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")

    def read_since(self, since):
        """(líneas nuevas desde `since`, siguiente offset, estado)."""
        with self._lock:
            self._ensure_loaded()
            since = max(0, min(since, len(self._lines)))
            return self._lines[since:], len(self._lines), self.status

    def last_error(self):
        """Última línea útil del log: la que explica el error, no el aviso
        de código de salida que agrega este mismo módulo."""
        with self._lock:
            self._ensure_loaded()
            for line in reversed(self._lines):
                text = line.strip()
                if text and not text.startswith("[el proceso terminó") and not text.startswith("$ "):
                    return text
        return None

    def set_status(self, status):
        self.status = status
        if status not in ACTIVE:
            self.finished = _now()
        self.save_meta()


class JobManager:
    def __init__(self, jobs_dir):
        self.jobs_dir = jobs_dir
        os.makedirs(jobs_dir, exist_ok=True)
        self._jobs = {}
        self._lock = threading.Lock()
        self._load()

    def _load(self):
        for name in os.listdir(self.jobs_dir):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.jobs_dir, name)) as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                continue
            job = Job(
                self.jobs_dir, meta["id"], meta.get("title") or "Tarea", meta.get("commands", []),
                meta.get("cwd"), result_path=meta.get("result_path"), lock_key=meta.get("lock_key"),
                status=meta.get("status", "error"), created=meta.get("created"), finished=meta.get("finished"),
            )
            if job.status in ACTIVE:
                job.set_status("interrumpido")
            self._jobs[job.id] = job

    def busy(self, lock_key):
        return any(j.lock_key == lock_key and j.status in ACTIVE for j in self._jobs.values())

    def start(self, title, commands, cwd, extra_env=None, result_path=None, lock_key=None):
        """commands: lista de comandos (cada uno, una lista de args) a correr
        en secuencia. Devuelve el job_id, o None si `lock_key` (el serial de
        un teléfono) ya está ocupado por otro job en curso."""
        with self._lock:
            if lock_key and self.busy(lock_key):
                return None
            job_id = uuid.uuid4().hex[:12]
            job = Job(self.jobs_dir, job_id, title, commands, cwd, extra_env, result_path, lock_key)
            job.save_meta()
            self._jobs[job_id] = job
        threading.Thread(target=self._run, args=(job,), daemon=True).start()
        return job_id

    def get(self, job_id):
        return self._jobs.get(job_id)

    def all(self):
        return sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)

    @staticmethod
    def _run(job):
        job.set_status("running")
        env = {**os.environ, **job.extra_env, "PYTHONUNBUFFERED": "1"}
        for cmd in job.commands:
            job.append(f"$ {' '.join(cmd)}")
            try:
                proc = subprocess.Popen(
                    cmd, cwd=job.cwd, env=env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, bufsize=1, errors="replace",
                )
            except OSError as e:
                job.append(f"ERROR al lanzar el comando: {e}")
                job.set_status("error")
                return
            for line in proc.stdout:
                job.append(line.rstrip("\n"))
            proc.wait()
            if proc.returncode != 0:
                job.append(f"[el proceso terminó con código {proc.returncode}]")
                job.set_status("error")
                return
        job.set_status("done")
