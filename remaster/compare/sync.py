"""Sincronización por contenido entre versiones con montajes distintos.

Cada vídeo se reduce a una «firma»: miniaturas de 64x28 en gris, una por
fotograma, normalizadas. Para cada instante de la versión de referencia se
busca en las demás la ventana de 10 s más parecida (correlación). Así se
encuentra el mismo fotograma aunque haya escenas añadidas, otra velocidad
(24 vs 23,976 fps) o logos distintos, y el desfase acumulado mide las
diferencias de montaje.

Detalle importante: en imágenes de Blu-ray (protocolo bluray:) el salto con
-ss no cae en el minuto pedido, pero es reproducible. Por eso cada fotograma
se guarda como (ss, índice desde ss) y se vuelve a leer exactamente igual.
"""
from __future__ import annotations

import numpy as np

from . import color, ff
from .probe import Source

W, H = 64, 28
SEG_SECONDS = 10.0
LEAD = 12  # fotogramas que se descartan al principio de cada lectura
GOOD = 0.6  # correlación mínima para dar un emparejamiento por bueno


def tonemap_chain(width: int | None = None, height: int | None = None) -> str:
    return color.zscale_tonemap(width, height)


def sig_filter(src: Source) -> str:
    """Filtro que deja cada fotograma en 64x28 (gris, o RGB de 16 bits si hay que mapear HDR en Python)."""
    if src.is_hdr and color.use_zscale():
        return tonemap_chain(W, H) + ",format=gray"
    if src.is_hdr:
        return (f"scale={W}:{H}:in_color_matrix=bt2020:in_range=tv:out_range=pc,format=rgb48le")
    return f"scale={W}:{H},format=gray"


def sig_decode(buf: bytes, src: Source) -> np.ndarray:
    """Bytes en bruto de ffmpeg → firmas normalizadas (n, W*H)."""
    if src.is_hdr and not color.use_zscale():
        a = np.frombuffer(buf, "<u2")
        n = len(a) // (W * H * 3)
        rgb = color.hdr_to_sdr(a[: n * W * H * 3].reshape(n, H, W, 3), src.mastering_max_nits,
                               hlg=src.hdr == "HLG").astype(np.float32)
        g = rgb @ np.array([0.2126, 0.7152, 0.0722], np.float32)
        a = g.reshape(n, W * H)
    else:
        a = np.frombuffer(buf, np.uint8)
        n = len(a) // (W * H)
        a = a[: n * W * H].reshape(n, W * H).astype(np.float32)
    a = a - a.mean(1, keepdims=True)
    a /= a.std(1, keepdims=True) + 1e-3
    return a


def crop_filter(src: Source, crop: dict | None) -> str | None:
    if not crop:
        return None
    w = src.width * (1 - crop["left"] - crop["right"])
    h = src.height * (1 - crop["top"] - crop["bottom"])
    x = src.width * crop["left"]
    y = src.height * crop["top"]
    w, h, x, y = (int(round(v / 2) * 2) for v in (w, h, x, y))
    if w >= src.width - 4 and h >= src.height - 4:
        return None
    return f"crop={w}:{h}:{x}:{y}"


def _decode_args(src: Source) -> list[str]:
    args = list(ff.hwaccel_args())
    if not args:
        args += ["-skip_loop_filter", "all"]  # firma: un poco menos de calidad, bastante más rápido
    return args


def signature(src: Source, ss: float, dur: float, crop: dict | None) -> np.ndarray:
    chain = []
    cf = crop_filter(src, crop)
    if cf:
        chain.append(cf)
    chain.append(sig_filter(src))
    cmd = [ff.FFMPEG, "-v", "error", *_decode_args(src), "-ss", f"{max(ss, 0):.3f}", "-t", f"{dur:.3f}",
           "-i", src.input, "-map", "0:v:0", "-vf", ",".join(chain), "-an", "-sn",
           *ff.passthrough_args(), "-f", "rawvideo", "-"]
    r = ff.run(cmd, binary=True)
    return sig_decode(r.stdout, src)


def best_match(seg: np.ndarray, win: np.ndarray) -> tuple[float, int]:
    """Correlación media de seg contra cada desplazamiento de win (vectorizado)."""
    n, m = len(seg), len(win)
    if m < n or n == 0:
        return 0.0, 0
    g = np.ascontiguousarray(seg @ win.T / seg.shape[1], dtype=np.float32)  # (n, m)
    s0, s1 = g.strides
    diag = np.lib.stride_tricks.as_strided(g, shape=(n, m - n + 1), strides=(s0 + s1, s1))
    corr = diag.mean(0)
    o = int(corr.argmax())
    return float(corr[o]), o


def detect_crop(src: Source) -> dict | None:
    """Detecta bandas negras mirando el máximo de varias capturas pequeñas."""
    if not src.duration or not src.width:
        return None
    acc = None
    w = 480
    h = max(2, int(round(src.height * w / src.width / 2)) * 2)
    for frac in (0.15, 0.3, 0.45, 0.6, 0.75, 0.9):
        cmd = [ff.FFMPEG, "-v", "error", "-ss", f"{src.duration * frac:.2f}", "-i", src.input,
               "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale={w}:{h},format=gray",
               "-f", "rawvideo", "-"]
        r = ff.run(cmd, binary=True)
        if len(r.stdout) < w * h:
            continue
        img = np.frombuffer(r.stdout[: w * h], np.uint8).reshape(h, w).astype(np.float32)
        acc = img if acc is None else np.maximum(acc, img)
    if acc is None:
        return None
    rows = np.where(acc.mean(1) > 26)[0]
    cols = np.where(acc.mean(0) > 26)[0]
    if len(rows) < h * 0.3 or len(cols) < w * 0.3:
        return None
    crop = {"top": rows[0] / h, "bottom": 1 - (rows[-1] + 1) / h,
            "left": cols[0] / w, "right": 1 - (cols[-1] + 1) / w}
    # pequeñas imprecisiones -> sin recorte
    crop = {k: (v if v > 0.012 else 0.0) for k, v in crop.items()}
    return crop if any(crop.values()) else None


