# Audio-remaster

*English | [Español](README.es.md)*

A deterministic pipeline that rebuilds the Spanish audio of *Sherlock Holmes (1984)*. It separates the Spanish dialogue from a DVD and lays it over the music and effects from the Blu-ray, in sync with the Blu-ray's frame rate, renders it in REAPER and muxes the final MKV.

Given an episode (a folder with the source videos inside), `remaster` extracts the audio tracks, fixes the frame rate, separates the stems (dialogue vs. music and effects), syncs them and sets loudness automatically, generates the REAPER project, renders it and muxes the final MKV. Every step is resumable and reproducible.

See [`SH1984/v2.0.0.md`](SH1984/v2.0.0.md) for the design of the process, and [`SH1984/v1.0.0.md`](SH1984/v1.0.0.md) / [`v1.0.1.md`](SH1984/v1.0.1.md) for the history of how it used to be done by hand. These design notes are in Spanish.

## Requirements

- macOS on Apple Silicon (tested on arm64).
- [REAPER](https://www.reaper.fm/download.php) installed in `/Applications`.
- `ffmpeg`/`ffprobe` and `mkvtoolnix` (`mkvmerge`, `mkvextract`): `brew install ffmpeg mkvtoolnix`.
- Python 3.12 and [`uv`](https://docs.astral.sh/uv/).

`remaster doctor` checks all of this (and with `--fix` it proposes the install commands, asking for confirmation before running anything).

## Installation

```bash
uv sync --extra audio                              # pipeline core
uv sync --extra audio --extra local-separation      # + local (offline) separation
uv sync --extra audio --extra ui                    # + local web UI
```

## Episode folder

The pipeline uses the same folder convention that was used by hand:

```
~/Movies/s03e01/
  00_sources/    # source video files go here (DVD + Blu-ray + optional 4K)
  01_stems/      # generated: stem separation
  02_finals/     # generated: REAPER render
  s03e01/        # generated: REAPER project (s03e01.RPP + s03e01_render.RPP)
  .remaster/     # generated: manifest.json, align.json, align.png
```

Only the source videos go in `00_sources/` (the DVD rip and the Blu-ray. The 4K remaster is optional: if present, the last step rebuilds the MKV with its video and corrects the offset between the 4K and the Blu-ray, see below). The pipeline works out the role of each file from its content (audio languages, codecs, resolution), so track indices are only needed in rare cases (`--es-track`, `--en-track`, etc.).

## Usage

The easy way, especially if you haven't used it in a while:

```bash
uv run remaster app        # once: creates ~/Applications/Remaster.app
```

Drag **Remaster.app** to the Dock. Opening it starts the UI in the browser. The **Cómo funciona** (how it works) tab walks through the whole process and checks the tools. Quitting the app (or the «Apagar» button in the UI) stops it. If you move the repo, run `remaster app` again.

Without the app:

```
REMASTER_MOVIES_DIR=~/Movies uv run remaster ui
```

```bash
remaster doctor                          # check the tools
remaster sources ~/Movies/s03e01         # show what it detects, without touching anything
remaster run ~/Movies/s03e01             # the full pipeline, end to end
remaster status ~/Movies/s03e01          # which steps are done and when
remaster notes ~/Movies/s03e01           # generate <ep>/NOTES.md from what was run
remaster ui                              # local web UI (needs --extra ui)
remaster app                             # create Remaster.app to open the UI with a double click
```

In stages, with real resumption (steps before `--from` are not recomputed, they are found by naming convention):

```bash
remaster run ~/Movies/s03e01 --to project        # up to the .RPP, without rendering
# ... edit the .RPP by hand if needed (patch gaps, ReaFir) ...
remaster run ~/Movies/s03e01 --from render        # render and mux from there
```

`--force` re-runs a stage even if the manifest says it is up to date (for example, after changing a parameter the pipeline does not detect on its own).

## Separation backend

`--separator local` separates on the machine itself (offline, no token). `--separator mvsep` uses the hosted service and needs `MVSEP_API_TOKEN` in the environment (never on the command line, so it doesn't end up in the shell history).

Each backend has a short list of models (`remaster/sep_models.py`) and the profile sets the default (`[separation.local]` / `[separation.mvsep]`). Pick another with `--sep-model` or from the step's panel in the UI, which shows before launching how long it will take (local) or how many credits it spends (MVSep) and asks for confirmation:

| Model | Backend | Tracks in REAPER |
|---|---|---|
| 🥇 `mvsep_bs_roformer_124` (MVSep default) | mvsep | voice + M&E |
| 🥇 `bs_roformer_viperx` (local default) | local (~4× the duration) | voice + M&E |
| `mvsep_bs_roformer_2025_07` | mvsep | voice + M&E |
| 🥈 `mvsep_bandit_plus` | mvsep | voice + MUSIC + FX |
| 🥈 `bandit_plus` | local (CPU, ~2.5× the duration) | voice + MUSIC + FX |

**Rule: BS-Roformer for the whole episode, BandIt Plus only for specific cuts.** BandIt Plus separates effects from voice better, but its three tracks make the edit much harder. BS-Roformer is good enough, and where it leaves effects in the voice, that cut goes through BandIt Plus (**Separar** tab) and gets patched in REAPER.

With BandIt Plus, music and effects go on separate tracks, unmixed: EN MUSIC and EN FX play in the render, ES MUSIC and ES FX stay muted. Changing the model invalidates the `separate` cache and separates again. Episodes separated before the model could be chosen are recognized and not repeated. The tests behind these choices: `SH1984/pruebas-separacion.md` (in Spanish).

## 4K remaster offset

The 4K remaster does not always start on the same frame as the Blu-ray (in s03e02 it is 1.001 s ahead), so `remux4k` can't just drop the audio in. It measures the offset by correlating the 4K's own audio (the original English, used only for measuring, it doesn't go into the MKV) with the Blu-ray's English, and corrects it with mkvmerge's `--sync`, delaying the 4K video and its subtitle, or the audio if the 4K is behind. Nothing is ever cut.

- With nothing saved, `remux4k` measures on its own and, if the measurement is clear, saves it to `.remaster/sync4k.json` and applies it. If it isn't (weak correlation or an offset that changes through the episode), it stops and asks for a decision.
- To measure or correct by hand: the «Desfase del 4K» panel of step 11 in the UI, or `remaster sync4k <ep>` (`--apply` saves the measurement, `--set <ms>` a manual value, `--clear` removes it). Positive means the 4K is ahead.
- Changing the saved value makes `remux4k` run again on the next execution.

## Separation lab

The UI has a second tab, **Separar** (separate), to try models on a standalone audio file without going through the pipeline. It's where models are compared before deciding: any MSST model, not only the ones the `separate` step knows how to put into REAPER.

It relies on [Music-Source-Separation-Training](https://github.com/ZFTurbo/Music-Source-Separation-Training) (MSST), which has to be cloned separately and **is not modified**: its configs are read and its `inference.py` runs with the interpreter from its own `venv`. It can stay on `main` and be updated with `git pull` without breaking anything here.

```bash
git clone https://github.com/ZFTurbo/Music-Source-Separation-Training
cd Music-Source-Separation-Training
python3 -m venv venv && venv/bin/pip install -r requirements.txt
```

And in this repo's `.env` (or from the UI itself):

```
MSST_REPO_DIR=/path/to/Music-Source-Separation-Training
MSST_OUTPUT_DIR=~/Movies/_separaciones
```

The interesting one for film and TV material is **Bandit**, which instead of voice/rest separates **dialogue / music / effects**, and in Bandit v2 has weights trained per language (Spanish, English, multilingual). The catalog also includes restoration models: background noise removal, dereverberation and audience isolation.

Also from the terminal:

```bash
remaster msst escena.flac --model bandit_v2 --lang spa
remaster msst-fetch mel_band_roformer_kj        # download missing weights
```

Models come from `remaster/msst_models.toml`. Adding your own needs no code change: create `msst_models.local.toml` next to the `.env` (or point `MSST_CATALOG` wherever you want) and its entries are merged on top, overriding by `id`.

Before launching, the interface says **how long it will take**. The first time it's a factory estimate. After that it adjusts to how long your machine really takes, because each run is logged in `~/.config/remaster/msst_timings.json` and the fit is recomputed with your measurements. The history is kept per model, language and device.

Each model states **the sample rate it works at**. Almost all were trained at 44.1 kHz and return stems at that rate, resampling whatever you give them (MVSep does the same). With film and TV material nothing audible is at stake: above 20 kHz a DVD source has no signal anyway. Bandit v2 is the only one in the catalog that works natively at 48 kHz.

**Bandit is forced to run on CPU**: the architecture uses `float64` and Metal doesn't support it, so long audio takes a while. That's what the cancel button is for, and it kills the whole process tree, not just the direct child.

## Comparing versions

The **Comparar** (compare) tab (and `remaster compare`) is for when you have several downloads of the same film and want to know **which video to keep and which audio track for each language**. It comes from the `video-compare` tool and adds audio comparison to it.

- Files are picked with a folder browser served by the app itself (the browser doesn't expose a file's real path). They can be on a mounted **network drive** (e.g. the mini PC over SMB at `/Volumes/minipc-data`): it works the same, just slower. Videos and standalone audio files are both fine (`.flac`, `.ac3`, `.dts`, `.mka`…).
- **Video** (two or more): content-based sync even when editions have different footage, detail, grain and blocking metrics, and a frame and crop comparer.
- **Audio per language**: on 6 fragments of 30 s at the same points in the film it measures loudness (BS.1770), true peak, clipping, how high the treble reaches, and whether there's a lossy codec cutoff (a "lossless" track that came from AC-3 gives itself away), silent channels or fake 5.1. It groups tracks into **same mix** (keep the best) or **different versions** (another dub or mix: your ear decides), with clips to listen A/B without losing the scene.
- **What to keep**: best video, best track per language, the offset to join it with `mkvmerge --sync` if it lives in another file, and which files are redundant.

### Building the final version

From the list of comparisons, **montar…** (build) opens a panel with every video, audio and subtitle track of the compared files, already selected according to the recommendation (best video, best audio per language, subtitles in those languages). Tracks can be selected, reordered, renamed, set as default and have their offset adjusted. `mkvmerge` joins them into a new MKV without re-encoding. The originals are not touched.

- Each track's offset to the chosen video comes from the comparison: against the same track if the video's file has it (to the millisecond), through another track of the same file that has it, or by the picture (±1 frame). Subtitles follow the picture. A standalone audio file with no video is placed by the music and effects it shares with another track, even in another language.
- A **constant offset** goes through `--sync`, without re-encoding.
- **Piecewise**, if the offset changes along the film (slow drift, missing bits at reel changes) and the video's file carries the same dub as a reference: it's measured every ~30 s against it, straight segments separated by jumps are fitted, and the track is repositioned segment by segment (resampled by each segment's factor, silence where material is missing, trimmed where there's too much). It goes in as FLAC: the decoded audio as is. Then it's measured again across the whole film. The panel only flags it when needed. Without that reference, or at another speed (PAL), it warns and doesn't propose it.
- The **segment map** is saved in `<report>/tramos-<track>.json` and works for any audio derived from the same track, e.g. its voices separated with MVSep: `remaster compare retime <report> v1.a0 voces.flac voces.tramos.flac`.
- At the end the result is **checked**: every track that came from another file has to be its original shifted as planned (or, piecewise, land on top of its reference) and, if the video's file carries that language, land on top of it (if not, it says by how much and which offset to try). Against another language it doesn't judge: each dub has its own mix and you get tens of ms even when everything is fine. `remaster compare mux <report> --check-only` repeats the check.
- Blu-ray folders have to be converted to MKV first.

```bash
remaster compare mux-options ~/Movies/_comparativas/pelicula   # the proposal, as JSON
remaster compare mux ~/Movies/_comparativas/pelicula            # build according to mux.json
```

Reports go to `~/Movies/_comparativas/<name>/` (or `COMPARE_OUTPUT_DIR` in the `.env`), always on a local disk. If it's interrupted (e.g. the network drive is unmounted), running the comparison again picks up where it left off.

```bash
remaster compare probe "/Volumes/minipc-data/downloads/complete/Pelicula"
remaster compare analyze peli.1080p.mkv peli.2160p.mkv castellano.flac --name "Pelicula (1999)"
```

To have the comparison read files locally, the UI can run on the machine where they are (`remaster ui --host 0.0.0.0`) and be opened from the Mac: the folder browser's paths are that machine's.

## Development

```bash
uv sync --extra audio --extra local-separation --extra ui --extra dev
uv run pytest
```

## License

GPL-3.0. See [`LICENSE`](LICENSE).
