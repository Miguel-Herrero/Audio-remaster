"""Tests de `remaster app` (remaster/macapp.py).

Se genera el applet de verdad en un tmp (osacompile es rapido) y se mira
su forma. Lo que hace al abrirse — arrancar el servidor, abrir el
navegador — se prueba a mano: necesita LaunchServices y una sesion grafica.
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import sys

import pytest

from remaster import macapp

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("osacompile"),
    reason="Remaster.app es solo para macOS",
)


def _build(tmp_path, **kw):
    (tmp_path / "repo").mkdir(parents=True, exist_ok=True)
    return macapp.build_app(dest_dir=tmp_path, repo=tmp_path / "repo", uv="/opt/fake/uv", with_icon=False, **kw)


def _info(app):
    with (app / "Contents" / "Info.plist").open("rb") as f:
        return plistlib.load(f)


def test_builds_a_signed_stay_open_applet(tmp_path):
    app = _build(tmp_path)

    assert app == tmp_path / "Remaster.app"
    assert _info(app)["CFBundleIdentifier"] == macapp.BUNDLE_ID
    # Sin `-s` no habria `idle` ni `reopen`: la app no veria el «Apagar»
    # de la UI ni volveria a abrir la pestaña desde el Dock.
    assert _info(app).get("OSAAppletStayOpen") is True
    # Una firma rota no arranca en Apple Silicon.
    check = subprocess.run(["codesign", "--verify", str(app)], capture_output=True, text=True)
    assert check.returncode == 0, check.stderr


def test_script_carries_the_paths(tmp_path):
    source = macapp.applescript_source(tmp_path / "repo", "/opt/fake/uv", 9999)
    assert f'property repoPath : "{tmp_path / "repo"}"' in source
    assert 'property uvPath : "/opt/fake/uv"' in source
    assert 'property uiPort : "9999"' in source
    # Finder no trae Homebrew en el PATH: sin esto el pipeline no veria ffmpeg.
    assert "/opt/homebrew/bin" in source


def test_quotes_and_backslashes_survive(tmp_path):
    """Una ruta rara no puede romper el literal de AppleScript (ni compilar
    otra cosa distinta de la que se queria).
    """
    weird = tmp_path / 'mi "repo" \\ raro'
    weird.mkdir()
    app = macapp.build_app(dest_dir=tmp_path, repo=weird, uv="/opt/fake/uv", with_icon=False)
    decompiled = subprocess.run(
        ["osadecompile", str(app / "Contents" / "Resources" / "Scripts" / "main.scpt")],
        capture_output=True, text=True,
    ).stdout
    assert 'property repoPath : "' + str(weird).replace("\\", "\\\\").replace('"', '\\"') + '"' in decompiled


def test_regenerating_replaces_our_own_app(tmp_path):
    _build(tmp_path, port=1111)
    app = _build(tmp_path, port=2222)
    decompiled = subprocess.run(
        ["osadecompile", str(app / "Contents" / "Resources" / "Scripts" / "main.scpt")],
        capture_output=True, text=True,
    ).stdout
    assert 'uiPort : "2222"' in decompiled


def test_refuses_to_overwrite_a_foreign_app(tmp_path):
    foreign = tmp_path / "Remaster.app" / "Contents"
    foreign.mkdir(parents=True)
    with (foreign / "Info.plist").open("wb") as f:
        plistlib.dump({"CFBundleIdentifier": "com.otro.remaster"}, f)

    with pytest.raises(FileExistsError):
        _build(tmp_path)
    assert (foreign / "Info.plist").exists()


def test_build_fails_clearly_without_uv(tmp_path, monkeypatch):
    monkeypatch.setattr(macapp.shutil, "which", lambda name: None)
    with pytest.raises(FileNotFoundError):
        macapp.build_app(dest_dir=tmp_path, repo=tmp_path, with_icon=False)


@pytest.mark.skipif(not shutil.which("iconutil"), reason="sin iconutil")
def test_icon_replaces_the_applet_one(tmp_path):
    pytest.importorskip("matplotlib")
    plain = _build(tmp_path / "a")
    with_icon = macapp.build_app(dest_dir=tmp_path / "b", repo=tmp_path / "a" / "repo", uv="/x/uv")
    icon = "Contents/Resources/applet.icns"
    assert (with_icon / icon).read_bytes() != (plain / icon).read_bytes()
