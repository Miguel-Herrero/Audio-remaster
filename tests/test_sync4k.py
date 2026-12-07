"""Desfase entre el video 4K y el audio del Blu-ray (remaster/sync4k.py) y
como lo aplica remux4k.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from remaster import sync4k
from remaster.layout import EpisodeLayout
from remaster.steps.remux4k import build_remux_command
from remaster.sync4k import (
    Sync4KError,
    Sync4KMeasurement,
    Sync4KSetting,
    load_setting,
    measure_samples,
    resolve_delay,
    save_setting,
)

RATE = sync4k.MEASURE_RATE


def _programme(seconds: float, seed: int = 1) -> np.ndarray:
    """Ruido con rafagas de volumen al azar: algo con envolvente que
    correlar, como dialogo y musica."""
    rng = np.random.default_rng(seed)
    n = int(seconds * RATE)
    blocks = rng.uniform(0.02, 1.0, size=n // 800 + 1)
    env = np.repeat(blocks, 800)[:n]
    return (rng.standard_normal(n) * env).astype(np.float32)


def test_4k_ahead_means_delay_the_video():
    """s03e02: el 4K empieza 1,001 s antes, todo lo demas igual."""
    ref = _programme(300)
    remaster = ref[int(1.001 * RATE):]
    m = measure_samples(ref, remaster)
    assert m.video_delay_ms == pytest.approx(1001, abs=1)
    assert m.reliable
    assert "por delante" in m.describe()


def test_4k_behind_means_a_negative_delay():
    ref = _programme(300, seed=2)
    remaster = np.concatenate([np.zeros(int(0.5 * RATE), dtype=np.float32), ref])
    m = measure_samples(ref, remaster)
    assert m.video_delay_ms == pytest.approx(-500, abs=1)
    assert "por detras" in m.describe()


def test_unrelated_audio_is_not_reliable():
    m = measure_samples(_programme(300, seed=3), _programme(300, seed=4))
    assert not m.reliable


# --------------------------------------------------------- mkvmerge --sync

def _cmd(delay, subtitle=True):
    return build_remux_command(
        "mkvmerge", Path("base.mkv"), Path("4k.webm"), 0, Path("out.mkv"),
        [1, 2], [3], Path("4k.vtt") if subtitle else None, "T (1984)", video_delay_ms=delay,
    )


def _sync_before(cmd, filename):
    """Los --sync que van con el fichero `filename` (justo antes de el)."""
    end = cmd.index(filename)
    start = max((i for i, a in enumerate(cmd[:end]) if a.endswith((".mkv", ".webm", ".vtt")) and i != 2), default=0)
    seg = cmd[start:end]
    return [seg[i + 1] for i, a in enumerate(seg) if a == "--sync"]


def test_no_delay_adds_no_sync():
    assert "--sync" not in _cmd(0)


def test_4k_ahead_delays_its_video_and_subtitle_not_the_audio():
    cmd = _cmd(1001)
    assert _sync_before(cmd, "4k.webm") == ["0:1001"]
    assert _sync_before(cmd, "4k.vtt") == ["0:1001"]
    assert _sync_before(cmd, "base.mkv") == []


def test_4k_behind_delays_the_audio_instead():
    cmd = _cmd(-500)
    assert _sync_before(cmd, "base.mkv") == ["-1:500"]
    assert _sync_before(cmd, "4k.webm") == []
    assert _sync_before(cmd, "4k.vtt") == []


# ------------------------------------------------------------ lo guardado

@pytest.fixture
def layout(tmp_path):
    return EpisodeLayout(root=tmp_path / "s01e01")


def test_setting_round_trip(layout):
    save_setting(layout, Sync4KSetting(video_delay_ms=1001, source="manual", remaster_video="a.webm"))
    saved = load_setting(layout)
    assert saved.video_delay_ms == 1001 and saved.source == "manual"


def test_saved_value_wins_over_measuring(layout, monkeypatch):
    save_setting(layout, Sync4KSetting(video_delay_ms=900, source="manual", remaster_video="a.webm"))
    monkeypatch.setattr(sync4k, "measure", lambda *a, **k: pytest.fail("no deberia medir"))
    assert resolve_delay(layout, Path("a.webm"))[0] == 900


def _fake(delay, confidence=1.0, spread=0.0):
    return lambda *a, **k: Sync4KMeasurement(delay, confidence, spread, ())


def test_without_saved_value_it_measures_and_saves(layout, monkeypatch):
    monkeypatch.setattr(sync4k, "measure", _fake(1001))
    assert resolve_delay(layout, Path("a.webm")) == (1001, "medido ahora")
    assert load_setting(layout).source == "medido"


def test_a_value_for_another_4k_file_is_measured_again(layout, monkeypatch):
    save_setting(layout, Sync4KSetting(video_delay_ms=900, source="medido", remaster_video="viejo.webm"))
    monkeypatch.setattr(sync4k, "measure", _fake(1001))
    assert resolve_delay(layout, Path("nuevo.webm"))[0] == 1001


def test_an_unclear_measurement_stops_instead_of_guessing(layout, monkeypatch):
    monkeypatch.setattr(sync4k, "measure", _fake(1001, spread=300.0))
    with pytest.raises(Sync4KError, match="paso 11"):
        resolve_delay(layout, Path("a.webm"))
    assert load_setting(layout) is None
