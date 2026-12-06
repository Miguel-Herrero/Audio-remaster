"""`remaster app`: genera un `Remaster.app` para abrir la UI con doble clic.

Existe porque arrancar la UI pedia acordarse de cuatro cosas (ir al repo,
`uv run`, los extras, abrir el navegador) y eso es justo lo que se olvida
entre episodio y episodio. La app no es nativa ni lleva Python dentro: es
un applet de AppleScript (`osacompile`) que se queda abierto mientras la UI
esta viva, y asi se comporta como una app normal en el Dock:

  * abrirla arranca `remaster ui` desde el repo y abre el navegador;
  * clic en el icono con la UI ya arrancada: vuelve a abrir la pestaña;
  * salir (⌘Q o desde el Dock) apaga la UI — avisando si hay algo en marcha;
  * «Apagar» desde la UI cierra tambien la app;
  * si algo falla, lo dice con un dialogo y deja el log en
    `~/Library/Logs/remaster-ui.log`, en vez de morir en silencio.

Por que un applet que se queda abierto y no un script que lanza y sale:
cuando una app termina, macOS termina tambien lo que lanzo — con `nohup`,
con `setsid` y hasta como job de launchd, el servidor moria a los dos
segundos de cerrarse el script. En vez de pelear contra eso, la vida de la
app y la del servidor son la misma.

Las rutas (repo, `uv`, log) se escriben al generar, asi que si mueves el
repo basta con volver a ejecutar `remaster app`. No se versiona el bundle:
es de esta maquina, igual que las preferencias de la UI.
"""

from __future__ import annotations

import plistlib
import shutil
import subprocess
import tempfile
from pathlib import Path

APP_NAME = "Remaster"
BUNDLE_ID = "local.remaster.ui"
DEFAULT_DEST = Path.home() / "Applications"
DEFAULT_PORT = 8765
LOG_PATH = Path.home() / "Library" / "Logs" / "remaster-ui.log"

# Una app abierta desde Finder hereda un PATH minimo (/usr/bin:/bin:...),
# sin Homebrew ni ~/.local/bin: sin esto el pipeline no encontraria ffmpeg
# ni mkvmerge, aunque `uv` vaya con ruta absoluta.
_SYSTEM_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"


def _server_path() -> str:
    home = Path.home()
    return ":".join([
        "/opt/homebrew/bin", "/usr/local/bin",
        str(home / ".local" / "bin"), str(home / ".cargo" / "bin"),
        _SYSTEM_PATH,
    ])


