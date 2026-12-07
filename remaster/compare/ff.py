"""Utilidades para llamar a ffmpeg/ffprobe."""
from __future__ import annotations

import functools
import os
import shutil
import subprocess
import sys
import time

FFMPEG = os.environ.get("VC_FFMPEG", "ffmpeg")
FFPROBE = os.environ.get("VC_FFPROBE", "ffprobe")

_T0 = time.time()


def log(msg: str) -> None:
    print(f"[{time.time() - _T0:7.1f}s] {msg}", file=sys.stderr, flush=True)


def check_tools() -> None:
    for tool in (FFMPEG, FFPROBE):
        if not shutil.which(tool):
            raise SystemExit(
                f"No encuentro '{tool}'. Instálalo (macOS: brew install ffmpeg; "
                "Debian/Ubuntu: sudo apt install ffmpeg) o indica la ruta con VC_FFMPEG/VC_FFPROBE."
            )


@functools.lru_cache(None)
def filters() -> set[str]:
    out = subprocess.run([FFMPEG, "-hide_banner", "-filters"], capture_output=True, text=True).stdout
    names = set()
    for line in out.splitlines():
        parts = line.split()
        # Formato: " TSC zscale  V->V  descripción"
        if len(parts) >= 3 and "->" in parts[2]:
            names.add(parts[1])
    return names


def has_filter(name: str) -> bool:
    return name in filters()


@functools.lru_cache(None)
def protocols() -> set[str]:
    out = subprocess.run([FFMPEG, "-hide_banner", "-protocols"], capture_output=True, text=True).stdout
    return {l.strip() for l in out.splitlines()}


@functools.lru_cache(None)
def hwaccel_args() -> list[str]:
    """Decodificación por hardware cuando compensa (VideoToolbox en macOS).

    Se desactiva con VC_HWACCEL=none. En Linux se usa software por defecto.
    """
    mode = os.environ.get("VC_HWACCEL", "auto")
    if mode == "none":
        return []
    out = subprocess.run([FFMPEG, "-hide_banner", "-hwaccels"], capture_output=True, text=True).stdout
    avail = {l.strip() for l in out.splitlines()[1:]}
    if mode != "auto":
        return ["-hwaccel", mode] if mode in avail else []
    if sys.platform == "darwin" and "videotoolbox" in avail:
        return ["-hwaccel", "videotoolbox"]
    return []


@functools.lru_cache(None)
def passthrough_args() -> list[str]:
    """Que ffmpeg no duplique ni descarte fotogramas al sacar vídeo en bruto.

    Sin esto, con marcas de tiempo irregulares (p. ej. Blu-ray) los índices de
    fotograma dejan de corresponder con los del decodificador.
    """
    out = subprocess.run([FFMPEG, "-hide_banner", "-h", "long"], capture_output=True, text=True).stdout
    return ["-fps_mode", "passthrough"] if "-fps_mode" in out else ["-vsync", "passthrough"]


def run(cmd: list[str], cwd: str | None = None, binary: bool = False, check: bool = False):
    r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=not binary)
    if check and r.returncode != 0:
        err = r.stderr if not binary else r.stderr.decode("utf-8", "replace")
        raise RuntimeError(f"Falló: {' '.join(cmd[:6])}…\n{err[-800:]}")
    return r
