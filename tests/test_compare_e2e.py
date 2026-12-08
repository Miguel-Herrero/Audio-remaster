"""La comparativa entera con archivos de verdad, generados con ffmpeg.

Dos «versiones» con el mismo vídeo (la segunda desenfocada): la segunda lleva
el mismo castellano en FLAC pero 300 ms tarde, y la primera además un inglés. Tiene que salir
que los dos castellanos son la misma mezcla, que el FLAC es mejor, y el
desfase para unirlo al otro vídeo con el signo correcto.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import numpy as np
import pytest

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
                                reason="sin ffmpeg")

SR = 48000
SECONDS = 150


def _program(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = SECONDS * SR
    env = np.repeat(rng.uniform(0.05, 1.0, n // 2400 + 1), 2400)[:n]
    tone = np.repeat(rng.uniform(200, 3000, n // 4800 + 1), 4800)[:n]
    phase = np.cumsum(2 * np.pi * tone / SR)
    x = env * (0.5 * np.sin(phase) + 0.15 * rng.standard_normal(n))
    return np.stack([x, np.roll(x, 7)], axis=1).astype(np.float32) * 0.5


def _wav(path, x):
    import soundfile as sf
    sf.write(str(path), x, SR, subtype="FLOAT")


def _make(tmp_path):
    spa, eng = _program(1), _program(2)
    late = np.concatenate([np.zeros((int(0.3 * SR), 2), np.float32), spa])[: len(spa)]
    _wav(tmp_path / "spa.wav", spa)
    _wav(tmp_path / "eng.wav", eng)
    _wav(tmp_path / "spa_late.wav", late)
    video = ["-f", "lavfi", "-i", f"testsrc2=size=320x180:rate=24000/1001:duration={SECONDS}"]
    a = tmp_path / "Peli.A.mkv"
    b = tmp_path / "Peli.B.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *video, "-i", tmp_path / "spa.wav", "-i", tmp_path / "eng.wav",
                    "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "ac3", "-b:a", "192k", "-metadata:s:a:0", "language=spa",
                    "-metadata:s:a:1", "language=eng", str(a)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", *video, "-i", tmp_path / "spa_late.wav",
                    "-map", "0:v", "-map", "1:a", "-vf", "boxblur=3", "-c:v", "libx264", "-preset", "ultrafast",
                    "-c:a", "flac", "-metadata:s:a:0", "language=spa", "-metadata:s:a:0", "title=Castellano",
                    str(b)], check=True)
    return a, b


def test_compare_two_versions_end_to_end(tmp_path):
    from remaster.compare.analyze import run

    a, b = _make(tmp_path)
    res = run([str(a), str(b)], name="Peli (2000)", out=tmp_path / "informes", points=6, crops_n=1)
    data = json.loads((tmp_path / "informes" / "peli-2000" / "data.json").read_text())
    tracks = {t["id"]: t for t in data["audio"]["tracks"]}
    groups = {g["lang"]: g for g in data["audio"]["groups"]}

    assert set(groups) == {"spa", "eng"}
    spa = groups["spa"]
    assert spa["mixes"] == [["v2.a0", "v1.a0"]], "mismo audio en dos códecs = misma mezcla"
    assert spa["best"] == "v2.a0", "el FLAC gana al AC-3 de la misma mezcla"
    assert tracks["v2.a0"]["lossless"] and not tracks["v1.a0"]["lossless"]
    assert tracks["v1.a0"]["m"]["cutoff_hz"], "el AC-3 de 192k tiene el corte de un códec con pérdida"

    # v2 está desenfocado: el mejor vídeo es v1, y el mejor castellano está en v2
    assert data["plan"]["video"] == "v1"
    remux = spa["remux"]
    assert remux["constant"] is True
    assert remux["ms"] == pytest.approx(-300, abs=25)  # el audio de v2 va 300 ms tarde: adelantarlo
    assert data["plan"]["needs_remux"] is True

    # informe y clips para escuchar
    html = (tmp_path / "informes" / "peli-2000" / "index.html").read_text()
    assert "Audio por idioma" in html
    assert any((tmp_path / "informes" / "peli-2000" / "audio").glob("v2.a0_*.m4a"))
    assert res["report"].endswith("index.html")

    # repetir no vuelve a leer nada: todo sale de .work
    again = run([str(a), str(b)], name="Peli (2000)", out=tmp_path / "informes", points=6, crops_n=1)
    assert again["dir"] == res["dir"]


def test_audio_only_files_are_compared(tmp_path):
    from remaster.compare.analyze import run

    spa = _program(3)
    _wav(tmp_path / "s.wav", spa)
    for name, codec in (("doblaje.flac", "flac"), ("doblaje.ac3", "ac3")):
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp_path / "s.wav", "-c:a", codec,
                        "-metadata:s:a:0", "language=spa", str(tmp_path / name)], check=True)
    run([str(tmp_path / "doblaje.flac"), str(tmp_path / "doblaje.ac3")], name="solo audio",
        out=tmp_path / "informes")
    data = json.loads((tmp_path / "informes" / "solo-audio" / "data.json").read_text())
    assert data["images"]["full"] == {}
    g = data["audio"]["groups"][0]
    assert len(g["mixes"]) == 1 and g["best"] == "v1.a0"


def test_on_equal_quality_the_track_in_the_best_video_file_wins(tmp_path):
    """Caso real (Love Actually): el mismo DTS italiano en dos archivos. Elegir el
    del archivo que ya tiene el mejor vídeo ahorra un remux.
    """
    from remaster.compare.analyze import run

    a, b = _make(tmp_path)  # v1 = mejor vídeo; los dos castellanos son la misma mezcla
    # mismo códec en los dos: se recodifica b con AC-3 como a
    b2 = tmp_path / "Peli.B2.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(b), "-map", "0", "-c:v", "copy", "-c:a", "ac3",
                    "-b:a", "192k", str(b2)], check=True)
    run([str(a), str(b2)], name="empate", out=tmp_path / "informes", points=6, crops_n=1)
    data = json.loads((tmp_path / "informes" / "empate" / "data.json").read_text())
    spa = next(g for g in data["audio"]["groups"] if g["lang"] == "spa")
    assert data["plan"]["video"] == "v1"
    assert spa["best"] == "v1.a0"
