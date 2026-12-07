"""Extracción de fotogramas sincronizados, recortes de detalle y detección de duplicados."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
from PIL import Image

from . import color, ff
from .probe import Source
from .sync import LEAD, SEG_SECONDS, best_match, crop_filter, sig_decode, sig_filter, signature, tonemap_chain

Image.MAX_IMAGE_PIXELS = None


def py_hdr(src: Source) -> bool:
    """True si el HDR→SDR de esta fuente se hace en Python (ffmpeg sin zscale)."""
    return src.is_hdr and not color.use_zscale()


def color_chain(src: Source) -> str:
    if src.is_hdr:
        return tonemap_chain() + ",format=rgb24" if color.use_zscale() else color.to_rgb16_chain(True)
    if src.height >= 600:
        # Muchos archivos SDR no declaran su espacio de color: se asume BT.709 (HD).
        return color.sdr_chain()
    return "format=rgb24"


def frame_dims(src: Source, crop: dict | None) -> tuple[int, int]:
    cf = crop_filter(src, crop)
    if cf:
        w, h, *_ = map(int, cf.split("=", 1)[1].split(":"))
        return w, h
    return src.width, src.height


def _out_args(src: Source, tmp: Path) -> list[str]:
    if py_hdr(src):
        return ["-f", "rawvideo", str(tmp.with_suffix(".raw"))]
    return [str(tmp)]


def _finish(src: Source, crop: dict | None, tmp: Path, out: Path) -> bool:
    """Convierte la salida temporal en el PNG final (atómico)."""
    raw = tmp.with_suffix(".raw")
    if py_hdr(src):
        if not raw.exists():
            return False
        w, h = frame_dims(src, crop)
        a = np.frombuffer(raw.read_bytes(), "<u2")
        if a.size < w * h * 3:
            return False
        rgb = color.hdr_to_sdr(a[: w * h * 3].reshape(h, w, 3), src.mastering_max_nits, hlg=src.hdr == "HLG")
        Image.fromarray(rgb).save(tmp)
        try:
            raw.unlink(missing_ok=True)
        except OSError:
            pass
    if not tmp.exists():
        return False
    tmp.replace(out)  # si se interrumpe, no queda un PNG a medias
    return True


def grab(src: Source, ss: float, idx: int, crop: dict | None, out: Path) -> str | None:
    if src.bluray:
        tseek, sel = ss, idx
    else:
        tseek = ss + (idx - LEAD) / src.fps
        sel = LEAD
        if tseek < 0:
            tseek, sel = ss, idx
    chain = [f"select=eq(n\\,{sel})"]
    cf = crop_filter(src, crop)
    if cf:
        chain.append(cf)
    chain.append(color_chain(src))
    tmp = out.with_name(out.stem + ".part.png")
    cmd = [ff.FFMPEG, "-v", "error", "-y", *ff.hwaccel_args(), "-ss", f"{tseek:.3f}", "-i", src.input,
           "-map", "0:v:0", "-vf", ",".join(chain), *ff.passthrough_args(), "-frames:v", "1",
           *_out_args(src, tmp)]
    r = ff.run(cmd)
    if not _finish(src, crop, tmp, out):
        return (r.stderr or "sin salida")[-300:]
    return None


def grab_verified(src: Source, approx_t: float, crop: dict | None, out: Path, refseg: np.ndarray,
                  tries: int = 4) -> str | None:
    """Captura comprobada para Blu-ray, donde el salto (-ss) no es exacto.

    En la misma lectura se saca la firma de baja resolución y el fotograma: así se sabe
    con certeza qué fotograma se ha capturado y se corrige hasta que coincide con la
    referencia.
    """
    ss = max(0.0, approx_t - 20.0)
    seg_n = len(refseg)
    k = int(round((approx_t - ss) * src.fps))
    dur = (k + seg_n) / src.fps + 20
    pre = (crop_filter(src, crop) + ",") if crop_filter(src, crop) else ""
    last = None
    tmp = out.with_name(out.stem + ".part.png")
    for _ in range(tries):
        fc = (f"[0:v]{pre}split=2[s][f];[s]{sig_filter(src)}[so];"
              f"[f]select=eq(n\\,{k}),{color_chain(src)}[fo]")
        cmd = [ff.FFMPEG, "-v", "error", "-y", "-ss", f"{ss:.3f}", "-t", f"{dur:.3f}", "-i", src.input,
               "-filter_complex", fc, "-map", "[fo]", *ff.passthrough_args(), "-frames:v", "1",
               *_out_args(src, tmp),
               "-map", "[so]", *ff.passthrough_args(), "-f", "rawvideo", "-"]
        r = ff.run(cmd, binary=True)
        sig = sig_decode(r.stdout, src)
        if len(sig) < seg_n:
            return "lectura demasiado corta"
        corr, m = best_match(refseg, sig)
        last = (corr, m)
        if m == k and _finish(src, crop, tmp, out):
            return None
        k = m  # el fotograma bueno es el m de esta lectura: repetir capturándolo
    return f"no convergió (corr {last[0]:.2f})" if last else "sin datos"


def grab_all(sources: list[Source], sync: dict, crops: dict, work: Path, jobs: int = 3) -> dict:
    """Devuelve {t: {key: ruta_png}} con los fotogramas completos a resolución nativa."""
    work.mkdir(parents=True, exist_ok=True)
    by_key = {s.key: s for s in sources}
    tasks = []
    for i, p in enumerate(sync["points"]):
        items = [(sync["ref"], p["ref"]["ss"], p["ref"]["idx"])]
        items += [(k, m["ss"], m["idx"]) for k, m in p["m"].items()]
        for k, ss, idx in items:
            out = work / f"p{i:02d}_{k}.png"
            tasks.append((i, k, by_key[k], ss, idx, crops.get(k), out))
    frames: dict[int, dict[str, str]] = {}

    ref = by_key[sync["ref"]]
    refsegs: dict[int, np.ndarray] = {}
    if any(s.bluray for s in sources):
        seg_n = int(SEG_SECONDS * ref.fps)
        for i, p in enumerate(sync["points"]):
            refsegs[i] = signature(ref, p["ref"]["ss"], SEG_SECONDS + 1.5, crops.get(ref.key))[LEAD: LEAD + seg_n]

    def valid(p: Path) -> bool:
        try:
            with Image.open(p) as im:
                im.load()
            return True
        except Exception:
            return False

    def job(t):
        i, k, s, ss, idx, cr, out = t
        if not out.exists() or not valid(out):
            if s.bluray and k != ref.key:
                m = sync["points"][i]["m"][k]
                err = grab_verified(s, m["t"], cr, out, refsegs[i])
            else:
                err = grab(s, ss, idx, cr, out)
            if err:
                ff.log(f"  aviso: no pude extraer p{i} {k}: {err.strip()[:120]}")
                return i, k, None
        return i, k, str(out)

    with ThreadPoolExecutor(jobs) as ex:
        for i, k, path in ex.map(job, tasks):
            if path:
                frames.setdefault(i, {})[k] = path
    return frames


def _luma(path: str, width: int | None = None) -> np.ndarray:
    im = Image.open(path).convert("L")
    if width and im.width != width:
        im = im.resize((width, max(1, round(im.height * width / im.width))), Image.LANCZOS)
    return np.asarray(im, dtype=np.float32)


def _laplacian(y: np.ndarray) -> np.ndarray:
    return np.abs(4 * y[1:-1, 1:-1] - y[:-2, 1:-1] - y[2:, 1:-1] - y[1:-1, :-2] - y[1:-1, 2:])


def pick_detail_crops(frames: dict, sources: list[Source], n: int = 3) -> list[dict]:
    """Elige los n instantes con más detalle y la zona más detallada de cada uno.

    La zona mide 1/4 del ancho en 16:9 y se busca en la versión de más resolución.
    """
    best = max(sources, key=lambda s: s.width * s.height)
    cands = []
    for i, fr in frames.items():
        path = fr.get(best.key)
        if not path:
            continue
        y = _luma(path, 960)
        lap = _laplacian(y)
        h, w = lap.shape
        cw, ch = w // 4, int(w // 4 * 9 / 16)
        if ch >= h:
            continue
        ii = np.pad(lap.cumsum(0).cumsum(1), ((1, 0), (1, 0)))
        box = ii[ch:, cw:] - ii[:-ch, cw:] - ii[ch:, :-cw] + ii[:-ch, :-cw]
        # evitar pegarse a los bordes
        my, mx = int(h * 0.06), int(w * 0.06)
        box[:my] = box[-my:] = 0
        box[:, :mx] = box[:, -mx:] = 0
        yy, xx = np.unravel_index(int(box.argmax()), box.shape)
        cands.append({"point": i, "score": float(box[yy, xx]) / (cw * ch),
                      "cx": (xx + cw / 2) / w, "cy": (yy + ch / 2) / h})
    cands.sort(key=lambda c: -c["score"])
    return cands[:n]


def write_jpegs(frames: dict, crops_sel: list[dict], img_dir: Path) -> dict:
    """Fotogramas a 1920 px y recortes a 960x540, en JPEG para el informe."""
    img_dir.mkdir(parents=True, exist_ok=True)
    files = {"full": {}, "crops": {}}
    for i, fr in frames.items():
        for k, path in fr.items():
            im = Image.open(path).convert("RGB")
            if im.width > 1920:
                im = im.resize((1920, round(im.height * 1920 / im.width)), Image.LANCZOS)
            name = f"p{i:02d}_{k}.jpg"
            im.save(img_dir / name, quality=90, optimize=True)
            files["full"].setdefault(i, {})[k] = name
    for c in crops_sel:
        i = c["point"]
        for k, path in frames.get(i, {}).items():
            im = Image.open(path).convert("RGB")
            cw = im.width / 4
            ch = cw * 9 / 16
            x0 = min(max(c["cx"] * im.width - cw / 2, 0), im.width - cw)
            y0 = min(max(c["cy"] * im.height - ch / 2, 0), im.height - ch)
            crop = im.crop((round(x0), round(y0), round(x0 + cw), round(y0 + ch))).resize((960, 540), Image.LANCZOS)
            name = f"c{i:02d}_{k}.jpg"
            crop.save(img_dir / name, quality=92, optimize=True)
            files["crops"].setdefault(i, {})[k] = name
    return files


def find_duplicates(frames: dict, sources: list[Source]) -> list[list[str]]:
    """Grupos de versiones cuyo vídeo es idéntico píxel a píxel (a 480 px) en todos los instantes."""
    keys = [s.key for s in sources]
    diff: dict[tuple[str, str], list[float]] = {}
    for fr in frames.values():
        lum = {k: _luma(p, 480) for k, p in fr.items()}
        for a in range(len(keys)):
            for b in range(a + 1, len(keys)):
                ka, kb = keys[a], keys[b]
                if ka in lum and kb in lum and lum[ka].shape == lum[kb].shape:
                    diff.setdefault((ka, kb), []).append(float(np.abs(lum[ka] - lum[kb]).mean()))
    n = len(frames)
    groups: list[set[str]] = []
    for (ka, kb), d in diff.items():
        if len(d) == n and n and max(d) < 0.35:
            g = next((g for g in groups if ka in g or kb in g), None)
            if g:
                g.update((ka, kb))
            else:
                groups.append({ka, kb})
    return [sorted(g) for g in groups]
