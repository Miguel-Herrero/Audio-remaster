"""UI web local. Lista las carpetas de episodio bajo una raiz, muestra el
estado de cada paso leido del manifiesto, y permite lanzar el pipeline sin
salir del navegador.

No duplica logica del pipeline: cada ejecucion lanza el mismo
`python -m remaster.cli run ...` como subproceso y muestra su salida en
vivo — la UI es una capa fina sobre la misma CLI, nunca un segundo camino
de codigo. Lo mismo con la prosa: que hace cada paso y que salvaguarda
tiene sale de `remaster/steps_meta.py`, no del HTML.

La carpeta base ya no es solo `REMASTER_MOVIES_DIR`: se puede cambiar
desde el navegador (`POST /api/root`) y se recuerda entre arranques, para
que abrir la UI no exija saberse una variable de entorno. Lo mismo con el
token de MVSEP, que se lee y se guarda en un `.env`.

Arranque: `remaster ui` (ver remaster/cli.py).
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from datetime import datetime
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from ..cli import (
    DEFAULT_MSST_DATA_DIR,
    MSST_TIMINGS_PATH,
    STEP_ORDER,
    run_calibration,
    stats_search_dirs,
)
from ..doctor import run_all as doctor_run_all
from ..msst import MsstError, MsstRepo, catalog_with_status, find_model, load_catalog
from ..msst_timing import device_for, format_eta, speed_for
from ..events import read_events
from ..layout import EpisodeLayout
from ..manifest import Manifest
from ..reaper.render_stats import newest_render_stats
from ..profile import load_profile
from ..sep_estimate import estimate as estimate_separation
from ..sep_models import SepModelError, find_sep_model, models_for
from ..steps.project import project_hand_edited
from ..steps_meta import STEP_INFO
from .envfile import read_env, set_env_value

app = FastAPI(title="remaster")

_TEMPLATE_PATH = Path(__file__).parent / "templates" / "index.html"

# Preferencias de la UI (carpeta base, recientes, separador). Fuera del
# repo a proposito: son de esta maquina, no del proyecto.
_PREFS_PATH = Path.home() / ".config" / "remaster" / "ui.json"

# El `.env` del que se lee (y en el que se guarda) el token de MVSEP: la
# raiz del repo, que es donde uno lo espera.
_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"

_MAX_RECENT_ROOTS = 8


@dataclass
class Job:
    id: str
    episode: str
    command: list[str]  # argv completo tras `-m remaster.cli`, p.ej. ["run", "<ep>", "--from", ...]
    status: str = "running"  # running | done | error | cancelled
    log: list[str] = field(default_factory=list)
    process: Optional[subprocess.Popen] = None
    events_path: Optional[Path] = None
    started_at: float = field(default_factory=time.time)
    finished_at: Optional[float] = None
    kind: str = "pipeline"  # pipeline | msst | fetch | compare | mux
    cancelled: bool = False
    # La ultima linea vino de un "\r" (una barra de progreso reescribiendose)
    # y la siguiente debe sustituirla en vez de acumularse.
    overwrite_last: bool = False


_jobs: dict[str, Job] = {}
_jobs_lock = threading.Lock()

# Token en memoria del proceso. Se pasa al subproceso por entorno y nunca
# por argv, que cualquiera puede leer con `ps`.
_mvsep_token: Optional[str] = None


def _msst_setting(name: str, default: str = "") -> str:
    """Un ajuste de MSST: primero el entorno, luego el `.env`, luego el default."""
    return os.environ.get(name) or read_env(_ENV_PATH).get(name) or default


def _msst_repo() -> MsstRepo:
    return MsstRepo(
        root=Path(_msst_setting("MSST_REPO_DIR", "~/no-configurado")).expanduser(),
        data_dir=Path(_msst_setting("MSST_DATA_DIR", str(DEFAULT_MSST_DATA_DIR))).expanduser(),
    )


def _msst_catalog():
    extra = _msst_setting("MSST_CATALOG")
    path = Path(extra).expanduser() if extra else _ENV_PATH.parent / "msst_models.local.toml"
    return load_catalog(extra=path)


def _msst_output_dir() -> Path:
    return Path(_msst_setting("MSST_OUTPUT_DIR", str(Path.home() / "Movies" / "_separaciones"))).expanduser()


# --------------------------------------------------------------------------
# Preferencias y carpeta base
# --------------------------------------------------------------------------

def _load_prefs() -> dict:
    try:
        return json.loads(_PREFS_PATH.read_text(encoding="utf-8"))
    except (FileNotFoundError, NotADirectoryError, PermissionError, json.JSONDecodeError):
        return {}


def _save_prefs(prefs: dict) -> None:
    try:
        _PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        _PREFS_PATH.write_text(json.dumps(prefs, indent=2, ensure_ascii=False), encoding="utf-8")
    except OSError:
        # Recordar la carpeta es una comodidad; si el disco dice que no,
        # la UI sigue funcionando con lo que haya en memoria.
        pass


def _default_root() -> Path:
    """Primero lo que dijo `remaster ui --movies-dir`/el entorno, luego lo
    ultimo que se uso en el navegador, y si no ~/Movies.
    """
    from_env = os.environ.get("REMASTER_MOVIES_DIR")
    if from_env:
        return Path(from_env).expanduser()
    recent = _load_prefs().get("recent_roots") or []
    if recent:
        return Path(recent[0]).expanduser()
    return Path.home() / "Movies"


_root: Path = _default_root()


def _movies_dir() -> Path:
    return _root


def _count_episodes(root: Path) -> int:
    if not root.is_dir():
        return 0
    try:
        return sum(1 for c in root.iterdir() if c.is_dir() and (c / "00_sources").is_dir())
    except PermissionError:
        return 0


def _root_payload() -> dict:
    root = _movies_dir()
    return {
        "path": str(root),
        "exists": root.is_dir(),
        "episode_count": _count_episodes(root),
        "recent": _load_prefs().get("recent_roots") or [],
        "home": str(Path.home()),
    }


@app.get("/api/root")
def api_root_get() -> JSONResponse:
    return JSONResponse(_root_payload())


def _clean_path(raw: str) -> str:
    """Lo que suelta un arrastre del Finder, convertido en ruta.

    El navegador entrega un `file://` URL con los espacios escapados. Se
    limpia aqui, en un solo sitio, porque lo arrastran tanto la carpeta base
    como el fichero a separar.
    """
    raw = (raw or "").strip()
    if raw.startswith("file://"):
        from urllib.parse import unquote, urlparse
        raw = unquote(urlparse(raw).path)
    return raw


@app.post("/api/root")
def api_root_set(payload: dict) -> JSONResponse:
    """Cambia la carpeta base. Valida antes de aceptar: decir 'ninguna
    carpeta' con un mensaje util es mejor que una lista vacia sin motivo.
    """
    global _root
    raw = _clean_path(payload.get("path") or "")
    if not raw:
        raise HTTPException(400, "falta 'path'")
    path = Path(raw).expanduser()
    if not path.exists():
        raise HTTPException(400, f"no existe: {path}")
    if not path.is_dir():
        raise HTTPException(400, f"no es una carpeta: {path}")

    _root = path.resolve()
    prefs = _load_prefs()
    recent = [str(_root)] + [r for r in (prefs.get("recent_roots") or []) if r != str(_root)]
    prefs["recent_roots"] = recent[:_MAX_RECENT_ROOTS]
    _save_prefs(prefs)
    return JSONResponse(_root_payload())


# --------------------------------------------------------------------------
# Token de MVSEP
# --------------------------------------------------------------------------

def _token_source() -> tuple[Optional[str], str]:
    """(token, de donde salio). Orden: lo que se metio en esta sesion,
    luego el `.env`, luego el entorno del proceso.
    """
    if _mvsep_token:
        return _mvsep_token, "sesion"
    from_file = read_env(_ENV_PATH).get("MVSEP_API_TOKEN")
    if from_file:
        return from_file, ".env"
    from_env = os.environ.get("MVSEP_API_TOKEN")
    if from_env:
        return from_env, "entorno"
    return None, ""


@app.get("/api/secrets")
def api_secrets_get() -> JSONResponse:
    """Si hay token y de donde sale. Nunca devuelve el token: la UI solo
    necesita saber que esta puesto para no volver a pedirlo.
    """
    token, source = _token_source()
    return JSONResponse({
        "mvsep_token_set": bool(token),
        "source": source,
        "env_path": str(_ENV_PATH),
    })


@app.post("/api/secrets")
def api_secrets_set(payload: dict) -> JSONResponse:
    global _mvsep_token
    token = (payload.get("mvsep_token") or "").strip()
    if not token:
        raise HTTPException(400, "falta 'mvsep_token'")
    _mvsep_token = token
    if payload.get("remember"):
        try:
            set_env_value(_ENV_PATH, "MVSEP_API_TOKEN", token)
        except OSError as exc:
            raise HTTPException(500, f"no he podido escribir {_ENV_PATH}: {exc}") from exc
    return api_secrets_get()


# --------------------------------------------------------------------------
# Episodios
# --------------------------------------------------------------------------

def _render_stats_info(layout: EpisodeLayout) -> dict:
    """Que sabemos del render_stats.html que REAPER deja en el temporal.

    La UI lo enseña porque el dry run es manual: sin el, `verify` se omite,
    y conviene ver de cuando es la medida antes de fiarse.
    """
    path = newest_render_stats(stats_search_dirs(layout))
    if path is None:
        return {"found": False}
    mtime = path.stat().st_mtime
    return {
        "found": True,
        "path": str(path),
        "age_minutes": round((time.time() - mtime) / 60),
        "modified": datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M"),
        # El proyecto guardado despues de medir invalida la medida: es el
        # error que mas veces lleva a mirar un informe caducado.
        "stale_vs_project": _project_saved_after(layout, mtime),
    }


def _project_saved_after(layout: EpisodeLayout, mtime: float) -> bool:
    try:
        return layout.rpp_edit.stat().st_mtime > mtime
    except OSError:
        return False


def _episode_steps(layout: EpisodeLayout, manifest: Manifest) -> dict[str, dict]:
    """Lo que ya esta hecho de cada paso, para poblar el timeline al abrir
    el episodio en vez de esperar a una ejecucion.

    Un paso puede tener varias entradas en el manifiesto, una por idioma
    (`extract:es`, `extract:en`, `separate:en`…): cuentan como el mismo
    paso, y la duracion del paso es la suma. Buscar solo la clave exacta
    daba por no hecho medio pipeline.

    Ni `ingest` ni `verify` escriben en el manifiesto — el primero solo
    clasifica y el segundo solo lee —, asi que su estado se deduce de lo
    que dejan a la vista.
    """
    out: dict[str, dict] = {}
    for key in STEP_ORDER:
        entries = [
            entry for name, entry in manifest.data.items()
            if name == key or name.startswith(f"{key}:")
        ]
        if not entries:
            continue
        seconds = sum(e.get("duration_seconds") or 0.0 for e in entries)
        out[key] = {
            "done": True,
            "seconds": round(seconds, 2),
            "recorded_at": max((e.get("recorded_at") or "") for e in entries) or None,
            "parts": len(entries),
        }

    if layout.sources.is_dir() and any(layout.sources.iterdir()):
        out.setdefault("ingest", {"done": True, "seconds": None, "recorded_at": None, "parts": 1})
    if (layout.state_dir / "verify.html").exists():
        out.setdefault("verify", {"done": True, "seconds": None, "recorded_at": None, "parts": 1})
    return out


def _list_episodes() -> list[dict]:
    root = _movies_dir()
    if not root.is_dir():
        return []
    episodes = []
    for child in sorted(root.iterdir()):
        if not child.is_dir() or not (child / "00_sources").is_dir():
            continue
        layout = EpisodeLayout(root=child)
        manifest = Manifest(layout.manifest_path)
        episodes.append({
            "code": layout.code,
            "path": str(child),
            "steps": _episode_steps(layout, manifest),
            "steps_total": len(STEP_ORDER),
            "has_align_png": layout.align_png_path.exists(),
            "has_final_mkv": any(child.glob("*.mkv")),
            "has_rpp": layout.rpp_edit.exists(),
            "has_verify": (layout.state_dir / "verify.html").exists(),
            "rpp_hand_edited": project_hand_edited(layout, manifest),
        })
    return episodes


@app.get("/api/episodes")
def api_episodes() -> JSONResponse:
    return JSONResponse(_list_episodes())


@app.get("/api/steps")
def api_steps() -> JSONResponse:
    """Los pasos en orden, cada uno con que hace y que protege."""
    return JSONResponse([info.as_dict() for info in STEP_INFO])


# --------------------------------------------------------------------------
# Ciclo de vida: lo que usa Remaster.app (ver remaster/macapp.py)
# --------------------------------------------------------------------------

@app.get("/api/health")
def api_health() -> JSONResponse:
    """La firma que busca el lanzador antes de abrir el navegador.

    No basta con que el puerto responda: podria ser otra aplicacion, y
    abrirla en el navegador seria peor que avisar.
    """
    return JSONResponse({"app": "remaster", "pid": os.getpid()})


@app.get("/api/doctor")
def api_doctor() -> JSONResponse:
    """`remaster doctor`, para la guia: que falta antes de empezar."""
    return JSONResponse([
        {"name": c.name, "ok": c.ok, "detail": c.detail, "fix_hint": c.fix_hint}
        for c in doctor_run_all()
    ])


def _running_jobs() -> list[Job]:
    with _jobs_lock:
        return [job for job in _jobs.values() if job.status == "running"]


@app.post("/api/shutdown")
def api_shutdown() -> JSONResponse:
    """Apaga el servidor. Lanzado desde la .app, no hay Ctrl+C que valga.

    Se niega con algo en marcha: los jobs van en su propio grupo de
    procesos, asi que apagar no los mataria — seguirian sin nadie que los
    mire ni los pueda cancelar.
    """
    running = _running_jobs()
    if running:
        raise HTTPException(409, f"hay {len(running)} tarea(s) en marcha: cancelalas o espera a que acaben")

    def _stop() -> None:
        # Un poco de margen para que la respuesta llegue al navegador.
        time.sleep(0.3)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop, daemon=True).start()
    return JSONResponse({"status": "stopping"})


@app.get("/api/sep-models")
def api_sep_models() -> JSONResponse:
    """Los modelos con que el paso «separate» puede separar, por backend,
    y el que usa el perfil de serie si no se elige otro."""
    profile = load_profile()
    return JSONResponse({
        "local": {
            "default": profile.local_separation.default_model,
            "models": [m.as_dict() for m in models_for("local")],
        },
        "mvsep": {
            "default": profile.mvsep_separation.default_model,
            "models": [m.as_dict() for m in models_for("mvsep")],
        },
    })


@app.get("/api/episodes/{code}/separate-estimate")
def api_separate_estimate(code: str, model: str, backend: str = "") -> JSONResponse:
    """Tiempo (local) o creditos (MVSep) del paso «separate» con ese modelo,
    para confirmarlo antes de lanzar."""
    layout = EpisodeLayout(root=_movies_dir() / code)
    if not layout.sources.is_dir():
        raise HTTPException(404, f"no existe el episodio {code}")
    try:
        sep_model = find_sep_model(model, backend or None)
    except SepModelError as exc:
        raise HTTPException(400, str(exc)) from exc
    catalog = _msst_catalog() if sep_model.engine == "msst" else None
    return JSONResponse(estimate_separation(
        layout, Manifest(layout.manifest_path), sep_model, catalog, MSST_TIMINGS_PATH,
    ))


def _remaster4k_video(layout: EpisodeLayout) -> Optional[Path]:
    from ..sources import SourcesError, classify_sources
    try:
        r4k = classify_sources(layout.sources).remaster4k
    except SourcesError:
        return None
    return r4k.video.path if r4k else None


def _sync4k_layout(code: str) -> EpisodeLayout:
    layout = EpisodeLayout(root=_movies_dir() / code)
    if not layout.sources.is_dir():
        raise HTTPException(404, f"no existe el episodio {code}")
    return layout


@app.get("/api/episodes/{code}/sync4k")
def api_sync4k(code: str) -> JSONResponse:
    """El desfase 4K guardado (lo que aplicara remux4k), si lo hay."""
    from ..sync4k import load_setting
    layout = _sync4k_layout(code)
    video = _remaster4k_video(layout)
    saved = load_setting(layout)
    return JSONResponse({
        "has_4k": video is not None,
        "video": video.name if video else None,
        "saved": None if saved is None else {
            "video_delay_ms": saved.video_delay_ms, "source": saved.source,
            "saved_at": saved.saved_at,
            "stale": bool(video and saved.remaster_video and saved.remaster_video != video.name),
        },
    })


@app.post("/api/episodes/{code}/sync4k/measure")
def api_sync4k_measure(code: str) -> JSONResponse:
    """Mide sin guardar: unos segundos de ffmpeg y una correlacion."""
    from ..sync4k import Sync4KError, measure, measurement_as_dict
    layout = _sync4k_layout(code)
    video = _remaster4k_video(layout)
    if video is None:
        raise HTTPException(400, "no hay fuente 4K en 00_sources")
    try:
        m = measure(layout.en_source, video)
    except Sync4KError as exc:
        raise HTTPException(400, str(exc)) from exc
    return JSONResponse(measurement_as_dict(m))


@app.post("/api/episodes/{code}/sync4k")
def api_sync4k_save(code: str, payload: dict) -> JSONResponse:
    """Guarda el desfase que aplicara remux4k. `source` dice si es el
    medido tal cual o uno puesto a mano."""
    from ..sync4k import Sync4KSetting, save_setting
    layout = _sync4k_layout(code)
    video = _remaster4k_video(layout)
    if video is None:
        raise HTTPException(400, "no hay fuente 4K en 00_sources")
    try:
        delay = int(round(float(payload["video_delay_ms"])))
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, "falta 'video_delay_ms' (milisegundos)") from exc
    if abs(delay) > 60_000:
        raise HTTPException(400, "un desfase de mas de un minuto no es un desfase: revisa la medida")
    source = "medido" if payload.get("source") == "medido" else "manual"
    save_setting(layout, Sync4KSetting(
        video_delay_ms=delay, source=source, remaster_video=video.name,
        measurement=payload.get("measurement") if source == "medido" else None,
    ))
    return api_sync4k(code)


@app.get("/api/episodes/{code}/render-stats")
def api_render_stats(code: str) -> JSONResponse:
    return JSONResponse(_render_stats_info(EpisodeLayout(root=_movies_dir() / code)))


@app.get("/api/episodes/{code}/verify.html")
def api_verify_report(code: str) -> FileResponse:
    path = EpisodeLayout(root=_movies_dir() / code).state_dir / "verify.html"
    if not path.exists():
        raise HTTPException(404, "todavia no hay informe: ejecuta el paso «verify»")
    return FileResponse(path, media_type="text/html")


@app.get("/api/episodes/{code}/align.png")
def api_align_png(code: str) -> FileResponse:
    layout = EpisodeLayout(root=_movies_dir() / code)
    if not layout.align_png_path.exists():
        raise HTTPException(404, "sin align.png todavia")
    return FileResponse(layout.align_png_path)


# --------------------------------------------------------------------------
# Ejecucion
# --------------------------------------------------------------------------

def _pump_output(proc: subprocess.Popen, job: Job) -> None:
    """Vuelca la salida del subproceso al log, en vivo.

    No se puede iterar por lineas: `tqdm` (y `ffmpeg`) pintan el progreso con
    "\r" y sin salto de linea, asi que un `for line in stdout` se quedaria
    bloqueado hasta el final de la fase y la barra pareceria congelada. Se lee
    con `read1`, que devuelve lo que haya sin esperar a llenar el bufer, y se
    trata "\r" como reescritura de la ultima linea, igual que un terminal.
    """
    assert proc.stdout is not None
    pending = ""
    while True:
        chunk = proc.stdout.read1(4096)
        if not chunk:
            break
        pending += chunk.decode("utf-8", errors="replace")
        while True:
            cut = min(
                (i for i in (pending.find("\n"), pending.find("\r")) if i >= 0),
                default=-1,
            )
            if cut < 0:
                break
            text, sep, pending = pending[:cut], pending[cut], pending[cut + 1:]
            _append_line(job, text, overwrite=sep == "\r")
    if pending:
        _append_line(job, pending, overwrite=True)


def _append_line(job: Job, text: str, overwrite: bool) -> None:
    with _jobs_lock:
        if job.overwrite_last and job.log:
            job.log[-1] = text
        else:
            job.log.append(text)
        job.overwrite_last = overwrite


def _run_job(job: Job) -> None:
    env = dict(os.environ)
    token, _ = _token_source()
    if token:
        # Por entorno, no por argv: `ps aux` enseña los argumentos de
        # cualquier proceso a cualquier usuario de la maquina.
        env["MVSEP_API_TOKEN"] = token
    # rich colorea con secuencias ANSI que en un <pre> del navegador se
    # ven como basura ("[1mverify[0m"). Se le pide que no coloree, y
    # se le da mas ancho que los 80 que asume al no hablar con un
    # terminal, que parten las tablas por la mitad.
    env["NO_COLOR"] = "1"
    env["TERM"] = "dumb"
    env["COLUMNS"] = "110"

    proc = subprocess.Popen(
        [sys.executable, "-m", "remaster.cli", *job.command],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
        # Sesion propia para poder matar al grupo entero: lo que de verdad
        # consume la maquina (ffmpeg, REAPER, inference.py) es un nieto, y
        # matar solo a la CLI lo dejaria vivo.
        start_new_session=True,
    )
    job.process = proc
    _pump_output(proc, job)
    proc.wait()
    with _jobs_lock:
        if job.cancelled:
            job.status = "cancelled"
        else:
            job.status = "done" if proc.returncode == 0 else "error"
        job.finished_at = time.time()


def _start_job(
    episode: str, command: list[str], with_events: bool = False, kind: str = "pipeline"
) -> JSONResponse:
    job_id = uuid.uuid4().hex[:12]
    events_path = None
    if with_events:
        fd, name = tempfile.mkstemp(prefix=f"remaster-{job_id}-", suffix=".ndjson")
        os.close(fd)
        events_path = Path(name)
        command = [*command, "--events", str(events_path)]
    job = Job(id=job_id, episode=episode, command=command, events_path=events_path, kind=kind)
    with _jobs_lock:
        _jobs[job_id] = job
    threading.Thread(target=_run_job, args=(job,), daemon=True).start()
    return JSONResponse({"job_id": job_id})


@app.post("/api/run")
def api_run(payload: dict) -> JSONResponse:
    episode = payload.get("episode")
    if not episode:
        raise HTTPException(400, "falta 'episode'")

    args = [
        "--from", payload.get("from_step", "ingest"),
        "--to", payload.get("to_step", "mux"),
        "--separator", payload.get("separator", "local"),
    ]
    if payload.get("sep_model"):
        args += ["--sep-model", payload["sep_model"]]
    if payload.get("force"):
        args.append("--force")
    if payload.get("final_name"):
        args += ["--name", payload["final_name"]]

    return _start_job(episode, ["run", episode, *args], with_events=True)


@app.get("/api/jobs/{job_id}")
def api_job(job_id: str) -> JSONResponse:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(404, "job no encontrado")
        payload = {
            "status": job.status,
            "kind": job.kind,
            "log": "\n".join(job.log),
            "events": read_events(job.events_path) if job.events_path else [],
            "seconds": round((job.finished_at or time.time()) - job.started_at, 1),
        }
    return JSONResponse(payload)


@app.post("/api/calibrate")
def api_calibrate(payload: dict) -> JSONResponse:
    """Misma logica que `remaster calibrate` (remaster/cli.py:run_calibration)
    — la UI no reimplementa el ajuste, solo lo envuelve en HTTP.
    """
    episode = payload.get("episode")
    points = payload.get("points") or []
    if not episode:
        raise HTTPException(400, "falta 'episode'")
    if len(points) < 2:
        raise HTTPException(400, "hacen falta al menos 2 puntos")

    try:
        es_times = [float(p["es"]) for p in points]
        en_times = [float(p["en"]) for p in points]
    except (KeyError, TypeError, ValueError) as exc:
        raise HTTPException(400, f"puntos invalidos: {exc}") from exc

    try:
        result, step_ran = run_calibration(
            Path(episode), es_times, en_times,
            against_offset=float(payload.get("against_offset", 0.0)),
            apply=bool(payload.get("apply", False)),
            force=bool(payload.get("force", False)),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc

    return JSONResponse({
        "offset_seconds": result.offset_seconds,
        "drift_slope": result.drift_slope,
        "residuals": list(result.residuals),
        "applied": bool(payload.get("apply", False)),
        "step_ran": step_ran,
    })


@app.post("/api/jobs/{job_id}/cancel")
def api_job_cancel(job_id: str) -> JSONResponse:
    """Para un job en marcha.

    Se manda la senal al *grupo* de procesos, no al hijo: `inference.py` y
    `ffmpeg` son nietos, y un terminate a la CLI los dejaria corriendo. Si a
    los cinco segundos siguen vivos, se pasa a SIGKILL.
    """
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job:
            raise HTTPException(404, "job no encontrado")
        if job.status != "running" or job.process is None:
            return JSONResponse({"status": job.status})
        job.cancelled = True
        proc = job.process

    def _stop() -> None:
        try:
            group = os.getpgid(proc.pid)
        except ProcessLookupError:
            return
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(group, sig)
            except ProcessLookupError:
                return
            try:
                proc.wait(timeout=5)
                return
            except subprocess.TimeoutExpired:
                continue

    threading.Thread(target=_stop, daemon=True).start()
    return JSONResponse({"status": "cancelling"})


# --------------------------------------------------------------------------
# Laboratorio de separacion (MSST)
# --------------------------------------------------------------------------

@app.get("/api/msst")
def api_msst() -> JSONResponse:
    repo = _msst_repo()
    configured = bool(_msst_setting("MSST_REPO_DIR"))
    return JSONResponse({
        "repo_path": str(repo.root) if configured else "",
        "data_dir": str(repo.data_dir),
        "output_dir": str(_msst_output_dir()),
        "problems": ["falta la carpeta del repo"] if not configured else repo.problems(),
        "env_path": str(_ENV_PATH),
    })


@app.post("/api/msst")
def api_msst_set(payload: dict) -> JSONResponse:
    """Fija las rutas y las deja escritas en el `.env`, para el proximo arranque."""
    for key, raw in (
        ("MSST_REPO_DIR", payload.get("repo_path")),
        ("MSST_OUTPUT_DIR", payload.get("output_dir")),
    ):
        if raw is None:
            continue
        value = _clean_path(str(raw))
        if key == "MSST_REPO_DIR" and value and not Path(value).is_dir():
            raise HTTPException(400, f"no existe la carpeta: {value}")
        os.environ[key] = value
        try:
            set_env_value(_ENV_PATH, key, value)
        except OSError:
            # Que no se pueda escribir el .env no debe impedir separar ahora.
            pass
    return api_msst()


@app.get("/api/msst/models")
def api_msst_models() -> JSONResponse:
    return JSONResponse(catalog_with_status(_msst_catalog(), _msst_repo()))


@app.post("/api/msst/models/{model_id}/download")
def api_msst_download(model_id: str, payload: dict | None = None) -> JSONResponse:
    lang = (payload or {}).get("lang")
    try:
        model = find_model(_msst_catalog(), model_id)
        model.variant(lang)
    except MsstError as exc:
        raise HTTPException(400, str(exc)) from exc
    command = ["msst-fetch", model_id]
    if lang:
        command += ["--lang", lang]
    return _start_job(model_id, command, kind="fetch")


@app.get("/api/msst/eta")
def api_msst_eta(path: str, model: str, lang: str = "", cpu: bool = False) -> JSONResponse:
    """Cuanto va a tardar, antes de lanzarlo.

    Se calcula aqui y no en el navegador porque hace falta la duracion real
    del audio (ffprobe) y el historial de esta maquina.
    """
    audio = Path(_clean_path(path))
    if not audio.is_file():
        raise HTTPException(400, "no existe el fichero")
    try:
        found = find_model(_msst_catalog(), model)
        variant = found.variant(lang or None)
    except MsstError as exc:
        raise HTTPException(400, str(exc)) from exc

    from ..probe import probe_file
    try:
        seconds = probe_file(audio).duration
    except Exception:
        raise HTTPException(400, "no he podido leer la duracion del audio")

    device = device_for(found, force_cpu=cpu)
    speed, origin = speed_for(found, variant.id if variant else None, device,
                              MSST_TIMINGS_PATH)
    return JSONResponse({
        "audio_seconds": round(seconds, 1),
        "eta_seconds": round(speed.estimate(seconds)),
        "eta": format_eta(speed.estimate(seconds)),
        "device": device,
        "source": origin,
    })


@app.post("/api/msst/run")
def api_msst_run(payload: dict) -> JSONResponse:
    audio = _clean_path(str(payload.get("input") or ""))
    if not audio:
        raise HTTPException(400, "falta el fichero de entrada")
    if not Path(audio).is_file():
        raise HTTPException(400, f"no existe el fichero: {audio}")

    model_id = payload.get("model")
    if not model_id:
        raise HTTPException(400, "falta el modelo")
    try:
        model = find_model(_msst_catalog(), model_id)
        variant = model.variant(payload.get("lang"))
    except MsstError as exc:
        raise HTTPException(400, str(exc)) from exc

    status = _msst_repo().status(model, variant)
    if not status["checkpoint_ok"]:
        raise HTTPException(400, "faltan los pesos de ese modelo: descargalos primero")

    out_dir = _clean_path(str(payload.get("output_dir") or "")) or str(_msst_output_dir())
    command = [
        "msst", audio,
        "--model", model_id,
        "--out", out_dir,
        "--format", payload.get("format", "flac24"),
    ]
    if variant:
        command += ["--lang", variant.id]
    if payload.get("extract_instrumental"):
        command.append("--extract-instrumental")
    if payload.get("tta"):
        command.append("--tta")
    if payload.get("cpu"):
        command.append("--cpu")
    return _start_job(Path(audio).name, command, with_events=True, kind="msst")


# --------------------------------------------------------------------------
# Comparar versiones (remaster/compare/)
# --------------------------------------------------------------------------
#
# El navegador no puede dar la ruta real de un fichero elegido con <input
# type=file>, y la comparativa la necesita (ffmpeg lee del disco, no de una
# subida). Por eso la UI explora carpetas a traves del servidor. Lo mismo
# vale si algun dia el servidor corre en el mini-pc y la UI en el Mac: las
# rutas son siempre las de la maquina que ejecuta la comparativa.

_NETWORK_FS = {"smbfs", "nfs", "afpfs", "webdav", "cifs", "nfs4", "fuse.sshfs", "osxfuse", "macfuse"}


def _network_mounts() -> list[tuple[str, str]]:
    """(punto de montaje, tipo) de los discos de red montados."""
    try:
        out = subprocess.run(["mount"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    mounts = []
    for line in out.splitlines():
        # macOS: "//user@host/share on /Volumes/share (smbfs, nodev, ...)"
        # Linux: "host:/x on /mnt/x type nfs4 (rw,...)"
        if " on " not in line:
            continue
        rest = line.split(" on ", 1)[1]
        if " type " in rest:
            point, _, tail = rest.partition(" type ")
            fstype = tail.split()[0]
        else:
            point, _, tail = rest.rpartition(" (")
            fstype = tail.split(",")[0].strip(") ")
        if fstype in _NETWORK_FS:
            mounts.append((point, fstype))
    return mounts


def _is_remote(path: str, mounts: list[tuple[str, str]]) -> bool:
    return any(path == mp or path.startswith(mp.rstrip("/") + "/") for mp, _ in mounts)


def _compare_out_dir() -> Path:
    from ..cli import compare_default_out
    return compare_default_out()


@app.get("/api/compare/places")
def api_compare_places() -> JSONResponse:
    """Atajos del explorador: casa, Peliculas, discos montados (los de red marcados)."""
    mounts = _network_mounts()
    places = [{"name": "Inicio", "path": str(Path.home()), "remote": False}]
    movies = Path.home() / "Movies"
    if movies.is_dir():
        places.append({"name": "Películas", "path": str(movies), "remote": False})
    volumes = Path("/Volumes")
    if volumes.is_dir():
        for v in sorted(volumes.iterdir()):
            # "Macintosh HD" es un enlace a /; Recovery y compañía son del sistema
            if v.name.startswith(".") or v.is_symlink() or v.name in ("Recovery", "Preboot", "VM", "Update"):
                continue
            places.append({"name": v.name, "path": str(v), "remote": _is_remote(str(v), mounts)})
    for mp, _ in mounts:  # Linux: /mnt, /media…
        if not any(p["path"] == mp for p in places):
            places.append({"name": Path(mp).name or mp, "path": mp, "remote": True})
    recent = _load_prefs().get("compare_recent") or []
    return JSONResponse({"places": places, "recent": recent[:8], "out_dir": str(_compare_out_dir())})


@app.get("/api/compare/browse")
def api_compare_browse(path: str = "") -> JSONResponse:
    from ..compare.probe import AUDIO_EXT, VIDEO_EXT, is_bluray

    raw = _clean_path(path) or str(Path.home())
    p = Path(raw).expanduser()
    if p.is_file():
        p = p.parent
    if not p.is_dir():
        hint = " (¿está montado el disco de red?)" if str(p).startswith("/Volumes/") else ""
        raise HTTPException(400, f"no existe la carpeta: {p}{hint}")
    entries = []
    try:
        children = sorted(p.iterdir(), key=lambda c: c.name.lower())
    except PermissionError as exc:
        raise HTTPException(403, f"sin permiso para leer {p}") from exc
    for c in children:
        if c.name.startswith("."):
            continue
        try:
            if c.is_dir():
                kind = "bluray" if is_bluray(c) else "dir"
                entries.append({"name": c.name, "path": str(c), "kind": kind, "size": None})
                continue
            ext = c.suffix.lower()
            if ext in VIDEO_EXT:
                kind = "video"
            elif ext in AUDIO_EXT:
                kind = "audio"
            else:
                continue
            entries.append({"name": c.name, "path": str(c), "kind": kind, "size": c.stat().st_size})
        except OSError:
            continue
    entries.sort(key=lambda e: (e["kind"] not in ("dir",), e["name"].lower()))
    return JSONResponse({
        "path": str(p), "parent": str(p.parent) if p.parent != p else None,
        "remote": _is_remote(str(p), _network_mounts()), "entries": entries,
    })


@app.post("/api/compare/probe")
def api_compare_probe(payload: dict) -> JSONResponse:
    """Ficha rapida (ffprobe) de los archivos elegidos, con el idioma ya agrupado.

    Solo lee cabeceras: unos segundos aunque esten en el disco de red.
    """
    from ..compare import ff as cff
    from ..compare.analyze import guess_name
    from ..compare.langs import is_commentary, name as lang_name, normalize
    from ..compare.probe import collect, probe_all

    paths = [_clean_path(str(x)) for x in (payload.get("paths") or []) if str(x).strip()]
    if not paths:
        raise HTTPException(400, "elige al menos un archivo")
    try:
        cff.check_tools()
        files = collect(paths)
        sources = probe_all(files)
    except SystemExit as exc:  # collect/check_tools avisan con SystemExit, pensado para la CLI
        raise HTTPException(400, str(exc)) from exc
    mounts = _network_mounts()
    out = []
    for s in sources:
        d = s.to_dict()
        d["has_video"] = s.has_video
        d["remote"] = _is_remote(s.path, mounts)
        for a in d["audio"]:
            a["group"] = normalize(a.get("lang"), a.get("title"))
            a["group_name"] = lang_name(a["group"])
            a["commentary"] = is_commentary(a.get("title"), a.get("comment", False))
        out.append(d)
    return JSONResponse({"sources": out, "name": guess_name(files) if files else ""})


@app.post("/api/compare/run")
def api_compare_run(payload: dict) -> JSONResponse:
    from ..compare.analyze import slug

    paths = [_clean_path(str(x)) for x in (payload.get("paths") or []) if str(x).strip()]
    if not paths:
        raise HTTPException(400, "elige al menos dos archivos")
    missing = [p for p in paths if not Path(p).exists()]
    if missing:
        raise HTTPException(400, "no existe: " + ", ".join(missing))
    name = (payload.get("name") or "").strip()
    command = ["compare", "analyze", *paths, "--out", str(_compare_out_dir())]
    if name:
        command += ["--name", name]
    if payload.get("fresh"):
        command.append("--fresh")
    if payload.get("points"):
        command += ["--points", str(int(payload["points"]))]

    prefs = _load_prefs()
    folders = [str(Path(p).parent) for p in paths]
    recent = [f for f in dict.fromkeys(folders + (prefs.get("compare_recent") or []))][:8]
    prefs["compare_recent"] = recent
    _save_prefs(prefs)

    response = _start_job(name or Path(paths[0]).name, command, kind="compare")
    job_id = json.loads(response.body)["job_id"]
    return JSONResponse({"job_id": job_id, "slug": slug(name) if name else None})


@app.get("/api/compare/reports")
def api_compare_reports() -> JSONResponse:
    out = _compare_out_dir()
    reports = []
    if out.is_dir():
        for d in out.iterdir():
            data_path = d / "data.json"
            if not data_path.is_file():
                continue
            try:
                data = json.loads(data_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            plan = data.get("plan") or {}
            reports.append({
                "slug": d.name, "name": data.get("name", d.name), "created": data.get("created", ""),
                "files": len(data.get("sources") or []),
                "languages": [l.get("name") for l in plan.get("languages") or []],
                "freed_bytes": plan.get("freed_bytes") or 0,
                "url": f"/compare/{d.name}/index.html",
            })
    reports.sort(key=lambda r: r["created"], reverse=True)
    return JSONResponse({"out_dir": str(out), "reports": reports})


def _report_dir(slug: str) -> Path:
    out = _compare_out_dir().resolve()
    d = (out / slug).resolve()
    if d.parent != out or not (d / "data.json").is_file():
        raise HTTPException(404, "comparativa no encontrada")
    return d


@app.get("/api/compare/mux/{slug}")
def api_compare_mux_options(slug: str) -> JSONResponse:
    """Pistas de la comparativa para montar la version definitiva, con la propuesta marcada."""
    from ..compare.mux import RESULT_FILE, options

    d = _report_dir(slug)
    try:
        opts = options(json.loads((d / "data.json").read_text(encoding="utf-8")))
    except SystemExit as exc:
        raise HTTPException(409, str(exc)) from exc
    result = d / RESULT_FILE
    opts["last"] = json.loads(result.read_text(encoding="utf-8")) if result.is_file() else None
    return JSONResponse(opts)


@app.post("/api/compare/mux/{slug}")
def api_compare_mux_run(slug: str, payload: dict) -> JSONResponse:
    from ..compare.mux import PLAN_FILE, validate

    d = _report_dir(slug)
    data = json.loads((d / "data.json").read_text(encoding="utf-8"))
    plan = {
        "video": payload.get("video"),
        "out": _clean_path(str(payload.get("out") or "")),
        "title": (payload.get("title") or "").strip(),
        "tracks": [
            {**{k: t.get(k) for k in ("id", "src", "type", "index", "lang", "name", "default", "forced",
                                       "sync_ms")}, "retime": bool(t.get("retime"))}
            for t in payload.get("tracks") or []
        ],
    }
    errs = validate(plan, data)
    if errs:
        raise HTTPException(400, " ".join(errs))
    if Path(plan["out"]).expanduser().exists() and not payload.get("overwrite"):
        raise HTTPException(409, f"Ya existe {plan['out']}")
    (d / PLAN_FILE).write_text(json.dumps(plan, ensure_ascii=False, indent=1), encoding="utf-8")
    command = ["compare", "mux", str(d)]
    if payload.get("overwrite"):
        command.append("--overwrite")
    return _start_job(Path(plan["out"]).name, command, kind="mux")


@app.get("/compare/{slug}/{rest:path}")
def compare_report_file(slug: str, rest: str):
    """El informe tal cual (index.html, img/, audio/), sin salir de la carpeta de informes."""
    out = _compare_out_dir().resolve()
    target = (out / slug / (rest or "index.html")).resolve()
    if out not in target.parents or not target.is_file() or "/.work/" in str(target):
        raise HTTPException(404, "no encontrado")
    return FileResponse(target)


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return _TEMPLATE_PATH.read_text(encoding="utf-8")
