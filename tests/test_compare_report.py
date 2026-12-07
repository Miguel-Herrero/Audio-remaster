"""Recomendación unificada del informe (remaster/compare/report.py:build_plan).

Lo que importa: un archivo solo es «prescindible» si no aporta el mejor vídeo,
ni la mejor pista de ningún idioma, ni otra versión distinta de un doblaje.
Decir que sobra un archivo que tiene el único doblaje original sería caro.
"""

from __future__ import annotations

from remaster.compare.report import build_plan


def _src(key, size=1_000_000_000, width=1920):
    return {"key": key, "size": size, "width": width, "height": 1080 if width else 0}


def _audio(groups, tracks):
    return {"groups": groups, "tracks": tracks}


def _t(id_):
    return {"id": id_, "key": id_.split(".")[0], "desc": id_}


def test_a_file_that_adds_nothing_is_dispensable():
    sources = [_src("v1"), _src("v2", 3_000_000_000)]
    metrics = {"v1": {"rank": 1}, "v2": {"rank": 2}}
    audio = _audio([{"lang": "spa", "name": "Castellano", "best": "v1.a0", "reasons": [],
                     "dubs": [["v1.a0", "v2.a0"]], "remux": None}],
                   [_t("v1.a0"), _t("v2.a0")])
    plan = build_plan(sources, metrics, audio)
    assert plan["video"] == "v1"
    assert [f["keep"] for f in plan["files"]] == [True, False]
    assert plan["freed_bytes"] == 3_000_000_000
    assert plan["needs_remux"] is False


def test_a_different_dub_keeps_its_file():
    sources = [_src("v1"), _src("v2")]
    metrics = {"v1": {"rank": 1}, "v2": {"rank": 2}}
    audio = _audio([{"lang": "spa", "name": "Castellano", "best": "v1.a0", "reasons": [],
                     "dubs": [["v1.a0"], ["v2.a0"]], "remux": None}],
                   [_t("v1.a0"), _t("v2.a0")])
    plan = build_plan(sources, metrics, audio)
    assert all(f["keep"] for f in plan["files"])
    assert plan["languages"][0]["alternatives"][0]["track"] == "v2.a0"


def test_best_audio_in_another_file_needs_remux():
    sources = [_src("v1"), _src("v2", width=0)]  # v2: audio suelto
    audio = _audio([{"lang": "spa", "name": "Castellano", "best": "v2.a0", "reasons": [],
                     "dubs": [["v2.a0", "v1.a0"]], "remux": {"video": "v1", "ms": 120, "constant": True}}],
                   [_t("v1.a0"), _t("v2.a0")])
    plan = build_plan(sources, {}, audio)
    assert plan["video"] == "v1"  # sin métricas: el de más resolución
    assert plan["needs_remux"] is True
    assert plan["languages"][0]["same_file_as_video"] is False
    assert [f["keep"] for f in plan["files"]] == [True, True]


def test_without_audio_only_the_video_counts():
    plan = build_plan([_src("v1"), _src("v2", width=1280)], {"v1": {"rank": 2}, "v2": {"rank": 1}}, None)
    assert plan["video"] == "v2"
    assert [f["keep"] for f in plan["files"]] == [False, True]
