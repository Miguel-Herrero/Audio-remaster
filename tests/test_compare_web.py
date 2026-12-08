"""Pestaña «Comparar» de la UI: explorador de carpetas, ficha, lanzar el job e
informes (remaster/web/app.py).

El explorador existe porque el navegador no da la ruta real de un fichero
elegido; la protección importante es que servir el informe no permita leer
nada fuera de la carpeta de informes.
"""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException

from remaster.web import app as web


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "_PREFS_PATH", tmp_path / "prefs.json")
    monkeypatch.setenv("COMPARE_OUTPUT_DIR", str(tmp_path / "informes"))
    monkeypatch.setattr(web, "_network_mounts", lambda: [(str(tmp_path / "red"), "smbfs")])


def _payload(response):
    return json.loads(response.body)


def _touch(path, size=10):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * size)
    return path


def test_browse_lists_folders_first_and_only_media(tmp_path):
    d = tmp_path / "pelis"
    (d / "Star Wars").mkdir(parents=True)
    _touch(d / "b.mkv")
    _touch(d / "a.flac")
    _touch(d / "notas.txt")
    _touch(d / ".oculto.mkv")
    data = _payload(web.api_compare_browse(str(d)))
    assert [e["name"] for e in data["entries"]] == ["Star Wars", "a.flac", "b.mkv"]
    assert [e["kind"] for e in data["entries"]] == ["dir", "audio", "video"]
    assert data["parent"] == str(tmp_path)
    assert data["remote"] is False


def test_browse_marks_bluray_folders(tmp_path):
    (tmp_path / "Disco" / "BDMV").mkdir(parents=True)
    data = _payload(web.api_compare_browse(str(tmp_path)))
    assert data["entries"][0]["kind"] == "bluray"


def test_browse_knows_the_network_share(tmp_path):
    (tmp_path / "red" / "downloads").mkdir(parents=True)
    data = _payload(web.api_compare_browse(str(tmp_path / "red" / "downloads")))
    assert data["remote"] is True


def test_browse_a_missing_share_says_so():
    with pytest.raises(HTTPException) as exc:
        web.api_compare_browse("/Volumes/no-montado/x")
    assert "montado" in exc.value.detail


def test_browse_accepts_a_dropped_file_url(tmp_path):
    d = tmp_path / "con espacio"
    _touch(d / "a.mkv")
    data = _payload(web.api_compare_browse("file://" + str(d).replace(" ", "%20")))
    assert data["path"] == str(d)


def test_probe_needs_paths():
    with pytest.raises(HTTPException):
        web.api_compare_probe({"paths": []})


