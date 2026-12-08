"""Montar la versión definitiva a partir de una comparativa.

Se elige un vídeo y las pistas de audio y subtítulos que se quieran de
cualquiera de los archivos comparados; mkvmerge las junta en un MKV nuevo con
el desfase que midió la comparativa (`--sync`), sin recodificar nada. Los
originales no se tocan.

Un desfase constante se corrige con `--sync`. Si la distancia al vídeo cambia
a lo largo de la película (deriva, trozos que faltan) y el archivo del vídeo
trae el mismo doblaje como referencia, se corrige por tramos (retime.py): la
pista se decodifica, se recoloca tramo a tramo y entra en FLAC. Sin esa
referencia, o a otra velocidad (PAL), se avisa y no se propone.

Después se comprueba el resultado (ver `verify`): que cada pista traída de otro
archivo es su original desplazado lo previsto y, si el vídeo trae ese idioma,
que cae encima de él.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

from . import audio as A
from . import ff, langs

PLAN_FILE = "mux.json"
RESULT_FILE = "mux-result.json"
CHECK_POINTS = (0.2, 0.4, 0.6, 0.8)
CHECK_EXCERPT = 20.0
CHECK_MARGIN = 3.0
CHECK_TOLERANCE_MS = 40

# Código de grupo → etiqueta de idioma para mkvmerge (BCP 47 donde hace falta).
_MKV_LANG = {"spa-lat": "es-419"}


def mkv_lang(code: str) -> str:
    return _MKV_LANG.get(code, code or "und")


def _sub_desc(s: dict) -> str:
    names = {"subrip": "SRT", "hdmv_pgs_subtitle": "PGS", "ass": "ASS", "ssa": "SSA",
             "dvd_subtitle": "VobSub", "mov_text": "MP4 text", "webvtt": "WebVTT"}
    return names.get(s.get("codec", ""), (s.get("codec") or "").upper())


def _video_desc(s: dict) -> str:
    codec = {"hevc": "HEVC", "h264": "H.264", "av1": "AV1", "mpeg2video": "MPEG-2", "vc1": "VC-1"}.get(
        s.get("codec", ""), (s.get("codec") or "").upper())
    parts = [f"{s.get('width')}×{s.get('height')}", codec]
    if s.get("hdr") and s["hdr"] != "SDR":
        parts.append(s["hdr"])
    return " · ".join(parts)


def audio_name(t: dict) -> str:
    """«Castellano · DTS 5.1»: el nombre limpio que se propone (el original se ve debajo)."""
    if t.get("commentary"):
        return t.get("title") or f"{t['lang_name']} · comentarios"
    return f"{t['lang_name']} · {(t.get('desc') or '').split(' · ')[0]}".strip(" ·")


def retime_name(t: dict) -> str:
    """El nombre si se corrige por tramos: entra en FLAC («Castellano · FLAC 2.0»)."""
    if t.get("commentary"):
        return audio_name(t)
    head = (t.get("desc") or "").split(" · ")[0].split()
    layout = head[-1] if len(head) > 1 and re.match(r"\d", head[-1]) else ""
    return f"{t['lang_name']} · FLAC {layout}".strip()


def is_forced(sub: dict) -> bool:
    """Marcados como forzados o que lo dicen en el título («Castellano Forzados», «FORCED iTA»)."""
    return bool(sub.get("forced")) or bool(re.search(r"forz|forced", sub.get("title") or "", re.I))


def sub_name(code: str, sub: dict) -> str:
    title = (sub.get("title") or "").lower()
    extra = " (forzados)" if is_forced(sub) else (" (SDH)" if "sdh" in title else "")
    return langs.name(code) + extra


def retime_ref(r: dict | None, video: str) -> str | None:
    """La pista del archivo del vídeo con el mismo doblaje, si el desfase se midió con ella.

    Es la condición para corregir por tramos: hace falta el mismo audio, ya en
    su sitio, contra el que medir a lo largo de toda la película.
    """
    if not r or r.get("ms") is None:
        return None
    via = r.get("via") or ""
    return via if re.fullmatch(rf"{re.escape(video)}\.a\d+", via) else None


def _sync_entry(r: dict | None, video: str = "") -> dict:
    """Desfase medido → lo que necesita el panel: ms, si se puede usar y por qué no."""
    if not r:
        return {"ms": None, "ok": False, "constant": False, "note": "sin medida"}
    ok = r.get("ms") is not None
    e = {"ms": r.get("ms"), "ok": ok, "constant": bool(r.get("constant")), "note": r.get("note") or "",
         "via": r.get("via") or "", "agree": r.get("agree"), "measured": r.get("measured")}
    ref = retime_ref(r, video) if video else None
    if ref:
        e["retime_ref"] = ref
    return e


def _shift(data: dict, track_id: str, video: str) -> dict | None:
    t = next((t for t in (data.get("audio") or {}).get("tracks") or [] if t["id"] == track_id), None)
    return ((t or {}).get("shifts") or {}).get(video)


def options(data: dict) -> dict:
    """Todo lo que se puede montar desde una comparativa, con la propuesta ya marcada.

    Para cada pista da el desfase hacia cada vídeo posible: si se cambia de
    vídeo en el panel, no hay que volver a medir.
    """
    au = data.get("audio") or {}
    if "videos" not in au:
        raise SystemExit("Esta comparativa es de antes de poder montar: repítela (casi todo sale de la "
                         "caché) para tener el desfase de todas las pistas.")
    sources = {s["key"]: s for s in data["sources"]}
    videos = au["videos"]
    plan = data.get("plan") or {}
    video = plan.get("video") if plan.get("video") in videos else (videos[0] if videos else None)
    if not video:
        raise SystemExit("No hay ningún vídeo sincronizado con el que montar.")
    maps = au.get("mappings") or {}

    out_videos = []
    for k in videos:
        s = sources[k]
        out_videos.append({"key": k, "name": s["name"], "desc": _video_desc(s), "bluray": s.get("bluray"),
                           "rank": (data.get("metrics") or {}).get(k, {}).get("rank")})

    # audio: la mejor de cada idioma marcada; las demás versiones distintas, a mano
    best = {g["best"] for g in au.get("groups") or []}
    order = {code: i for i, code in enumerate(g["lang"] for g in au.get("groups") or [])}
    audio = []
    for t in au.get("tracks") or []:
        audio.append({
            "id": t["id"], "src": t["key"], "type": "audio", "index": t["index"],
            "lang": t["lang"], "lang_name": t["lang_name"], "desc": t.get("desc", ""),
            "title": t.get("title") or "", "commentary": t.get("commentary", False),
            "name": audio_name(t),
            "retime_name": retime_name(t),
            "recommended": t["id"] in best,
            "sync": {v: _sync_entry((t.get("shifts") or {}).get(v), v) for v in videos},
        })
    audio.sort(key=lambda a: (not a["recommended"], order.get(a["lang"], 99), a["commentary"], a["id"]))

    # subtítulos: los de los idiomas elegidos, del archivo del vídeo si los tiene
    chosen_langs = [a["lang"] for a in audio if a["recommended"]]
    subs = []
    for k, s in sources.items():
        file_sync = (maps.get(k) or {}).get("shift_to") or {}
        for sub in s.get("subtitles") or []:
            code = langs.normalize(sub.get("lang"), sub.get("title"))
            subs.append({
                "id": f"{k}.s{sub.get('index', 0)}", "src": k, "type": "subtitle", "index": sub.get("index", 0),
                "lang": code, "lang_name": langs.name(code), "desc": _sub_desc(sub),
                "title": sub.get("title") or "", "forced": is_forced(sub),
                "name": sub_name(code, sub),
                "recommended": False,
                "sync": {v: _sync_entry(file_sync.get(v)) for v in videos},
            })
    for code in chosen_langs:
        for forced in (True, False):
            cands = [x for x in subs if x["lang"] == code and x["forced"] == forced and x["sync"][video]["ok"]]
            # del archivo del vídeo primero; texto antes que imagen (pesa poco y se puede editar)
            cands.sort(key=lambda x: (x["src"] != video, x["desc"] != "SRT"))
            if cands:
                cands[0]["recommended"] = True
    subs.sort(key=lambda x: (not x["recommended"], order.get(x["lang"], 99), not x["forced"], x["id"]))

    src = sources[video]
    out = str(Path(src["path"]).parent / f"{data.get('name', 'Película')}.mkv")
    return {"name": data.get("name", ""), "video": video, "videos": out_videos, "audio": audio,
            "subtitles": subs, "out": out, "title": data.get("name", ""),
            "sources": {k: {"name": s["name"], "path": s["path"], "bluray": s.get("bluray", False)}
                        for k, s in sources.items()}}


# --------------------------------------------------------------- orden de mkvmerge

def _mkv_ids(path: str) -> dict[str, list[int]]:
    """Ids de pista de mkvmerge por tipo, en el orden del archivo (= el de ffprobe)."""
    r = subprocess.run(["mkvmerge", "-J", path], capture_output=True, text=True)
    try:
        info = json.loads(r.stdout or "{}")
    except ValueError:
        info = {}
    if not info.get("container", {}).get("recognized", False) and not info.get("tracks"):
        raise SystemExit(f"mkvmerge no reconoce {Path(path).name}: {(r.stdout or r.stderr)[-300:].strip()}")
    ids: dict[str, list[int]] = {"video": [], "audio": [], "subtitles": []}
    for t in info.get("tracks") or []:
        if t.get("type") in ids:
            ids[t["type"]].append(t["id"])
    return ids


def validate(plan: dict, data: dict) -> list[str]:
    """Problemas que impiden montar (lista vacía = se puede)."""
    errs = []
    sources = {s["key"]: s for s in data["sources"]}
    video = plan.get("video")
    if video not in sources:
        errs.append("Falta el vídeo.")
        return errs
    out = plan.get("out") or ""
    if not out.lower().endswith(".mkv"):
        errs.append("El archivo de salida tiene que acabar en .mkv.")
    if any(Path(out).expanduser().resolve() == Path(s["path"]).resolve() for s in sources.values()):
        errs.append("El archivo de salida no puede ser uno de los originales.")
    if out and not Path(out).expanduser().parent.is_dir():
        errs.append(f"No existe la carpeta {Path(out).expanduser().parent}.")
    used = {video} | {t["src"] for t in plan.get("tracks") or []}
    for k in sorted(used):
        if k not in sources:
            errs.append(f"No conozco el archivo {k}.")
        elif sources[k].get("bluray"):
            errs.append(f"{k} es una carpeta de Blu-ray: pásala antes a MKV (MakeMKV) para poder montar.")
    for t in plan.get("tracks") or []:
        if t.get("type") not in ("audio", "subtitle"):
            errs.append(f"Tipo de pista desconocido: {t.get('type')}.")
        elif t["src"] != video and t.get("sync_ms") is None:
            errs.append(f"{t.get('id')}: sin desfase medido hacia {video}; no se puede unir con seguridad.")
        elif t.get("retime"):
            if t["type"] != "audio" or t["src"] == video:
                errs.append(f"{t.get('id')}: solo se corrige por tramos un audio traído de otro archivo.")
            elif not retime_ref(_shift(data, t["id"], video), video):
                errs.append(f"{t.get('id')}: para corregir por tramos, el archivo del vídeo tiene que traer "
                            "el mismo doblaje como referencia.")
    if not any(t.get("type") == "audio" for t in plan.get("tracks") or []):
        errs.append("Elige al menos una pista de audio.")
    return errs


def command(plan: dict, data: dict, out: str) -> list[str]:
    """La orden de mkvmerge. El archivo del vídeo va primero: de él salen capítulos y duración."""
    sources = {s["key"]: s for s in data["sources"]}
    video = plan["video"]
    tracks = plan["tracks"]
    files = [video] + [k for k in dict.fromkeys(t["src"] for t in tracks) if k != video]
    ids = {k: _mkv_ids(sources[k]["path"]) for k in files}
    cmd = ["mkvmerge", "--gui-mode", "-o", out]
    if plan.get("title"):
        cmd += ["--title", plan["title"]]
    order = []
    for fi, k in enumerate(files):
        mine = [t for t in tracks if t["src"] == k]
        a_ids, s_ids = [], []
        args: list[str] = []
        if k == video:
            if not ids[k]["video"]:
                raise SystemExit(f"mkvmerge no ve vídeo en {sources[k]['name']}.")
            vid = ids[k]["video"][0]
            args += ["--video-tracks", str(vid), "--default-track-flag", f"{vid}:1"]
            order.append(f"{fi}:{vid}")
        else:
            args += ["--no-video", "--no-chapters", "--no-attachments", "--no-global-tags"]
        for t in mine:
            kind = "audio" if t["type"] == "audio" else "subtitles"
            try:
                tid = ids[k][kind][int(t["index"])]
            except IndexError:
                raise SystemExit(f"{t.get('id')}: mkvmerge no encuentra esa pista en {sources[k]['name']}.")
            (a_ids if kind == "audio" else s_ids).append(tid)
            args += ["--language", f"{tid}:{mkv_lang(t.get('lang', 'und'))}",
                     "--track-name", f"{tid}:{t.get('name') or ''}",
                     "--default-track-flag", f"{tid}:{1 if t.get('default') else 0}"]
            if kind == "subtitles":
                args += ["--forced-display-flag", f"{tid}:{1 if t.get('forced') else 0}"]
            ms = int(t.get("sync_ms") or 0) if k != video else 0
            if ms:
                args += ["--sync", f"{tid}:{ms}"]
        args += ["--audio-tracks", ",".join(map(str, a_ids))] if a_ids else ["--no-audio"]
        args += ["--subtitle-tracks", ",".join(map(str, s_ids))] if s_ids else ["--no-subtitles"]
        cmd += [*args, sources[k]["path"]]
        # orden final: el del plan (vídeo, audios, subtítulos)
    for t in tracks:
        fi = files.index(t["src"])
        kind = "audio" if t["type"] == "audio" else "subtitles"
        order.append(f"{fi}:{ids[t['src']][kind][int(t['index'])]}")
    cmd += ["--track-order", ",".join(order)]
    return cmd


def _sorted_tracks(plan: dict) -> list[dict]:
    """Audios antes que subtítulos, respetando el orden elegido dentro de cada tipo."""
    tr = plan.get("tracks") or []
    return [t for t in tr if t["type"] == "audio"] + [t for t in tr if t["type"] == "subtitle"]


def _run_mkvmerge(cmd: list[str]) -> int:
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    last = -10
    for line in proc.stdout:  # type: ignore[union-attr]
        line = line.strip()
        m = re.match(r"#GUI#progress\s+(\d+)%", line)
        if m:
            p = int(m.group(1))
            if p >= last + 5:
                ff.log(f"mkvmerge {p} %")
                last = p
        elif line.startswith("#GUI#warning") or line.startswith("#GUI#error"):
            ff.log(line.replace("#GUI#", "").replace("\\s", " "))
    return proc.wait()


def mux(report_dir: Path, *, overwrite: bool = False, check: bool = True, check_only: bool = False) -> dict:
    """Monta el MKV según `<informe>/mux.json` y lo comprueba (`check_only`: solo lo segundo)."""
    if not shutil.which("mkvmerge"):
        raise SystemExit("No encuentro mkvmerge (macOS: brew install mkvtoolnix).")
    data = json.loads((report_dir / "data.json").read_text())
    plan = json.loads((report_dir / PLAN_FILE).read_text())
    plan["tracks"] = _sorted_tracks(plan)
    errs = validate(plan, data)
    if errs:
        raise SystemExit("No se puede montar:\n- " + "\n- ".join(errs))
    out = Path(plan["out"]).expanduser()
    if check_only:
        if not out.exists():
            raise SystemExit(f"No existe {out}: no hay nada que comprobar.")
        result = {"out": str(out), "size": out.stat().st_size, "seconds": 0, "video": plan["video"],
                  "tracks": plan["tracks"], "warnings": False, "checks": verify(out, plan, data)}
        (report_dir / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False, indent=1))
        return result
    if out.exists() and not overwrite:
        raise SystemExit(f"Ya existe {out}. Bórralo o elige otro nombre.")
    tmp = out.with_name(out.stem + ".montando.mkv")
    t0 = time.time()
    work = report_dir / ".work"
    retimed, mdata, mplan = _retime_tracks(report_dir, work, plan, data)
    try:
        cmd = command(mplan, mdata, str(tmp))
        ff.log(f"Montando {out.name} con {len(plan['tracks'])} pista(s) además del vídeo")
        for t in plan["tracks"]:
            ms = t.get("sync_ms") or 0
            how = ", por tramos" if t.get("retime") else (f", desfase {ms:+d} ms" if ms else "")
            ff.log(f"  {t['type']} {t['id']} «{t.get('name', '')}»" + how)
        rc = _run_mkvmerge(cmd)
    finally:
        for m in retimed.values():
            Path(m["render"]["out"]).unlink(missing_ok=True)
    if rc >= 2 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise SystemExit(f"mkvmerge falló (código {rc}).")
    os.replace(tmp, out)
    ff.log(f"Listo: {out} ({out.stat().st_size / 1e9:.1f} GB, {time.time() - t0:.0f} s)")
    result = {"out": str(out), "size": out.stat().st_size, "seconds": round(time.time() - t0),
              "video": plan["video"], "tracks": plan["tracks"], "warnings": rc == 1, "checks": {},
              "retime": {k: _retime_summary(m) for k, m in retimed.items()}}
    if check:
        result["checks"] = verify(out, plan, data)
    (report_dir / RESULT_FILE).write_text(json.dumps(result, ensure_ascii=False, indent=1))
    return result


def map_file(report_dir: Path, track_id: str) -> Path:
    """El mapa de tiempos de una pista corregida por tramos (sirve para sus stems)."""
    return report_dir / f"tramos-{track_id}.json"


def _retime_tracks(report_dir: Path, work: Path, plan: dict, data: dict) -> tuple[dict, dict, dict]:
    """Corrige por tramos las pistas que lo piden y devuelve plan y datos para mkvmerge.

    Cada pista corregida pasa a ser un FLAC propio (fuente nueva, índice 0,
    sin `--sync`: el desfase ya va dentro).
    """
    from . import retime

    video = plan["video"]
    sources = {s["key"]: s for s in data["sources"]}
    retimed: dict[str, dict] = {}
    new_sources = list(data["sources"])
    tracks = []
    for t in plan["tracks"]:
        if not t.get("retime"):
            tracks.append(t)
            continue
        ref_id = retime_ref(_shift(data, t["id"], video), video)
        ref_index = int(ref_id.rsplit(".a", 1)[1])  # type: ignore[union-attr]
        ff.log(f"Corrigiendo {t['id']} por tramos contra {ref_id}")
        flac = work / f"tramos-{t['id']}-{video}.flac"
        m = retime.correct(sources[t["src"]]["path"], int(t["index"]), sources[video]["path"], ref_index,
                           (t.get("sync_ms") or 0) / 1000, flac)
        m.update({"track": t["id"], "video": video, "ref_track": ref_id, "lines": retime.describe(m["segments"])})
        map_file(report_dir, t["id"]).write_text(json.dumps(m, ensure_ascii=False, indent=1))
        retimed[t["id"]] = m
        key = f"{t['id']}~tramos"
        new_sources.append({"key": key, "name": flac.name, "path": str(flac)})
        tracks.append({**t, "src": key, "index": 0, "sync_ms": 0})
    return retimed, {**data, "sources": new_sources}, {**plan, "tracks": tracks}


def _retime_summary(m: dict) -> dict:
    return {"ref": m["ref_track"], "lines": m["lines"], "check": m["check"],
            "misfit": m["residual"]["misfit"], "silence_s": m["render"]["silence_s"],
            "cut_s": m["render"]["cut_s"], "map": f"tramos-{m['track']}.json"}


# --------------------------------------------------------------- comprobación

def _excerpts(inp: str, items: list[tuple[int, float]], work: Path, tag: str) -> list:
    """(huella, envolvente) de la pista `index` empezando en `t0`, para cada (index, t0)."""
    import soundfile as sf

    out = []
    src = SimpleNamespace(input=inp, key=tag)
    for k, (index, t0) in enumerate(items):
        wavs = A._extract(src, [{"id": "x", "index": index}], t0 - CHECK_MARGIN,
                          CHECK_EXCERPT + 2 * CHECK_MARGIN, work, f"{tag}_{k}")
        w = wavs.get("x")
        if not w:
            out.append(None)
            continue
        x, sr = sf.read(str(w), dtype="float32", always_2d=True)
        mono = A.mono_mix(x, A.channel_names("", x.shape[1]))
        out.append((A.features(mono, sr), A.onset_envelope(mono, sr)))
        w.unlink(missing_ok=True)
    return out


def _lag(ref: list, got: list) -> tuple[int | None, str]:
    """Retraso (ms) de `got` respecto de `ref`, por consenso entre puntos, y «n/m»."""
    length = int(CHECK_EXCERPT / A.FEAT_HOP_S)
    center = int(round(CHECK_MARGIN / A.FEAT_HOP_S))
    feats = {"r": [e[0] if e else None for e in ref], "o": [e[0] if e else None for e in got]}
    envs = {"r": [e[1] if e else None for e in ref], "o": [e[1] if e else None for e in got]}
    centers = {"r": [center] * len(ref), "o": [center] * len(got)}
    p = A.compare_group([{"id": "r"}, {"id": "o"}], feats, centers, length, envs)["pairs"][("r", "o")]
    lags = list((p.get("lags") or {}).values())
    lag, agree = A.consensus(lags)
    if lag is None or agree < max(2, (len(ref) + 1) // 2):
        return None, f"{agree}/{len(ref)}"
    return int(round(lag * 1000)), f"{agree}/{len(ref)}"


def verify(out: Path, plan: dict, data: dict) -> dict:
    """Dos comprobaciones por cada pista de audio que vino de otro archivo.

    - Aplicado: la pista del montaje contra su original desplazado lo planeado
      (out(t) = original(t - desfase)). Tiene que dar 0: confirma que mkvmerge
      cogió la pista buena con el signo y los ms correctos.
    - Contra el vídeo: si el archivo del vídeo tiene una pista del mismo idioma,
      la del montaje tiene que caer encima (0 ms). Contra otro idioma no se
      juzga: cada doblaje tiene su propia mezcla de música y efectos, y entre
      idiomas del mismo archivo ya salen decenas de ms.
    """
    sources = {s["key"]: s for s in data["sources"]}
    video = plan["video"]
    vsrc = sources[video]
    audios = [t for t in plan["tracks"] if t["type"] == "audio"]
    moved = [(n, t) for n, t in enumerate(audios) if t["src"] != video]
    if not moved:
        return {}
    dur = vsrc.get("duration") or 0
    points = [round(dur * p, 1) for p in CHECK_POINTS]
    ff.log("Comprobando el resultado")
    partner = {}
    for _, t in moved:
        ref_id = retime_ref(_shift(data, t["id"], video), video) if t.get("retime") else None
        if ref_id:
            partner[t["id"]] = int(ref_id.rsplit(".a", 1)[1])
            continue
        same = [a for a in vsrc.get("audio") or []
                if langs.normalize(a.get("lang"), a.get("title")) == t.get("lang")
                and not langs.is_commentary(a.get("title"), a.get("comment", False))]
        if same:
            partner[t["id"]] = same[0]["index"]

    work = Path(os.environ.get("TMPDIR", "/tmp")) / f"remaster-mux-check-{os.getpid()}"
    work.mkdir(parents=True, exist_ok=True)
    checks = {}
    try:
        for n, t in moved:
            ms = int(t.get("sync_ms") or 0)
            got = _excerpts(str(out), [(n, p) for p in points], work, "out")
            if t.get("retime"):
                # no hay «original desplazado» con el que comparar: se juzga solo contra la referencia
                c = {"applied_ms": None, "applied_agree": "", "applied_ok": True, "retimed": True}
            else:
                orig = _excerpts(sources[t["src"]]["path"], [(int(t["index"]), p - ms / 1000) for p in points],
                                 work, "src")
                applied, agree = _lag(orig, got)
                c = {"applied_ms": applied, "applied_agree": agree,
                     "applied_ok": applied is not None and abs(applied) <= 20}
            if t["id"] in partner:
                ref = _excerpts(vsrc["path"], [(partner[t["id"]], p) for p in points], work, "vid")
                lag, agree = _lag(ref, got)
                c.update({"ref": f"{video}.a{partner[t['id']]}", "ms": lag, "agree": agree})
            if not c["applied_ok"]:
                c["ok"] = False
                c["note"] = ("no coincide con su original desplazado lo previsto"
                             + (f" ({applied:+d} ms)" if applied is not None else "") + ": el montaje no hizo lo planeado")
            elif c.get("ms") is not None:
                c["ok"] = abs(c["ms"]) <= CHECK_TOLERANCE_MS
                how = "corregida por tramos: " if t.get("retime") else ""
                c["note"] = how + (f"en su sitio respecto de {c['ref']} ({c['ms']:+d} ms)" if c["ok"] else
                                   f"parece {abs(c['ms'])} ms {'tarde' if c['ms'] > 0 else 'adelantada'} respecto de "
                                   f"{c['ref']}" + ("" if t.get("retime") else
                                                    f": prueba con desfase {ms - c['ms']:+d} ms"))
            else:
                c["ok"] = None
                c["note"] = ("corregida por tramos; " if t.get("retime") else f"desfase {ms:+d} ms aplicado tal cual; ") + (
                             ("no se parece lo bastante a la del mismo idioma del vídeo para confirmarlo"
                              if t["id"] in partner else
                              "el vídeo no trae este idioma con el que confirmarlo: escúchala"))
            checks[t["id"]] = c
            ff.log(f"  {t['id']} → {c['note']}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return checks
