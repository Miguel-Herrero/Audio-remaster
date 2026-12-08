"""Montar la versión definitiva (remaster/compare/mux.py), con archivos de verdad.

Las dos «versiones» de test_compare_e2e: el mejor vídeo es v1 y el castellano
en FLAC de v2 va 300 ms tarde. Montar v1 + ese FLAC tiene que dejarlo en su
sitio (la comprobación final da ~0 ms), y sin corregir el desfase la
comprobación tiene que verlo.
"""

from __future__ import annotations

import json
import shutil
import subprocess

import pytest

from tests.test_compare_e2e import SR, _make, _program, _wav

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("ffmpeg", "ffprobe", "mkvmerge")), reason="sin ffmpeg o mkvmerge")


@pytest.fixture(scope="module")
def report(tmp_path_factory):
    from remaster.compare.analyze import run

    tmp = tmp_path_factory.mktemp("mux")
    a, b = _make(tmp)
    # un subtítulo en v2 para montarlo también
    srt = tmp / "s.srt"
    srt.write_text("1\n00:00:10,000 --> 00:00:12,000\nHola\n")
    b_sub = tmp / "Peli.B.sub.mkv"
    subprocess.run(["mkvmerge", "-q", "-o", str(b_sub), str(b), "--language", "0:spa", str(srt)], check=True)
    res = run([str(a), str(b_sub)], name="Peli", out=tmp / "informes", points=6, crops_n=1)
    from pathlib import Path
    return Path(res["dir"])


def _data(d):
    return json.loads((d / "data.json").read_text())


def test_options_propose_the_best_tracks_with_their_shift(report):
    from remaster.compare.mux import options

    o = options(_data(report))
    assert o["video"] == "v1"
    rec = [t["id"] for t in o["audio"] if t["recommended"]]
    assert rec[0] == "v2.a0"  # el FLAC castellano
    flac = next(t for t in o["audio"] if t["id"] == "v2.a0")
    assert flac["sync"]["v1"]["ms"] == pytest.approx(-300, abs=25)
    assert flac["sync"]["v2"]["ms"] == 0
    sub = o["subtitles"][0]
    assert sub["src"] == "v2" and sub["recommended"]
    # el subtítulo de v2 se mueve con su archivo: el vídeo es el mismo, así que 0 ms
    assert sub["sync"]["v1"]["ms"] == pytest.approx(0, abs=50)


def _plan(o, ms):
    flac = next(t for t in o["audio"] if t["id"] == "v2.a0")
    eng = next(t for t in o["audio"] if t["id"] == "v1.a1")
    sub = o["subtitles"][0]
    return {"video": "v1", "title": "Peli", "tracks": [
        {**{k: flac[k] for k in ("id", "src", "type", "index", "lang", "name")}, "default": True, "sync_ms": ms},
        {**{k: eng[k] for k in ("id", "src", "type", "index", "lang", "name")}, "default": False, "sync_ms": 0},
        {**{k: sub[k] for k in ("id", "src", "type", "index", "lang", "name")}, "default": False,
         "forced": False, "sync_ms": sub["sync"]["v1"]["ms"]},
    ]}


def _mux(report, plan, name):
    from remaster.compare.mux import PLAN_FILE, mux

    plan["out"] = str(report / name)
    (report / PLAN_FILE).write_text(json.dumps(plan))
    return mux(report, overwrite=True)


