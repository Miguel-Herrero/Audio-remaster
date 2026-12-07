"""Comparativa de pistas de audio por idioma.

Para cada pista (de cualquier archivo, también de archivos de solo audio) se leen
unos pocos fragmentos de ~40 s en los mismos instantes de la película — los da la
sincronización de vídeo, así que caen en la misma escena aunque las ediciones
tengan metraje distinto — y se mide:

- loudness integrado (BS.1770, sin el LFE), LRA aproximada y true peak;
- recortes (clipping) y canales mudos o copiados (5.1 sintético, mono en estéreo);
- ancho de banda efectivo: un corte brusco a 16 kHz delata una fuente con pérdida
  aunque el códec sea sin pérdida;
- una huella (energía por bandas cada 20 ms) para saber qué pistas del mismo
  idioma son la misma mezcla, el mismo doblaje con otra mezcla, o algo distinto,
  y cuánto desfase hay entre ellas.

No se lee la película entera: con la mitad de los fragmentos por red ya se tarda
bastante, y para comparar versiones basta.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from . import ff, langs
from .probe import Source

EXCERPT = 30.0  # segundos útiles por fragmento
MARGIN = 6.0  # holgura a cada lado para encontrar el desfase fino
MARGIN_LOOSE = 20.0  # sin sincronía de vídeo, o Blu-ray (el salto no es exacto)
N_ANCHORS = 6
CLIP_ANCHORS = (1, 3, 4)  # fragmentos que se guardan para escuchar
FEAT_SR = 16000
FEAT_HOP = 320  # 20 ms
FEAT_HOP_S = FEAT_HOP / FEAT_SR
N_BANDS = 24

# Umbrales de parecido (correlación de huellas, 0..1), sobre el cuartil bajo de los
# fragmentos y no sobre la media: en una escena solo con música dos idiomas distintos
# se parecen tanto como la misma pista (0,9), así que lo que distingue es el
# fragmento con diálogo. Con pares reales: misma mezcla en otra edición ≥ 0,8;
# idiomas distintos de la misma película ~0,2.
SAME_MIX = 0.75
SAME_DUB = 0.5
ENV_SR = 1000  # envolvente de ataques para afinar el desfase al milisegundo
CACHE_VERSION = 2

LOSSLESS = {"truehd", "mlp", "flac", "alac", "pcm_s16le", "pcm_s24le", "pcm_s32le", "pcm_bluray",
            "pcm_dvd", "pcm_s16be", "pcm_s24be", "wavpack", "tta", "ape"}

LAYOUTS = {
    "mono": ["FC"], "stereo": ["FL", "FR"], "2.1": ["FL", "FR", "LFE"], "3.0": ["FL", "FR", "FC"],
    "3.0(back)": ["FL", "FR", "BC"], "4.0": ["FL", "FR", "FC", "BC"], "quad": ["FL", "FR", "BL", "BR"],
    "quad(side)": ["FL", "FR", "SL", "SR"], "3.1": ["FL", "FR", "FC", "LFE"],
    "5.0": ["FL", "FR", "FC", "BL", "BR"], "5.0(side)": ["FL", "FR", "FC", "SL", "SR"],
    "4.1": ["FL", "FR", "FC", "LFE", "BC"],
    "5.1": ["FL", "FR", "FC", "LFE", "BL", "BR"], "5.1(side)": ["FL", "FR", "FC", "LFE", "SL", "SR"],
    "6.0": ["FL", "FR", "FC", "BC", "SL", "SR"], "6.1": ["FL", "FR", "FC", "LFE", "BC", "SL", "SR"],
    "7.0": ["FL", "FR", "FC", "BL", "BR", "SL", "SR"],
    "7.1": ["FL", "FR", "FC", "LFE", "BL", "BR", "SL", "SR"],
    "7.1(wide)": ["FL", "FR", "FC", "LFE", "BL", "BR", "FLC", "FRC"],
}
_BY_COUNT = {1: "mono", 2: "stereo", 3: "2.1", 4: "quad", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
SURROUND = {"BL", "BR", "SL", "SR", "BC"}


def channel_names(layout: str, n: int) -> list[str]:
    names = LAYOUTS.get(layout or "")
    if not names or len(names) != n:
        names = LAYOUTS.get(_BY_COUNT.get(n, ""), [f"C{i + 1}" for i in range(n)])
    return names if len(names) == n else [f"C{i + 1}" for i in range(n)]


# --------------------------------------------------------------- pistas

def track_id(key: str, index: int) -> str:
    return f"{key}.a{index}"


def list_tracks(sources: list[Source]) -> list[dict]:
    """Todas las pistas de audio con su grupo de idioma ya resuelto."""
    out = []
    for s in sources:
        for a in s.audio:
            code = langs.normalize(a.get("lang"), a.get("title"))
            out.append({
                "id": track_id(s.key, a["index"]), "key": s.key, "index": a["index"],
                "lang": code, "lang_name": langs.name(code),
                "commentary": langs.is_commentary(a.get("title"), a.get("comment", False)),
                "codec": a.get("codec", ""), "profile": a.get("profile", ""),
                "channels": a.get("channels") or 0, "layout": a.get("layout", ""),
                "sample_rate": a.get("sample_rate"), "bits": a.get("bits"),
                "bitrate": a.get("bitrate"), "title": a.get("title", ""),
                "lossless": is_lossless(a.get("codec", ""), a.get("profile", "")),
            })
    return out


def is_lossless(codec: str, profile: str = "") -> bool:
    if codec in LOSSLESS or codec.startswith("pcm_"):
        return True
    return codec == "dts" and "MA" in (profile or "").upper().replace("-", " ").split()


def describe(t: dict) -> str:
    """«DTS-HD MA 5.1 · 24 bits» y similares, para la tabla."""
    names = {"truehd": "TrueHD", "eac3": "E-AC-3", "ac3": "AC-3", "dts": "DTS", "flac": "FLAC",
             "aac": "AAC", "mp3": "MP3", "opus": "Opus", "vorbis": "Vorbis", "mp2": "MP2", "alac": "ALAC"}
    codec = names.get(t["codec"], t["codec"].upper())
    prof = t.get("profile") or ""
    if t["codec"] == "dts" and prof and prof.upper() != "DTS":
        codec = prof  # «DTS-HD MA», «DTS-ES»…
    elif t["codec"] == "truehd" and "atmos" in (t.get("title") or "").lower():
        codec = "TrueHD Atmos"
    elif t["codec"].startswith("pcm_"):
        codec = "PCM"
    ch = t.get("channels") or 0
    chs = {1: "1.0", 2: "2.0", 3: "2.1", 6: "5.1", 7: "6.1", 8: "7.1"}.get(ch, f"{ch}ch")
    parts = [f"{codec} {chs}"]
    if t.get("bitrate") and not t["lossless"]:
        parts.append(f"{t['bitrate'] / 1000:.0f} kb/s")
    if t.get("bits") and t["lossless"]:
        parts.append(f"{t['bits']} bits")
    if t.get("sample_rate") and t["sample_rate"] != 48000:
        parts.append(f"{t['sample_rate'] / 1000:g} kHz")
    return " · ".join(parts)


# --------------------------------------------------------------- dónde leer

@dataclass
class Mapping:
    """Cómo se traduce un instante de la referencia a este archivo."""
    offsets: list[float | None]  # por fragmento: desfase de vídeo medido (o None)
    speed: float = 1.0  # duración de este archivo / duración de la referencia
    synced: bool = False
    note: str = ""

    def at(self, i: int, t_ref: float) -> float:
        """Instante de este archivo con el mismo contenido que `t_ref` en la referencia."""
        if i < len(self.offsets) and self.offsets[i] is not None:
            return t_ref + self.offsets[i]
        known = [o for o in self.offsets if o is not None]
        if known:  # ese instante no se emparejó: el desfase más típico
            return t_ref + float(np.median(known))
        return t_ref * self.speed


def _speed_from_durations(d_src: float, d_ref: float) -> tuple[float, str]:
    if not d_src or not d_ref:
        return 1.0, ""
    r = d_src / d_ref
    if abs(r - 1) < 0.01:
        return 1.0, ""
    pal = 24000 / 1001 / 25  # 0,959: la versión PAL va un 4 % más rápida
    if abs(r - pal) < 0.006:
        return r, "versión PAL (4 % más rápida y más aguda)"
    if abs(r - 1 / pal) < 0.006:
        return r, "versión a 23,976 frente a una referencia PAL (4 % más lenta)"
    return 1.0, f"duración distinta ({r * 100 - 100:+.1f} %): puede ser otro montaje"


def plan(sources: list[Source], sync: dict | None, ref_key: str) -> tuple[list[float], dict[str, Mapping]]:
    """Instantes de la referencia donde leer y cómo llegar a ellos en cada archivo."""
    by_key = {s.key: s for s in sources}
    ref = by_key[ref_key]
    if sync and sync.get("points"):
        pts = sync["points"]
        idx = sorted({round(i * (len(pts) - 1) / max(N_ANCHORS - 1, 1)) for i in range(N_ANCHORS)})
        anchors = [pts[i]["t"] for i in idx]
        chosen = [pts[i] for i in idx]
    else:
        d = ref.duration or 0
        anchors = [round(d * (0.1 + 0.8 * i / max(N_ANCHORS - 1, 1)), 1) for i in range(N_ANCHORS)]
        chosen = []
    maps: dict[str, Mapping] = {}
    from .sync import GOOD
    for s in sources:
        if s.key == ref_key:
            maps[s.key] = Mapping(offsets=[0.0] * len(anchors), synced=True)
            continue
        if chosen and any(s.key in p["m"] for p in chosen):
            offs = [p["m"][s.key]["offset"] if s.key in p["m"] and p["m"][s.key]["corr"] >= GOOD else None
                    for p in chosen]
            if any(o is not None for o in offs):
                maps[s.key] = Mapping(offsets=offs, synced=True)
                continue
        speed, note = _speed_from_durations(s.duration, ref.duration)
        maps[s.key] = Mapping(offsets=[None] * len(anchors), speed=speed, note=note)
    return anchors, maps


# --------------------------------------------------------------- medidas

def _biquad(b, a, x):
    from scipy.signal import lfilter
    return lfilter(np.asarray(b) / a[0], np.asarray(a) / a[0], x, axis=0)


def k_weight(x: np.ndarray, sr: int) -> np.ndarray:
    """Filtro K de BS.1770 (shelf de +4 dB a 1,5 kHz y paso alto a 38 Hz), por canal."""
    w0 = 2 * math.pi * 1500 / sr
    A = 10 ** (4.0 / 40)
    q = 1 / math.sqrt(2)
    al = math.sin(w0) / (2 * q)
    c = math.cos(w0)
    b = [A * ((A + 1) + (A - 1) * c + 2 * math.sqrt(A) * al), -2 * A * ((A - 1) + (A + 1) * c),
         A * ((A + 1) + (A - 1) * c - 2 * math.sqrt(A) * al)]
    a = [(A + 1) - (A - 1) * c + 2 * math.sqrt(A) * al, 2 * ((A - 1) - (A + 1) * c),
         (A + 1) - (A - 1) * c - 2 * math.sqrt(A) * al]
    y = _biquad(b, a, x)
    w0 = 2 * math.pi * 38 / sr
    al = math.sin(w0) / (2 * 0.5)
    c = math.cos(w0)
    b = [(1 + c) / 2, -(1 + c), (1 + c) / 2]
    a = [1 + al, -2 * c, 1 - al]
    return _biquad(b, a, y)


def _weights(names: list[str]) -> np.ndarray:
    return np.array([0.0 if n == "LFE" else (1.41 if n in SURROUND else 1.0) for n in names])


def block_powers(x: np.ndarray, sr: int, names: list[str], win: float, hop: float) -> np.ndarray:
    """Potencia ponderada (suma de canales con su peso) por bloque."""
    y = k_weight(x, sr)
    w = _weights(names)
    n, h = int(win * sr), int(hop * sr)
    if len(y) < n:
        return np.zeros(0)
    sq = (y.astype(np.float64) ** 2) @ w
    cs = np.concatenate([[0.0], np.cumsum(sq)])
    starts = np.arange(0, len(y) - n + 1, h)
    return (cs[starts + n] - cs[starts]) / n


def integrated_lufs(powers: np.ndarray) -> float | None:
    p = powers[powers > 10 ** ((-70 + 0.691) / 10)]
    if not p.size:
        return None
    rel = 10 * math.log10(p.mean()) - 0.691 - 10
    p = p[p > 10 ** ((rel + 0.691) / 10)]
    return round(10 * math.log10(p.mean()) - 0.691, 1) if p.size else None


def loudness_range(st_powers: np.ndarray) -> float | None:
    p = st_powers[st_powers > 10 ** ((-70 + 0.691) / 10)]
    if p.size < 5:
        return None
    rel = 10 * math.log10(p.mean()) - 0.691 - 20
    p = p[p > 10 ** ((rel + 0.691) / 10)]
    if p.size < 5:
        return None
    l = 10 * np.log10(p) - 0.691
    return round(float(np.percentile(l, 95) - np.percentile(l, 10)), 1)


def true_peak(x: np.ndarray) -> float:
    """Pico con sobremuestreo x4 (aproximación al true peak de BS.1770)."""
    from scipy.signal import resample_poly
    peak = 0.0
    step = 48000 * 4
    for i in range(0, len(x), step):
        seg = x[max(0, i - 64): i + step + 64]
        if len(seg) < 16:
            continue
        up = resample_poly(seg, 4, 1, axis=0)
        peak = max(peak, float(np.abs(up).max()))
    return peak


def clipped_samples(x: np.ndarray, thr: float = 0.9995, run: int = 3) -> int:
    """Muestras en tramos de ≥3 seguidas pegadas al máximo: recortes de verdad."""
    hot = np.abs(x) >= thr
    if not hot.any():
        return 0
    total = 0
    for ch in range(hot.shape[1]):
        h = hot[:, ch].astype(np.int8)
        d = np.diff(np.concatenate([[0], h, [0]]))
        starts, ends = np.where(d == 1)[0], np.where(d == -1)[0]
        lens = ends - starts
        total += int(lens[lens >= run].sum())
    return total


def mono_mix(x: np.ndarray, names: list[str]) -> np.ndarray:
    keep = [i for i, n in enumerate(names) if n != "LFE"] or list(range(x.shape[1]))
    return x[:, keep].mean(axis=1)


def psd(mono: np.ndarray, sr: int) -> tuple[np.ndarray, np.ndarray]:
    from scipy.signal import welch
    nper = 8192 if sr > 30000 else 4096
    f, p = welch(mono, sr, nperseg=min(nper, len(mono)))
    return f, p


def bandwidth(f: np.ndarray, p: np.ndarray) -> tuple[float | None, float | None]:
    """(hasta dónde llega la señal, corte brusco) en Hz.

    - Hasta dónde llega: la frecuencia más alta que sigue a menos de 60 dB del nivel
      de los medios (500 Hz-2 kHz). Un doblaje de los 50 se queda en 6-8 kHz.
    - Corte brusco: un escalón de ≥ 25 dB que ya no se recupera, la firma de un códec
      con pérdida (AC-3, AAC, MP3 cortan a 15-20 kHz). None si no lo hay.
    """
    if p is None or not len(p) or not np.any(p > 0):
        return None, None
    from scipy.ndimage import median_filter
    db = 10 * np.log10(p + 1e-20)
    df = float(f[1] - f[0]) if len(f) > 1 else 1.0
    sm = median_filter(db, size=max(3, int(300 / df) | 1), mode="nearest")
    band = (f >= 500) & (f <= 2000)
    if not band.any():
        return None, None
    ref = float(np.median(sm[band]))
    ok = np.where((sm >= ref - 60) & (f > 500))[0]
    natural = float(f[ok[-1]]) if len(ok) else None
    # escalón: lo de antes (1 kHz) frente a lo máximo que queda después
    w = max(2, int(1000 / df))
    best_i, best_drop, levels = None, 0.0, (0.0, 0.0)
    tail_max = np.maximum.accumulate(sm[::-1])[::-1]  # máximo desde cada f hasta el final
    for i in range(int(3000 / df), len(sm) - 2):
        before = float(np.percentile(sm[max(0, i - w): i], 75))
        after = float(tail_max[i + 2])
        if before - after > best_drop:
            best_i, best_drop, levels = i, before - after, (before, after)
    if best_i is None or best_drop < 25 or f[best_i] >= f[-1] * 0.97:
        return natural, None
    # la ventana de «antes» hace que el máximo caiga pasado el borde: el corte está
    # donde la señal cruza la mitad del escalón
    mid = (levels[0] + levels[1]) / 2
    j = best_i
    while j > 0 and sm[j] < mid:
        j -= 1
    return natural, float(f[j])


def onset_envelope(mono: np.ndarray, sr: int) -> np.ndarray:
    """Ataques a 1 kHz (subidas de energía): sirve para afinar el desfase al ms."""
    n = int(sr) // ENV_SR
    if n < 1 or len(mono) < n * 10:
        return np.zeros(0, np.float32)
    m = len(mono) // n
    env = np.sqrt((mono[: m * n].astype(np.float64) ** 2).reshape(m, n).mean(axis=1) + 1e-12)
    env = np.log10(env)
    on = np.maximum(np.diff(env, prepend=env[0]), 0)
    return on.astype(np.float32)


def match_fine(ea: np.ndarray, eb: np.ndarray, a0: int, length: int, b0: int, radius: int = 150) -> int | None:
    """Afina en ±radius ms dónde está en `eb` el tramo de `ea` que empieza en a0 (ms)."""
    seg = ea[a0: a0 + length]
    if len(seg) < length or not seg.any():
        return None
    lo, hi = max(0, b0 - radius), min(len(eb) - length, b0 + radius)
    if hi <= lo:
        return None
    win = eb[lo: hi + length]
    seg = seg - seg.mean()
    c = np.correlate(win - win.mean(), seg, mode="valid")
    return lo + int(np.argmax(c))


def features(mono: np.ndarray, sr: int) -> np.ndarray:
    """Huella: log-energía en 24 bandas (80 Hz-7 kHz), cada 20 ms. (frames, bandas)."""
    from scipy.signal import resample_poly
    g = math.gcd(int(sr), FEAT_SR)
    y = resample_poly(mono, FEAT_SR // g, int(sr) // g) if sr != FEAT_SR else mono
    win = 640
    n = 1 + (len(y) - win) // FEAT_HOP if len(y) >= win else 0
    if n <= 0:
        return np.zeros((0, N_BANDS), np.float32)
    idx = np.arange(win)[None, :] + FEAT_HOP * np.arange(n)[:, None]
    frames = y[idx] * np.hanning(win)[None, :]
    spec = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    freqs = np.fft.rfftfreq(win, 1 / FEAT_SR)
    edges = np.geomspace(80, 7000, N_BANDS + 1)
    out = np.empty((n, N_BANDS), np.float32)
    for b in range(N_BANDS):
        sel = (freqs >= edges[b]) & (freqs < edges[b + 1])
        if not sel.any():
            sel = np.argmin(np.abs(freqs - edges[b]))
            out[:, b] = np.log10(spec[:, sel] + 1e-10)
        else:
            out[:, b] = np.log10(spec[:, sel].sum(axis=1) + 1e-10)
    return out


def rescale_time(feat: np.ndarray, speed: float) -> np.ndarray:
    """Lleva la huella de un archivo con otra velocidad (PAL) al tiempo de la referencia."""
    if abs(speed - 1) < 1e-4 or not len(feat):
        return feat
    n_out = int(round(len(feat) / speed))
    src = np.linspace(0, len(feat) - 1, n_out)
    return np.stack([np.interp(src, np.arange(len(feat)), feat[:, b]) for b in range(feat.shape[1])],
                    axis=1).astype(np.float32)


def _standardize(f: np.ndarray) -> np.ndarray:
    f = f - f.mean(axis=0, keepdims=True)
    return f / (f.std(axis=0, keepdims=True) + 1e-6)


def match(a: np.ndarray, b: np.ndarray, center: int, length: int) -> tuple[float, int]:
    """Busca el tramo central de `a` dentro de `b`. Devuelve (correlación, posición en b).

    La correlación es la de Pearson entre huellas normalizadas, 1 = idénticas.
    """
    seg = a[center: center + length]
    if len(seg) < length or len(b) < length:
        return 0.0, 0
    seg = _standardize(seg)
    bz = _standardize(b)
    n_lags = len(bz) - length + 1
    num = np.zeros(n_lags)
    for k in range(seg.shape[1]):
        num += np.correlate(bz[:, k], seg[:, k], mode="valid")
    # norma de cada ventana de b (con su media local quitada) para normalizar
    cs = np.concatenate([np.zeros((1, bz.shape[1])), np.cumsum(bz, axis=0)])
    cs2 = np.concatenate([np.zeros((1, bz.shape[1])), np.cumsum(bz ** 2, axis=0)])
    s1 = cs[length:] - cs[:-length]
    s2 = cs2[length:] - cs2[:-length]
    var_b = np.maximum(s2 - s1 ** 2 / length, 1e-9).sum(axis=1)
    seg_norm = math.sqrt(float((seg ** 2).sum()))
    corr = num / (np.sqrt(var_b) * seg_norm)
    o = int(np.argmax(corr))
    return float(corr[o]), o


# --------------------------------------------------------------- lectura

def _extract(src: Source, tracks: list[dict], start: float, dur: float, work: Path, tag: str) -> dict[str, Path]:
    """Un solo ffmpeg por archivo y fragmento: todas sus pistas a WAV de 32 bits."""
    outs: dict[str, Path] = {}
    cmd = [ff.FFMPEG, "-v", "error", "-y", "-ss", f"{max(start, 0):.3f}", "-t", f"{dur:.3f}",
           "-i", src.input]
    for t in tracks:
        out = work / f"{tag}_{t['id']}.wav"
        outs[t["id"]] = out
        cmd += ["-map", f"0:a:{t['index']}", "-vn", "-sn", "-dn", "-c:a", "pcm_f32le", str(out)]
    r = ff.run(cmd)
    if r.returncode != 0:
        ff.log(f"  aviso: no pude leer audio de {src.key} en {start:.0f}s: {(r.stderr or '')[-200:].strip()}")
    return {k: v for k, v in outs.items() if v.exists() and v.stat().st_size > 1000}


def _clip(wav: Path, out: Path) -> bool:
    """Fragmento para escuchar en el navegador: AAC estéreo (Safari lo reproduce)."""
    out.parent.mkdir(parents=True, exist_ok=True)
    r = ff.run([ff.FFMPEG, "-v", "error", "-y", "-i", str(wav), "-ac", "2", "-c:a", "aac", "-b:a", "192k",
                "-movflags", "+faststart", str(out)])
    return r.returncode == 0 and out.exists()


@dataclass
class Acc:
    """Lo que se va acumulando de una pista fragmento a fragmento."""
    names: list[str] = field(default_factory=list)
    sr: int = 0
    blocks: list[float] = field(default_factory=list)
    st: list[float] = field(default_factory=list)
    peak: float = 0.0
    clipped: int = 0
    samples: int = 0
    ch_sq: list[float] = field(default_factory=list)
    pairs: dict = field(default_factory=dict)  # "FL|SL" -> [xy, xx, yy]
    psd_f: list[float] = field(default_factory=list)
    psd_sum: list[float] = field(default_factory=list)
    psd_n: int = 0


def analyze_excerpt(acc: Acc, x: np.ndarray, sr: int, names: list[str]) -> np.ndarray:
    """Suma las medidas de un fragmento a la pista. Devuelve la huella."""
    acc.names, acc.sr = names, sr
    acc.blocks += block_powers(x, sr, names, 0.4, 0.1).tolist()
    acc.st += block_powers(x, sr, names, 3.0, 1.0).tolist()
    acc.peak = max(acc.peak, true_peak(x))
    acc.clipped += clipped_samples(x)
    acc.samples += x.size
    sq = (x.astype(np.float64) ** 2).sum(axis=0)
    acc.ch_sq = (np.asarray(acc.ch_sq) + sq).tolist() if acc.ch_sq else sq.tolist()
    want = [("FL", "FR"), ("FL", "SL"), ("FR", "SR"), ("FL", "BL"), ("FR", "BR")]
    pos = {n: i for i, n in enumerate(names)}
    for a, b in want:
        if a in pos and b in pos:
            xa, xb = x[:, pos[a]].astype(np.float64), x[:, pos[b]].astype(np.float64)
            prev = acc.pairs.get(f"{a}|{b}", [0.0, 0.0, 0.0])
            acc.pairs[f"{a}|{b}"] = [prev[0] + float(xa @ xb), prev[1] + float(xa @ xa), prev[2] + float(xb @ xb)]
    if "FC" in pos and "FL" in pos and "FR" in pos and len(names) > 2:
        xc = x[:, pos["FC"]].astype(np.float64)
        lr = (x[:, pos["FL"]] + x[:, pos["FR"]]).astype(np.float64)
        prev = acc.pairs.get("FC|LR", [0.0, 0.0, 0.0])
        acc.pairs["FC|LR"] = [prev[0] + float(xc @ lr), prev[1] + float(xc @ xc), prev[2] + float(lr @ lr)]
    mono = mono_mix(x, names)
    f, p = psd(mono, sr)
    if acc.psd_sum and len(acc.psd_sum) == len(p):
        acc.psd_sum = (np.asarray(acc.psd_sum) + p).tolist()
    else:
        acc.psd_f, acc.psd_sum = f.tolist(), p.tolist()
    acc.psd_n += 1
    return features(mono, sr), onset_envelope(mono, sr)


def _db(x: float) -> float | None:
    return round(20 * math.log10(x), 1) if x > 0 else None


def finish(acc: Acc) -> dict:
    """Medidas finales de una pista y sus avisos técnicos."""
    out: dict = {"lufs": integrated_lufs(np.asarray(acc.blocks)),
                 "lra": loudness_range(np.asarray(acc.st)),
                 "true_peak_db": _db(acc.peak),
                 "clipped_pct": round(100 * acc.clipped / acc.samples, 4) if acc.samples else 0.0}
    bw, cut = bandwidth(np.asarray(acc.psd_f), np.asarray(acc.psd_sum)) if acc.psd_sum else (None, None)
    out["bandwidth_hz"] = round(bw) if bw else None
    out["cutoff_hz"] = round(cut) if cut else None
    out["nyquist_hz"] = acc.sr / 2 if acc.sr else None
    flags: list[str] = []
    rms = {}
    if acc.ch_sq and acc.samples:
        per = acc.samples / max(len(acc.names), 1)
        rms = {n: (acc.ch_sq[i] / per) for i, n in enumerate(acc.names)}
    loud = max((v for n, v in rms.items() if n != "LFE"), default=0.0)
    rel = {n: (10 * math.log10(v / loud) if v > 0 and loud > 0 else -120.0) for n, v in rms.items()}
    out["channels_db"] = {n: round(v, 1) for n, v in rel.items()}

    def corr(key):
        v = acc.pairs.get(key)
        if not v or v[1] <= 0 or v[2] <= 0:
            return None
        return v[0] / math.sqrt(v[1] * v[2])

    surr = [n for n in acc.names if n in SURROUND]
    effective = len([n for n in acc.names if n != "LFE"])
    if surr and all(rel.get(n, -120) < -45 for n in surr):
        flags.append("surrounds prácticamente mudos")
        effective -= len(surr)
    else:
        copies = [corr(k) for k in ("FL|SL", "FR|SR", "FL|BL", "FR|BR") if corr(k) is not None]
        if copies and min(copies) > 0.9:
            flags.append("surrounds copiados de los frontales: 5.1 sintético (subido desde estéreo)")
            effective = 2
    if "FC" in rel and len(acc.names) > 2 and rel["FC"] < -50:
        flags.append("canal central vacío")
        effective -= 1
    lr = corr("FL|FR")
    if lr is not None and lr > 0.995 and len(acc.names) == 2:
        out["dual_mono"] = True  # mono de origen en dos canales: no es un defecto
        effective = 1
    if out["clipped_pct"] and out["clipped_pct"] > 0.005:
        flags.append(f"recortes (clipping) en el {out['clipped_pct']:.3f} % de las muestras")
    if out["true_peak_db"] is not None and out["true_peak_db"] > 0.5:
        flags.append(f"picos por encima de 0 dBTP ({out['true_peak_db']:+.1f})")
    out["effective_channels"] = max(effective, 1)
    out["flags"] = flags
    return out


# --------------------------------------------------------------- comparación

def _uf_groups(ids: list[str], pairs: dict, thr: float) -> list[list[str]]:
    parent = {i: i for i in ids}

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for (a, b), p in pairs.items():
        if p["corr"] is not None and p["corr"] >= thr:
            parent[find(a)] = find(b)
    groups: dict[str, list[str]] = {}
    for i in ids:
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def relation(corr: float | None) -> str:
    if corr is None:
        return "sin datos"
    if corr >= SAME_MIX:
        return "misma mezcla"
    if corr >= SAME_DUB:
        return "mismo doblaje, otra mezcla o máster"
    return "distinta (otro doblaje, mezcla o montaje)"


def quality_key(t: dict) -> tuple:
    """Orden técnico dentro de una misma mezcla: sin problemas > sin pérdida > agudos > bitrate."""
    m = t.get("m") or {}
    serious = len([f for f in m.get("flags", []) if "sintético" in f or "mudos" in f or "recortes" in f])
    bw = m.get("bandwidth_hz") or 0
    fake_lossless = t["lossless"] and t.get("lossless_note")
    br = t.get("bitrate") or (5e6 if t["lossless"] else 0)
    return (-serious, int(t["lossless"] and not fake_lossless), round(bw / 1000),
            m.get("effective_channels") or 0, br)


def compare_group(tracks: list[dict], feats: dict[str, list], center: dict[str, list[int]],
                  length: int, envs: dict[str, list] | None = None) -> dict:
    """Parecidos dos a dos y agrupación en mezclas, para las pistas de un idioma."""
    pairs: dict[tuple[str, str], dict] = {}
    envs = envs or {}
    ms = int(round(FEAT_HOP_S * 1000))
    for i, a in enumerate(tracks):
        for b in tracks[i + 1:]:
            cs, lags = [], []
            ea_all, eb_all = envs.get(a["id"], []), envs.get(b["id"], [])
            for k, (fa, fb) in enumerate(zip(feats.get(a["id"], []), feats.get(b["id"], []))):
                if fa is None or fb is None:
                    continue
                ca, cb = center[a["id"]][k], center[b["id"]][k]
                c, pos = match(fa, fb, ca, length)
                lag = (pos - cb) * FEAT_HOP_S
                ea = ea_all[k] if k < len(ea_all) else None
                eb = eb_all[k] if k < len(eb_all) else None
                if ea is not None and eb is not None and len(ea) and len(eb):
                    fine = match_fine(ea, eb, ca * ms, length * ms, pos * ms)
                    if fine is not None:
                        lag = (fine - cb * ms) / 1000
                cs.append(c)
                lags.append((k, lag))
            if not cs:
                pairs[(a["id"], b["id"])] = {"corr": None, "lag": None, "lag_agree": None}
                continue
            # cuartil bajo: lo que manda es el fragmento con diálogo (ver SAME_MIX)
            med = float(np.percentile(cs, 25))
            good = [lag for (k, lag), c in zip(lags, cs) if c >= SAME_DUB]
            lag, agree = consensus(good)
            pairs[(a["id"], b["id"])] = {
                "corr": round(med, 3),
                "lag": round(lag, 3) if lag is not None else None,
                "lag_agree": f"{agree}/{len(good)}" if good else None,
                "lags": {k: round(lag, 3) for (k, lag), c in zip(lags, cs) if c >= SAME_DUB},
            }
    ids = [t["id"] for t in tracks]
    return {"pairs": pairs, "mixes": _uf_groups(ids, pairs, SAME_MIX), "dubs": _uf_groups(ids, pairs, SAME_DUB)}


def consensus(values: list[float], tol: float = 0.02) -> tuple[float | None, int]:
    """El valor en el que coinciden más medidas (±tol) y cuántas coinciden.

    La mediana no sirve: con 6 fragmentos, dos emparejamientos raros la mueven.
    """
    if not values:
        return None, 0
    v = np.asarray(values, float)
    counts = [(np.abs(v - x) <= tol).sum() for x in v]
    best = v[int(np.argmax(counts))]
    near = v[np.abs(v - best) <= tol]
    return float(np.median(near)), int(len(near))


def pair_lags(pairs: dict, a: str, b: str) -> dict[int, float]:
    """Retraso de la pista b respecto de la a en cada fragmento (solo las medidas fiables)."""
    p, sign = pairs.get((a, b)), 1
    if p is None:
        p, sign = pairs.get((b, a)), -1
    return {int(k): sign * v for k, v in ((p or {}).get("lags") or {}).items()}


def remux_shift(t: dict, video_key: str, anchor_track: dict | None, group: dict | None,
                maps: dict[str, Mapping], anchors: list[float], lags: dict[int, float] | None = None) -> dict | None:
    """Desfase para poner la pista `t` sobre el vídeo de `video_key` (mkvmerge --sync).

    `lags` (o, si no se dan, los de `anchor_track` en `group`) es el retraso de t
    respecto de una pista que se da por buena: una de un archivo sincronizado
    por imagen. Sin ellos se supone que t va en sincronía con su propio vídeo.
    Positivo = retrasar.
    """
    if t["key"] == video_key:
        return {"ms": 0, "constant": True, "note": "ya está en ese archivo"}
    mt, mv = maps.get(t["key"]), maps.get(video_key)
    if not mt or not mv:
        return None
    if abs(mt.speed - mv.speed) > 1e-3:
        return {"ms": None, "constant": False,
                "note": "velocidad distinta (PAL frente a cine): habría que reajustar la duración del audio"}
    if lags is None and anchor_track and anchor_track["id"] != t["id"]:
        lags = pair_lags(group["pairs"], anchor_track["id"], t["id"])
    if not mv.synced or (lags is None and not mt.synced):
        return {"ms": None, "constant": False,
                "note": "no pude situar este archivo respecto de ese vídeo: ni la imagen ni el audio coinciden lo bastante"}
    shifts = []
    for i, tr in enumerate(anchors):
        if lags is not None and i not in lags:
            continue
        d = lags[i] if lags is not None else 0.0
        shifts.append(mv.at(i, tr) - mt.at(i, tr) - d)
    if not shifts:
        return None
    value, n = consensus(shifts)
    ms = int(round(value * 1000))
    if n < max(2, math.ceil(0.6 * len(shifts))):
        spread = float(np.ptp(shifts))
        return {"ms": ms, "constant": False, "agree": n, "measured": len(shifts),
                "note": f"el desfase no es constante (varía {spread:.2f} s entre fragmentos): "
                        "otro montaje o audio de otra fuente; comprueba a oído antes de unirlo"}
    return {"ms": ms, "constant": True, "agree": n, "measured": len(shifts), "note": ""}


def cross_lags(t: dict, refs: list[dict], feats: dict, envs: dict, centers: dict, length: int) -> dict | None:
    """Sitúa una pista de un archivo sin vídeo sincronizado midiéndola contra
    pistas de archivos que sí lo están, también de otro idioma: música y efectos
    suelen ser los mismos. Devuelve el retraso por fragmento respecto de la mejor.
    """
    best = None
    for r in refs:
        p = compare_group([r, t], feats, centers, length, envs)["pairs"][(r["id"], t["id"])]
        lags = {int(k): v for k, v in (p.get("lags") or {}).items()}
        if len(lags) < 2:
            continue
        _, n = consensus(list(lags.values()))
        score = (n, r["lang"] == t["lang"], p["corr"] or 0)
        if n >= 2 and (best is None or score > best[0]):
            best = (score, r["id"], lags)
    return {"ref": best[1], "lags": best[2]} if best else None


# --------------------------------------------------------------- orquestación

def analyze(sources: list[Source], sync: dict | None, ref_key: str, work: Path, out_dir: Path,
            video_rank: list[str] | None = None) -> dict:
    """Análisis completo de audio. Reanudable: cada fragmento leído queda en work/."""
    import soundfile as sf

    by_key = {s.key: s for s in sources}
    tracks = list_tracks(sources)
    todo = [t for t in tracks if not t["commentary"]]
    if not todo:
        return {"tracks": tracks, "groups": [], "anchors": []}
    anchors, maps = plan(sources, sync, ref_key)
    adir = work / "audio"
    adir.mkdir(parents=True, exist_ok=True)
    state_path = adir / "state.json"
    files = [s.path for s in sources]
    state = {}
    if state_path.exists():
        try:
            state = json.loads(state_path.read_text())
        except ValueError:
            state = {}
    if (state.get("files") != files or state.get("anchors") != anchors
            or state.get("version") != CACHE_VERSION):
        state = {"files": files, "anchors": anchors, "done": {}, "version": CACHE_VERSION}

    accs: dict[str, Acc] = {t["id"]: Acc() for t in todo}
    feats: dict[str, list] = {t["id"]: [None] * len(anchors) for t in todo}
    envs: dict[str, list] = {t["id"]: [None] * len(anchors) for t in todo}
    centers: dict[str, list[int]] = {}  # por pista y fragmento: dónde empieza el tramo útil
    clips: dict[str, dict] = {}
    length = int(EXCERPT / FEAT_HOP_S)

    for s in sources:
        st = [t for t in todo if t["key"] == s.key]
        if not st:
            continue
        mp = maps[s.key]
        margin = MARGIN if (mp.synced and not s.bluray) else MARGIN_LOOSE
        for t in st:
            centers[t["id"]] = [int(round(margin / FEAT_HOP_S))] * len(anchors)
        for i, ta in enumerate(anchors):
            tag = f"{s.key}_{i}"
            cache = adir / f"{tag}.npz"
            start = mp.at(i, ta) - margin * mp.speed
            dur = (EXCERPT + 2 * margin) * mp.speed
            if start < 0:  # al principio del archivo: se recorta la holgura de la izquierda
                for t in st:
                    centers[t["id"]][i] = int(round((margin + start / mp.speed) / FEAT_HOP_S))
                start = 0.0
            if cache.exists() and state["done"].get(tag):
                data = np.load(cache, allow_pickle=True)
                for t in st:
                    k = t["id"]
                    if f"f_{k}" in data:
                        feats[k][i] = data[f"f_{k}"]
                        envs[k][i] = data[f"e_{k}"] if f"e_{k}" in data else None
                        a = state["done"][tag].get(k)
                        if a:
                            _merge(accs[k], a)
                    if k in state.get("clips", {}).get(str(i), {}):
                        clips.setdefault(k, {})[str(i)] = state["clips"][str(i)][k]
                continue
            ff.log(f"Audio {s.key}: fragmento {i + 1}/{len(anchors)} ({_hms(start)})")
            wavs = _extract(s, st, start, dur, adir, tag)
            saved, partial = {}, {}
            for t in st:
                k = t["id"]
                w = wavs.get(k)
                if not w:
                    continue
                x, sr = sf.read(str(w), dtype="float32", always_2d=True)
                names = channel_names(t["layout"], x.shape[1])
                one = Acc()
                f, e = analyze_excerpt(one, x, sr, names)
                _merge(accs[k], one.__dict__)
                f = rescale_time(f, mp.speed)
                e = rescale_time(e[:, None], mp.speed)[:, 0] if len(e) else e
                feats[k][i], envs[k][i] = f, e
                saved[f"f_{k}"], saved[f"e_{k}"] = f, e
                partial[k] = one.__dict__
                if i in CLIP_ANCHORS:
                    name = f"{k}_{i}.m4a"
                    if _clip(w, out_dir / "audio" / name):
                        clips.setdefault(k, {})[str(i)] = name
                        state.setdefault("clips", {}).setdefault(str(i), {})[k] = name
                w.unlink(missing_ok=True)
            np.savez_compressed(cache, **saved)
            state["done"][tag] = partial
            state_path.write_text(json.dumps(state))

    measured = {k: finish(a) for k, a in accs.items() if a.samples}
    for t in tracks:
        t["m"] = measured.get(t["id"])
        t["desc"] = describe(t)

    # Agrupar por idioma y comparar dentro de cada idioma.
    order = video_rank or [s.key for s in sources]
    best_video = next((k for k in order if by_key.get(k) and by_key[k].has_video), None)
    videos = [k for k in order if by_key.get(k) and by_key[k].has_video and maps[k].synced]
    codes = sorted({t["lang"] for t in todo}, key=_lang_order)
    cmps, rankings, all_pairs = {}, {}, {}
    for code in codes:
        g_tracks = [t for t in todo if t["lang"] == code]
        cmps[code] = cmp = compare_group(g_tracks, feats, centers, length, envs)
        _mark_band_limited(g_tracks, cmp)
        # a igual calidad, la que ya está en el archivo del mejor vídeo: ahorra un remux
        rankings[code] = sorted(g_tracks, key=lambda t: (*quality_key(t), t["key"] == best_video), reverse=True)
        all_pairs.update(cmp["pairs"])

    # Pistas de archivos sin vídeo sincronizado (audios sueltos): se sitúan por el audio.
    refs = [t for t in todo if maps[t["key"]].synced and any(f is not None for f in feats[t["id"]])]
    xlags = {}
    for t in todo:
        if not maps[t["key"]].synced:
            x = cross_lags(t, [r for r in refs if r["key"] != t["key"]], feats, envs, centers, length)
            if x:
                xlags[t["id"]] = x

    def related(a: str, b: str) -> dict | None:
        """La pareja (a, b) si es el mismo doblaje: solo entonces su desfase vale como medida."""
        p = all_pairs.get((a, b)) or all_pairs.get((b, a))
        return p if p and p["corr"] is not None and p["corr"] >= SAME_DUB else None

    def via_audio(x_key: str, v: str) -> tuple[dict, dict[int, float], str] | None:
        """La mejor pareja del mismo doblaje entre el archivo x y el v: el audio
        da el desfase al milisegundo; la imagen, al fotograma."""
        best = None
        for x in todo:
            if x["key"] != x_key:
                continue
            for y in rankings.get(x["lang"], []):
                p = related(x["id"], y["id"]) if y["key"] == v else None
                lags = pair_lags(all_pairs, y["id"], x["id"]) if p else {}
                if len(lags) >= 2 and (best is None or p["corr"] > best[0]):
                    best = (p["corr"], x, lags, f"{x['id']}↔{y['id']}")
        return best[1:] if best else None

    def with_via(r: dict | None, via: str) -> dict | None:
        return {**r, "via": via} if r else r

    def shift_to(t: dict, v: str, picture: bool = False) -> dict | None:
        """Desfase de la pista t (o del archivo entero si no tiene id) sobre el vídeo v.

        `picture`: para subtítulos, que van con la imagen; a un fotograma de
        precisión les sobra.
        """
        if t["key"] == v:
            return remux_shift(t, v, None, None, maps, anchors)
        if picture and maps[t["key"]].synced:
            return with_via(remux_shift(t, v, None, None, maps, anchors), "imagen")
        for a in rankings.get(t.get("lang"), []):  # la misma pista en ese archivo: lo más fino
            if a["key"] == v and related(a["id"], t["id"]):
                lags = pair_lags(all_pairs, a["id"], t["id"])
                if len(lags) >= 2:
                    return with_via(remux_shift(t, v, None, None, maps, anchors, lags=lags), a["id"])
        bridge = via_audio(t["key"], v)  # otra pista del mismo archivo que sí está en v
        if bridge:
            x, lags, via = bridge
            return with_via(remux_shift(x, v, None, None, maps, anchors, lags=lags), via)
        if maps[t["key"]].synced:
            return with_via(remux_shift(t, v, None, None, maps, anchors), "imagen")
        x = xlags.get(t.get("id")) or next((xlags[o["id"]] for o in todo if o["key"] == t["key"]
                                            and o["id"] in xlags), None)
        if x:
            return with_via(remux_shift(t, v, None, None, maps, anchors, lags=x["lags"]), f"audio de {x['ref']}")
        return remux_shift(t, v, None, None, maps, anchors)

    groups = []
    for code in codes:
        g_tracks, cmp, ranked = [t for t in todo if t["lang"] == code], cmps[code], rankings[code]
        best = ranked[0]
        anchor = next((t for t in ranked if best_video and t["key"] == best_video), best)
        shift = shift_to(best, best_video) if best_video else None
        mixes = [sorted(m, key=lambda i: [x["id"] for x in ranked].index(i)) for m in cmp["mixes"]]
        mixes.sort(key=lambda m: [x["id"] for x in ranked].index(m[0]))
        dubs = [sorted(d, key=lambda i: [x["id"] for x in ranked].index(i)) for d in cmp["dubs"]]
        dubs.sort(key=lambda d: [x["id"] for x in ranked].index(d[0]))
        groups.append({
            "lang": code, "name": langs.name(code),
            "ranking": [t["id"] for t in ranked],
            "best": best["id"],
            "reasons": _reasons(best, ranked, cmp),
            "mixes": mixes, "dubs": dubs,
            "pairs": [{"a": a, "b": b, **{kk: v for kk, v in p.items() if kk != "lags"},
                       "relation": relation(p["corr"])} for (a, b), p in cmp["pairs"].items()],
            "remux": {"video": best_video, **shift} if shift else None,
            "clip_offsets": _clip_offsets(g_tracks, cmp, anchor, centers),
            "clip_anchor": anchor["id"],
        })
    for t in tracks:
        t["clips"] = clips.get(t["id"], {})
        # para montar la versión definitiva con cualquier vídeo, no solo el recomendado
        t["shifts"] = {v: shift_to(t, v) for v in videos}
        if t["id"] in xlags:
            t["synced_by"] = xlags[t["id"]]["ref"]
    mappings = {}
    for k, m in maps.items():
        # desfase del archivo entero, para sus subtítulos
        mappings[k] = {"synced": m.synced, "speed": round(m.speed, 5), "note": m.note,
                       "shift_to": {v: shift_to({"id": "", "key": k}, v, picture=True) for v in videos}}
    return {
        "tracks": tracks, "groups": groups, "anchors": anchors, "best_video": best_video,
        "clip_anchors": [i for i in CLIP_ANCHORS if i < len(anchors)],
        "videos": videos, "mappings": mappings,
    }


def _merge(acc: Acc, part: dict) -> None:
    acc.names = part.get("names") or acc.names
    acc.sr = part.get("sr") or acc.sr
    acc.blocks += list(part.get("blocks") or [])
    acc.st += list(part.get("st") or [])
    acc.peak = max(acc.peak, part.get("peak") or 0.0)
    acc.clipped += part.get("clipped") or 0
    acc.samples += part.get("samples") or 0
    sq = part.get("ch_sq") or []
    if sq:
        acc.ch_sq = (np.asarray(acc.ch_sq) + np.asarray(sq)).tolist() if len(acc.ch_sq) == len(sq) else list(sq)
    for k, v in (part.get("pairs") or {}).items():
        prev = acc.pairs.get(k, [0.0, 0.0, 0.0])
        acc.pairs[k] = [prev[j] + v[j] for j in range(3)]
    p = part.get("psd_sum") or []
    if p:
        if acc.psd_sum and len(acc.psd_sum) == len(p):
            acc.psd_sum = (np.asarray(acc.psd_sum) + np.asarray(p)).tolist()
        else:
            acc.psd_f, acc.psd_sum = list(part.get("psd_f") or []), list(p)
        acc.psd_n += part.get("psd_n") or 1


def _mark_band_limited(tracks: list[dict], cmp: dict) -> None:
    """Dentro de un mismo doblaje, la pista con muchos menos agudos viene de peor fuente."""
    for t in tracks:
        m = t.get("m") or {}
        if t["lossless"] and m.get("cutoff_hz") and m["cutoff_hz"] < 20500:
            t["lossless_note"] = "sin pérdida, pero con el corte de un códec con pérdida"
            m["flags"].append(f"corte brusco a {m['cutoff_hz'] / 1000:.1f} kHz: este «sin pérdida» viene "
                              "de una fuente con pérdida")
    for dub in cmp["dubs"]:
        members = [t for t in tracks if t["id"] in dub and t.get("m") and t["m"].get("bandwidth_hz")]
        if len(members) < 2:
            continue
        top = max(t["m"]["bandwidth_hz"] for t in members)
        for t in members:
            bw = t["m"]["bandwidth_hz"]
            if top - bw >= 2500:
                t["m"]["flags"].append(f"llega a {bw / 1000:.1f} kHz; otra del mismo doblaje, a {top / 1000:.1f}")
                if t["lossless"] and not t.get("lossless_note"):
                    t["lossless_note"] = "sin pérdida, pero sale de una fuente con pérdida o peor"
                    t["m"]["flags"].append("sin pérdida «de mentira»: se codificó desde una fuente peor")


def _reasons(best: dict, ranked: list[dict], cmp: dict) -> list[str]:
    out = []
    if best["lossless"] and not best.get("lossless_note"):
        out.append("sin pérdida")
    m = best.get("m") or {}
    if m.get("bandwidth_hz"):
        out.append(f"llega a {m['bandwidth_hz'] / 1000:.1f} kHz")
    if m.get("effective_channels", 0) > 2:
        out.append(f"{m['effective_channels']} canales con contenido propio")
    same = []
    for t in ranked[1:]:
        pair = cmp["pairs"].get((best["id"], t["id"])) or cmp["pairs"].get((t["id"], best["id"]))
        if pair and pair["corr"] is not None and pair["corr"] >= SAME_MIX:
            same.append(t["id"])
    if same:
        out.append(f"misma mezcla que {', '.join(same)}, que suenan peor o igual")
    return out


def _clip_offsets(tracks: list[dict], cmp: dict, anchor: dict, centers: dict) -> dict:
    """Dónde cae la misma escena en el clip de cada pista, para cambiar sin saltos.

    En el clip de la pista T, el contenido que en la ancla está en el segundo p
    está en p - base[ancla] + base[T] + lag[T] (todo por fragmento).
    """
    out = {}
    for t in tracks:
        base = {str(i): round(c * FEAT_HOP_S, 3) for i, c in enumerate(centers.get(t["id"], []))}
        if t["id"] == anchor["id"]:
            out[t["id"]] = {"base": base, "lags": {}}
            continue
        pair = cmp["pairs"].get((anchor["id"], t["id"]))
        sign = 1
        if pair is None:
            pair = cmp["pairs"].get((t["id"], anchor["id"]))
            sign = -1
        lags = {str(k): round(sign * v, 3) for k, v in ((pair or {}).get("lags") or {}).items()}
        out[t["id"]] = {"base": base, "lags": lags}
    return out


def _lang_order(code: str) -> tuple:
    pref = ["spa", "spa-lat", "eng"]
    return (pref.index(code) if code in pref else len(pref), code == "und", code)


def _hms(s: float) -> str:
    s = int(round(s or 0))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"
