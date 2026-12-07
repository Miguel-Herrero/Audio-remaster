"""Tests de la API de la UI (remaster/web/app.py).

Los endpoints se llaman como funciones normales, que es lo que son: no
hace falta `fastapi.testclient` (que arrastraria httpx) para comprobar la
logica, y lo que se prueba aqui es logica, no HTTP.
"""

from __future__ import annotations

import json
import threading

import pytest
from fastapi import HTTPException

from remaster.web import app as web


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Sin esto, los tests escribirian el .env y las preferencias de
    verdad del usuario que los ejecute.
    """
    monkeypatch.setattr(web, "_PREFS_PATH", tmp_path / "prefs.json")
    monkeypatch.setattr(web, "_ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(web, "_root", tmp_path / "movies")
    monkeypatch.setattr(web, "_mvsep_token", None)
    monkeypatch.delenv("MVSEP_API_TOKEN", raising=False)
    # Los ajustes de MSST viven en el entorno y en el .env, no en una global:
    # hay que limpiarlos o los tests verian la configuracion real de la maquina.
    for key in ("MSST_REPO_DIR", "MSST_OUTPUT_DIR", "MSST_CATALOG"):
        monkeypatch.delenv(key, raising=False)
    # Y la carpeta de datos hay que apuntarla a otro sitio, no solo vaciarla:
    # su valor por defecto es ~/.cache/remaster/msst, donde el usuario que
    # ejecute los tests puede tener pesos de verdad descargados.
    monkeypatch.setenv("MSST_DATA_DIR", str(tmp_path / "msst-data"))


def _payload(response):
    return json.loads(response.body)


def _episode(root, code):
    ep = root / code
    (ep / "00_sources").mkdir(parents=True)
    return ep


# --------------------------------------------------------------- carpeta base

def test_root_reports_a_missing_folder(tmp_path):
    data = _payload(web.api_root_get())
    assert data["exists"] is False
    assert data["episode_count"] == 0


def test_setting_the_root_counts_episodes(tmp_path):
    root = tmp_path / "movies"
    _episode(root, "s01e01")
    _episode(root, "s01e02")
    (root / "no-es-episodio").mkdir()

    data = _payload(web.api_root_set({"path": str(root)}))
    assert data["exists"] is True
    assert data["episode_count"] == 2


def test_setting_a_missing_root_is_rejected(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_root_set({"path": str(tmp_path / "no-existe")})
    assert exc.value.status_code == 400
    assert "no existe" in exc.value.detail


def test_setting_a_file_as_root_is_rejected(tmp_path):
    f = tmp_path / "algo.txt"
    f.write_text("x")
    with pytest.raises(HTTPException) as exc:
        web.api_root_set({"path": str(f)})
    assert "no es una carpeta" in exc.value.detail


def test_empty_root_is_rejected():
    with pytest.raises(HTTPException):
        web.api_root_set({"path": "  "})


def test_file_url_from_a_finder_drop_is_accepted(tmp_path):
    """Arrastrar del Finder deja un file:// con la ruta escapada."""
    root = tmp_path / "mis videos"
    _episode(root, "s01e01")
    data = _payload(web.api_root_set({"path": f"file://{root}".replace(" ", "%20")}))
    assert data["path"] == str(root.resolve())


def test_root_is_remembered_as_recent(tmp_path):
    first = tmp_path / "a"
    second = tmp_path / "b"
    first.mkdir()
    second.mkdir()
    web.api_root_set({"path": str(first)})
    data = _payload(web.api_root_set({"path": str(second)}))
    assert data["recent"][:2] == [str(second.resolve()), str(first.resolve())]


def test_recent_has_no_duplicates(tmp_path):
    d = tmp_path / "a"
    d.mkdir()
    web.api_root_set({"path": str(d)})
    data = _payload(web.api_root_set({"path": str(d)}))
    assert data["recent"].count(str(d.resolve())) == 1


# --------------------------------------------------------------- secretos

def test_secrets_report_no_token_by_default():
    data = _payload(web.api_secrets_get())
    assert data["mvsep_token_set"] is False
    assert data["source"] == ""


def test_secrets_never_return_the_token():
    web.api_secrets_set({"mvsep_token": "s3cr3t-abc", "remember": False})
    body = web.api_secrets_get().body.decode()
    assert "s3cr3t-abc" not in body
    assert json.loads(body)["mvsep_token_set"] is True


def test_remember_writes_the_env_file(tmp_path):
    web.api_secrets_set({"mvsep_token": "tok-123", "remember": True})
    assert "tok-123" in (tmp_path / ".env").read_text()


def test_without_remember_nothing_is_written(tmp_path):
    web.api_secrets_set({"mvsep_token": "tok-123", "remember": False})
    assert not (tmp_path / ".env").exists()


