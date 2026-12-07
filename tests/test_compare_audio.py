"""Medidas de audio de la comparativa (remaster/compare/audio.py), con señales
sintéticas cuyo resultado se sabe de antemano.

Lo que se protege: que el loudness sea BS.1770 de verdad (si no, comparar
LUFS entre versiones no vale nada), que el corte de un códec con pérdida se
detecte, que un 5.1 subido desde estéreo se delate, y que el desfase para
unir un audio a otro vídeo salga con el signo correcto — un signo al revés
es un remux desincronizado que nadie nota hasta verlo.
"""

from __future__ import annotations

import numpy as np
import pytest

from remaster.compare import audio as A

SR = 48000


def _sine(freq=997.0, seconds=5.0, amp=1.0, sr=SR):
    t = np.arange(int(seconds * sr)) / sr
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float64)


def _noise(seconds, seed=0, sr=SR):
    return np.random.default_rng(seed).standard_normal(int(seconds * sr)) * 0.1


def _modulated(seconds, seed=0, sr=SR):
    """Ruido con envolvente irregular: tiene «forma» que se puede emparejar."""
    rng = np.random.default_rng(seed)
    n = int(seconds * sr)
    env = np.repeat(rng.uniform(0.05, 1.0, n // 2400 + 1), 2400)[:n]
    tone = np.repeat(rng.uniform(200, 3000, n // 4800 + 1), 4800)[:n]
    phase = np.cumsum(2 * np.pi * tone / sr)
    return (env * (0.6 * np.sin(phase) + 0.2 * rng.standard_normal(n))).astype(np.float64)


# --------------------------------------------------------------- loudness

def test_full_scale_sine_on_one_channel_is_minus_3_lufs():
    """La referencia de BS.1770: seno de 997 Hz a fondo de escala en un canal = -3,01 LUFS."""
    x = _sine()[:, None]
    p = A.block_powers(x, SR, ["FC"], 0.4, 0.1)
    assert A.integrated_lufs(p) == pytest.approx(-3.01, abs=0.1)


def test_lfe_does_not_count_and_surrounds_weigh_more():
    x = _sine(amp=0.5)
    silent = np.zeros_like(x)
    front = np.stack([x, silent, silent, x * 4, silent, silent], axis=1)  # FL + LFE fuerte
    surround = np.stack([silent, silent, silent, silent, x, silent], axis=1)  # solo BL
    names = A.channel_names("5.1", 6)
    l_front = A.integrated_lufs(A.block_powers(front, SR, names, 0.4, 0.1))
    l_surr = A.integrated_lufs(A.block_powers(surround, SR, names, 0.4, 0.1))
    assert l_surr - l_front == pytest.approx(1.5, abs=0.1)  # 10·log10(1,41)


def test_matches_pyloudnorm_on_program_material():
    pyln = pytest.importorskip("pyloudnorm")
    x = np.stack([_modulated(20, 1), _modulated(20, 2)], axis=1) * 0.5
    ours = A.integrated_lufs(A.block_powers(x, SR, ["FL", "FR"], 0.4, 0.1))
    theirs = pyln.Meter(SR).integrated_loudness(x)
    assert ours == pytest.approx(theirs, abs=0.3)


def test_silence_has_no_loudness():
    x = np.zeros((SR * 3, 2))
    assert A.integrated_lufs(A.block_powers(x, SR, ["FL", "FR"], 0.4, 0.1)) is None


# --------------------------------------------------------------- ancho de banda

def _brickwall(x, cutoff, sr=SR):
    spec = np.fft.rfft(x)
    spec[np.fft.rfftfreq(len(x), 1 / sr) > cutoff] = 0
    return np.fft.irfft(spec, len(x))


def test_lossy_brickwall_is_detected():
    x = _brickwall(_noise(10), 16000) + 1e-7 * np.random.default_rng(1).standard_normal(SR * 10)
    natural, cutoff = A.bandwidth(*A.psd(x, SR))
    assert cutoff == pytest.approx(16000, abs=400)
    assert natural == pytest.approx(16000, abs=600)


def test_full_band_noise_has_no_cutoff():
    natural, cutoff = A.bandwidth(*A.psd(_noise(10), SR))
    assert cutoff is None
    assert natural > 22000


def test_natural_rolloff_of_an_old_recording():
    """Un doblaje antiguo cae poco a poco: llega hasta donde cae 60 dB, sin «corte brusco»."""
    x = _noise(10)
    spec = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    spec *= np.where(f < 3000, 1.0, (3000 / np.maximum(f, 1)) ** 4)  # -24 dB/octava desde 3 kHz
    natural, cutoff = A.bandwidth(*A.psd(np.fft.irfft(spec, len(x)), SR))
    assert 8000 < natural < 18000
    assert cutoff is None


# --------------------------------------------------------------- canales

def _finish(x, layout):
    acc = A.Acc()
    A.analyze_excerpt(acc, x.astype(np.float32), SR, A.channel_names(layout, x.shape[1]))
    return A.finish(acc)


def test_upmixed_51_is_flagged():
    l, r = _modulated(8, 1) * 0.5, _modulated(8, 2) * 0.5
    c = (l + r) / 2
    x = np.stack([l, r, c, np.zeros_like(l), l * 0.7, r * 0.7], axis=1)
    m = _finish(x, "5.1")
    assert any("sintético" in f for f in m["flags"])
    assert m["effective_channels"] == 2


def test_silent_surrounds_are_flagged():
    l, r = _modulated(8, 1) * 0.5, _modulated(8, 2) * 0.5
    z = np.zeros_like(l)
    m = _finish(np.stack([l, r, (l + r) / 2, z, z, z], axis=1), "5.1")
    assert any("mudos" in f for f in m["flags"])


def test_real_51_is_not_flagged():
    chans = [_modulated(8, i) * 0.4 for i in range(6)]
    m = _finish(np.stack(chans, axis=1), "5.1")
    assert m["flags"] == []
    assert m["effective_channels"] == 5


def test_dual_mono_is_noted_but_not_a_defect():
    x = _modulated(8, 3) * 0.5
    m = _finish(np.stack([x, x], axis=1), "stereo")
    assert m["dual_mono"] is True
    assert m["flags"] == []


def test_clipping_is_counted_only_in_runs():
    x = _sine(amp=1.4).clip(-1, 1)[:, None]
    assert A.clipped_samples(x) > 0
    single = np.zeros((1000, 1))
    single[500] = 1.0  # una muestra sola en el máximo no es recorte
    assert A.clipped_samples(single) == 0


# --------------------------------------------------------------- parecido y desfase

def _feats(x):
    return A.features(x, SR)


def test_same_audio_matches_and_measures_the_shift():
    base = _modulated(42, 7)
    shift = 0.5
    late = np.concatenate([np.zeros(int(shift * SR)), base])[: len(base)]
    center = int(6 / A.FEAT_HOP_S)
    length = int(30 / A.FEAT_HOP_S)
    corr, pos = A.match(_feats(base), _feats(late), center, length)
    assert corr > 0.95
    assert (pos - center) * A.FEAT_HOP_S == pytest.approx(shift, abs=0.03)


def test_fine_match_reaches_the_millisecond():
    base = _modulated(42, 8)
    shift_ms = 137
    late = np.concatenate([np.zeros(int(shift_ms / 1000 * SR)), base])[: len(base)]
    ea, eb = A.onset_envelope(base, SR), A.onset_envelope(late, SR)
    fine = A.match_fine(ea, eb, 6000, 30000, 6000 + 140)
    assert fine - 6000 == pytest.approx(shift_ms, abs=2)


def test_unrelated_audio_does_not_match():
    center, length = int(6 / A.FEAT_HOP_S), int(30 / A.FEAT_HOP_S)
    corr, _ = A.match(_feats(_modulated(42, 1)), _feats(_modulated(42, 2)), center, length)
    assert corr < A.SAME_DUB


def test_consensus_ignores_odd_measurements():
    """Caso real (El bufón de la corte): 4 de 6 fragmentos coinciden en 626 ms."""
    value, n = A.consensus([0.866, 0.495, 0.626, 0.653, 0.626, 0.626], tol=0.02)
    assert value == pytest.approx(0.626, abs=0.001)
    assert n == 3 or n == 4


def test_pal_speed_is_recognised():
    speed, note = A._speed_from_durations(5409.0, 5640.0)  # 25 fps frente a 23,976
    assert speed == pytest.approx(5409 / 5640)
    assert "PAL" in note
    assert A._speed_from_durations(5640.0, 5641.0) == (1.0, "")


def test_rescale_time_undoes_pal_speedup():
    f = np.arange(100, dtype=np.float32)[:, None].repeat(2, axis=1)
    out = A.rescale_time(f, 0.96)
    assert len(out) == round(100 / 0.96)


# --------------------------------------------------------------- remux

def _maps(off_v):
    return {"v1": A.Mapping(offsets=[off_v] * 3, synced=True), "v2": A.Mapping(offsets=[0.0] * 3, synced=True)}


def test_remux_shift_sign():
    """El mismo caso que El bufón: el vídeo de v1 va 0,711 s por detrás del de v2 y el
    audio de v2 va 85 ms tarde respecto a su vídeo → hay que retrasarlo 626 ms.
    """
    t = {"id": "v2.a0", "key": "v2"}
    anchor = {"id": "v1.a0", "key": "v1"}
    group = {"pairs": {("v1.a0", "v2.a0"): {"lags": {0: 0.085, 1: 0.085, 2: 0.085}}}}
    r = A.remux_shift(t, "v1", anchor, group, _maps(0.711), [100.0, 200.0, 300.0])
    assert r["constant"] is True
    assert r["ms"] == 626


def test_remux_shift_is_flagged_when_it_changes():
    t = {"id": "v2.a0", "key": "v2"}
    anchor = {"id": "v1.a0", "key": "v1"}
    group = {"pairs": {("v1.a0", "v2.a0"): {"lags": {0: 0.0, 1: 0.4, 2: 0.9}}}}
    r = A.remux_shift(t, "v1", anchor, group, _maps(0.0), [100.0, 200.0, 300.0])
    assert r["constant"] is False
    assert "no es constante" in r["note"]


def test_remux_refuses_a_constant_shift_across_speeds():
    maps = _maps(0.0)
    maps["v2"].speed = 0.959
    t = {"id": "v2.a0", "key": "v2"}
    r = A.remux_shift(t, "v1", None, {"pairs": {}}, maps, [100.0])
    assert r["ms"] is None and "PAL" in r["note"]


def test_track_in_the_video_file_needs_no_shift():
    r = A.remux_shift({"id": "v1.a0", "key": "v1"}, "v1", None, {"pairs": {}}, _maps(0.3), [1.0])
    assert r == {"ms": 0, "constant": True, "note": "ya está en ese archivo"}


# --------------------------------------------------------------- ranking

def _track(id_, codec, profile="", bitrate=None, bw=None, flags=(), channels=6):
    t = {"id": id_, "key": id_.split(".")[0], "codec": codec, "profile": profile, "bitrate": bitrate,
         "channels": channels, "lossless": A.is_lossless(codec, profile)}
    t["m"] = {"bandwidth_hz": bw, "flags": list(flags), "effective_channels": channels - 1}
    return t


def test_lossless_beats_lossy_within_the_same_mix():
    a = _track("v1.a0", "dts", "DTS-HD MA", None, 22000)
    b = _track("v2.a0", "ac3", "", 640000, 20000)
    assert sorted([b, a], key=A.quality_key, reverse=True)[0]["id"] == "v1.a0"


def test_upmix_loses_even_if_lossless():
    a = _track("v1.a0", "flac", bw=22000, flags=["surrounds copiados de los frontales: 5.1 sintético"])
    b = _track("v2.a0", "ac3", bitrate=448000, bw=20000)
    assert sorted([a, b], key=A.quality_key, reverse=True)[0]["id"] == "v2.a0"


def test_dts_ma_profile_is_lossless_and_core_is_not():
    assert A.is_lossless("dts", "DTS-HD MA")
    assert not A.is_lossless("dts", "DTS")
    assert not A.is_lossless("dts", "DTS-HD HRA")
    assert A.is_lossless("truehd")


def test_describe_reads_like_a_spec_sheet():
    t = {"codec": "dts", "profile": "DTS-HD MA", "channels": 8, "bitrate": None, "bits": 24,
         "sample_rate": 48000, "lossless": True, "title": ""}
    assert A.describe(t) == "DTS-HD MA 7.1 · 24 bits"
    t = {"codec": "ac3", "profile": "", "channels": 2, "bitrate": 192000, "bits": None,
         "sample_rate": 48000, "lossless": False, "title": ""}
    assert A.describe(t) == "AC-3 2.0 · 192 kb/s"


def test_channel_names_fall_back_on_the_count():
    assert A.channel_names("", 6) == ["FL", "FR", "FC", "LFE", "BL", "BR"]
    assert A.channel_names("5.1(side)", 6)[-2:] == ["SL", "SR"]
    assert A.channel_names("raro", 3) == ["FL", "FR", "LFE"]