# `startedByMe` distingue la UI que arranco esta app de una que ya estaba
# corriendo (p.ej. `remaster ui` en una terminal): esa no es nuestra, asi
# que ni se vigila ni se apaga al salir — solo se abre y la app se va.
_APPLESCRIPT = """\
-- Generado por `remaster app`. No lo edites: se regenera entero.
property repoPath : {repo}
property uvPath : {uv}
property uiPort : "{port}"
property logPath : {log}
property serverPath : {path}
property startedByMe : false

on baseURL()
\treturn "http://127.0.0.1:" & uiPort
end baseURL

-- Que algo responda en el puerto no basta: tiene que ser esta UI, o
-- abririamos en el navegador otra aplicacion que use el mismo puerto.
on isUp()
\ttry
\t\tset r to do shell script "/usr/bin/curl -fsS --max-time 1 " & quoted form of (my baseURL() & "/api/health")
\t\treturn r contains "\\"remaster\\""
\ton error
\t\treturn false
\tend try
end isUp

on portBusy()
\ttry
\t\tdo shell script "/usr/sbin/lsof -nP -iTCP:" & uiPort & " -sTCP:LISTEN >/dev/null"
\t\treturn true
\ton error
\t\treturn false
\tend try
end portBusy

on openUI()
\tdo shell script "/usr/bin/open " & quoted form of my baseURL()
end openUI

on failAndQuit(msg)
\tdisplay dialog msg with title "Remaster" buttons {{"OK"}} default button 1 with icon caution
\ttell me to quit
end failAndQuit

on run
\tif my isUp() then
\t\tmy openUI()
\t\ttell me to quit
\t\treturn
\tend if
\tif my portBusy() then
\t\tmy failAndQuit("El puerto " & uiPort & " esta ocupado por otra aplicacion. Cierrala, o genera la app con otro puerto: uv run remaster app --port 8766")
\t\treturn
\tend if
\ttry
\t\tdo shell script "test -d " & quoted form of repoPath
\ton error
\t\tmy failAndQuit("No encuentro el repositorio en " & repoPath & ". Si lo has movido, vuelve a generar la app desde alli con: uv run remaster app")
\t\treturn
\tend try
\ttry
\t\tdo shell script "test -x " & quoted form of uvPath
\ton error
\t\tmy failAndQuit("No encuentro uv en " & uvPath & ". Si lo has reinstalado en otro sitio, vuelve a generar la app con: uv run remaster app")
\t\treturn
\tend try

\tset startedByMe to true
\tdo shell script "mkdir -p \\"$(dirname " & quoted form of logPath & ")\\"; echo \\"--- $(date '+%Y-%m-%d %H:%M:%S') arranque desde Remaster.app\\" >> " & quoted form of logPath
\t-- `do shell script` espera a que se cierre su salida, asi que la
\t-- redireccion tiene que cubrir el subshell entero: con `cd … && cmd >log &`
\t-- el subshell seguia agarrado a la salida y `run` no volvia nunca
\t-- (ni se abria el navegador, ni corrian `idle` y `reopen`).
\tdo shell script "(cd " & quoted form of repoPath & " && PATH=" & quoted form of serverPath & " exec " & quoted form of uvPath & " run --extra audio --extra ui remaster ui --port " & uiPort & ") </dev/null >> " & quoted form of logPath & " 2>&1 &"

\t-- La primera vez `uv` puede tener que instalar dependencias: se espera
\t-- hasta dos minutos, avisando para que no parezca colgado.
\trepeat with i from 1 to 240
\t\tif my isUp() then
\t\t\tmy openUI()
\t\t\treturn
\t\tend if
\t\tif i is 6 then display notification "Arrancando la UI… la primera vez tarda un poco." with title "Remaster"
\t\tdelay 0.5
\tend repeat

\tdo shell script "/usr/bin/open -a Console " & quoted form of logPath & " || /usr/bin/open -R " & quoted form of logPath
\tmy failAndQuit("La UI no ha arrancado en dos minutos. El detalle esta en " & logPath & " (abierto en Consola).")
end run

-- Clic en el icono del Dock con la app ya abierta.
on reopen
\tif my isUp() then my openUI()
end reopen

-- Si la UI se apaga por su cuenta (boton «Apagar», o se cae), la app no
-- tiene nada que hacer abierta.
on idle
\tif startedByMe and not my isUp() then
\t\tset startedByMe to false
\t\ttell me to quit
\tend if
\treturn 5
end idle

on quit
\tif startedByMe and my isUp() then
\t\ttry
\t\t\tdo shell script "/usr/bin/curl -fsS -X POST --max-time 3 " & quoted form of (my baseURL() & "/api/shutdown")
\t\ton error
\t\t\t-- 409: hay tareas en marcha. Al salir la app se cortan igual
\t\t\t-- (macOS se lleva por delante lo que lanzo), asi que se pregunta.
\t\t\tset answer to button returned of (display dialog "Hay una tarea en marcha en la UI (separando, renderizando…). Si sales ahora, se corta." with title "Remaster" buttons {{"Seguir abierta", "Salir igualmente"}} default button 1 with icon caution)
\t\t\tif answer is "Seguir abierta" then return
\t\t\ttry
\t\t\t\tdo shell script "/usr/sbin/lsof -tiTCP:" & uiPort & " -sTCP:LISTEN | xargs kill"
\t\t\tend try
\t\tend try
\tend if
\tcontinue quit
end quit
"""