def test_token_is_read_back_from_the_env_file(tmp_path, monkeypatch):
    (tmp_path / ".env").write_text("MVSEP_API_TOKEN=desde-fichero\n")
    monkeypatch.setattr(web, "_mvsep_token", None)
    token, source = web._token_source()
    assert (token, source) == ("desde-fichero", ".env")


def test_empty_token_is_rejected():
    with pytest.raises(HTTPException):
        web.api_secrets_set({"mvsep_token": "   "})


# --------------------------------------------------------------- pasos y episodios

def test_steps_carry_their_description():
    steps = _payload(web.api_steps())
    keys = [s["key"] for s in steps]
    assert keys == web.STEP_ORDER
    assert all(s["summary"] and s["safeguard"] for s in steps)
    assert next(s for s in steps if s["key"] == "verify")["manual"] is True


def test_episodes_list_only_folders_with_sources(tmp_path):
    root = tmp_path / "movies"
    _episode(root, "s01e01")
    (root / "suelto").mkdir()
    web.api_root_set({"path": str(root)})

    episodes = _payload(web.api_episodes())
    assert [e["code"] for e in episodes] == ["s01e01"]
    assert episodes[0]["steps"] == {}
    assert episodes[0]["rpp_hand_edited"] is False
    assert episodes[0]["steps_total"] == len(web.STEP_ORDER)


def test_episodes_report_manifest_progress(tmp_path):
    root = tmp_path / "movies"
    ep = _episode(root, "s01e01")
    state = ep / ".remaster"
    state.mkdir()
    (state / "manifest.json").write_text(json.dumps({
        "extract": {"outputs": {}, "duration_seconds": 41.2, "recorded_at": "2026-08-30T10:00:00+0200"},
    }))
    web.api_root_set({"path": str(root)})

    steps = _payload(web.api_episodes())[0]["steps"]
    assert steps["extract"]["done"] is True
    assert steps["extract"]["seconds"] == 41.2


# --------------------------------------------------------------- laboratorio MSST

def _msst_repo(tmp_path):
    """Un clon de MSST creible: interprete, inference.py y la carpeta de configs."""
    root = tmp_path / "msst"
    (root / "venv" / "bin").mkdir(parents=True)
    (root / "venv" / "bin" / "python").touch()
    (root / "inference.py").touch()
    (root / "configs").mkdir()
    return root


def test_msst_starts_unconfigured(tmp_path):
    payload = _payload(web.api_msst())
    assert payload["repo_path"] == ""
    assert payload["problems"]


def test_setting_the_repo_path_persists_it(tmp_path):
    root = _msst_repo(tmp_path)
    payload = _payload(web.api_msst_set({"repo_path": str(root)}))
    assert payload["repo_path"] == str(root)
    assert payload["problems"] == []
    assert f"MSST_REPO_DIR={root}" in (tmp_path / ".env").read_text()


