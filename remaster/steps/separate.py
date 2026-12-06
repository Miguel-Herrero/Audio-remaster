"""Paso 4: separacion de stems.

Que modelo se usa lo decide `remaster/sep_models.py` (por defecto, el del
perfil; la UI o `--sep-model` pueden elegir otro). Cada modelo va atado a un
backend, y todos devuelven lo mismo: la voz y uno o dos fondos
(`me`, o `music` + `effects`), ya a 48 kHz / 24 bit para el proyecto.

  * local + audio-separator: BS-Roformer en la GPU del Mac.
  * local + MSST: BandIt Plus, con el `inference.py` del clon de MSST que ya
    usa la pestaña «Separar». Solo CPU.
  * mvsep: cualquier modelo de la API de MVSep.

Politica de bits: 24-bit siempre. Los backends producen contenido nuevo
derivado de un modelo (no una copia de las muestras originales), asi que
24-bit evita requantizar ese contenido — a diferencia de extract.py, donde
conservar la profundidad de la fuente ya basta.

Frecuencia: BandIt (y MVSep) devuelven 44,1 kHz; el proyecto va a 48 kHz,
asi que toda salida se lleva a la frecuencia del perfil antes de guardarse.
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol
from urllib.parse import unquote, urlparse

import requests

from ..layout import EpisodeLayout
from ..manifest import Manifest, StepResult
from ..probe import probe_file, require_binary
from ..sep_models import BED_EFFECTS, BED_ME, BED_MUSIC, SEP_MODELS, SepModel

LANGS = ("es", "en")


class SeparationError(RuntimeError):
    pass


class SeparatorBackend(Protocol):
    name: str
    model: SepModel

    def separate(self, input_path: Path, output_dir: Path) -> dict[str, Path]:
        """Devuelve {"vocals": ..., <fondo>: ...} segun `model.beds`."""
        ...

    def tool_version(self) -> str:
        ...


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

def _ensure_24bit_flac(input_path: Path, work_dir: Path, ffmpeg_path: str = "ffmpeg") -> Path:
    """Si `input_path` ya es 24-bit (o mas), lo devuelve tal cual. Si no,
    genera una copia temporal a 24-bit para que el separador reciba
    siempre la maxima precision disponible como entrada.
    """
    probe = probe_file(input_path)
    audio = probe.audio[0] if probe.audio else None
    if audio and (audio.bits_per_raw_sample or 0) >= 24:
        return input_path

    ffmpeg = require_binary("ffmpeg", ffmpeg_path)
    work_dir.mkdir(parents=True, exist_ok=True)
    upsampled = work_dir / f"{input_path.stem}_24bit.flac"
    cmd = [ffmpeg, "-y", "-i", str(input_path), "-sample_fmt", "s32", "-c:a", "flac", str(upsampled)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SeparationError(f"No se pudo subir {input_path.name} a 24-bit:\n{result.stderr.strip()}")
    return upsampled


def _to_pipeline_format(src: Path, dest: Path, sample_rate: int, ffmpeg_path: str = "ffmpeg") -> None:
    """Deja `dest` como FLAC 24 bit a `sample_rate`. Si `src` ya lo es, se
    mueve sin recodificar.
    """
    probe = probe_file(src)
    audio = probe.audio[0] if probe.audio else None
    ok = (
        audio is not None and src.suffix.lower() == ".flac"
        and audio.sample_rate == sample_rate and (audio.bits_per_raw_sample or 0) >= 24
    )
    if ok:
        src.replace(dest)
        return
    ffmpeg = require_binary("ffmpeg", ffmpeg_path)
    tmp = dest.with_name(dest.stem + ".tmp.flac")
    cmd = [ffmpeg, "-y", "-i", str(src), "-ar", str(sample_rate), "-sample_fmt", "s32",
           "-c:a", "flac", str(tmp)]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        raise SeparationError(f"No se pudo convertir {src.name} a {sample_rate} Hz / 24 bit:\n{result.stderr.strip()}")
    tmp.replace(dest)
    src.unlink(missing_ok=True)


# Que palabra delata cada salida. El orden importa: «instrumental» se mira
# despues de musica y efectos, y la voz antes que nada. MVSep no documenta
# los nombres; en sus descargas BandIt Plus sale como `_speech_`, `_music_`,
# `_effects_` y BS Roformer como `_vocals_`, `_instrum_`.
_KEYWORDS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("vocals", ("vocal", "speech", "dialog")),
    (BED_EFFECTS, ("effect", "sfx")),
    (BED_MUSIC, ("music",)),
    (BED_ME, ("instrum", "other", "no_vocal")),
)


def classify_outputs(names: dict[str, str], wanted: tuple[str, ...]) -> dict[str, str]:
    """De {clave: texto descriptivo} a {tipo: clave}, para los tipos pedidos.

    El texto puede ser un nombre de fichero, el campo `type` de MVSep o los
    dos juntos. Lanza si falta alguno de los tipos pedidos.
    """
    found: dict[str, str] = {}
    for key, text in names.items():
        lowered = text.lower()
        for kind, words in _KEYWORDS:
            if any(w in lowered for w in words):
                if kind in wanted and kind not in found:
                    found[kind] = key
                break
    missing = [k for k in wanted if k not in found]
    if missing:
        raise SeparationError(
            f"No se identificaron {missing} entre las salidas del modelo: {sorted(names.values())}"
        )
    return found


def _wanted(model: SepModel) -> tuple[str, ...]:
    return ("vocals", *model.beds)


# --------------------------------------------------------------------------
# Backends
# --------------------------------------------------------------------------

@dataclass
class AudioSeparatorBackend:
    """`audio-separator` (BS-Roformer u otro modelo MDXC) sobre CPU/MPS.
    Offline, sin token, pesos cacheados localmente.
    """

    model: SepModel
    model_dir: Path
    sample_rate: int = 48000
    name: str = "local"

    def tool_version(self) -> str:
        try:
            from importlib.metadata import PackageNotFoundError, version
            try:
                pkg_version = version("audio-separator")
            except PackageNotFoundError:
                pkg_version = "version desconocida"
        except ImportError:
            pkg_version = "no instalado"
        return f"audio-separator {pkg_version}, model={self.model.model_filename}"

    def separate(self, input_path: Path, output_dir: Path) -> dict[str, Path]:
        try:
            from audio_separator.separator import Separator
        except ImportError as exc:
            raise SeparationError(
                "El backend 'local' necesita el extra 'local-separation' "
                "(uv sync --extra local-separation --extra audio)."
            ) from exc

        output_dir.mkdir(parents=True, exist_ok=True)
        source = _ensure_24bit_flac(input_path, output_dir / "_24bit_in")

        separator = Separator(
            output_dir=str(output_dir),
            output_format="FLAC",
            sample_rate=self.sample_rate,
            model_file_dir=str(self.model_dir),
        )
        separator.load_model(model_filename=self.model.model_filename)
        produced = [Path(p) for p in separator.separate(str(source))]
        # audio-separator a veces devuelve rutas relativas a output_dir.
        produced = [p if p.is_absolute() else output_dir / p for p in produced]
        picked = classify_outputs({str(p): p.name for p in produced}, _wanted(self.model))
        return {kind: Path(key) for kind, key in picked.items()}


@dataclass
class MsstBackend:
    """Un modelo del catalogo de MSST (BandIt Plus), con el `inference.py`
    del clon de Music-Source-Separation-Training. Mismo camino que la
    pestaña «Separar», asi que lo que alli suena es lo que sale aqui.
    """

    model: SepModel
    repo: object  # remaster.msst.MsstRepo
    msst_model: object  # remaster.msst.MsstModel
    name: str = "local"

    def tool_version(self) -> str:
        return f"msst {self.model.msst_id}"

    def separate(self, input_path: Path, output_dir: Path) -> dict[str, Path]:
        from ..msst import build_command

        problems = self.repo.problems()
        if problems:
            raise SeparationError("No puedo usar MSST: " + "; ".join(problems))
        status = self.repo.status(self.msst_model, None)
        if not status["checkpoint_ok"]:
            raise SeparationError(
                f"Faltan los pesos de {self.model.msst_id}: {status['checkpoint_path']}. "
                f"Descargalos con: remaster msst-fetch {self.model.msst_id}"
            )

        output_dir.mkdir(parents=True, exist_ok=True)
        # inference.py solo acepta una carpeta: se le da una con un enlace.
        work = Path(tempfile.mkdtemp(prefix="remaster-sep-", dir=output_dir))
        try:
            link = work / "in" / input_path.name
            link.parent.mkdir(parents=True)
            link.symlink_to(input_path.resolve())
            raw_out = work / "out"
            raw_out.mkdir()
            argv = build_command(self.repo, self.msst_model, link.parent, raw_out, fmt="flac24")
            # Sin capturar: la barra de progreso de inference.py sale tal cual
            # en la salida del paso, que es lo que la UI muestra en vivo.
            code = subprocess.run(argv, cwd=self.repo.root).returncode
            if code != 0:
                raise SeparationError(f"inference.py ha salido con codigo {code}")
            produced = [p for p in raw_out.rglob("*") if p.is_file()]
            picked = classify_outputs({str(p): p.stem for p in produced}, _wanted(self.model))
            result = {}
            for kind, key in picked.items():
                dest = output_dir / f"{input_path.stem}_{kind}{Path(key).suffix}"
                shutil.move(key, dest)
                result[kind] = dest
            return result
        finally:
            shutil.rmtree(work, ignore_errors=True)


@dataclass
class MvsepSeparatorBackend:
    """Cliente HTTP de MVSEP. El token nunca se pasa por argv: viene de
    `MVSEP_API_TOKEN` o se inyecta explicitamente al construir el backend.
    """

    model: SepModel
    api_token: str
    output_format: str = "5"
    name: str = "mvsep"
    create_url: str = "https://mvsep.com/api/separation/create"
    check_url: str = "https://mvsep.com/api/separation/get"
    poll_interval_s: float = 5.0
    max_attempts: int = 720  # una hora: un episodio entero puede esperar cola

    def tool_version(self) -> str:
        opts = " ".join(f"{k}={v}" for k, v in sorted(self.model.add_opts.items()))
        return f"mvsep sep_type={self.model.sep_type} {opts}".strip()

    def _post_with_retries(self, input_path: Path) -> str:
        last_error: Exception | None = None
        data = {
            "api_token": self.api_token,
            "sep_type": self.model.sep_type,
            **self.model.add_opts,
            "output_format": self.output_format,
            "is_demo": "0",
        }
        for attempt in range(3):
            try:
                with input_path.open("rb") as f:
                    response = requests.post(self.create_url, files={"audiofile": f}, data=data, timeout=300)
                result = response.json()
                if not result.get("success"):
                    raise SeparationError(result.get("message", result.get("error", "error desconocido")))
                return result["data"]["hash"]
            except (requests.RequestException, SeparationError) as exc:
                last_error = exc
                time.sleep(2 ** attempt)
        raise SeparationError(f"MVSEP: fallo subiendo {input_path.name} tras 3 intentos: {last_error}")

    def separate(self, input_path: Path, output_dir: Path) -> dict[str, Path]:
        output_dir.mkdir(parents=True, exist_ok=True)
        separation_hash = self._post_with_retries(input_path)

        for _ in range(self.max_attempts):
            response = requests.get(
                self.check_url,
                params={"hash": separation_hash, "api_token": self.api_token},
                timeout=60,
            )
            result = response.json()
            if not result.get("success"):
                raise SeparationError(f"MVSEP: {result}")

            status = result.get("status", "unknown")
            if status == "done":
                files = result["data"].get("files", [])
                described = {
                    f["url"]: f"{f.get('type', '')} {unquote(Path(urlparse(f['url']).path).name)}"
                    for f in files if f.get("url")
                }
                picked = classify_outputs(described, _wanted(self.model))
                out = {}
                for kind, url in picked.items():
                    dest = output_dir / f"{input_path.stem}_{kind}{Path(urlparse(url).path).suffix or '.flac'}"
                    dest.write_bytes(requests.get(url, timeout=600).content)
                    out[kind] = dest
                return out

            if status in ("failed", "error"):
                raise SeparationError(f"MVSEP: separacion fallida: {result}")

            time.sleep(self.poll_interval_s)

        raise SeparationError(f"MVSEP: timeout esperando la separacion de {input_path.name}")


# --------------------------------------------------------------------------
# El paso
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Stems:
    """Lo que hay separado de un idioma: la voz y sus fondos, en orden."""

    vocals: Path
    beds: tuple[tuple[str, Path], ...]  # ((kind, path), ...)

    @property
    def bed_paths(self) -> list[Path]:
        return [p for _, p in self.beds]


@dataclass(frozen=True)
class SeparateOutcome:
    es: StepResult
    en: StepResult
    model: SepModel
    stems: dict[str, Stems]  # "es"/"en" -> Stems


def _params(backend: SeparatorBackend) -> dict:
    return {"backend": backend.name, **backend.model.cache_params()}


def legacy_model_id(record: dict) -> Optional[str]:
    """Que modelo produjo un registro anterior a poder elegir modelo.

    Entonces los parametros eran solo {"backend": ...}; el modelo se lee de
    la version de herramienta que se guardaba al lado.
    """
    tool = (record.get("tool_versions") or {}).get("separator", "")
    for model in SEP_MODELS:
        if model.engine == "audio_separator" and model.model_filename and f"model={model.model_filename}" in tool:
            return model.id
        if model.backend == "mvsep" and tool.startswith("mvsep "):
            opt1 = model.add_opts.get("add_opt1")
            if f"sep_type={model.sep_type}" in tool and (opt1 is None or f"add_opt1={opt1}" in tool):
                return model.id
    return None


def _upgrade_legacy_record(manifest: Manifest, step_name: str, backend: SeparatorBackend) -> None:
    """Si lo separado antes es justo lo que se pide ahora, se reescribe el
    registro con los parametros nuevos en vez de volver a separar un
    episodio entero solo porque cambio la forma de la clave de cache.
    """
    record = manifest.get(step_name)
    if not record or set((record.get("params") or {}).keys()) != {"backend"}:
        return
    if record["params"]["backend"] != backend.name:
        return
    if legacy_model_id(record) != backend.model.id:
        return
    record["params"] = _params(backend)
    manifest.save()


def separate_all(
    es_input: Path,
    en_input: Path,
    layout: EpisodeLayout,
    manifest: Manifest,
    backend: SeparatorBackend,
    force: bool = False,
    sample_rate: int = 48000,
    on_timing=None,
) -> SeparateOutcome:
    """`on_timing(audio_seconds, elapsed)` se llama tras cada separacion
    real, para que la estimacion de tiempo aprenda de esta maquina.
    """
    tool_versions = {"separator": backend.tool_version()}
    model = backend.model

    def _run_one(lang: str, input_path: Path) -> tuple[StepResult, Stems]:
        out_dir = layout.stems / lang
        targets = {kind: layout.stem(lang, kind) for kind in _wanted(model)}
        step_name = f"separate:{lang}"
        _upgrade_legacy_record(manifest, step_name, backend)

        def fn() -> None:
            started = time.time()
            produced = backend.separate(input_path, out_dir)
            for kind, dest in targets.items():
                _to_pipeline_format(produced[kind], dest, sample_rate)
            if on_timing is not None:
                try:
                    seconds = probe_file(input_path).duration
                except Exception:
                    seconds = 0.0
                if seconds:
                    on_timing(seconds, time.time() - started)

        result = manifest.run_step(
            step_name=step_name,
            input_paths=[input_path],
            params=_params(backend),
            output_paths=list(targets.values()),
            tool_versions=tool_versions,
            fn=fn,
            force=force,
        )
        return result, Stems(
            vocals=targets["vocals"],
            beds=tuple((kind, targets[kind]) for kind in model.beds),
        )

    es_result, es_stems = _run_one("es", es_input)
    en_result, en_stems = _run_one("en", en_input)
    return SeparateOutcome(es=es_result, en=en_result, model=model, stems={"es": es_stems, "en": en_stems})


def stems_on_disk(layout: EpisodeLayout, manifest: Manifest, lang: str) -> Stems:
    """Lo separado de un idioma, segun lo que dejo apuntado el ultimo
    `separate`. Sirve para reanudar desde un paso posterior sin re-separar:
    los fondos que cuentan son los del modelo que se uso, no los ficheros
    que haya por la carpeta (puede quedar un `instrumental` de un modelo
    anterior junto a `music` y `effects` del actual).
    """
    record = manifest.get(f"separate:{lang}") or {}
    beds = (record.get("params") or {}).get("beds") or [BED_ME]
    return Stems(
        vocals=layout.stem(lang, "vocals"),
        beds=tuple((kind, layout.stem(lang, kind)) for kind in beds),
    )


def separated_with(manifest: Manifest) -> Optional[str]:
    """Id del modelo de la ultima separacion (ES), o None si no la hay."""
    record = manifest.get("separate:es")
    if not record:
        return None
    return (record.get("params") or {}).get("model") or legacy_model_id(record)
