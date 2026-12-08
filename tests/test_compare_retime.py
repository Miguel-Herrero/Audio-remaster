"""Corrección por tramos (remaster/compare/retime.py), con archivos de verdad.

Como El arma secreta: el mismo castellano en dos versiones, pero en la segunda
el desfase deriva y le faltan trozos a los 50 s y a los 100 s. Un `--sync`
constante no lo arregla; por tramos tiene que quedar encima del original en
toda la película.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from tests.test_compare_e2e import SECONDS, SR, _program, _wav

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")), reason="sin ffmpeg o mkvmerge")

CUTS = (50.0, 100.0)  # s de la original donde empieza cada tramo nuevo
JUMPS = (0.3, 0.25)   # s que le faltan a la original ahí
SLOPES = (0.0005, -0.0003, 0.0002)


def lag_true(t):
    """Dónde cae en el vídeo el contenido de t de la versión deformada: t + lag."""
    t = np.asarray(t, float)
    lag = 0.30 + SLOPES[0] * np.minimum(t, CUTS[0])
    lag = lag + (t >= CUTS[0]) * (JUMPS[0] + SLOPES[1] * (np.minimum(t, CUTS[1]) - CUTS[0]))
    return lag + (t >= CUTS[1]) * (JUMPS[1] + SLOPES[2] * (t - CUTS[1]))


def _warp(x):
    t = np.arange(len(x)) / SR
    pos = (t + lag_true(t)) * SR
    return np.stack([np.interp(pos, np.arange(len(x)), x[:, c], left=0, right=0) for c in range(x.shape[1])],
                    axis=1).astype(np.float32)


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("retime")
    spa = _program(21)
    _wav(tmp / "spa.wav", spa)
    _wav(tmp / "spa_warp.wav", _warp(spa))
    video = ["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24000/1001:duration={SECONDS}"]
    a, b = tmp / "Peli.A.mkv", tmp / "Peli.B.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *video, "-i", tmp / "spa.wav", "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3", "-b:a", "192k",
                    "-metadata:s:a:0", "language=spa", str(a)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", *video, "-i", tmp / "spa_warp.wav", "-map", "0:v", "-map", "1:a",
                    "-vf", "boxblur=3", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "flac",
                    "-metadata:s:a:0", "language=spa", str(b)], check=True)
    return tmp, a, b


def test_fit_finds_the_drift_and_the_jump(files):
    from remaster.compare import retime as R

    _, a, b = files
    src, ref = R.decode_mono(str(b), 0), R.decode_mono(str(a), 0)
    pts = R.measure(src, ref, 0.3)
    segs = R.locate_cuts(src, ref, R.fit(pts))
    assert len(segs) == 3
    assert [s["start"] for s in segs[1:]] == [pytest.approx(c, abs=1.0) for c in CUTS]
    # la señal sintética mide con ±6 ms de ruido: en tramos de 50 s la pendiente sale aproximada
    for s, b in zip(segs, SLOPES):
        assert s["b"] == pytest.approx(b, abs=0.0003)
    for s in segs:
        mid = (s["start"] + (s["end"] or SECONDS)) / 2
        assert s["a"] + s["b"] * mid == pytest.approx(float(lag_true(mid)), abs=0.01)
    assert R.residuals(pts, segs)["p95_ms"] < 10


def test_correct_writes_a_track_that_sits_on_the_reference(files, tmp_path):
    from remaster.compare import retime as R

    _, a, b = files
    m = R.correct(str(b), 0, str(a), 0, 0.3, tmp_path / "fixed.flac")
    assert m["check"]["ok"], m["check"]
    assert m["check"]["p95_ms"] < 15
    assert m["render"]["silence_s"] == pytest.approx(sum(JUMPS), abs=0.05)
    assert any("salto" in line and "silencio" in line for line in R.describe(m["segments"]))


def test_mux_by_segments_end_to_end(files):
    """Comparativa → el panel propone «por tramos» → montaje → comprobación."""
    from remaster.compare.analyze import run
    from remaster.compare.mux import PLAN_FILE, map_file, mux, options, validate

    tmp, a, b = files
    d = Path(run([str(a), str(b)], name="Tramos", out=tmp / "informes", points=6, crops_n=1)["dir"])
    data = json.loads((d / "data.json").read_text())
    o = options(data)
    assert o["video"] == "v1"
    t = next(x for x in o["audio"] if x["id"] == "v2.a0")
    s = t["sync"]["v1"]
    assert s["constant"] is False, "la deriva y el salto hacen que no sea constante"
    assert s["retime_ref"] == "v1.a0"
    assert t["retime_name"] == "Castellano · FLAC 2.0"

    plan = {"video": "v1", "title": "Tramos", "out": str(d / "Tramos.mkv"), "tracks": [
        {**{k: t[k] for k in ("id", "src", "type", "index", "lang")}, "name": t["retime_name"],
         "default": True, "sync_ms": s["ms"], "retime": True}]}
    assert validate(plan, data) == []
    (d / PLAN_FILE).write_text(json.dumps(plan))
    res = mux(d, overwrite=True)
    info = json.loads(subprocess.run(["mkvmerge", "-J", res["out"]], capture_output=True, text=True).stdout)
    assert [x["type"] for x in info["tracks"]] == ["video", "audio"]
    assert info["tracks"][1]["codec"] == "FLAC"
    assert res["retime"]["v2.a0"]["check"]["ok"]
    c = res["checks"]["v2.a0"]
    assert c["ok"] is True and abs(c["ms"]) <= 25 and "tramos" in c["note"]
    assert not list((d / ".work").glob("tramos-*.flac")), "el FLAC intermedio se borra"

    # el mapa sirve para otra pista de la misma fuente (p. ej. sus voces separadas)
    assert map_file(d, "v2.a0").exists()
    out = tmp / "voces.flac"
    r = subprocess.run([sys.executable, "-m", "remaster.cli", "compare", "retime",
                        str(d), "v2.a0", str(b), str(out)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    from remaster.compare import retime as R
    chk = R.check_render(out, str(a), 0)
    assert chk["ok"], chk


def test_validate_refuses_retime_without_a_reference(files):
    from remaster.compare.mux import validate

    tmp, a, b = files
    data = json.loads(next((tmp / "informes").glob("*/data.json")).read_text()) \
        if (tmp / "informes").exists() else None
    if data is None:
        pytest.skip("necesita la comparativa del test anterior")
    # hacia su propio archivo no hay nada que corregir
    errs = validate({"video": "v2", "out": str(tmp / "x.mkv"), "tracks": [
        {"id": "v2.a0", "src": "v2", "type": "audio", "index": 0, "sync_ms": 0, "retime": True}]}, data)
    assert any("por tramos" in e for e in errs)