def test_probe_reports_a_missing_file_as_400(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_compare_probe({"paths": [str(tmp_path / "no.mkv")]})
    assert exc.value.status_code == 400


def test_run_builds_the_cli_command_and_remembers_the_folder(tmp_path, monkeypatch):
    a = _touch(tmp_path / "pelis" / "a.mkv")
    b = _touch(tmp_path / "pelis" / "b.mkv")
    seen = {}

    def fake_start(episode, command, with_events=False, kind="pipeline"):
        seen.update(command=command, kind=kind)
        return web.JSONResponse({"job_id": "x"})

    monkeypatch.setattr(web, "_start_job", fake_start)
    data = _payload(web.api_compare_run({"paths": [str(a), str(b)], "name": "Peli (2000)", "fresh": True}))
    assert data["job_id"] == "x"
    assert data["slug"] == "peli-2000"
    assert seen["kind"] == "compare"
    cmd = seen["command"]
    assert cmd[:4] == ["compare", "analyze", str(a), str(b)]
    assert cmd[cmd.index("--out") + 1] == str(tmp_path / "informes")
    assert "--fresh" in cmd and cmd[cmd.index("--name") + 1] == "Peli (2000)"
    assert web._load_prefs()["compare_recent"] == [str(tmp_path / "pelis")]


def test_run_refuses_missing_files(tmp_path):
    with pytest.raises(HTTPException) as exc:
        web.api_compare_run({"paths": [str(tmp_path / "no.mkv")]})
    assert "no existe" in exc.value.detail


def test_reports_are_listed_newest_first(tmp_path):
    out = tmp_path / "informes"
    for slug, created in (("vieja", "2026-01-01T10:00:00"), ("nueva", "2026-12-01T10:00:00")):
        (out / slug).mkdir(parents=True)
        (out / slug / "data.json").write_text(json.dumps({
            "name": slug, "created": created, "sources": [{}, {}],
            "plan": {"languages": [{"name": "Castellano"}], "freed_bytes": 5}}))
    (out / "a-medias").mkdir()  # sin data.json: comparativa interrumpida
    data = _payload(web.api_compare_reports())
    assert [r["slug"] for r in data["reports"]] == ["nueva", "vieja"]
    assert data["reports"][0]["url"] == "/compare/nueva/index.html"
    assert data["reports"][0]["languages"] == ["Castellano"]


def test_report_files_are_served(tmp_path):
    f = _touch(tmp_path / "informes" / "peli" / "audio" / "v1.a0_1.m4a")
    assert web.compare_report_file("peli", "audio/v1.a0_1.m4a").path == f.resolve()


@pytest.mark.parametrize("slug,rest", [
    ("..", "prefs.json"),
    ("peli", "../../prefs.json"),
    ("peli", ".work/audio/state.json"),
])
def test_report_files_cannot_escape(tmp_path, slug, rest):
    _touch(tmp_path / "prefs.json")
    _touch(tmp_path / "informes" / "peli" / ".work" / "audio" / "state.json")
    with pytest.raises(HTTPException):
        web.compare_report_file(slug, rest)


def test_network_mounts_parse_macos_and_linux(monkeypatch):
    class R:
        stdout = ("//miguel@192.168.1.80/minipc-data on /Volumes/minipc-data (smbfs, nodev, nosuid)\n"
                  "/dev/disk3s1 on / (apfs, local, journaled)\n"
                  "nas:/export on /mnt/nas type nfs4 (rw,relatime)\n")
    monkeypatch.setattr(web.subprocess, "run", lambda *a, **k: R())
    monkeypatch.undo()  # quita también el _network_mounts falso del fixture
    monkeypatch.setattr(web.subprocess, "run", lambda *a, **k: R())
    assert web._network_mounts() == [("/Volumes/minipc-data", "smbfs"), ("/mnt/nas", "nfs4")]
    assert web._is_remote("/Volumes/minipc-data/downloads/x.mkv", web._network_mounts())
    assert not web._is_remote("/Volumes/minipc-data2/x.mkv", web._network_mounts())


def _report(tmp_path, slug="peli", audio=None):
    d = tmp_path / "informes" / slug
    d.mkdir(parents=True)
    data = {"name": "Peli", "sources": [
        {"key": "v1", "name": "a.mkv", "path": str(tmp_path / "a.mkv"), "bluray": False, "width": 1920,
         "height": 1080, "codec": "h264", "subtitles": []},
        {"key": "v2", "name": "b.flac", "path": str(tmp_path / "b.flac"), "bluray": False, "width": 0,
         "height": 0, "subtitles": []}],
        "plan": {"video": "v1"}, "metrics": {}, "audio": audio or {}}
    (d / "data.json").write_text(json.dumps(data))
    return d


def test_mux_options_ask_to_redo_old_reports(tmp_path):
    _report(tmp_path)
    with pytest.raises(HTTPException) as e:
        web.api_compare_mux_options("peli")
    assert e.value.status_code == 409 and "repítela" in e.value.detail


def test_mux_does_not_leave_the_reports_folder(tmp_path):
    _report(tmp_path)
    for slug in ("..", "../..", "peli/.."):
        with pytest.raises(HTTPException):
            web.api_compare_mux_options(slug)


def test_mux_refuses_a_track_without_a_measured_shift(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(web, "_start_job", lambda *a, **k: started.append(a))
    _report(tmp_path, audio={"videos": ["v1"], "tracks": [], "groups": [], "mappings": {}})
    with pytest.raises(HTTPException) as e:
        web.api_compare_mux_run("peli", {"video": "v1", "out": str(tmp_path / "x.mkv"), "tracks": [
            {"id": "v2.a0", "src": "v2", "type": "audio", "index": 0, "sync_ms": None}]})
    assert "sin desfase" in e.value.detail
    assert not started


def test_mux_writes_the_plan_and_starts_the_job(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(web, "_start_job", lambda *a, **k: started.append((a, k)) or web.JSONResponse({"job_id": "x"}))
    d = _report(tmp_path, audio={"videos": ["v1"], "tracks": [], "groups": [], "mappings": {}})
    web.api_compare_mux_run("peli", {"video": "v1", "out": str(tmp_path / "Peli.mkv"), "title": "Peli", "tracks": [
        {"id": "v2.a0", "src": "v2", "type": "audio", "index": 0, "lang": "spa", "name": "Castellano",
         "default": True, "sync_ms": -118, "extra": "fuera"}]})
    plan = json.loads((d / "mux.json").read_text())
    assert plan["tracks"][0]["sync_ms"] == -118 and "extra" not in plan["tracks"][0]
    (args, kwargs), = started
    assert args[1] == ["compare", "mux", str(d)] and kwargs["kind"] == "mux"


def test_mux_retime_needs_the_same_dub_in_the_video_file(tmp_path, monkeypatch):
    """«Por tramos» pasa al plan, pero solo si el desfase se midió contra una
    pista del archivo del vídeo (la referencia contra la que corregir)."""
    started = []
    monkeypatch.setattr(web, "_start_job", lambda *a, **k: started.append(a) or web.JSONResponse({"job_id": "x"}))
    shifts = {"v1": {"ms": 9282, "constant": False, "via": "imagen"}}
    audio = {"videos": ["v1"], "groups": [], "mappings": {},
             "tracks": [{"id": "v2.a0", "key": "v2", "index": 0, "shifts": shifts}]}
    d = _report(tmp_path, audio=audio)
    track = {"id": "v2.a0", "src": "v2", "type": "audio", "index": 0, "lang": "spa", "name": "Castellano",
             "default": True, "sync_ms": 9282, "retime": True}
    with pytest.raises(HTTPException) as e:
        web.api_compare_mux_run("peli", {"video": "v1", "out": str(tmp_path / "Peli.mkv"), "tracks": [track]})
    assert "mismo doblaje" in e.value.detail and not started

    shifts["v1"]["via"] = "v1.a0"
    (d / "data.json").write_text(json.dumps({**json.loads((d / "data.json").read_text()), "audio": audio}))
    web.api_compare_mux_run("peli", {"video": "v1", "out": str(tmp_path / "Peli.mkv"), "tracks": [track]})
    assert json.loads((d / "mux.json").read_text())["tracks"][0]["retime"] is True
    assert started


def test_the_jobs_find_their_commands_when_run_as_a_module():
    """Los jobs lanzan `python -m remaster.cli`: un comando definido después
    del `if __name__ == "__main__"` no existe ahí aunque los tests lo vean."""
    import subprocess
    import sys

    for cmd in ("analyze", "mux", "mux-options", "retime"):
        r = subprocess.run([sys.executable, "-m", "remaster.cli", "compare", cmd, "--help"],
                           capture_output=True, text=True)
        assert r.returncode == 0, (cmd, r.stdout + r.stderr)