def decode_cost(src: Source) -> float:
    c = (src.width * src.height) or 1
    if src.codec in ("hevc", "av1", "vp9"):
        c *= 1.6
    if src.bluray:
        c *= 1.3
    return c


def choose_reference(sources: list[Source]) -> Source:
    ok = [s for s in sources if s.duration and not s.bluray] or [s for s in sources if s.duration]
    return min(ok, key=decode_cost)


def plan_points(ref: Source, n: int) -> list[float]:
    d = ref.duration
    return [round(d * (0.06 + 0.88 * i / max(n - 1, 1)), 1) for i in range(n)]


def synchronize(sources: list[Source], crops: dict[str, dict | None], n_points: int = 8,
                ref_key: str | None = None, state_path=None) -> dict:
    """Empareja los instantes. Si se interrumpe, continúa desde state_path."""
    import json
    ref = next((s for s in sources if s.key == ref_key), None) if ref_key else None
    ref = ref or choose_reference(sources)
    points = plan_points(ref, n_points)
    seg_n = int(SEG_SECONDS * ref.fps)
    ff.log(f"Referencia: {ref.key} ({ref.name}); {len(points)} instantes")
    result = {"ref": ref.key, "planned": points, "points": [], "complete": False,
              "files": [x.path for x in sources]}
    offs = {s.key: 0.0 for s in sources if s.key != ref.key}
    first = {k: True for k in offs}
    if state_path and state_path.exists():
        prev = json.loads(state_path.read_text() or "{}")
        if prev.get("ref") == ref.key and prev.get("planned") == points:
            result = prev
            for p in result["points"] + ([result["partial"]] if result.get("partial") else []):
                for k, m in p["m"].items():
                    if m["corr"] >= GOOD:
                        offs[k], first[k] = m["offset"], False
            ff.log(f"Continuando: {len(result['points'])} de {len(points)} instantes ya hechos")
    for t in points[len(result["points"]):]:
        sig = signature(ref, t, SEG_SECONDS + 1.5, crops.get(ref.key))
        seg = sig[LEAD: LEAD + seg_n]
        anchor_t = t + LEAD / ref.fps
        pt = {"t": round(anchor_t, 3), "ref": {"ss": t, "idx": LEAD}, "m": {}}
        part = result.get("partial")
        if part and part.get("t") == pt["t"]:
            pt = part  # instante a medias de una ejecución anterior
        for s in sources:
            if s.key == ref.key or not s.duration or s.key in pt["m"]:
                continue
            fast = decode_cost(s) < 2.5e6
            if first[s.key]:
                tries = [300.0, 600.0] if s.bluray else ([120.0, 300.0] if fast else [75.0, 200.0])
            else:
                tries = [25.0, 90.0, 240.0] if fast else [20.0, 75.0, 180.0]
            best = None
            for wn in tries:
                ss = max(0.0, anchor_t + offs[s.key] - wn)
                win = signature(s, ss, 2 * wn + SEG_SECONDS + 1, crops.get(s.key))
                corr, o = best_match(seg, win)
                cand = {"ss": round(ss, 3), "idx": int(o), "corr": round(corr, 3),
                        "t": round(ss + o / s.fps, 3)}
                if best is None or corr > best["corr"]:
                    best = cand
                if corr >= GOOD:
                    break
            best["offset"] = round(best["t"] - anchor_t, 3)
            if best["corr"] >= GOOD:
                offs[s.key] = best["offset"]
                first[s.key] = False
            ff.log(f"  t={anchor_t:8.1f}s {s.key}: corr {best['corr']:.3f} desfase {best['offset']:+.2f}s")
            pt["m"][s.key] = best
            if state_path:  # guardar tras cada versión: los 4K pueden tardar minutos
                result["partial"] = pt
                state_path.parent.mkdir(parents=True, exist_ok=True)
                state_path.write_text(json.dumps(result))
        result.pop("partial", None)
        result["points"].append(pt)
        if state_path:
            state_path.parent.mkdir(parents=True, exist_ok=True)
            state_path.write_text(json.dumps(result))
    result["complete"] = True
    if state_path:
        state_path.write_text(json.dumps(result))
    return result


def edit_differences(sync: dict, min_jump: float = 0.6) -> dict[str, dict]:
    """Resume los cambios de desfase entre instantes consecutivos bien emparejados."""
    out: dict[str, dict] = {}
    keys = {k for p in sync["points"] for k in p["m"]}
    for k in keys:
        good = [(p["t"], p["m"][k]["offset"]) for p in sync["points"]
                if k in p["m"] and p["m"][k]["corr"] >= GOOD]
        segs = []
        for (t0, o0), (t1, o1) in zip(good, good[1:]):
            if abs(o1 - o0) >= min_jump:
                segs.append({"from": t0, "to": t1, "delta": round(o1 - o0, 2)})
        matched = len(good)
        total = len([p for p in sync["points"] if k in p["m"]])
        out[k] = {
            "matched": matched, "total": total,
            "first_offset": good[0][1] if good else None,
            "last_offset": good[-1][1] if good else None,
            "net": round(good[-1][1] - good[0][1], 2) if len(good) > 1 else 0.0,
            "segments": segs,
            # Mismo máster y mismo montaje a baja resolución (puede ser otro encode del mismo disco).
            "same_master": bool(good) and matched == total and all(
                p["m"][k]["corr"] >= 0.99 for p in sync["points"] if k in p["m"]),
        }
    return out
