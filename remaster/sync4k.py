"""Desfase entre el video del remaster 4K y el audio del Blu-ray.

El remaster 4K no siempre empieza en el mismo fotograma que el Blu-ray: en
s03e02 su video va 1,001 s por delante (24 fotogramas a 23,976 fps), igual
de principio a fin. Meterle el audio del mux de 1080p tal cual lo deja un
segundo tarde.

El 4K trae su propio audio (el ingles original, en Opus), asi que el
desfase se mide correlando ese audio con el ingles del Blu-ray
(`00_sources/en_source.flac`), igual que el paso `align` mide ES frente a
EN. El audio del 4K solo se usa para medir: al MKV final no va nunca.

Convencion: `video_delay_ms` es cuanto hay que RETRASAR el video 4K (y su
subtitulo, que va en su misma linea de tiempo) respecto al audio. Positivo
= el 4K va por delante. Negativo = va por detras, y entonces se retrasa el
audio en vez de adelantar el video: asi no se recorta nunca el principio
del audio castellano.

Lo que se aplica se guarda en `.remaster/sync4k.json`, sea medido o puesto
a mano desde la UI o con `remaster sync4k --set`.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

from .layout import EpisodeLayout
from .probe import require_binary

# Frecuencia a la que se decodifica para medir: sobra para voz y musica y
# deja la correlacion fina en 0,125 ms.
MEASURE_RATE = 8000
# Si las ventanas discrepan mas que esto, hay deriva o cortes distintos: un
# solo desfase no arregla el episodio entero, y se avisa.
MAX_SPREAD_MS = 40.0
# Por debajo, la correlacion no es fiable (el 4K no es el mismo montaje, o
# su audio no es el ingles del Blu-ray).
MIN_CONFIDENCE = 0.2


class Sync4KError(RuntimeError):
    pass


@dataclass(frozen=True)
class Sync4KMeasurement:
    video_delay_ms: int
    confidence: float
    spread_ms: float  # dispersion entre ventanas; ~0 = desfase constante
    windows: tuple[tuple[float, float], ...]  # (segundo, desfase_ms) por ventana

    @property
    def reliable(self) -> bool:
        return self.confidence >= MIN_CONFIDENCE and self.spread_ms <= MAX_SPREAD_MS

    def describe(self) -> str:
        s = abs(self.video_delay_ms) / 1000
        if abs(self.video_delay_ms) < 5:
            where = "El 4K y el Blu-ray van sincronizados."
        elif self.video_delay_ms > 0:
            where = f"El 4K va {s:.3f} s por delante del Blu-ray."
        else:
            where = f"El 4K va {s:.3f} s por detras del Blu-ray."
        if self.spread_ms > MAX_SPREAD_MS:
            return f"{where} Pero no es constante (varia {self.spread_ms:.0f} ms): revisalo a mano."
        if self.confidence < MIN_CONFIDENCE:
            return f"{where} Correlacion debil ({self.confidence:.2f}): revisalo a mano."
        return f"{where} Constante en todo el episodio."


def _decode_mono(src: Path, dest: Path, ffmpeg: str, audio_index: int = 0) -> None:
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-y", "-i", str(src),
           "-map", f"0:a:{audio_index}", "-ac", "1", "-ar", str(MEASURE_RATE), str(dest)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise Sync4KError(f"No se pudo leer el audio de {src.name}:\n{result.stderr.strip()}")


def has_audio(path: Path) -> bool:
    from .probe import probe_file
    try:
        return bool(probe_file(path).audio)
    except Exception:
        return False


def measure_samples(reference: np.ndarray, remaster: np.ndarray, rate: int = MEASURE_RATE) -> Sync4KMeasurement:
    """El desfase entre dos señales ya decodificadas (mono, misma frecuencia).

    Primero la envolvente (rapido, aguanta desfases de varios segundos) y
    luego la señal en tres puntos, para afinar al milisegundo.
    """
    from .audio.envelope import energy_envelope_db
    from .audio.xcorr import estimate_drift, gcc_phat_offset

    env_ref, frame_rate = energy_envelope_db(reference, rate, 10.0)
    env_4k, _ = energy_envelope_db(remaster, rate, 10.0)
    drift = estimate_drift(env_ref, env_4k, frame_rate, n_windows=12, window_seconds=40.0)
    coarse = drift.global_offset.offset_seconds

    # Afinar sobre la señal: trozos de 60 s, buscando cerca del valor grueso.
    total = min(len(reference), len(remaster)) / rate
    fine: list[tuple[float, float]] = []
    chunk = 60.0
    for frac in (0.25, 0.5, 0.75):
        start = total * frac
        a0 = int(start * rate)
        b0 = int((start + coarse) * rate)  # b[t] ~ a[t - offset]
        n = int(chunk * rate)
        if b0 < 0 or a0 + n > len(reference) or b0 + n > len(remaster):
            continue
        est = gcc_phat_offset(reference[a0:a0 + n], remaster[b0:b0 + n], rate, max_offset_seconds=0.05)
        if est.confidence > 0.05:
            fine.append((start, coarse + est.offset_seconds))
    offset = float(np.median([o for _, o in fine])) if fine else coarse

    good = [w for w in drift.windows if w.confidence > 0.05] or list(drift.windows)
    window_ms = [w.offset_seconds * 1000 for w in good]
    spread = float(np.percentile(window_ms, 90) - np.percentile(window_ms, 10)) if len(window_ms) >= 3 else 0.0
    # La envolvente va en pasos de 10 ms: una dispersion de un paso es ruido.
    spread = 0.0 if spread <= 10.0 else spread

    return Sync4KMeasurement(
        # offset negativo = el 4K va por delante = hay que retrasar su video.
        video_delay_ms=int(round(-offset * 1000)),
        confidence=round(float(drift.global_offset.confidence), 3),
        spread_ms=round(spread, 1),
        windows=tuple((round(w.center_time_s, 1), round(-w.offset_seconds * 1000, 1)) for w in drift.windows),
    )


def measure(reference_audio: Path, remaster_video: Path, ffmpeg_path: str = "ffmpeg") -> Sync4KMeasurement:
    """Mide el desfase de `remaster_video` frente a `reference_audio` (el
    ingles del Blu-ray). Tarda lo que ffmpeg en decodificar dos pistas de
    un episodio: del orden de medio minuto."""
    import soundfile as sf

    if not reference_audio.exists():
        raise Sync4KError(f"Falta {reference_audio.name}: ejecuta antes el paso «extract».")
    if not has_audio(remaster_video):
        raise Sync4KError(
            f"{remaster_video.name} no trae audio con el que medir: pon el desfase a mano."
        )
    ffmpeg = require_binary("ffmpeg", ffmpeg_path)
    with tempfile.TemporaryDirectory(prefix="sync4k-") as tmp:
        ref_wav, rem_wav = Path(tmp) / "ref.wav", Path(tmp) / "4k.wav"
        _decode_mono(reference_audio, ref_wav, ffmpeg)
        _decode_mono(remaster_video, rem_wav, ffmpeg)
        reference, _ = sf.read(ref_wav, dtype="float32")
        remaster, _ = sf.read(rem_wav, dtype="float32")
    return measure_samples(reference, remaster)


# --------------------------------------------------------------------------
# Lo aplicado
# --------------------------------------------------------------------------

@dataclass
class Sync4KSetting:
    video_delay_ms: int
    source: str  # "medido" | "manual"
    remaster_video: str = ""
    measurement: Optional[dict] = None
    saved_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


def setting_path(layout: EpisodeLayout) -> Path:
    return layout.state_dir / "sync4k.json"


def load_setting(layout: EpisodeLayout) -> Optional[Sync4KSetting]:
    try:
        data = json.loads(setting_path(layout).read_text(encoding="utf-8"))
        return Sync4KSetting(
            video_delay_ms=int(data["video_delay_ms"]), source=str(data.get("source", "manual")),
            remaster_video=str(data.get("remaster_video", "")),
            measurement=data.get("measurement"), saved_at=str(data.get("saved_at", "")),
        )
    except (FileNotFoundError, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def save_setting(layout: EpisodeLayout, setting: Sync4KSetting) -> None:
    path = setting_path(layout)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(asdict(setting), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def measurement_as_dict(m: Sync4KMeasurement) -> dict:
    return {
        "video_delay_ms": m.video_delay_ms, "confidence": m.confidence, "spread_ms": m.spread_ms,
        "reliable": m.reliable, "summary": m.describe(),
        "windows": [list(w) for w in m.windows],
    }


def resolve_delay(
    layout: EpisodeLayout, remaster_video: Path, ffmpeg_path: str = "ffmpeg",
) -> tuple[int, str]:
    """El desfase con que remuxar, y una frase de donde sale.

    Lo guardado manda. Si no hay nada guardado (o era de otro fichero 4K),
    se mide; si la medida es fiable se guarda y se usa, y si no, se para:
    mejor que decidas tu que un MKV con el audio corrido.
    """
    saved = load_setting(layout)
    if saved and (not saved.remaster_video or saved.remaster_video == remaster_video.name):
        return saved.video_delay_ms, f"{saved.source} ({saved.saved_at})"
    m = measure(layout.en_source, remaster_video, ffmpeg_path)
    if not m.reliable:
        raise Sync4KError(
            f"{m.describe()} Desfase medido: {m.video_delay_ms} ms. Mira la medida en el paso 11 "
            "de la UI y aplica el valor bueno, o usa `remaster sync4k --set <ms>`."
        )
    save_setting(layout, Sync4KSetting(
        video_delay_ms=m.video_delay_ms, source="medido",
        remaster_video=remaster_video.name, measurement=measurement_as_dict(m),
    ))
    return m.video_delay_ms, "medido ahora"
