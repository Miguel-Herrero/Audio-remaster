"""Métricas sin referencia para un ranking orientativo.

No hay «original» con el que comparar (cada versión puede venir de un máster
distinto), así que se mide cada imagen por sí misma, en los mismos fotogramas:

- detalle: energía de alta frecuencia (laplaciano) con todas las versiones
  llevadas a la misma resolución y normalizadas en contraste, para que el
  etalonaje no influya.
- grano/ruido: variación fina en las zonas lisas. Mucho grano no es malo (es
  la película); muy poco junto a poco detalle suele indicar filtrado de ruido.
- bloques: cuánto más saltan los píxeles en la rejilla de 8x8 del códec que
  fuera de ella. Por encima de ~1,05 se empiezan a ver bloques.
- bits por píxel: bitrate de vídeo / (ancho x alto x fps).
"""
from __future__ import annotations

import numpy as np
from PIL import Image

from .probe import Source


def _luma(path: str) -> np.ndarray:
    return np.asarray(Image.open(path).convert("L"), dtype=np.float32)


def _resize(y: np.ndarray, w: int, h: int) -> np.ndarray:
    if y.shape == (h, w):
        return y
    return np.asarray(Image.fromarray(y).resize((w, h), Image.LANCZOS), dtype=np.float32)


def _norm(y: np.ndarray) -> np.ndarray:
    return (y - y.mean()) / (y.std() + 1e-3)


def _detail(y: np.ndarray) -> float:
    lap = 4 * y[1:-1, 1:-1] - y[:-2, 1:-1] - y[2:, 1:-1] - y[1:-1, :-2] - y[1:-1, 2:]
    return float(np.mean(np.abs(lap)))


def _grain(y: np.ndarray, block: int = 16) -> float:
    """Desviación de la alta frecuencia en el 25 % de bloques más lisos."""
    blur = (y[:-2, :-2] + y[1:-1, :-2] + y[2:, :-2] + y[:-2, 1:-1] + y[1:-1, 1:-1] + y[2:, 1:-1]
            + y[:-2, 2:] + y[1:-1, 2:] + y[2:, 2:]) / 9
    hp = y[1:-1, 1:-1] - blur
    h, w = (s // block * block for s in hp.shape)
    if h == 0 or w == 0:
        return 0.0
    hpb = hp[:h, :w].reshape(h // block, block, w // block, block)
    bl = blur[:h, :w].reshape(h // block, block, w // block, block)
    tex = bl.std(axis=(1, 3))  # textura de la escena en cada bloque
    noise = hpb.std(axis=(1, 3))
    # descartar zonas negras o quemadas
    mean = bl.mean(axis=(1, 3))
    ok = (mean > np.percentile(mean, 10)) & (mean < np.percentile(mean, 97))
    if ok.sum() < 8:
        ok = np.ones_like(ok, bool)
    thr = np.percentile(tex[ok], 25)
    sel = noise[ok & (tex <= thr)]
    return float(np.median(sel)) if sel.size else 0.0


def _blockiness(y: np.ndarray) -> float:
    """Salto en la rejilla de 8 px frente al resto. Se prueba cada fase porque el
    recorte de bandas negras puede desplazar la rejilla del códec."""
    def axis_ratio(d: np.ndarray) -> float:
        prof = d.mean(axis=0)  # media por columna
        n = len(prof) // 8 * 8
        if n < 16:
            return 1.0
        ph = prof[:n].reshape(-1, 8).mean(axis=0)  # media por fase 0..7
        k = int(ph.argmax())
        # comparar con las fases de la misma paridad: el escalado deja patrones de periodo 2
        same = [ph[j] for j in range(8) if j != k and j % 2 == k % 2]
        return float(ph[k] / (np.mean(same) + 1e-6))
    bh = axis_ratio(np.abs(np.diff(y, axis=1)))
    bv = axis_ratio(np.abs(np.diff(y, axis=0)).T)
    return (bh + bv) / 2


def compute(frames: dict, sources: list[Source]) -> dict:
    keys = [s.key for s in sources]
    per: dict[str, dict[str, list[float]]] = {k: {"detail": [], "grain": [], "block": []} for k in keys}
    for fr in frames.values():
        if len(fr) < 2:
            continue
        lum = {k: _luma(p) for k, p in fr.items()}
        # resolución común: la mayor del grupo, con la proporción de cada imagen
        W = max(y.shape[1] for y in lum.values())
        for k, y in lum.items():
            per[k]["block"].append(_blockiness(y))
            h = round(y.shape[0] * W / y.shape[1])
            yc = _norm(_resize(y, W, h))
            per[k]["detail"].append(_detail(yc))
            # el grano se mide en la resolución nativa, normalizado
            per[k]["grain"].append(_grain(_norm(y)) * 100)
    by_key = {s.key: s for s in sources}
    out = {}
    for k in keys:
        d = per[k]
        if not d["detail"]:
            continue
        s = by_key[k]
        bpp = (s.video_bitrate / (s.width * s.height * s.fps)) if (s.video_bitrate and s.width and s.fps) else None
        out[k] = {
            "detail": float(np.median(d["detail"])),
            "grain": float(np.median(d["grain"])),
            "blockiness": float(np.median(d["block"])),
            "bpp": bpp,
        }
    if not out:
        return {}
    dmax = max(v["detail"] for v in out.values()) or 1
    gmax = max(v["grain"] for v in out.values()) or 1
    for k, v in out.items():
        v["detail_rel"] = v["detail"] / dmax
        v["grain_rel"] = v["grain"] / gmax
        codec = by_key[k].codec
        low_bpp = {"hevc": 0.05, "av1": 0.04, "vp9": 0.05, "h264": 0.08}.get(codec, 0.15)
        penalty = max(0.0, v["blockiness"] - 1.15) * 200  # métrica experimental: solo casos claros
        if v["bpp"] is not None and v["bpp"] < low_bpp:
            penalty += (1 - v["bpp"] / low_bpp) * 20  # compresión muy fuerte
        v["score"] = round(max(0.0, 100 * v["detail_rel"] - penalty), 1)
        flags = []
        if v["blockiness"] > 1.15:
            flags.append("posibles bloques de compresión (revisar en los recortes)")
        if v["grain_rel"] < 0.45:
            flags.append("mucho menos grano/ruido que la que más: filtrado (DNR) o encode más limpio, revisar")
        if v["bpp"] is not None and v["bpp"] < low_bpp:
            flags.append("bitrate muy bajo para su resolución y códec")
        v["flags"] = flags
    ranking = sorted(out, key=lambda k: -out[k]["score"])
    for i, k in enumerate(ranking):
        out[k]["rank"] = i + 1
    return out
