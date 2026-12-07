"""Nombre del fichero final: mismo formato que ya usas a mano, p.ej.

    Las aventuras de Sherlock Holmes (1984) S02E06 El problema final -
    [1080p AVC] [FLAC ENG SPA JPN] [Subs ENG JPN].mkv

Todo lo que va delante del " - " lo pone el usuario tal cual (`--name`).
Antes se componia aqui a partir de serie + codigo + titulo de episodio, y
eso ataba el formato a "<serie> SxxExx <titulo>": no valia para una
pelicula, ni para una serie con otra convencion, y obligaba a llevar el
nombre de la serie en el perfil. Lo que si se compone aqui son los
corchetes, que salen de lo detectado en el video y en las pistas.

Separado de mux.py/remux4k.py porque lo usan los dos (el mux normal y el
remux 4K generan cada uno su propio nombre, con su propia resolucion/codec
de video y sus propios idiomas de subtitulos).
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Optional

_CODEC_LABELS = {
    "h264": "AVC",
    "avc1": "AVC",
    "hevc": "HEVC",
    "h265": "HEVC",
    "vp9": "VP9",
    "vp09": "VP9",
    "vp8": "VP8",
    "av1": "AV1",
    "mpeg2video": "MPEG2",
}


def codec_label(codec_name: str) -> str:
    return _CODEC_LABELS.get(codec_name.lower(), codec_name.upper())


def build_final_filename(
    name: str,
    video_height: int,
    video_codec: str,
    audio_langs: list[str],
    sub_langs: list[str],
) -> str:
    """`name` es el nombre completo hasta el guion, sin interpolar nada:
    "Las aventuras de Sherlock Holmes (1984) S02E06 El problema final".

    `audio_langs`/`sub_langs` en el orden en que deben aparecer en el
    nombre (normalmente eng, spa, jpn) — ya filtrados a los presentes.
    """
    parts = [f"{name.strip()} -", f"[{video_height}p {codec_label(video_codec)}]"]
    if audio_langs:
        parts.append(f"[FLAC {' '.join(l.upper() for l in audio_langs)}]")
    if sub_langs:
        parts.append(f"[Subs {' '.join(l.upper() for l in sub_langs)}]")
    return " ".join(parts) + ".mkv"


_FINAL_NAME_RE = re.compile(r"^(?P<name>.+?) - \[\d+p [^\]]+\]")


def name_from_filename(filename: str) -> Optional[str]:
    """Lo que iba delante del guion en un nombre hecho con
    `build_final_filename`, o None si el fichero no sigue ese formato."""
    m = _FINAL_NAME_RE.match(filename)
    return m.group("name") if m else None


def last_mux_output(manifest) -> Optional[Path]:
    """El MKV que escribio el ultimo `mux`, si sigue en disco.

    Al continuar desde `remux4k` sin `--name` (la UI no siempre lo manda),
    el nombre del 1080p no se puede deducir de las fuentes: hay que tomar
    el que quedo apuntado.
    """
    outputs = (manifest.get("mux") or {}).get("outputs") or {}
    for path in map(Path, outputs):
        if path.suffix == ".mkv" and path.exists():
            return path
    return None
