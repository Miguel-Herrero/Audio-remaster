# Changelog

Formato basado en [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
versionado con [SemVer](https://semver.org/lang/es/).

## [Unreleased]

### Added
- **Pestaña «Comparar»: qué vídeo y qué audio de cada idioma quedarse** entre
  varias descargas de la misma película. Integra `video-compare` (ficha
  técnica, sincronización por contenido, métricas de imagen y comparador) en
  `remaster/compare/` y le añade el audio: por idioma (castellano y latino
  separados por el título de la pista), mide loudness BS.1770, LRA, true peak,
  recortes, ancho de banda y corte de códec con pérdida, canales mudos y 5.1
  sintético; agrupa las pistas en «misma mezcla» o «versiones distintas»; da el
  desfase para unir el mejor audio a otro vídeo con `mkvmerge --sync`, y genera
  clips para escuchar A/B sin perder la escena. El informe recomienda vídeo,
  audio por idioma y qué archivos sobran. Los archivos pueden estar en un disco
  de red (el explorador lo marca) y los informes van siempre a disco local.
  En terminal: `remaster compare probe|analyze|render`. Endpoints
  `/api/compare/{places,browse,probe,run,reports}` y `/compare/<informe>/…`.
- **Montar la versión definitiva desde una comparativa.** Un panel en
  «Comparar» propone las pistas recomendadas (vídeo, audio por idioma,
  subtítulos) de todos los archivos y deja elegir, ordenar, renombrar y marcar
  por defecto; `mkvmerge` las junta en un MKV nuevo con el desfase medido
  (`--sync`) y después se comprueba que cada pista traída de otro archivo quedó
  en su sitio contra el audio del original. La comparativa guarda ahora el
  desfase de cada pista hacia cada vídeo posible, medido por el audio cuando se
  puede (al milisegundo) y por la imagen si no. En terminal:
  `remaster compare mux-options|mux`.
- **Corrección por tramos al montar.** Cuando el desfase de una pista cambia a
  lo largo de la película (deriva de ±0,02 %, trozos que faltan en cambios de
  rollo) y el archivo del vídeo trae el mismo doblaje, se mide contra él cada
  ~30 s, se ajustan tramos rectos separados por saltos y la pista se recoloca
  tramo a tramo en FLAC (remuestreo por tramo, silencio o recorte en los
  saltos), con una segunda medida de toda la película como comprobación. El
  mapa se guarda y `remaster compare retime` lo aplica a otros audios de la
  misma fuente (stems separados).

### Fixed
- **Lanzar solo el paso 11 fallaba con «Falta …mkv».** Sin `--name` (la UI
  no siempre lo manda), `remux4k` buscaba el 1080p con el nombre del Blu-ray.
  Ahora toma el MKV que dejo apuntado el ultimo `mux` y nombra el 4K igual.
- **El MKV 4K podia llevar el audio corrido.** El remaster 4K no siempre
  empieza en el mismo fotograma que el Blu-ray: en s03e02 su video va 1,001 s
  por delante (24 fotogramas), constante de principio a fin, y `remux4k` le
  metia el audio del mux de 1080p tal cual. Ahora `remux4k` mide el desfase
  correlando el audio que trae el 4K con el ingles del Blu-ray y lo corrige
  con `--sync` de mkvmerge: retrasa el video 4K y su subtitulo (o el audio,
  si el 4K fuera por detras), sin recortar nunca nada. Si la medida no es
  clara (correlacion debil o desfase que cambia a lo largo del episodio), el
  paso para en vez de adivinar.

### Added
- **Panel «Desfase del 4K» en el paso 11** de la UI: medir, ver el resultado
  y guardar el valor medido o uno puesto a mano. Lo guardado va a
  `.remaster/sync4k.json` y manda sobre la medida automatica. En terminal:
  `remaster sync4k <ep>` (medir), `--apply` (guardar lo medido),
  `--set <ms>` (a mano) y `--clear`. Endpoints
  `GET/POST /api/episodes/{code}/sync4k` y
  `POST /api/episodes/{code}/sync4k/measure`.

### Changed
- **BS-Roformer pasa a 🥇 y BandIt Plus a 🥈**, en la pestaña Separar y en
  el paso `separate`. BandIt Plus separa mejor los efectos, pero sus tres
  pistas complican mucho el montaje; BS-Roformer es suficientemente bueno, y
  BandIt Plus queda para cortes concretos. El modelo por defecto de MVSep
  pasa de BandIt Plus a BS-Roformer 124 bands, y BS-Roformer va primero en
  las listas.

### Added
- **`remaster app`: Remaster.app con doble clic.** Genera en `~/Applications`
  un applet que arranca la UI desde el repo y la abre en el navegador, sin
  terminal ni variables de entorno. Se queda en el Dock mientras la UI vive:
  clic en el icono vuelve a abrir la pestaña, salir de la app apaga la UI
  (avisando si hay una tarea en marcha) y «Apagar» desde la UI cierra la app.
  El log queda en `~/Library/Logs/remaster-ui.log`. Es un applet que se queda
  abierto y no un script que lanza y sale porque macOS termina lo que lanzo
  una app al cerrarse: con `nohup`, `setsid` o un job de launchd, el servidor
  moria a los dos segundos.
- **Pestaña «Cómo funciona»** en la UI: el proceso en cuatro tramos (preparar
  la carpeta, automático hasta el proyecto, tu parte en REAPER, revisar y
  terminar), el estado de `remaster doctor` en vivo, la lista de pasos (sacada
  de `/api/steps`, no copiada) y qué hacer si algo va mal.
- Boton **Apagar** y endpoints `GET /api/health`, `GET /api/doctor` y
  `POST /api/shutdown`. Apagar se niega con tareas en marcha: van en su propio
  grupo de procesos y se quedarian huerfanas.
- **Elegir el modelo del paso `separate`**, con `--sep-model` o desde su panel
  en la UI. Lista corta por backend en `remaster/sep_models.py`; el perfil fija
  el de por defecto (local: BS-Roformer viperx, MVSep: BS-Roformer 124 bands). Antes de
  ejecutar, la UI enseña el tiempo estimado (local, con el historial de esta
  maquina) o los creditos (MVSep, 1 por minuto completo y aviso si pasa de los
  10 min gratuitos) y pide confirmacion. Endpoints `GET /api/sep-models` y
  `GET /api/episodes/{code}/separate-estimate`.
- **BandIt Plus en el pipeline** (local via MSST y en MVSep): la voz sale de
  `speech` y el fondo queda en dos pistas de REAPER por idioma, MUSIC y FX, sin
  mezclar. Con BS-Roformer sigue la pista M&E unica. El render mutea o deja
  sonar las pistas que tenga cada proyecto.

### Fixed
- Cambiar de modelo de separacion no invalidaba la cache de `separate`: la
  clave solo tenia el backend. Ahora incluye el modelo y sus opciones. Los
  episodios separados antes se reconocen por la version de herramienta
  guardada y no se vuelven a separar.

## [2.3.0] - 2026-09-01

### Added
- **Pestana «Separar»**: un banco de pruebas para separar un audio suelto con
  un modelo concreto, sin pasar por el pipeline ni por un episodio. La UI gana
  un nav de dos vistas y lo que habia hasta ahora pasa a «Episodios».
  Nace de una necesidad concreta: el paso `separate` siempre usa el modelo
  fijado en el perfil, asi que no habia forma de escuchar que hace otro.
- Se apoya en [Music-Source-Separation-Training](https://github.com/ZFTurbo/Music-Source-Separation-Training)
  (MSST), que da acceso a arquitecturas que `audio-separator` no expone.
  **El clon de MSST se usa en solo lectura**: se leen sus configs y se ejecuta
  su `inference.py` con el interprete de su propio `venv`, pero no se escribe
  nunca dentro de su arbol, para que pueda seguir en `main` y actualizarse con
  `git pull`. Su ruta se indica con `MSST_REPO_DIR`, en el `.env` o desde la UI.
- **Bandit**, que en vez de voz/resto separa **dialogo / musica / efectos** —
  el reparto de una banda sonora, y el motivo principal de todo esto. Estan las
  dos versiones, con sus diferencias escritas en el catalogo en vez de elegir
  por ti: v2 trabaja a 48 kHz (los del pipeline, sin remuestreo) y v1 a 44.1 kHz
  pero con metricas publicadas (DnR 11.50).
- **Pesos por idioma para Bandit v2**: castellano, ingles y multilingue, ya
  descargados y convertidos. Salen de [Zenodo 12701995](https://zenodo.org/records/12701995),
  del paper *Remastering Divide and Remaster* (Netflix + Georgia Tech, 2024).
  Que el castellano sea uno de los seis idiomas publicados es una casualidad
  afortunada para este proyecto. Los otros cuatro (frances, aleman, mandarin,
  feroes) quedan documentados y comentados en el catalogo.
- `remaster/msst_models.toml`, un catalogo curado de diez modelos con lo que
  hace falta para invocarlos: `model_type`, config y checkpoint, que en MSST van
  acoplados. Ademas de Bandit y BS-Roformer, incluye modelos de restauracion
  utiles para material viejo: **quitar ruido de fondo** (SDR 27.99), **quitar
  reverberacion** (19.17) y **aislar publico y aplausos**.
  **Es ampliable sin tocar codigo**: un `msst_models.local.toml` junto al `.env`
  (o donde apunte `MSST_CATALOG`) se fusiona encima, sobrescribiendo por `id`.
- **Cada modelo dice a que frecuencia trabaja**, junto a las pistas que separa.
  Casi todos se entrenaron a 44,1 kHz: remuestrean lo que les des y devuelven
  los stems a esa frecuencia. Bandit v2 es el unico del catalogo que trabaja
  nativamente a 48 kHz, la del pipeline. Un test compara lo que declara el
  catalogo con el YAML de MSST, para que no se quede viejo al actualizar el repo.
- Comandos `remaster msst` y `remaster msst-fetch`, que es donde vive toda la
  logica: la UI solo los lanza, como con el resto del pipeline.
- **Estimacion de cuanto va a tardar**, antes de lanzar. Separar un episodio
  entero puede irse a horas y no habia forma de saberlo sin probar. El coste se
  modela como una recta — `tiempo = carga + ritmo * segundos_de_audio` —, porque
  cargar el modelo cuesta lo mismo con tres segundos que con una hora y solo la
  segunda parte crece.
- Los valores de partida de esa estimacion estan **medidos**, no supuestos, y
  viven en el catalogo junto a cada modelo. Pero a partir de la primera
  ejecucion **manda lo que tarda en tu maquina**: cada separacion se apunta en
  `~/.config/remaster/msst_timings.json` y, en cuanto hay dos duraciones
  distintas, la recta se reajusta por minimos cuadrados con tus propias medidas.
  La interfaz dice de donde sale la cifra («estimacion de fabrica» o «N
  ejecuciones tuyas»), que no es lo mismo. El historial se guarda por modelo,
  idioma y dispositivo: lo que tarda Bandit en CPU no dice nada de lo que
  tardara BS-Roformer en la GPU.
- **Cancelar un job**, que hasta ahora no se podia: un `run` largo solo se
  paraba matando el servidor. Vale para las dos vistas.
- `tests/test_msst.py`, `tests/test_msst_cli.py`, `tests/test_msst_fix.py`,
  `tests/test_msst_timing.py` y `tests/test_jobs.py`. 281 tests en total,
  frente a los 186 de la version anterior.

### Fixed
- **El log de la UI se movia solo al terminar cada fase.** `tqdm` y `ffmpeg`
  pintan el progreso con `\r` y sin salto de linea, y el lector iteraba por
  lineas: la barra parecia congelada. Ahora se lee con `read1` y `\r` reescribe
  la ultima linea, como en un terminal. El pipeline tambien lo nota.
- **Cancelar mataba al proceso equivocado.** Lo que consume la maquina
  (`inference.py`, `ffmpeg`, REAPER) es un nieto del proceso que lanza la UI;
  un terminate al hijo lo habria dejado corriendo. Se lanza con
  `start_new_session=True` y se mata el grupo entero, escalando a `SIGKILL`.
  La CLI ademas atiende `SIGTERM`, para que su directorio temporal se limpie
  igual al cancelar.
- El manejo de rutas `file://` que deja el Finder al arrastrar estaba dentro
  del endpoint de la carpeta base; ahora es un helper que usan las dos vistas.

### Notes
- **Bandit no puede usar la GPU de Apple.** La arquitectura registra buffers en
  `float64` y Metal no soporta doble precision: `model.to("mps")` aborta con
  «Cannot convert a MPS Tensor to float64». Los dos Bandit van marcados
  `cpu_only` en el catalogo y se les fuerza CPU sin que haya que descubrirlo
  fallando. El resto de modelos si usan MPS.
- Los pesos de Bandit v2 publicados en Zenodo son checkpoints de PyTorch
  Lightning enteros y **no cargan tal cual en MSST**: el cargador desenvuelve
  `state_dict` pero deja el prefijo `model.` en las claves, y su
  `load_state_dict` es estricto. `msst-fetch` aplica la conversion sola
  ([issue #41](https://github.com/ZFTurbo/Music-Source-Separation-Training/issues/41))
  y borra el original de 446 MB.
- Sobre el remuestreo a 44,1 kHz: **MVSEP hace exactamente lo mismo** — los
  stems generados con el pipeline hasta ahora tambien estan a 44,1 kHz. No es
  cosa de un backend ni del otro, es que estos modelos se entrenaron asi.
  Medido sobre material del proyecto, la banda que se pierde en el viaje
  48 -> 44,1 -> 48 (22-24 kHz) esta a -115 dBFS: el suelo de ruido digital.
  Por encima de 20 kHz ya no hay senal en una fuente de DVD de 1984, asi que
  no hay nada audible en juego.
- Medido tambien: los tiempos **crecen peor que lineal** con la duracion del
  audio, asi que la estimacion es un suelo y no una promesa. Se acepta a
  proposito, porque ajustar la recta con los tamanos que de verdad uses sale
  mejor que inventar una curva con dos puntos.
- El pipeline **no cambia**: para episodios de 50 minutos MVSEP sigue siendo
  mas rapido y el paso `separate` se queda como estaba. Esta pestana es para
  pruebas con audio corto.

## [2.2.0] - 2026-08-31

### Added
- La UI web se rehace entera. La anterior era un andamio: una tabla, dos
  desplegables con los nombres tecnicos de los pasos y un `<pre>` con el log
  crudo. No se podia saber que iba a hacer «Ejecutar» sin haber escrito el
  pipeline.
- **Timeline** como pieza central: un nodo numerado por paso, unidos por una
  linea punteada que se vuelve solida al completarse, de modo que el
  recorrido hace de barra de progreso. Cada nodo lleva su estado (pendiente,
  en curso, hecho, sin cambios, omitido con motivo, error), su duracion, que
  hace el paso y **que salvaguarda tiene**. El rango a ejecutar se elige
  pulsando nodos (clic = uno; mayusculas = rango), en vez de con dos
  desplegables.
- El estado inicial sale del manifiesto, asi que el timeline esta poblado
  nada mas abrir el episodio. Un paso con varias entradas (`extract:es`,
  `extract:en`, `separate:en`…) cuenta como uno solo y suma duraciones;
  `ingest` y `verify`, que no escriben en el manifiesto, se deducen de lo que
  dejan en disco.
- **La carpeta base se elige desde el navegador** (`GET`/`POST /api/root`) y se
  recuerda entre arranques en `~/.config/remaster/ui.json`, junto con las
  ultimas usadas. Se puede escribir la ruta o arrastrar la carpeta desde el
  Finder. Ya no hace falta `REMASTER_MOVIES_DIR` ni `--movies-dir`, que pasan
  a fijar solo por donde se empieza la primera vez.
- **El token de MVSEP se mete en la UI**, no en una variable de entorno. Se lee
  de `.env` al arrancar y se puede guardar ahi con un check. La API nunca
  devuelve el token, solo si esta puesto y de donde sale; al ejecutar se pasa
  al subproceso por entorno y nunca por argumentos, que `ps` enseña a
  cualquiera. Nuevo `remaster/web/envfile.py`: escribir una clave preserva
  comentarios y orden del fichero. `.env` va a `.gitignore`.
- **Paneles contextuales**: la calibracion manual y el re-analisis dejan de ser
  secciones sueltas siempre visibles y aparecen bajo el nodo del paso al que
  pertenecen, solo cuando ese paso esta en el rango elegido. La calibracion
  ademas solo sale si `align` ya ha corrido — antes no hay nada que corregir.
  El nombre del fichero final (`--name`) sale bajo `mux`, con vista previa.
- **Las salvaguardas se ven antes de pulsar.** Se extrae de `_guard_hand_edits`
  un `project_hand_edited()` reutilizable; la lista de episodios lo expone y
  la UI marca «editado a mano». Si el rango incluye `project` con el `.RPP`
  tocado, el nodo se pinta en rojo con la alternativa, en vez de que te
  enteres por el error al intentarlo.
- `remaster run --events <fichero>`: traza NDJSON con una linea por transicion
  de paso (`remaster/events.py`). La UI la usa para el timeline en vez de
  parsear la salida de `rich`, que esta pensada para leerse, no para
  maquinas. Sin la opcion es un no-op y la CLI se comporta igual que antes.
- `remaster/steps_meta.py`: que hace cada paso y que protege, en una linea.
  Fuente unica — `STEP_ORDER` se deriva de ahi, asi que no se puede añadir un
  paso sin explicarlo. Se sirve por `GET /api/steps`.
- Los episodios pasan de filas de tabla a tarjetas con anillo de progreso y
  distintivos de lo que hay hecho («editado a mano», informe, MKV). Los mismos
  distintivos, con enlaces al informe y al grafico de sync, encabezan el
  episodio abierto.
- El rango que se propone al abrir un episodio es «lo que falta»; si no falta
  nada, `verify` a secas, que es el bucle de trabajo real (editar en REAPER ⇄
  revisar). Antes se seleccionaban los once pasos y se abrian los cuatro
  paneles a la vez, que es el amontonamiento del que se venia.
- Tema claro/oscuro con interruptor (oscuro por defecto), enlace directo a un
  episodio por `#codigo`, atajos de teclado, avisos al terminar y textos
  utiles cuando no hay nada que enseñar.
- `tests/test_ui_contract.py`: aqui no hay tests de JS, pero los puntos donde
  el HTML y el paquete acuerdan un vocabulario si se comprueban leyendo el
  fichero, y son justo donde las cosas se rompen sin fallar. Todo `outcome`
  que emita la traza tiene que tener estado visual, y todo estado visual su
  glifo y su regla CSS.

### Changed
- **`verify` pasa a ser un paso mas**, entre `project` y `render`, que es
  justo donde cae: entre generar el proyecto y renderizarlo esta el rato en
  el que lo editas a mano. Nunca corta el pipeline — es un informe, no una
  puerta. Sin medida de REAPER se omite diciendo por que, en vez de dar un
  analisis parcial sin avisar; el analisis parcial sigue estando en
  `remaster verify --no-stats`, pero pedirlo es ahora una decision explicita.
  Desaparece de la UI el check «sin medir».
- El log de la UI ya no sale con codigos ANSI en crudo (`[1mverify[0m`):
  al subproceso se le pide que no coloree y se le da mas ancho que los 80
  que asume al no hablar con un terminal.

## [2.1.0] - 2026-08-30

### Added
- `remaster verify <episodio>`: re-analiza el proyecto TAL COMO queda tras
  editarlo a mano en REAPER. Lee el `.RPP` (no `loudness.json`) y compara el
  nivel resultante de cada item contra EN VOX, en vez de comprobar de qué
  fichero sale cada uno — rellenar huecos con otra fuente es parte del
  flujo, no un fallo. Detecta el caso en que un trozo del inglés puesto en
  su sitio recibe encima la envolvente de compensación del castellano
  ("ganancia doble"). Con el `render_stats.html` de un dry run añade la
  medida post-FX: LUFS-I global, pico real, deriva por ventanas de 2 min,
  puntos sueltos más desviados, y un A/B que dice si la envolvente sigue
  ayudando tras re-sincronizar.
- Informe en `.remaster/verify.json` y `.remaster/verify.html`. Empieza por
  «Qué tengo que hacer»: cada hallazgo traducido a una instrucción concreta
  en lenguaje llano (qué pasa, por qué importa y los pasos exactos en
  REAPER, con los tramos y los dB de cada uno). El detalle técnico queda
  debajo, plegado. Detecta además si el proyecto se guardó después de la
  última medida y, en ese caso, lo primero que pide es volver a medir.
- Botón «Re-analizar tras sincronizar a mano» en la UI web, con el estado de
  la última medida detectada y las instrucciones para obtenerla (en REAPER:
  seleccionar las pistas y ejecutar la acción «Calculate loudness of selected
  tracks via dry run render»).
- Lector de `.RPP` (`remaster/reaper/rpp_read.py`) y de `render_stats.html`
  de REAPER (`remaster/reaper/render_stats.py`).
- Claves de perfil `[loudness] peak_ceiling_dbfs`, `verify_tolerance_db` y
  `verify_item_tolerance_db`.

### Changed
- `<ep>_render.RPP` pasa a **derivarse** de `<ep>.RPP` en el paso `render`,
  en vez de escribirse aparte en el paso `project`.
- El nombre del fichero final se pasa entero, sin interpolar nada:
  `--name "Las aventuras de Sherlock Holmes (1984) S02E06 El problema final"`.
  Sustituye a `--episode-title` y `--series-title`, y deja sin uso la clave
  `series_title` del perfil (eliminada). Antes se componía como
  `<serie> <SxxExx> <título>`, lo que fijaba tanto el orden como la
  presencia de las tres partes: no había forma de cambiar el nombre de la
  serie sin tocar el TOML, ni de nombrar una película. Ahora `naming.py`
  solo añade los corchetes (`[1080p AVC] [FLAC ...] [Subs ...]`), que sí
  salen de lo detectado. Sin `--name` se sigue conservando el nombre del
  Blu-ray tal cual; el título interno del MKV, si no se da `--title`,
  pasa a ser el propio `--name`.

### Fixed
- El paso `project` ya no puede sobrescribir un `<ep>.RPP` editado a mano.
  El riesgo era real y no hipotético: la ganancia global es uno de los
  parámetros del paso y cambia sola al recalcular `loudness`, así que
  bastaba con eso para que el paso se considerase desactualizado y
  reescribiera el proyecto encima de horas de sync manual. Ahora compara el
  hash del fichero con el que el manifiesto registró al escribirlo y, si no
  coincide, aborta explicando cómo continuar. Con `--force` procede, pero
  guardando antes una copia con marca de tiempo.
- El render usaba un `<ep>_render.RPP` congelado en el momento de generarlo,
  así que ignoraba por completo las ediciones manuales. Medido en s03e01:
  352 items en el proyecto editado frente a 25 en el de render, con día y
  medio de trabajo entre uno y otro. Ahora se deriva del editado justo antes
  de renderizar, copiándolo línea a línea y forzando solo el destino/formato
  de render y el mute de las pistas que no deben sonar — de modo que una
  pista nueva que añada el usuario entra en el render. No se renderiza el
  editado directamente porque lleva los ajustes del diálogo de Render que
  haya dejado el usuario (en s03e01 apuntaban a `hudson_risa.flac`).
- La protección de pico medía el pico sobre el downmix a mono, que esconde
  hasta 6 dB de un transitorio presente en un solo canal. Medido en
  `es_vocals.flac` de s03e01: pico real -2.6 dBFS, pico del mono -5.2 dBFS.
  Ese error de 2.6 dB llegaba entero a la ganancia global — que es justo la
  que debía impedir el recorte — y dejaba el render con 0.8 dB de margen
  donde el código creía tener 6. Ahora el pico se mide por frames sobre
  todos los canales (`load_mono_and_peak_frames`), tanto en la ganancia
  global como en la protección por escena.

## [2.0.0] - 2026-08-29

### Added
- Pipeline determinista completo (`remaster` package): ingest, extract, retime,
  separate, align, loudness, project, render, mux, remux4k.
- CLI (`remaster doctor|run|step|status|clean|calibrate|notes|ui`) con
  reanudación por pasos vía manifiesto (`.remaster/manifest.json`: hashes de
  entrada, parámetros, versiones de herramientas).
- Clasificación automática de fuentes por contenido (`remaster/sources.py`):
  DVD castellano, Blu-ray de referencia, remaster 4K opcional (solo vídeo).
- Sincronización automática ES↔EN por GCC-PHAT con detección de deriva
  (`remaster/audio/xcorr.py`), corregida por cortes en silencio, no por
  time-stretch.
- Calibración manual de sync (2 puntos exactos o N puntos por mínimos
  cuadrados) vía `remaster calibrate` y `/api/calibrate`.
- Igualación de sonoridad LUFS global y por escena, con límite de ganancia
  segura por pico (`remaster/audio/lufs.py`).
- Backend de separación de stems intercambiable: local (`audio-separator`,
  offline) o MVSEP (remoto).
- Generador de proyectos REAPER (`.RPP`) determinista desde dataclasses, sin
  sesión interactiva de REAPER ni `reapy`: preset ReaEQ "Holmes_1.0.1"
  embebido, envolvente de volumen por escena, FX ReaFir (Cockos) incluido
  desactivado y listo para captura manual de perfil de ruido.
- Render headless vía `REAPER -renderproject`.
- Mux final a MKV con orden de pistas fijo (vídeo, ES, EN, JA, subs) y
  nombrado de fichero final configurable (`--episode-title`/`--series-title`)
  siguiendo la convención `<serie> <SxxExx> <título> - [<altura>p <códec>]
  [FLAC <idiomas>] [Subs <idiomas>]`.
- Remux opcional del vídeo por el remaster 4K, sin re-codificar.
- UI web local (FastAPI) como capa fina sobre la CLI: estado de episodios,
  lanzar ejecuciones, calibrado manual colapsable, previsualización de
  `align.png`.
- Suite de tests unitarios (pytest) cubriendo fuentes, retiming, xcorr,
  loudness, generación de `.RPP` (snapshot determinista), mux y nombrado.

### Changed
- Sustituye el flujo manual/`reapy_boost` de la rama `automation-steps` por
  un pipeline reproducible de carpeta a MKV.

### Fixed
- Corrige la premisa invertida y los ejemplos de CLI obsoletos del README.
- Corrige la documentación de origen del audio inglés en
  `SH1984/v1.0.1.md` (venía del Blu-ray, no del remaster 4K).