def test_a_repo_path_that_does_not_exist_is_rejected(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_msst_set({"repo_path": str(tmp_path / "no-existe")})
    assert exc.value.status_code == 400


def test_a_dragged_repo_path_is_accepted(tmp_path):
    """Arrastrar del Finder entrega un file:// con los espacios escapados."""
    root = _msst_repo(tmp_path)
    payload = _payload(web.api_msst_set({"repo_path": f"file://{root}"}))
    assert payload["repo_path"] == str(root)


def test_the_output_dir_is_remembered(tmp_path):
    payload = _payload(web.api_msst_set({"output_dir": str(tmp_path / "salida")}))
    assert payload["output_dir"] == str(tmp_path / "salida")
    assert "MSST_OUTPUT_DIR" in (tmp_path / ".env").read_text()


def test_the_model_list_reports_what_is_on_disk(tmp_path):
    web.api_msst_set({"repo_path": str(_msst_repo(tmp_path))})
    models = _payload(web.api_msst_models())
    assert models
    for model in models:
        assert set(model) >= {"id", "name", "stems", "ready", "variants"}
        # Sin pesos descargados, nada puede estar listo.
        assert model["checkpoint_ok"] is False


def test_running_without_a_file_is_rejected():
    with pytest.raises(HTTPException) as exc:
        web.api_msst_run({"model": "bandit_v2"})
    assert exc.value.status_code == 400


def test_running_with_a_missing_file_is_rejected(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_msst_run({"input": str(tmp_path / "nada.flac"), "model": "bandit_v2"})
    assert "no existe" in exc.value.detail


def test_running_with_an_unknown_model_is_rejected(tmp_path):
    audio = tmp_path / "a.flac"
    audio.touch()
    with pytest.raises(HTTPException) as exc:
        web.api_msst_run({"input": str(audio), "model": "inventado"})
    assert exc.value.status_code == 400


def test_running_without_weights_says_so(tmp_path):
    """Mejor un mensaje claro que un subproceso que arranca solo para fallar."""
    web.api_msst_set({"repo_path": str(_msst_repo(tmp_path))})
    audio = tmp_path / "a.flac"
    audio.touch()
    with pytest.raises(HTTPException) as exc:
        web.api_msst_run({"input": str(audio), "model": "bandit_v2"})
    assert "pesos" in exc.value.detail


def test_downloading_an_unknown_language_is_rejected():
    with pytest.raises(HTTPException) as exc:
        web.api_msst_download("bandit_v2", {"lang": "klingon"})
    assert exc.value.status_code == 400


# ---------------------------------------------------------------- ciclo de vida

def test_health_identifies_the_ui():
    """El lanzador de Remaster.app busca exactamente esta firma."""
    assert _payload(web.api_health())["app"] == "remaster"


def test_doctor_lists_every_check():
    checks = _payload(web.api_doctor())
    assert {"Python", "ffmpeg", "REAPER.app"} <= {c["name"] for c in checks}
    assert all({"name", "ok", "detail", "fix_hint"} <= c.keys() for c in checks)


def test_shutdown_refuses_while_a_job_runs(monkeypatch):
    monkeypatch.setattr(web, "_jobs", {"j": web.Job(id="j", episode="x", command=[])})
    killed = []
    monkeypatch.setattr(web.os, "kill", lambda *a: killed.append(a))

    with pytest.raises(HTTPException) as exc:
        web.api_shutdown()
    assert exc.value.status_code == 409
    assert not killed


def test_shutdown_signals_itself(monkeypatch):
    monkeypatch.setattr(web, "_jobs", {"j": web.Job(id="j", episode="x", command=[], status="done")})
    killed = threading.Event()
    monkeypatch.setattr(web.os, "kill", lambda pid, sig: killed.set())
    monkeypatch.setattr(web.time, "sleep", lambda s: None)

    assert _payload(web.api_shutdown())["status"] == "stopping"
    assert killed.wait(2)


# ------------------------------------------------- modelo de separacion

def test_sep_models_lists_both_backends_with_profile_defaults():
    data = _payload(web.api_sep_models())
    for backend in ("local", "mvsep"):
        ids = [m["id"] for m in data[backend]["models"]]
        assert data[backend]["default"] in ids
    assert data["mvsep"]["default"] == "mvsep_bs_roformer_124"


def test_run_passes_the_chosen_model(monkeypatch):
    seen = {}
    monkeypatch.setattr(web, "_start_job", lambda ep, argv, **kw: seen.setdefault("argv", argv) and None)
    web.api_run({"episode": "/x/s01e01", "separator": "mvsep", "sep_model": "mvsep_bs_roformer_124"})
    argv = seen["argv"]
    assert argv[argv.index("--sep-model") + 1] == "mvsep_bs_roformer_124"


def test_run_without_a_model_leaves_the_profile_default(monkeypatch):
    seen = {}
    monkeypatch.setattr(web, "_start_job", lambda ep, argv, **kw: seen.setdefault("argv", argv) and None)
    web.api_run({"episode": "/x/s01e01"})
    assert "--sep-model" not in seen["argv"]


def test_estimate_for_a_missing_episode_is_404(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_separate_estimate("s09e09", model="mvsep_bandit_plus")
    assert exc.value.status_code == 404


def test_estimate_rejects_a_model_of_another_backend(tmp_path):
    _episode(tmp_path / "movies", "s01e01")
    with pytest.raises(HTTPException) as exc:
        web.api_separate_estimate("s01e01", model="bandit_plus", backend="mvsep")
    assert exc.value.status_code == 400


def test_estimate_without_audio_says_it_cannot(tmp_path):
    _episode(tmp_path / "movies", "s01e01")
    data = _payload(web.api_separate_estimate("s01e01", model="mvsep_bandit_plus", backend="mvsep"))
    assert "No se puede estimar" in data["summary"]


# ---------------------------------------------------------- desfase 4K

def test_sync4k_for_a_missing_episode_is_404():
    with pytest.raises(HTTPException) as exc:
        web.api_sync4k("s09e09")
    assert exc.value.status_code == 404


def test_sync4k_without_4k_source(tmp_path):
    _episode(tmp_path / "movies", "s01e01")
    data = _payload(web.api_sync4k("s01e01"))
    assert data == {"has_4k": False, "video": None, "saved": None}
    with pytest.raises(HTTPException):
        web.api_sync4k_measure("s01e01")


def test_sync4k_save_validates_and_stores(tmp_path, monkeypatch):
    _episode(tmp_path / "movies", "s01e01")
    monkeypatch.setattr(web, "_remaster4k_video", lambda layout: tmp_path / "4k.webm")
    with pytest.raises(HTTPException):
        web.api_sync4k_save("s01e01", {})
    with pytest.raises(HTTPException):
        web.api_sync4k_save("s01e01", {"video_delay_ms": 120_000})
    data = _payload(web.api_sync4k_save("s01e01", {"video_delay_ms": "1001"}))
    assert data["saved"]["video_delay_ms"] == 1001
    assert data["saved"]["source"] == "manual"
    assert data["saved"]["stale"] is False
