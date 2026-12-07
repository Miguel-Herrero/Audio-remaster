"""Elegir modelo de separacion: cache por modelo, BandIt Plus con musica y
efectos en pistas separadas, y la estimacion que la UI enseña antes de
lanzar.
"""

from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf

from remaster.layout import EpisodeLayout
from remaster.manifest import Manifest
from remaster.profile import load_profile
from remaster.sep_estimate import already_separated, estimate
from remaster.sep_models import BY_ID, SepModelError, find_sep_model, models_for
from remaster.steps.loudness import load_bed_mono
from remaster.steps.project import _used_track_names
from remaster.steps.render import render_copy_plan
from remaster.steps.separate import (
    SeparationError,
    Stems,
    classify_outputs,
    legacy_model_id,
    separate_all,
    separated_with,
    stems_on_disk,
)

SR = 48000


def _flac(path: Path, seconds: float = 0.5, value: float = 0.1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(path, np.full((int(SR * seconds), 2), value, dtype="float32"), SR, subtype="PCM_24")
    return path


class FakeBackend:
    """Escribe una salida por tipo, como haria un modelo de verdad."""

    def __init__(self, model_id: str, name: str = "local"):
        self.model = BY_ID[model_id]
        self.name = name
        self.calls = 0

    def tool_version(self) -> str:
        return f"fake {self.model.id}"

    def separate(self, input_path: Path, output_dir: Path) -> dict[str, Path]:
        self.calls += 1
        return {
            kind: _flac(output_dir / f"{input_path.stem}_{kind}.flac")
            for kind in ("vocals", *self.model.beds)
        }


@pytest.fixture
def episode(tmp_path):
    layout = EpisodeLayout(root=tmp_path / "s01e01")
    layout.ensure_dirs()
    es = _flac(layout.es_retimed(Fraction(24000, 1001)), 1.0)
    en = _flac(layout.en_source, 1.0)
    return layout, es, en


# ------------------------------------------------------------- catalogo

def test_each_backend_has_bandit_plus_and_a_single_bed_model():
    for backend in ("local", "mvsep"):
        beds = {m.beds for m in models_for(backend)}
        assert ("music", "effects") in beds
        assert ("me",) in beds


def test_profile_defaults_exist_in_the_catalog():
    profile = load_profile()
    find_sep_model(profile.local_separation.default_model, "local")
    find_sep_model(profile.mvsep_separation.default_model, "mvsep")


def test_a_model_of_the_other_backend_is_rejected():
    with pytest.raises(SepModelError):
        find_sep_model("mvsep_bandit_plus", "local")
    with pytest.raises(SepModelError):
        find_sep_model("no_existe")


def test_cache_params_differ_between_models():
    params = {m.id: json.dumps(m.cache_params(), sort_keys=True) for m in BY_ID.values()}
    assert len(set(params.values())) == len(params)


# ------------------------------------------------------- clasificacion

def test_classify_mvsep_bandit_outputs():
    names = {
        "a": "banco_speech_bandit_plus.flac",
        "b": "banco_music_bandit_plus.flac",
        "c": "banco_effects_bandit_plus.flac",
    }
    assert classify_outputs(names, ("vocals", "music", "effects")) == {
        "vocals": "a", "music": "b", "effects": "c",
    }


def test_classify_roformer_outputs():
    names = {"x": "ep_(Vocals)_model.flac", "y": "ep_(Instrumental)_model.flac"}
    assert classify_outputs(names, ("vocals", "me")) == {"vocals": "x", "me": "y"}


def test_classify_complains_about_a_missing_kind():
    with pytest.raises(SeparationError):
        classify_outputs({"a": "x_vocals.flac"}, ("vocals", "music", "effects"))


# ------------------------------------------------------------- cache

def test_bandit_writes_music_and_effects_per_language(episode):
    layout, es, en = episode
    manifest = Manifest(layout.manifest_path)
    outcome = separate_all(es, en, layout, manifest, FakeBackend("bandit_plus"))
    for lang in ("es", "en"):
        stems = outcome.stems[lang]
        assert [k for k, _ in stems.beds] == ["music", "effects"]
        assert layout.stem(lang, "music").exists() and layout.stem(lang, "effects").exists()
        assert stems_on_disk(layout, manifest, lang) == stems
    assert separated_with(manifest) == "bandit_plus"


def test_changing_model_separates_again(episode):
    layout, es, en = episode
    manifest = Manifest(layout.manifest_path)
    first = FakeBackend("bs_roformer_viperx")
    separate_all(es, en, layout, manifest, first)
    again = FakeBackend("bs_roformer_viperx")
    separate_all(es, en, layout, Manifest(layout.manifest_path), again)
    assert again.calls == 0  # mismo modelo: cache

    other = FakeBackend("bandit_plus")
    separate_all(es, en, layout, Manifest(layout.manifest_path), other)
    assert other.calls == 2  # otro modelo: se repite


def test_stems_on_disk_defaults_to_one_me_bed(tmp_path):
    layout = EpisodeLayout(root=tmp_path / "s01e01")
    stems = stems_on_disk(layout, Manifest(layout.manifest_path), "en")
    assert stems.beds == (("me", layout.en_instrumental),)


def test_legacy_record_is_recognised_and_not_resplit(episode):
    """Un episodio separado antes de poder elegir modelo no se vuelve a
    separar si se pide el mismo modelo."""
    layout, es, en = episode
    manifest = Manifest(layout.manifest_path)
    backend = FakeBackend("bs_roformer_viperx")
    separate_all(es, en, layout, manifest, backend)
    model_file = BY_ID["bs_roformer_viperx"].model_filename
    data = json.loads(layout.manifest_path.read_text())
    for lang in ("es", "en"):
        data[f"separate:{lang}"]["params"] = {"backend": "local"}
        data[f"separate:{lang}"]["tool_versions"] = {"separator": f"audio-separator 0.30 model={model_file}"}
    layout.manifest_path.write_text(json.dumps(data))

    assert legacy_model_id(data["separate:es"]) == "bs_roformer_viperx"
    again = FakeBackend("bs_roformer_viperx")
    separate_all(es, en, layout, Manifest(layout.manifest_path), again)
    assert again.calls == 0


def test_legacy_mvsep_record():
    record = {"tool_versions": {"separator": "mvsep sep_type=40 add_opt1=81 add_opt2=2"}}
    assert legacy_model_id(record) == "mvsep_bs_roformer_2025_07"


# ------------------------------------------------- loudness / REAPER

def test_two_beds_are_summed_for_scene_detection(tmp_path):
    a = _flac(tmp_path / "music.flac", value=0.1)
    b = _flac(tmp_path / "effects.flac", value=0.2)
    mono, sr = load_bed_mono([a, b])
    assert sr == SR
    assert mono.mean() == pytest.approx(0.3, abs=1e-3)


def _stems(layout, lang, beds):
    return Stems(layout.stem(lang, "vocals"), tuple((k, layout.stem(lang, k)) for k in beds))


def test_project_names_only_the_tracks_it_has(tmp_path):
    layout, profile = EpisodeLayout(root=tmp_path / "ep"), load_profile()
    me = _used_track_names(profile, _stems(layout, "en", ["me"]), _stems(layout, "es", ["me"]))
    assert profile.tracks.en_music not in me.values()

    split = _used_track_names(
        profile, _stems(layout, "en", ["music", "effects"]), _stems(layout, "es", ["music", "effects"]),
    )
    for name in (profile.tracks.en_music, profile.tracks.en_fx, profile.tracks.es_music, profile.tracks.es_fx):
        assert name in split.values()


def test_render_mutes_spanish_beds_and_keeps_english_ones(tmp_path):
    layout, profile = EpisodeLayout(root=tmp_path / "ep"), load_profile()
    names = _used_track_names(
        profile, _stems(layout, "en", ["music", "effects"]), _stems(layout, "es", ["music", "effects"]),
    )
    plan = render_copy_plan(layout, profile, names.values())
    assert {profile.tracks.es_music, profile.tracks.es_fx, profile.tracks.en_vox} <= plan.mute
    assert {profile.tracks.en_music, profile.tracks.en_fx, profile.tracks.es_vox} <= plan.unmute
    assert profile.tracks.en_me not in plan.unmute


def test_render_without_project_record_assumes_me(tmp_path):
    layout, profile = EpisodeLayout(root=tmp_path / "ep"), load_profile()
    plan = render_copy_plan(layout, profile)
    assert profile.tracks.en_me in plan.unmute
    assert profile.tracks.en_music not in plan.unmute | plan.mute


# --------------------------------------------------------- estimacion

def _probe(seconds):
    return lambda path: seconds


def test_mvsep_estimate_counts_credits_and_premium(episode):
    layout, _, _ = episode
    est = estimate(layout, Manifest(layout.manifest_path), BY_ID["mvsep_bandit_plus"], probe=_probe(50 * 60 + 30))
    assert est["credits"] == 100
    assert est["needs_premium"] is True
    assert "100 creditos" in est["summary"]


def test_local_estimate_uses_the_timing_model(episode, tmp_path):
    layout, _, _ = episode
    est = estimate(layout, Manifest(layout.manifest_path), BY_ID["bs_roformer_viperx"],
                   timings_path=tmp_path / "t.json", probe=_probe(600))
    # Medido con viperx: 5 s de carga + 4,3 s por segundo, dos audios.
    assert est["eta_seconds"] == round(2 * (5.0 + 4.3 * 600))
    assert est["device"] == "mps"


def test_estimate_knows_when_nothing_will_run(episode):
    layout, es, en = episode
    manifest = Manifest(layout.manifest_path)
    separate_all(es, en, layout, manifest, FakeBackend("mvsep_bandit_plus", name="mvsep"))
    assert already_separated(layout, manifest, BY_ID["mvsep_bandit_plus"])
    assert not already_separated(layout, manifest, BY_ID["mvsep_bs_roformer_124"])
    est = estimate(layout, manifest, BY_ID["mvsep_bandit_plus"], probe=_probe(60))
    assert est["already_done"] and "Ya separado" in est["summary"]


def test_bs_roformer_is_gold_default_and_first_for_each_backend():
    """Decision de montaje (dic. 2026): voz + M&E para el episodio entero;
    BandIt Plus, con sus tres pistas, solo para cortes concretos."""
    profile = load_profile()
    defaults = {"local": profile.local_separation.default_model,
                "mvsep": profile.mvsep_separation.default_model}
    for backend, default in defaults.items():
        models = models_for(backend)
        assert models[0].id == default
        assert models[0].beds == ("me",) and models[0].label.startswith("🥇")
        bandit = next(m for m in models if m.beds == ("music", "effects"))
        assert bandit.label.startswith("🥈")
