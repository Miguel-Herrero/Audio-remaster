"""Corrección por tramos: una pista cuyo desfase cambia a lo largo de la película.

Caso real (Sherlock Holmes y el arma secreta): el castellano de un DVD contra
el mismo doblaje del Blu-ray. El desfase deriva despacio (±0,02 %, rollos
transferidos cada uno a su velocidad) y da saltos donde al DVD le falta un
trozo (cambios de rollo). Un `--sync` constante no lo arregla.

1. `measure`: el desfase cada pocos segundos contra una pista del mismo
   doblaje que ya está sincronizada con el vídeo (GCC-PHAT sobre audio a
   8 kHz, precisión de décimas de ms).
2. `fit`: tramos rectos (desfase = a + b·t) separados por saltos; los puntos
   sueltos que no encajan (títulos, música repetida) se descartan.
3. `render`: la pista entera, tramo a tramo, remuestreada por el factor de
   su tramo (1 + b, cambios de tono inaudibles: 0,02 % = 0,003 semitonos) y
   con silencio donde falta material o recortada donde sobra. Sale en FLAC:
   el audio decodificado tal cual, sin otra pérdida.

El mapa (`segments`) vale para cualquier pista derivada de la misma fuente,
p. ej. las voces separadas con MVSep (`apply_map`).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np

from . import ff

SR = 8000            # para medir
WIN = 20.0           # s de cada ventana de medida
SEARCH = 8.0         # ± s alrededor de lo esperado
Q_MIN = 10.0         # pico / mediana de la correlación: por debajo, medida dudosa
STEP_TOL = 0.025     # s: más que esto entre puntos seguidos (quitada la deriva) = salto
FIT_TOL = 0.015      # s: residuo máximo de un punto dentro de su tramo
MIN_POINTS = 2       # puntos para que un tramo cuente
RESIDUAL_OK = 0.020  # s: tras corregir, cada medida tiene que caer aquí


def step_for(duration: float) -> float:
    """Cada cuánto medir: 30 s en una película, más denso en archivos cortos."""
    return float(min(30.0, max(4.0, duration / 60)))


# --------------------------------------------------------------- lectura

def probe_audio(path: str, index: int) -> tuple[int, int]:
    r = subprocess.run([ff.FFPROBE, "-v", "error", "-select_streams", f"a:{index}", "-show_entries",
                        "stream=sample_rate,channels", "-of", "json", path], capture_output=True, text=True)
    s = (json.loads(r.stdout or "{}").get("streams") or [{}])[0]
    if not s.get("sample_rate"):
        raise SystemExit(f"No encuentro la pista de audio {index} en {Path(path).name}.")
    return int(s["sample_rate"]), int(s.get("channels") or 2)


def decode_mono(path: str, index: int, sr: int = SR) -> np.ndarray:
    """La pista entera, mezclada a mono y a `sr` Hz, en float32."""
    cmd = [ff.FFMPEG, "-v", "error", "-nostdin", "-i", path, "-map", f"0:a:{index}", "-vn", "-sn", "-dn",
           "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"]
    r = subprocess.run(cmd, capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"No pude leer el audio de {Path(path).name}: {r.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(r.stdout, dtype=np.float32)


# --------------------------------------------------------------- medida

def _gcc(x: np.ndarray, y: np.ndarray) -> tuple[int, float]:
    """Posición de x dentro de y (muestras) y la nitidez del pico."""
    n = 1 << int(np.ceil(np.log2(len(x) + len(y))))
    X = np.fft.rfft(x - x.mean(), n)
    Y = np.fft.rfft(y - y.mean(), n)
    R = Y * np.conj(X)
    c = np.fft.irfft(R / (np.abs(R) + 1e-9), n)[: len(y) - len(x) + 1]
    k = int(np.argmax(c))
    return k, float(c[k] / (np.median(np.abs(c)) + 1e-12))


def lag_at(src: np.ndarray, ref: np.ndarray, t: float, guess: float, *, win: float = WIN,
           search: float = SEARCH, sr: int = SR) -> tuple[float | None, float]:
    """Desfase (s) del contenido de `src` en t: aparece en `ref` en t + desfase."""
    x = src[int(t * sr): int((t + win) * sr)]
    if len(x) < win * sr * 0.9 or np.abs(x).max(initial=0) < 1e-5:
        return None, 0.0
    s0 = int((t + guess - search) * sr)
    y = ref[max(s0, 0): max(int((t + guess + search + win) * sr), 0)]
    if len(y) <= len(x):
        return None, 0.0
    k, q = _gcc(x, y)
    return (max(s0, 0) + k) / sr - t, q


def measure(src: np.ndarray, ref: np.ndarray, guess: float, *, step: float | None = None,
            sr: int = SR) -> list[dict]:
    """El desfase a lo largo de la pista. Sigue la deriva: cada medida buena
    centra la búsqueda de la siguiente."""
    dur = len(src) / sr
    step = step or step_for(dur)
    pts = []
    t = min(step, max(dur - WIN, 0) / 2)
    g = guess
    while t + WIN <= dur:
        lag, q = lag_at(src, ref, t, g, sr=sr)
        if lag is not None:
            pts.append({"t": round(t, 3), "lag": round(lag, 4), "q": round(q, 1)})
            if q >= Q_MIN:
                g = lag
        t += step
    return pts


# --------------------------------------------------------------- tramos

def _tc(p: dict) -> float:
    """La medida de una ventana vale para su centro (con deriva, el inicio sesgaría a)."""
    return p["t"] + WIN / 2


def _linfit(pts: list[dict]) -> tuple[float, float]:
    """(a, b) con desfase = a + b·t."""
    t = np.array([_tc(p) for p in pts])
    y = np.array([p["lag"] for p in pts])
    if len(pts) < 2 or np.ptp(t) < 1:
        return float(np.median(y)), 0.0
    b, a = np.polyfit(t, y, 1)
    return float(a), float(b)


def _split(pts: list[dict]) -> list[list[dict]]:
    """Grupos de puntos seguidos sin saltos entre ellos."""
    groups: list[list[dict]] = []
    for p in pts:
        if groups:
            g = groups[-1]
            if len(g) >= 3:
                a, b = _linfit(g[-6:])
                pred = a + b * _tc(p)
            else:
                pred = g[-1]["lag"]
            if abs(p["lag"] - pred) <= STEP_TOL:
                g.append(p)
                continue
        groups.append([p])
    return groups


def fit(points: list[dict]) -> list[dict]:
    """Tramos rectos separados por saltos.

    Devuelve [{start, end, a, b, n}] en tiempo de la pista original, con
    `start` del primero = 0 y `end` del último = None (hasta el final). En
    cada tramo, el contenido de t aparece en el vídeo en t + a + b·t.
    """
    good = [p for p in points if p["q"] >= Q_MIN]
    groups = _split(good)
    # fuera los grupos de un solo punto (medidas sueltas que no encajan) y se vuelve a unir
    for _ in range(3):
        kept = [p for g in groups if len(g) >= MIN_POINTS for p in g]
        groups = _split(kept)
        if all(len(g) >= MIN_POINTS for g in groups):
            break
    groups = [g for g in groups if len(g) >= MIN_POINTS]
    if not groups:
        return []
    segs = []
    for g in groups:
        a, b = _linfit(g)
        g2 = [p for p in g if abs(p["lag"] - (a + b * _tc(p))) <= FIT_TOL] or g
        a, b = _linfit(g2)
        segs.append({"first": g2[0]["t"], "last": g2[-1]["t"], "a": a, "b": b, "n": len(g2)})
    return segs


def _quiet_point(src: np.ndarray, t0: float, t1: float, sr: int = SR) -> float:
    """El instante más silencioso (bloques de 20 ms) entre t0 y t1."""
    i0, i1 = int(max(t0, 0) * sr), int(t1 * sr)
    blk = int(0.02 * sr)
    x = src[i0:i1]
    n = len(x) // blk
    if n < 1:
        return (t0 + t1) / 2
    e = (x[: n * blk].reshape(n, blk) ** 2).mean(axis=1)
    return (i0 + int(np.argmin(e)) * blk + blk / 2) / sr


def locate_cuts(src: np.ndarray, ref: np.ndarray, segs: list[dict], sr: int = SR) -> list[dict]:
    """Dónde empieza cada tramo: barrido fino entre el último punto de uno y el
    primero del siguiente, y luego el instante más callado cerca."""
    if not segs:
        return []
    out = [dict(segs[0], start=0.0)]
    for prev, nxt in zip(segs, segs[1:]):
        lo, hi = prev["last"], nxt["first"] + WIN
        w, hop = 3.0, 0.5
        labels = []
        t = lo
        while t + w <= hi:
            mid = t + w / 2
            pa, pb = prev["a"] + prev["b"] * mid, nxt["a"] + nxt["b"] * mid
            g = (pa + pb) / 2
            lag, q = lag_at(src, ref, t, g, win=w, search=abs(pa - pb) / 2 + 0.5, sr=sr)
            if lag is not None and q >= Q_MIN * 0.8:
                labels.append((mid, 0 if abs(lag - pa) < abs(lag - pb) else 1))
            t += hop
        # corte = el que menos medidas contradice
        cands = np.arange(lo, hi, 0.25)
        if labels:
            errs = [sum((m >= c) != bool(lab) for m, lab in labels) for c in cands]
            c = float(cands[int(np.argmin(errs))])
        else:
            c = (prev["last"] + WIN + nxt["first"]) / 2
        c = _quiet_point(src, c - 0.5, c + 0.5, sr)
        out.append(dict(nxt, start=round(c, 3)))
    for s, n in zip(out, out[1:] + [None]):
        s["end"] = n["start"] if n else None
    return out


def residuals(points: list[dict], segs: list[dict]) -> dict:
    """Cuánto se separan las medidas de los tramos: lo que quedará desfasado."""
    errs = []
    for p in points:
        if p["q"] < Q_MIN:
            continue
        # una ventana que pisa un corte puede medir cualquiera de los dos tramos
        errs.append(min(abs(p["lag"] - (s["a"] + s["b"] * _tc(p)))
                        for s in (seg_at(segs, p["t"]), seg_at(segs, p["t"] + WIN))))
    if not errs:
        return {"n": 0, "max_ms": None, "p95_ms": None, "misfit": []}
    e = np.array(errs)
    good = [p for p in points if p["q"] >= Q_MIN]
    return {"n": len(e), "max_ms": round(float(e.max()) * 1000, 1),
            "p95_ms": round(float(np.percentile(e, 95)) * 1000, 1),
            # dónde no encaja (p. ej. títulos de crédito montados de otra forma)
            "misfit": [p["t"] for p, x in zip(good, e) if x > RESIDUAL_OK]}


def seg_at(segs: list[dict], t: float) -> dict:
    for s in segs:
        if s["end"] is None or t < s["end"]:
            return s
    return segs[-1]


def describe(segs: list[dict]) -> list[str]:
    """Una línea por tramo/salto, para el registro y el panel."""
    lines = []
    for i, s in enumerate(segs):
        a0 = s["a"] + s["b"] * s["start"]
        end = s["end"]
        a1 = s["a"] + s["b"] * end if end is not None else None
        span = f"{_hms(s['start'])}–{_hms(end) if end is not None else 'final'}"
        drift = f", deriva {s['b'] * 100:+.3f} %" if abs(s["b"]) > 5e-6 else ""
        lines.append(f"tramo {i + 1} ({span}): {a0 * 1000:+.0f} ms"
                     + (f" → {a1 * 1000:+.0f} ms" if a1 is not None and abs(a1 - a0) > 0.002 else "") + drift)
        if i + 1 < len(segs):
            n = segs[i + 1]
            jump = (n["a"] + n["b"] * n["start"]) - (s["a"] + s["b"] * n["start"])
            lines.append(f"  salto en {_hms(n['start'])}: {jump * 1000:+.0f} ms "
                         + ("(falta material: silencio)" if jump > 0 else "(sobra material: se recorta)"))
    return lines


def _hms(s: float) -> str:
    s = int(round(s))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def build_map(src_path: str, src_index: int, ref_path: str, ref_index: int, guess_s: float,
              ref: np.ndarray | None = None) -> dict:
    """Medir y ajustar. Devuelve el mapa listo para `render` (y para guardar)."""
    ff.log("Por tramos: leyendo la pista a corregir")
    src = decode_mono(src_path, src_index)
    if ref is None:
        ff.log("Por tramos: leyendo la de referencia")
        ref = decode_mono(ref_path, ref_index)
    ff.log("Por tramos: midiendo el desfase a lo largo de la película")
    pts = measure(src, ref, guess_s)
    segs = fit(pts)
    if not segs:
        raise SystemExit("Por tramos: no encuentro el mismo audio en la referencia; no se puede corregir así.")
    segs = locate_cuts(src, ref, segs)
    return {"segments": [{k: s[k] for k in ("start", "end", "a", "b", "n")} for s in segs],
            "points": pts, "measured": len(pts), "good": sum(p["q"] >= Q_MIN for p in pts),
            "residual": residuals(pts, segs),
            "src": {"path": src_path, "index": src_index}, "ref": {"path": ref_path, "index": ref_index}}


def correct(src_path: str, src_index: int, ref_path: str, ref_index: int, guess_s: float, out: Path) -> dict:
    """Todo: medir, ajustar, escribir el FLAC corregido y volver a medirlo."""
    ff.log("Por tramos: leyendo la de referencia")
    ref = decode_mono(ref_path, ref_index)
    m = build_map(src_path, src_index, ref_path, ref_index, guess_s, ref=ref)
    for line in describe(m["segments"]):
        ff.log("  " + line)
    if m["residual"]["misfit"]:
        ff.log("  no encaja en: " + ", ".join(_hms(t) for t in m["residual"]["misfit"]))
    ff.log("Por tramos: escribiendo la pista corregida")
    m["render"] = render(src_path, src_index, m["segments"], out)
    ff.log("Por tramos: comprobando la pista corregida")
    m["check"] = check_render(out, ref_path, ref_index, ref=ref)
    c = m["check"]
    ff.log(f"  {c['within']}/{c['n']} medidas a menos de {RESIDUAL_OK * 1000:.0f} ms (p95 {c['p95_ms']} ms)")
    return m


# --------------------------------------------------------------- render

class _Reader:
    """PCM entrelazado de un pipe de ffmpeg, leído en orden (con saltos hacia delante)."""

    def __init__(self, proc: subprocess.Popen, channels: int):
        self.p, self.ch, self.pos = proc, channels, 0
        self.fr = 4 * channels

    def read(self, n: int) -> np.ndarray:
        data = self.p.stdout.read(n * self.fr) if n > 0 else b""  # type: ignore[union-attr]
        x = np.frombuffer(data[: len(data) // self.fr * self.fr], dtype=np.float32).reshape(-1, self.ch)
        self.pos += len(x)
        return x

    def skip(self, n: int) -> None:
        while n > 0:
            k = len(self.read(min(n, 1 << 18)))
            if k == 0:
                return
            n -= k


def render(src_path: str, src_index: int, segs: list[dict], out: Path, *, out_sr: int | None = None) -> dict:
    """Escribe la pista corregida en FLAC de 24 bits, ya en el tiempo del vídeo.

    El tramo k cubre [start, end) de la original y empieza en el vídeo en
    start + a + b·start; dentro, cada segundo dura (1 + b). Entre tramos: silencio
    si queda hueco, recorte si se pisan. Al principio, silencio (o recorte) por
    el desfase inicial, como haría `--sync`.
    """
    import soundfile as sf
    import soxr

    sr, ch = probe_audio(src_path, src_index)
    osr = out_sr or sr
    cmd = [ff.FFMPEG, "-v", "error", "-nostdin", "-i", src_path, "-map", f"0:a:{src_index}", "-vn", "-sn", "-dn",
           "-f", "f32le", "-acodec", "pcm_f32le", "-"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    rd = _Reader(proc, ch)
    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0          # muestras escritas (a osr)
    pad_total = cut_total = 0.0
    chunk = 1 << 16
    try:
        with sf.SoundFile(str(out), "w", samplerate=osr, channels=ch, format="FLAC", subtype="PCM_24") as w:
            for k, s in enumerate(segs):
                start, end, a, b = s["start"], s["end"], s["a"], s["b"]
                at = start + a + b * start          # dónde empieza en el vídeo (s)
                at_n = int(round(at * osr))
                src_pos = int(round(start * sr))
                if rd.pos < src_pos:
                    rd.skip(src_pos - rd.pos)
                if at_n > written:
                    gap = at_n - written
                    w.write(np.zeros((gap, ch), np.float32))
                    written += gap
                    if k:
                        pad_total += gap / osr
                elif at_n < written:
                    over = (written - at_n) / osr / (1 + b)   # s de original que ya no caben
                    rd.skip(int(round(over * sr)))
                    if k:
                        cut_total += over
                ratio = (1 + b) * osr / sr          # muestras de salida por muestra de entrada
                rs = soxr.ResampleStream(sr, sr * ratio, ch, dtype="float32", quality="VHQ") \
                    if abs(ratio - 1) > 1e-9 else None
                left = None if end is None else int(round(end * sr)) - rd.pos
                while left is None or left > 0:
                    x = rd.read(chunk if left is None else min(chunk, left))
                    last = len(x) == 0 or (left is not None and left - len(x) <= 0)
                    if left is not None:
                        left -= len(x)
                    y = rs.resample_chunk(x, last=last) if rs else x
                    if len(y):
                        w.write(np.clip(y, -1.0, 1.0))
                        written += len(y)
                    if len(x) == 0 or last:
                        break
                ff.log(f"  tramo {k + 1}/{len(segs)} escrito ({written / osr / 60:.1f} min)")
    finally:
        proc.stdout.close()  # type: ignore[union-attr]
        err = proc.stderr.read().decode(errors="replace") if proc.stderr else ""
        rc = proc.wait()
    if rc != 0:
        raise SystemExit(f"ffmpeg falló leyendo {Path(src_path).name}: {err[-300:]}")
    return {"out": str(out), "seconds": round(written / osr, 3), "sample_rate": osr, "channels": ch,
            "silence_s": round(pad_total, 3), "cut_s": round(cut_total, 3)}


def check_render(rendered: Path, ref_path: str, ref_index: int, ref: np.ndarray | None = None) -> dict:
    """Mide lo escrito contra la referencia: tiene que dar ~0 en toda la película."""
    got = decode_mono(str(rendered), 0)
    ref = ref if ref is not None else decode_mono(ref_path, ref_index)
    pts = [p for p in measure(got, ref, 0.0) if p["q"] >= Q_MIN]
    if not pts:
        return {"n": 0, "ok": False, "max_ms": None, "p95_ms": None, "within": 0}
    e = np.abs([p["lag"] for p in pts])
    within = int((e <= RESIDUAL_OK).sum())
    return {"n": len(pts), "within": within, "max_ms": round(float(e.max()) * 1000, 1),
            "p95_ms": round(float(np.percentile(e, 95)) * 1000, 1),
            "ok": within >= 0.9 * len(pts)}


def apply_map(m: dict, inp: str, out: Path, index: int = 0) -> dict:
    """El mismo mapa sobre otra pista de la misma fuente (p. ej. voces separadas)."""
    segs = [dict(s) for s in m["segments"]]
    return render(inp, index, segs, out)
