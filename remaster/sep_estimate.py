"""Cuanto va a costar el paso `separate` antes de lanzarlo: tiempo en local,
creditos en MVSep. Lo usa la UI para pedir confirmacion y no lanzar sin
querer dos horas de CPU o 100 creditos.

Separar son dos audios — el castellano (retimeado si hace falta) y el ingles
del Blu-ray —, uno detras de otro.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Optional

from .layout import EpisodeLayout
from .manifest import Manifest
from .msst import MsstError, find_model
from .msst_timing import device_for, format_eta, speed_for
from .sep_models import SepModel
from .steps.separate import legacy_model_id

# Limite de MVSep sin creditos, por fichero.
MVSEP_FREE_SECONDS = 10 * 60


def _probe_seconds(path: Path) -> Optional[float]:
    from .probe import probe_file
    try:
        return probe_file(path).duration
    except Exception:
        return None


def separation_inputs(layout: EpisodeLayout) -> dict[str, Optional[Path]]:
    """Los audios que `separate` va a leer, si ya existen."""
    retimed = sorted(p for p in layout.sources.glob("es_*.flac") if p != layout.es_source)
    es = retimed[0] if retimed else (layout.es_source if layout.es_source.exists() else None)
    en = layout.en_source if layout.en_source.exists() else None
    return {"es": es, "en": en}


def input_durations(
    layout: EpisodeLayout, probe: Callable[[Path], Optional[float]] = _probe_seconds,
) -> tuple[dict[str, Optional[float]], str]:
    """Duracion de cada audio y de donde sale.

    Antes de `extract` no hay audios sueltos: se toma la duracion del
    Blu-ray para los dos, que tras el retime es casi la misma.
    """
    inputs = separation_inputs(layout)
    out = {lang: (probe(p) if p else None) for lang, p in inputs.items()}
    if all(v is not None for v in out.values()):
        return out, "audios extraidos"
    fallback = next((v for v in out.values() if v is not None), None)
    origin = "audios extraidos"
    if fallback is None:
        try:
            from .sources import classify_sources
            fallback = probe(classify_sources(layout.sources).bluray_container)
            origin = "duracion del Blu-ray (aun no hay audio extraido)"
        except Exception:
            # Sin fuentes completas: el video mas largo de la carpeta da al
            # menos el orden de magnitud.
            durations = [d for d in (probe(v) for v in sorted(layout.sources.glob("*.mkv"))) if d]
            fallback = max(durations) if durations else None
            origin = "duracion del video de la carpeta (aun no hay audio extraido)"
    out = {lang: (v if v is not None else fallback) for lang, v in out.items()}
    return out, origin


def already_separated(layout: EpisodeLayout, manifest: Manifest, model: SepModel) -> bool:
    """La ultima separacion de los dos idiomas es de este modelo y sus
    salidas siguen ahi: el paso no hara nada (salvo con --force)."""
    for lang in ("es", "en"):
        record = manifest.get(f"separate:{lang}") or {}
        params = record.get("params") or {}
        if params.get("backend") != model.backend:
            return False
        # Un registro de antes de poder elegir modelo se reconoce igual que
        # en el paso (y alli se actualiza sin volver a separar).
        if (params.get("model") or legacy_model_id(record)) != model.id:
            return False
        outputs = [layout.stem(lang, "vocals"), *(layout.stem(lang, b) for b in model.beds)]
        if not all(p.exists() for p in outputs):
            return False
    return True


def timing_model(model: SepModel, catalog):
    """El objeto que `speed_for` entiende y su dispositivo. Coincide con
    la clave con que `remaster run` apunta lo que tardo (cli.sep_timing_key)."""
    if model.engine == "msst":
        found = find_model(catalog, model.msst_id)
        return found, device_for(found)
    # audio-separator. Medido con viperx en este Mac (dic. 2026): 511 s para
    # 120 s de audio. Luego aprende de cada `remaster run`.
    return SimpleNamespace(id=f"pipeline:{model.id}", speed=(("mps", 5.0, 4.3),)), "mps"


def estimate(
    layout: EpisodeLayout,
    manifest: Manifest,
    model: SepModel,
    catalog=None,
    timings_path: Optional[Path] = None,
    probe: Callable[[Path], Optional[float]] = _probe_seconds,
) -> dict:
    durations, origin = input_durations(layout, probe)
    out: dict = {
        "model": model.as_dict(),
        "already_done": already_separated(layout, manifest, model),
        "durations": {k: (round(v, 1) if v is not None else None) for k, v in durations.items()},
        "durations_source": origin,
    }
    known = [v for v in durations.values() if v is not None]
    if len(known) < 2:
        out["summary"] = "No se puede estimar: no encuentro el audio del episodio."
        return out

    if model.backend == "local":
        try:
            timed, device = timing_model(model, catalog)
        except MsstError as exc:
            out["summary"] = f"No se puede estimar: {exc}"
            return out
        speed, source = speed_for(timed, None, device, timings_path)
        seconds = sum(speed.estimate(d) for d in known)
        out.update(
            eta_seconds=round(seconds), eta=format_eta(seconds),
            device=device, eta_source=source,
            summary=f"≈ {format_eta(seconds)} en {'CPU' if device == 'cpu' else 'GPU'} ({source})",
        )
    else:
        # 1 credito por minuto completo de audio, por fichero; BandIt Plus y
        # BS Roformer tienen multiplicador 1 (pruebas-separacion.md).
        credits = sum(int(d // 60) for d in known)
        needs_premium = any(d > MVSEP_FREE_SECONDS for d in known)
        out.update(
            credits=credits, needs_premium=needs_premium,
            summary=(
                f"≈ {credits} creditos de MVSep"
                + (" (pasa de 10 min por fichero: hacen falta creditos)" if needs_premium else "")
                + ". El tiempo depende de la cola de MVSep."
            ),
        )
    if out["already_done"]:
        out["summary"] = "Ya separado con este modelo: el paso no repetira nada (salvo con «forzar»)."
    return out
