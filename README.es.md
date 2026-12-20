# Audio-remaster

*[English](README.md) | Español*

Pipeline determinista para reconstruir el audio de *Sherlock Holmes (1984)*: separa el dialogo en castellano de un DVD y lo remonta sobre la musica y efectos del Blu-ray, sincronizado al frame rate del Blu-ray, con render en REAPER y mux final a MKV.

Dado un episodio (una carpeta con las fuentes de video dentro), `remaster` extrae los audios, corrige el frame rate, separa los stems (dialogo vs musica+efectos), sincroniza y ajusta el loudness automaticamente, genera el proyecto REAPER, renderiza y mezcla el MKV final — todo reanudable y reproducible.

Ver [`SH1984/v2.0.0.md`](SH1984/v2.0.0.md) para el diseño del proceso, y [`SH1984/v1.0.0.md`](SH1984/v1.0.0.md) / [`v1.0.1.md`](SH1984/v1.0.1.md) / [`v1.1.0.md`](SH1984/v1.1.0.md) para el registro historico de como se hacia a mano.

## Requisitos

- macOS con Apple Silicon (probado en arm64).
- [REAPER](https://www.reaper.fm/download.php) instalado en `/Applications`.
- `ffmpeg`/`ffprobe` y `mkvtoolnix` (`mkvmerge`, `mkvextract`): `brew install ffmpeg mkvtoolnix`.
- Python 3.12 y [`uv`](https://docs.astral.sh/uv/).

`remaster doctor` comprueba todo esto (y con `--fix` propone los comandos de instalacion, pidiendo confirmacion antes de ejecutar nada).

## Instalacion

```bash
uv sync --extra audio                              # nucleo del pipeline
uv sync --extra audio --extra local-separation      # + separacion local (offline)
uv sync --extra audio --extra ui                    # + UI web local
```

## Carpeta de episodio

El pipeline usa la misma convencion de carpetas que ya se usaba a mano:

```
~/Movies/s03e01/
  00_sources/    # aqui van los ficheros de video de origen (DVD + Blu-ray + 4K opcional)
  01_stems/      # generado: separacion de stems
  02_finals/     # generado: render de REAPER
  s03e01/        # generado: proyecto REAPER (s03e01.RPP + s03e01_render.RPP)
  .remaster/     # generado: manifest.json, align.json, align.png
```

Solo hace falta poner en `00_sources/` los ficheros de video de origen (el rip del DVD y el Blu-ray; el remaster 4K es opcional — si esta, el ultimo paso rehace el MKV con su video y corrige el desfase entre el 4K y el Blu-ray, ver mas abajo). El pipeline detecta el rol de cada fichero por su contenido (idiomas de audio, codecs, resolucion) — no hace falta indicar indices de pista salvo en casos raros (`--es-track`, `--en-track`, etc.).

## Uso

La forma facil, sobre todo si hace tiempo que no lo usas:

```bash
uv run remaster app        # una vez: crea ~/Applications/Remaster.app
```

Arrastra **Remaster.app** al Dock. Al abrirla arranca la UI y se abre en el
navegador; la pestaña **Cómo funciona** recuerda el proceso entero y comprueba
las herramientas. Salir de la app (o el boton «Apagar» de la UI) la para. Si
mueves el repo, vuelve a ejecutar `remaster app`.

Sin la app:

```
REMASTER_MOVIES_DIR=~/Movies uv run remaster ui
```

```bash
remaster doctor                          # comprobar herramientas
remaster sources ~/Movies/s03e01         # ver que detecta, sin tocar nada
remaster run ~/Movies/s03e01             # pipeline completo, de punta a punta
remaster status ~/Movies/s03e01          # que pasos hay hechos y cuando
remaster notes ~/Movies/s03e01           # generar <ep>/NOTES.md desde lo que se ejecuto
remaster ui                              # UI web local (necesita --extra ui)
remaster app                             # crear Remaster.app para abrir la UI con doble clic
```

Por tramos, con reanudacion real (los pasos anteriores al `--from` no se recalculan, se localizan por convencion de nombre):

```bash
remaster run ~/Movies/s03e01 --to project        # hasta generar el .RPP, sin renderizar
# ... editas el .RPP a mano si hace falta (parchear huecos, ReaFir) ...
remaster run ~/Movies/s03e01 --from render        # renderiza y mezcla desde ahi
```

`--force` re-ejecuta un tramo aunque el manifiesto diga que esta al dia (por ejemplo, tras cambiar un parametro que el pipeline no detecta automaticamente).

## Backend de separacion

`--separator local` separa en la propia maquina (offline, sin token). `--separator mvsep` usa el servicio hospedado — necesita `MVSEP_API_TOKEN` en el entorno (nunca por linea de comandos, para no dejarlo en el historial de shell).

Cada backend tiene una lista corta de modelos (`remaster/sep_models.py`) y el perfil fija el de por defecto (`[separation.local]` / `[separation.mvsep]`). Se elige otro con `--sep-model` o desde el panel del paso en la UI, que antes de lanzar enseña cuanto tardara (local) o cuantos creditos gasta (MVSep) y pide confirmacion:

| Modelo | Backend | Pistas en REAPER |
|---|---|---|
| 🥇 `mvsep_bs_roformer_124` (por defecto en MVSep) | mvsep | voz + M&E |
| 🥇 `bs_roformer_viperx` (por defecto en local) | local (~4× la duracion) | voz + M&E |
| `mvsep_bs_roformer_2025_07` | mvsep | voz + M&E |
| 🥈 `mvsep_bandit_plus` | mvsep | voz + MUSIC + FX |
| 🥈 `bandit_plus` | local (CPU, ~2,5× la duracion) | voz + MUSIC + FX |

**Regla: BS-Roformer para el episodio entero; BandIt Plus solo para cortes concretos.** BandIt Plus separa mejor los efectos de la voz, pero sus tres pistas complican mucho el montaje. BS-Roformer es suficientemente bueno, y donde deje efectos en la voz se pasa ese corte por BandIt Plus (pestaña **Separar**) y se parchea en REAPER.

Con BandIt Plus la musica y los efectos van en pistas separadas, sin mezclar: EN MUSIC y EN FX suenan en el render, ES MUSIC y ES FX quedan muteadas. Cambiar de modelo invalida la cache de `separate` y vuelve a separar; los episodios separados antes de poder elegir modelo se reconocen y no se repiten. Las pruebas que hay detras: `SH1984/pruebas-separacion.md`.

## Desfase del remaster 4K

El remaster 4K no siempre empieza en el mismo fotograma que el Blu-ray (en s03e02 va 1,001 s por delante), asi que `remux4k` no puede meterle el audio tal cual. Lo mide correlando el audio que trae el 4K (el ingles original; solo se usa para medir, no va al MKV) con el ingles del Blu-ray, y lo corrige con `--sync` de mkvmerge retrasando el video 4K y su subtitulo — o el audio, si el 4K fuera por detras: nunca se recorta nada.

- Sin nada guardado, `remux4k` mide solo y, si la medida es clara, la guarda en `.remaster/sync4k.json` y la aplica. Si no lo es (correlacion debil o un desfase que cambia a lo largo del episodio), para y pide decidir.
- Para medir o corregir a mano: panel «Desfase del 4K» del paso 11 en la UI, o `remaster sync4k <ep>` (`--apply` guarda lo medido, `--set <ms>` un valor a mano, `--clear` lo borra). Positivo = el 4K va por delante.
- Cambiar el valor guardado hace que `remux4k` se rehaga en la siguiente ejecucion.

## Laboratorio de separacion

La UI tiene una segunda pestana, **Separar**, para probar modelos sobre un
audio suelto sin pasar por el pipeline. Es donde se compara antes de decidir:
cualquier modelo de MSST, no solo los que el paso `separate` sabe meter en
REAPER.

Se apoya en [Music-Source-Separation-Training](https://github.com/ZFTurbo/Music-Source-Separation-Training)
(MSST), que hay que clonar aparte y **no se modifica**: se leen sus configs y
se ejecuta su `inference.py` con el interprete de su propio `venv`. Puede
quedarse en `main` y actualizarse con `git pull` sin romper nada de aqui.

```bash
git clone https://github.com/ZFTurbo/Music-Source-Separation-Training
cd Music-Source-Separation-Training
python3 -m venv venv && venv/bin/pip install -r requirements.txt
```

Y en el `.env` de este repo (o desde la propia UI):

```
MSST_REPO_DIR=/ruta/a/Music-Source-Separation-Training
MSST_OUTPUT_DIR=~/Movies/_separaciones
```

Lo interesante para material de cine y TV es **Bandit**, que en vez de
voz/resto separa **dialogo / musica / efectos**, y que en Bandit v2 tiene pesos
entrenados por idioma (castellano, ingles, multilingue). El catalogo trae
ademas modelos de restauracion: quitar ruido de fondo, quitar reverberacion y
aislar publico.

Tambien desde la terminal:

```bash
remaster msst escena.flac --model bandit_v2 --lang spa
remaster msst-fetch mel_band_roformer_kj        # descarga los pesos que falten
```

Los modelos salen de `remaster/msst_models.toml`. Para anadir uno propio no
hace falta tocar el codigo: crea `msst_models.local.toml` junto al `.env` (o
apunta `MSST_CATALOG` donde quieras) y sus entradas se fusionan encima,
sobrescribiendo por `id`.

Antes de lanzar, la interfaz dice **cuanto va a tardar**. La primera vez es
una estimacion de fabrica; a partir de ahi se ajusta a lo que de verdad tarda tu
maquina, porque cada ejecucion se apunta en
`~/.config/remaster/msst_timings.json` y la recta se recalcula con tus medidas.
El historial va por modelo, idioma y dispositivo.

Cada modelo indica **a que frecuencia trabaja**. Casi todos se entrenaron a
44,1 kHz y devuelven los stems a esa frecuencia, remuestreando lo que les des
(MVSEP hace lo mismo). Con material de cine y TV no hay nada audible en juego:
por encima de 20 kHz una fuente de DVD ya no tiene senal. Bandit v2 es el unico
del catalogo que trabaja nativamente a 48 kHz.

**Bandit corre en CPU a la fuerza**: la arquitectura usa `float64` y Metal no
lo soporta, asi que con audio largo tarda. Para eso esta el boton de cancelar,
que ademas mata el arbol de procesos entero y no solo el hijo directo.

## Comparar versiones

La pestana **Comparar** (y `remaster compare`) es para cuando tienes varias
descargas de la misma pelicula y quieres saber **con que video quedarte y que
pista de audio de cada idioma**. Viene de la herramienta `video-compare` y le
anade la comparacion de audio.

- Eliges los archivos con un explorador de carpetas del propio servidor (el
  navegador no da la ruta real de un fichero). Pueden estar en un **disco de
  red** montado (p. ej. el mini-pc por SMB en `/Volumes/minipc-data`): funciona
  igual, solo que tarda mas. Valen videos y audios sueltos (`.flac`, `.ac3`,
  `.dts`, `.mka`…).
- **Video** (si hay dos o mas): sincronizacion por contenido aunque las
  ediciones tengan metraje distinto, metricas de detalle, grano y bloques, y un
  comparador de fotogramas y recortes.
- **Audio por idioma**: en 6 fragmentos de 30 s en los mismos instantes de la
  pelicula mide loudness (BS.1770), true peak, recortes, hasta donde llegan los
  agudos y si hay un corte de codec con perdida (un «sin perdida» que viene de un
  AC-3 se delata), canales mudos o 5.1 sintetico. Agrupa las pistas en
  **misma mezcla** (quedate la mejor) o **versiones distintas** (otro doblaje o
  mezcla: decide tu oido), con clips para escucharlas A/B sin perder la escena.
- **Que quedarse**: mejor video, mejor pista de cada idioma, el desfase para
  unirla con `mkvmerge --sync` si esta en otro archivo, y que archivos sobran.

### Montar la version definitiva

Desde la lista de comparativas, **montar…** abre un panel con todas las pistas
de video, audio y subtitulos de los archivos comparados, ya marcadas segun la
recomendacion (mejor video, mejor audio de cada idioma, subtitulos de esos
idiomas). Se pueden marcar, ordenar, renombrar, elegir cual va por defecto y
retocar el desfase. `mkvmerge` las junta en un MKV nuevo sin recodificar; los
originales no se tocan.

- El desfase de cada pista hacia el video elegido sale de la comparativa:
  contra la misma pista si el archivo del video la tiene (al milisegundo), o a
  traves de otra pista del mismo archivo que si la tenga, o por la imagen (±1
  fotograma). Los subtitulos van con la imagen. Un audio suelto sin video se
  situa por la musica y los efectos que comparte con otra pista, aunque sea de
  otro idioma.
- Un **desfase constante** va con `--sync`, sin recodificar.
- **Por tramos**, si el desfase cambia a lo largo de la pelicula (deriva lenta,
  trozos que faltan en cambios de rollo) y el archivo del video trae el mismo
  doblaje como referencia: se mide cada ~30 s contra ella, se ajustan tramos
  rectos separados por saltos, y la pista se recoloca tramo a tramo
  (remuestreo por el factor de cada tramo, silencio donde falta material,
  recorte donde sobra). Entra en FLAC: el audio decodificado tal cual. Luego se
  vuelve a medir en toda la pelicula. El panel lo marca solo cuando hace falta.
  Sin esa referencia, o a otra velocidad (PAL), se avisa y no se propone.
- El **mapa de tramos** queda en `<informe>/tramos-<pista>.json` y vale para
  cualquier audio derivado de la misma pista, p. ej. sus voces separadas con
  MVSep: `remaster compare retime <informe> v1.a0 voces.flac voces.tramos.flac`.
- Al acabar se **comprueba** el resultado: cada pista que vino de otro archivo
  tiene que ser su original desplazado lo previsto (o, por tramos, caer encima
  de su referencia) y, si el archivo del video
  trae ese idioma, caer encima de el (si no, dice cuanto y que desfase probar).
  Contra otro idioma no se juzga: cada doblaje tiene su propia mezcla y salen
  decenas de ms aunque todo este bien. `remaster compare mux <informe>
  --check-only` repite la comprobacion.
- Las carpetas de Blu-ray hay que pasarlas antes a MKV.

```bash
remaster compare mux-options ~/Movies/_comparativas/pelicula   # la propuesta, en JSON
remaster compare mux ~/Movies/_comparativas/pelicula            # monta segun mux.json
```

Los informes van a `~/Movies/_comparativas/<nombre>/` (o a
`COMPARE_OUTPUT_DIR` en el `.env`), siempre en disco local. Si se corta (p. ej.
se desmonta el disco de red), repetir la comparativa sigue donde iba.

```bash
remaster compare probe "/Volumes/minipc-data/downloads/complete/Pelicula"
remaster compare analyze peli.1080p.mkv peli.2160p.mkv castellano.flac --name "Pelicula (1999)"
```

Para que la comparativa lea los archivos en local, se puede ejecutar la UI en
la maquina donde estan (`remaster ui --host 0.0.0.0`) y abrirla desde el Mac:
las rutas del explorador son las de esa maquina.

## Desarrollo

```bash
uv sync --extra audio --extra local-separation --extra ui --extra dev
uv run pytest
```

## Licencia

GPL-3.0. Ver [`LICENSE`](LICENSE).
