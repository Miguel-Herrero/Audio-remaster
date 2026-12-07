# Pruebas de separacion: que modelo usar

Registro de comparaciones a oido. Lo que importa en esta serie es que la pista
de voz castellana salga **limpia de efectos y musica**, porque se mezcla encima
de la M&E del Blu-ray: lo que se cuele se oye doble.

La conclusion vigente tambien sale en la nota de cada modelo de la pestaña
**Separar** de la UI (`remaster/msst_models.toml`).

## Conclusion vigente (dic. 2026)

**Uso normal: BS-Roformer. BandIt Plus, solo en cortes concretos.**

BandIt Plus es el que mejor separa la voz de los efectos, pero lo hace en tres
pistas (voz, musica, efectos), y eso complica mucho el montaje. BS-Roformer
saca voz + M&E, que es lo que encaja, y es suficientemente bueno. Donde deje
efectos en la voz, se pasa ese corte por BandIt Plus y se parchea.
(Decidido el 2026-12-07, tras las pruebas de abajo.)

| Modelo | Donde | Resultado |
|---|---|---|
| 🥇 **BS-Roformer 124 bands** (ver. 2026.07) | MVSep (y viperx en local) | **El de uso normal**: voz + M&E. Deja efectos en la voz: −22 dB de media, peor en algunos cortes |
| 🥈 BandIt Plus | MVSep (`sep_type` 36) y local | Separa mejor los efectos, pero en tres pistas. Para cortes concretos |
| Bandit v2 (castellano) | local | Se lleva parte de la voz a musica y efectos |

Matiz: es una sola prueba, con cortes dificiles de un episodio. Si un episodio
tiene problemas distintos (musica por encima de la voz mas que efectos),
vale la pena repetirla.

## 2026-12-06 — BS-Roformer 124 bands vs BandIt Plus vs Bandit v2

**Material:** `banco_es.flac`, los 10 cortes dificiles de `s03e05/00_sources/cuts`
(el tren, «para calmar los nervios», «recuerdo», «son ellos»…) concatenados con
2 s de silencio, 6 min 53 s, FLAC 24 bit / 48 kHz. Esta, con `marcas.txt` (donde
empieza cada corte) y las salidas locales, en
`~/Movies/_separaciones/prueba-124bands-vs-bandit/`.

**Ajustes en MVSep:** BS Roformer → 124 bands, overlap 50 %, set of stems Standard.

**Resultado (a oido, en MVSep):**
- **BandIt Plus**: el que mejor separa los efectos de la voz.
- **Bandit v2**: se lleva parte de la voz a los otros canales (musica/efectos).
- **BS-Roformer 124 bands**: deja algo de efectos en la pista Vocals. Es el
  mejor en SDR de musica (Multisong 12.33), pero esta entrenado con canciones,
  no con cine.

**Tiempos en local (CPU, este Mac):** Bandit v2 20 min, BandIt Plus 17,5 min para
los 6 min 53 s: unas 2,5–3 veces la duracion del audio. Un episodio entero
(~50 min) seria del orden de 2–2,5 h por modelo. Los dos Bandit van en CPU a la
fuerza (usan float64 y Metal no lo soporta).

**Coste en MVSep:** BandIt Plus tiene multiplicador 1, igual que BS Roformer: se
cobra 1 credito por minuto completo de audio, sin importar que saque 3 pistas.
Solo los «Ensemble» cuestan mas (x2, x4, x6). Un episodio de ~50 min ≈ 50
creditos: unos 0,85 $ con el pack de 10 $ (600 creditos). Sin creditos, el
limite gratuito es de 10 min y 100 MB por fichero, asi que un episodio entero
pide premium o trocearlo.

### Medido: BS-Roformer 124 bands frente a BandIt Plus (los dos de MVSep)

Sin una pista «correcta» con la que comparar, se mide lo que la voz de
BS-Roformer tiene **de mas** frente a la de BandIt Plus, y cuanto de ese
extra se explica con las pistas de efectos y de musica que separo BandIt
(minimos cuadrados, corte a corte). Confirma lo que se oyo:

- **Efectos colados en la voz de BS-Roformer: 22 dB por debajo de la voz de
  media.** Musica: 48 dB por debajo, despreciable. El problema son los
  efectos, no la musica.
- En varios cortes se lleva **todos** los efectos que BandIt aparto
  (ganancia ≈ 1): «curiosa como otras», «o el esta seguro», «para calmar los
  nervios», «hemos terminado».
- Los peores: **«recuerdo»**, con efectos tan fuertes como la voz, y
  **«son ellos»**, 10 dB por debajo.
- En los cortes del tren se cuela poco (unos 28–34 dB por debajo).

Para dar escala: la diferencia entre BandIt Plus en local y en MVSep (abajo)
es de −60 dBFS y solo en los primeros 6 s. Comparada con esta, despreciable.

### BandIt Plus en local vs en MVSep

A oido, la version local arrastraba algo de efectos en la voz al principio del
banco y la de MVSep no. Medido: **es el mismo modelo con los mismos pesos**. Las
dos voces coinciden entre 25 y 69 dB por debajo de la señal en todo el banco.
La diferencia se concentra en los primeros 6 s: la local tiene ahi un resto de
efectos de unos −60 dBFS, 27 dB por debajo de la voz (correlacion 0,53 con la
pista de efectos).

No es el relleno reflejado del principio (poner silencio delante no cambia
nada) ni el overlap (50 % frente a 75 % no lo iguala). Es numerico: MVSep
devuelve 44,1 kHz / 16 bit, asi que remuestrea por su cuenta, y probablemente corre
en GPU con media precision (suposicion: MVSep no lo documenta). Remuestrear antes con ffmpeg a 44,1 kHz / 16 bit lo
acerca (en 3–6 s la diferencia baja de −27 a −43 dB), pero no lo calca. En un
pasaje en el que el modelo duda, diferencias minimas en la entrada cambian
cuanto efecto se cuela. Las variantes estan en `diagnostico/`, dentro de la
carpeta de la prueba.

## En el pipeline

El paso `separate` ya deja elegir modelo (`remaster/sep_models.py`, `--sep-model`
o el panel del paso en la UI). Por defecto: BS-Roformer 124 bands en MVSep y
BS-Roformer viperx en local (el local de BandIt Plus va en CPU, unas 2,5 veces
la duracion).
Con BandIt Plus la voz sale de `speech` y el fondo va en dos pistas de REAPER,
MUSIC y FX, sin mezclar; con BS-Roformer, en una pista M&E.