def test_mux_applies_the_shift_and_the_check_confirms_it(report):
    from remaster.compare.mux import options

    o = options(_data(report))
    ms = next(t for t in o["audio"] if t["id"] == "v2.a0")["sync"]["v1"]["ms"]
    res = _mux(report, _plan(o, ms), "Peli.mkv")
    info = json.loads(subprocess.run(["mkvmerge", "-J", res["out"]], capture_output=True, text=True).stdout)
    kinds = [(t["type"], t["properties"].get("language_ietf") or t["properties"].get("language")) for t in info["tracks"]]
    assert kinds == [("video", "und"), ("audio", "es"), ("audio", "en"), ("subtitles", "es")]
    assert info["tracks"][1]["properties"]["default_track"] is True
    assert info["tracks"][1]["codec"] == "FLAC"
    c = res["checks"]["v2.a0"]
    assert c["applied_ok"] is True, "la pista montada es su original desplazado lo planeado"
    assert c["ok"] is True and abs(c["ms"]) <= 25 and c["ref"] == "v1.a0"
    assert "v1.a1" not in res["checks"]  # ya estaba en el archivo del vídeo
    assert (report / "mux-result.json").exists()


def test_the_check_catches_a_wrong_shift(report):
    from remaster.compare.mux import options

    res = _mux(report, _plan(options(_data(report)), 0), "Peli.mal.mkv")
    c = res["checks"]["v2.a0"]
    assert c["applied_ok"] is True  # se aplicó lo pedido (0 ms)...
    assert c["ok"] is False  # ...pero no cae encima del castellano del vídeo
    assert c["ms"] == pytest.approx(300, abs=25)
    assert "prueba con desfase -" in c["note"]


def test_validate_refuses_unmeasured_tracks_and_overwriting_originals(report):
    from remaster.compare.mux import validate

    data = _data(report)
    src = data["sources"][0]["path"]
    errs = validate({"video": "v1", "out": src, "tracks": [
        {"id": "v2.a0", "src": "v2", "type": "audio", "index": 0, "sync_ms": None}]}, data)
    assert any("originales" in e for e in errs)
    assert any("sin desfase" in e for e in errs)


def test_loose_audio_file_is_placed_by_its_sound(tmp_path):
    """Un castellano suelto (sin vídeo) 300 ms tarde junto a un vídeo que solo
    tiene inglés: no hay imagen ni pista del mismo idioma; se sitúa por la
    música y los efectos que comparte con el inglés.
    """
    import numpy as np

    from remaster.compare.analyze import run

    me = _program(11)  # música y efectos comunes
    eng = me + 0.6 * _program(12)
    spa = me + 0.6 * _program(13)
    late = np.concatenate([np.zeros((int(0.3 * SR), 2), np.float32), spa])[: len(spa)]
    _wav(tmp_path / "eng.wav", eng.astype(np.float32) * 0.6)
    _wav(tmp_path / "spa.wav", late.astype(np.float32) * 0.6)
    v = tmp_path / "Peli.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc2=size=320x180:rate=24000/1001:duration=150", "-i", tmp_path / "eng.wav",
                    "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "ac3",
                    "-metadata:s:a:0", "language=eng", str(v)], check=True)
    a = tmp_path / "Peli.castellano.ac3"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", tmp_path / "spa.wav", "-c:a", "ac3",
                    "-metadata:s:a:0", "language=spa", str(a)], check=True)
    res = run([str(v), str(a)], name="suelto", out=tmp_path / "informes")
    data = json.loads((tmp_path / "informes" / "suelto" / "data.json").read_text())
    t = next(t for t in data["audio"]["tracks"] if t["key"] == "v2")
    assert t["synced_by"] == "v1.a0"
    assert t["shifts"]["v1"]["ms"] == pytest.approx(-300, abs=25)
    assert t["shifts"]["v1"]["constant"] is True
    assert res["dir"]


def test_without_the_language_in_the_video_the_check_does_not_guess(report):
    """Contra otro idioma no se juzga: solo se confirma que se aplicó lo previsto."""
    from remaster.compare.mux import options

    o = options(_data(report))
    plan = _plan(o, next(t for t in o["audio"] if t["id"] == "v2.a0")["sync"]["v1"]["ms"])
    plan["tracks"][0]["lang"] = "cat"  # el vídeo no tiene catalán
    res = _mux(report, plan, "Peli.cat.mkv")
    c = res["checks"]["v2.a0"]
    assert c["applied_ok"] is True and c["ok"] is None and "escúchala" in c["note"]
