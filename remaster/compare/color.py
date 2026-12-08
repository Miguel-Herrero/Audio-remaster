"""Conversión de color para capturas y firmas, con o sin zscale en ffmpeg.

Con zscale (ffmpeg de Linux, o compilado con zimg) la conversión HDR→SDR la hace
ffmpeg. Sin zscale (el ffmpeg de Homebrew) ffmpeg entrega R'G'B' de 16 bits y la
conversión se hace aquí en numpy: curva PQ → luz lineal → gama BT.2020 a BT.709 →
mapeo de tonos Hable (como el filtro tonemap) → curva BT.709.
"""
from __future__ import annotations

import os

import numpy as np

from . import ff


def use_zscale() -> bool:
    if os.environ.get("VC_PY_TONEMAP") == "1":
        return False
    return ff.has_filter("zscale") and ff.has_filter("tonemap")


def zscale_tonemap(width: int | None = None, height: int | None = None) -> str:
    size = f"w={width}:h={height}:" if width else ""
    return (f"zscale={size}t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
            "tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv")


# --- versión numpy ---------------------------------------------------------

_M1, _M2 = 2610 / 16384, 2523 / 4096 * 128
_C1, _C2, _C3 = 3424 / 4096, 2413 / 4096 * 32, 2392 / 4096 * 32
_BT2020_TO_709 = np.array([[1.6605, -0.5876, -0.0728],
                           [-0.1246, 1.1329, -0.0083],
                           [-0.0182, -0.1006, 1.1187]], dtype=np.float32)


def _hable(x):
    a, b, c, d, e, f = 0.15, 0.50, 0.10, 0.20, 0.02, 0.30
    return (x * (a * x + c * b) + d * e) / (x * (a * x + b) + d * f) - e / f


def hdr_to_sdr(rgb16: np.ndarray, peak_nits: float | None = None, hlg: bool = False) -> np.ndarray:
    """R'G'B' 16 bits (BT.2020, PQ o HLG) → RGB 8 bits BT.709."""
    v = rgb16.astype(np.float32) / 65535.0
    if hlg:
        # aproximación: HLG inverso sencillo, pico 1000 nits
        a, b, c = 0.17883277, 0.28466892, 0.55991073
        lin = np.where(v <= 0.5, (v * v) / 3, (np.exp((v - c) / a) + b) / 12)
        nits = lin * 1000.0
    else:
        p = np.power(np.clip(v, 0, 1), 1 / _M2)
        nits = np.power(np.maximum(p - _C1, 0) / (_C2 - _C3 * p), 1 / _M1) * 10000.0
    lin = nits / 100.0  # 1,0 = 100 nits, como npl=100 en zscale
    lin = np.maximum(lin @ _BT2020_TO_709.T, 0)
    # Referencia fija de 100 nits: es lo que más se parece, en brillo medio, a la salida de
    # zscale+tonemap de ffmpeg; así las capturas salen parecidas en Mac y en Linux.
    # (peak_nits se acepta por compatibilidad, pero no se usa.)
    peak = 1.0
    sig = np.maximum(lin.max(axis=-1, keepdims=True), 1e-6)
    mapped = np.minimum(_hable(sig) / _hable(peak), 1.0)
    out = np.clip(lin * (mapped / sig), 0, 1)
    out = np.where(out < 0.018, 4.5 * out, 1.099 * np.power(out, 0.45) - 0.099)
    return np.clip(out * 255 + 0.5, 0, 255).astype(np.uint8)


def to_rgb16_chain(hdr: bool) -> str:
    """Filtro ffmpeg (sin zscale) que entrega R'G'B' de 16 bits en rango completo."""
    m = "bt2020" if hdr else "bt709"
    return f"scale=in_color_matrix={m}:in_range=tv:out_range=pc,format=rgb48le"


def sdr_chain() -> str:
    if ff.has_filter("zscale"):
        return ("zscale=min=bt709:tin=bt709:pin=bt709:rin=tv:m=bt709:t=bt709:p=bt709:r=tv,"
                "format=rgb24")
    return "scale=in_color_matrix=bt709:in_range=tv:out_range=pc,format=rgb24"