def _as_string(value: str) -> str:
    """Un literal de cadena de AppleScript."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def repo_root() -> Path:
    """La raiz del repo, que es desde donde `uv run` encuentra el proyecto."""
    return Path(__file__).resolve().parents[1]


def applescript_source(repo: Path, uv: str, port: int = DEFAULT_PORT, log: Path = LOG_PATH) -> str:
    return _APPLESCRIPT.format(
        repo=_as_string(str(repo)),
        uv=_as_string(uv),
        port=int(port),
        log=_as_string(str(log)),
        path=_as_string(_server_path()),
    )


def build_app(
    dest_dir: Path = DEFAULT_DEST,
    port: int = DEFAULT_PORT,
    repo: Path | None = None,
    uv: str | None = None,
    with_icon: bool = True,
) -> Path:
    """Escribe `<dest_dir>/Remaster.app`, sustituyendo la que hubiera.

    Devuelve la ruta del bundle. `uv` por defecto es el que haya en el PATH
    de quien la genera, que es el que ya sabemos que funciona.
    """
    repo = (repo or repo_root()).resolve()
    uv = uv if uv is not None else shutil.which("uv")
    if not uv:
        raise FileNotFoundError("no encuentro `uv` en el PATH; la app lo necesita para arrancar la UI")
    for tool in ("osacompile", "plutil", "codesign"):
        if not shutil.which(tool):
            raise FileNotFoundError(f"falta `{tool}`, que viene con macOS")

    app = dest_dir.expanduser() / f"{APP_NAME}.app"
    if app.exists() and not _is_ours(app):
        # `--dest` es libre: no nos llevamos por delante otra app que se llame igual.
        raise FileExistsError(f"{app} ya existe y no la genero remaster; no la toco")

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        source = tmpdir / "Remaster.applescript"
        source.write_text(applescript_source(repo, uv, port), encoding="utf-8")
        built = tmpdir / f"{APP_NAME}.app"
        # -s: applet que se queda abierto (necesario para `idle` y `reopen`).
        _run(["osacompile", "-s", "-o", str(built), str(source)])

        info = built / "Contents" / "Info.plist"
        _run(["plutil", "-replace", "CFBundleIdentifier", "-string", BUNDLE_ID, str(info)])
        _run(["plutil", "-replace", "CFBundleName", "-string", APP_NAME, str(info)])
        if with_icon:
            _write_icon(built / "Contents" / "Resources" / "applet.icns")
        # Tocar el Info.plist y el icono rompe la firma ad hoc de osacompile;
        # en Apple Silicon una firma rota no arranca, asi que se rehace.
        _run(["codesign", "--force", "--deep", "--sign", "-", str(built)])

        if app.exists():
            shutil.rmtree(app)
        app.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(built), str(app))

    # Finder cachea los iconos; tocar el bundle le avisa de que mire otra vez.
    app.touch()
    return app


def _is_ours(app: Path) -> bool:
    try:
        with (app / "Contents" / "Info.plist").open("rb") as f:
            return plistlib.load(f).get("CFBundleIdentifier") == BUNDLE_ID
    except (OSError, plistlib.InvalidFileException):
        return False


def _run(argv: list[str]) -> None:
    result = subprocess.run(argv, capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"{argv[0]} fallo: {(result.stderr or result.stdout).strip()}")


def _write_icon(target: Path) -> bool:
    """Icono con una forma de onda. Es cosmetico: si falta matplotlib
    (extra `audio`) o `iconutil`, la app se queda con el icono de applet.
    """
    if not shutil.which("iconutil") or not shutil.which("sips"):
        return False
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
        from matplotlib.patches import FancyBboxPatch
    except ImportError:
        return False

    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        png = tmpdir / "icon.png"

        fig = plt.figure(figsize=(10.24, 10.24), dpi=100)
        fig.patch.set_alpha(0)
        ax = fig.add_axes([0, 0, 1, 1])
        ax.set_xlim(0, 1)
        ax.set_ylim(0, 1)
        ax.axis("off")
        # Margen y radio de la plantilla de iconos de macOS (824 de 1024).
        ax.add_patch(FancyBboxPatch(
            (0.1, 0.1), 0.8, 0.8, boxstyle="round,pad=0,rounding_size=0.18",
            facecolor="#1b1e24", edgecolor="none",
        ))
        x = np.linspace(0.2, 0.8, 600)
        t = (x - 0.2) / 0.6
        envelope = np.clip(np.sin(np.pi * t), 0, None) ** 1.5
        y = 0.5 + 0.26 * envelope * np.sin(2 * np.pi * 9 * t) * np.cos(2 * np.pi * 1.3 * t)
        ax.plot(x, y, color="#7dd3a0", linewidth=14, solid_capstyle="round")
        fig.savefig(png, transparent=True)
        plt.close(fig)

        iconset = tmpdir / "AppIcon.iconset"
        iconset.mkdir()
        for size in (16, 32, 128, 256, 512):
            for scale in (1, 2):
                px = size * scale
                name = f"icon_{size}x{size}{'@2x' if scale == 2 else ''}.png"
                result = subprocess.run(
                    ["sips", "-z", str(px), str(px), str(png), "--out", str(iconset / name)],
                    capture_output=True,
                )
                if result.returncode != 0:
                    return False
        result = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset), "-o", str(target)], capture_output=True,
        )
        return result.returncode == 0 and target.exists()
