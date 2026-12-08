"""La comparativa completa de un grupo de versiones, de principio a fin.

1. Ficha técnica de cada archivo.
2. Si hay al menos dos vídeos: bandas negras, sincronización por contenido,
   fotogramas, métricas y recortes (lo de video-compare).
3. Audio por idioma, leyendo en los instantes que dio la sincronización.
4. data.json, summary.json, review.jpg e index.html.

Todo lo caro se guarda en `<informe>/.work/`: si se corta (p. ej. se cae el
disco de red), repetir la misma orden continúa donde iba.
"""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from pathlib import Path

from . import audio, ff, frames, metrics, report, sync
from .probe import Source, collect, probe_all

DEFAULT_OUT = Path.home() / "Movies" / "_comparativas"


def slug(s: str) -> str:
    s = re.sub(r"[^\w\s-]", "", s.lower(), flags=re.U)
    return re.sub(r"[\s_-]+", "-", s).strip("-")[:60] or "comparativa"


def guess_name(paths: list[Path]) -> str:
    """El prefijo común de los nombres («Love.Actually.2160p» y «Love actually [BDRip]» → «Love Actually»)."""
    names = [re.sub(r"[._]+", " ", p.stem) for p in paths]
    if len(names) == 1:
        return names[0]
    pre = names[0]
    for n in names[1:]:
        while not n.lower().startswith(pre.lower()) and pre:
            pre = pre[:-1]
    pre = re.sub(r"[\W_]+$", "", pre)
    return pre if len(pre) >= 4 else paths[0].parent.name


def _video_part(usable: list[Source], sources: list[Source], work: Path, out_dir: Path, *, points: int,
                crops_n: int, ref: str | None, jobs: int, resync: bool, keep_frames: bool) -> dict:
    """Sincronización y métricas de imagen. Devuelve lo que necesita el informe."""
    crop_cache = work / "crops.json"
    files = [s.path for s in usable]
    prev_files = []
    for f in (work / "sync.json", work / "crops.json"):
        try:
            prev_files = prev_files or json.loads(f.read_text() or "{}").get("files", [])
        except (OSError, ValueError):
            pass
    unread = [s.name for s in sources if s.path in prev_files and s not in usable]
    if unread and not resync:
        raise SystemExit("No pude leer ahora: " + ", ".join(unread) +
                         ". Reintenta (el progreso se conserva) o usa --resync para empezar de cero.")
    cached = json.loads(crop_cache.read_text()) if crop_cache.exists() and not resync else {}
    if cached.get("files") == files:
        crops = cached["crops"]
    else:
        ff.log("Detectando bandas negras")
        crops = {s.key: sync.detect_crop(s) for s in usable}
        work.mkdir(parents=True, exist_ok=True)
        crop_cache.write_text(json.dumps({"files": files, "crops": crops}))

    cache = work / "sync.json"
    prev = json.loads(cache.read_text() or "{}") if cache.exists() else {}
    if resync or (prev and prev.get("files", files) != files):
        cache.write_text("{}")
        prev = {}
    if prev.get("complete"):
        sy = prev
        ff.log("Sincronización recuperada de la caché (--resync para repetir)")
    else:
        if prev and "files" not in prev:
            prev["files"] = files
            cache.write_text(json.dumps(prev))
        sy = sync.synchronize(usable, crops, n_points=points, ref_key=ref, state_path=cache)
        sy["files"] = files
        cache.write_text(json.dumps(sy))
    edits = sync.edit_differences(sy)

    ff.log("Extrayendo fotogramas")
    tag = hashlib.sha1(json.dumps([files, sy["ref"], [p["t"] for p in sy["points"]]]).encode()).hexdigest()[:10]
    frames_dir = work / f"frames-{tag}"
    fr = frames.grab_all(usable, sy, crops, frames_dir, jobs=jobs)
    ff.log("Métricas de imagen")
    met = metrics.compute(fr, usable)
    dups = frames.find_duplicates(fr, usable)
    sel = frames.pick_detail_crops(fr, usable, n=crops_n)
    ff.log("Generando imágenes del informe")
    imgs = frames.write_jpegs(fr, sel, out_dir / "img")
    if not keep_frames:
        shutil.rmtree(frames_dir, ignore_errors=True)
    return {"crops": crops, "sync": sy, "edits": edits, "metrics": met, "dups": dups, "images": imgs,
            "crops_sel": sel}


def run(paths: list[str], *, name: str | None = None, out: Path = DEFAULT_OUT, points: int = 8,
        crops_n: int = 3, ref: str | None = None, jobs: int = 3, resync: bool = False,
        fresh: bool = False, keep_frames: bool = False, with_audio: bool = True) -> dict:
    ff.check_tools()
    t0 = time.time()
    files = collect(paths)
    if not files:
        raise SystemExit("No hay archivos de vídeo ni de audio que comparar.")
    name = name or guess_name(files)
    out_dir = Path(out).expanduser() / slug(name)
    if out_dir.exists() and fresh:
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    work = out_dir / ".work"
    work.mkdir(parents=True, exist_ok=True)
    ff.log(f"Comparativa «{name}» → {out_dir}")
    remote = [str(p) for p in files if str(p).startswith("/Volumes/")]
    if remote:
        ff.log(f"{len(remote)} archivo(s) en un disco externo o de red: la lectura irá más lenta")

    sources = probe_all(files)
    for s in sources:
        for w in s.warnings:
            ff.log(f"aviso {s.key}: {w}")
    videos = [s for s in sources if s.duration and s.has_video]
    n_tracks = sum(len(s.audio) for s in sources)
    if len(videos) < 2 and n_tracks < 2:
        raise SystemExit("Necesito al menos dos vídeos o dos pistas de audio para comparar.")

    v = None
    if len(videos) >= 2:
        if not ff.has_filter("zscale"):
            ff.log("ffmpeg sin zscale: el HDR→SDR se hará en Python")
        if ff.hwaccel_args():
            ff.log(f"Decodificación por hardware: {' '.join(ff.hwaccel_args())}")
        v = _video_part(videos, sources, work, out_dir, points=points, crops_n=crops_n, ref=ref,
                        jobs=jobs, resync=resync, keep_frames=keep_frames)
    else:
        ff.log("Menos de dos vídeos: solo se compara el audio")

    au = None
    if with_audio and n_tracks:
        ff.log("Audio por idioma")
        ref_key = v["sync"]["ref"] if v else (videos[0].key if videos else
                                               max(sources, key=lambda s: s.duration or 0).key)
        rank = sorted(v["metrics"], key=lambda k: v["metrics"][k].get("rank", 99)) if v and v["metrics"] else None
        au = audio.analyze([s for s in sources if s.duration], v["sync"] if v else None, ref_key, work,
                           out_dir, video_rank=rank)
        au["ref"] = ref_key

    data = report.build_data(name, sources, v and v["crops"], v and v["sync"], v and v["edits"],
                             v and v["metrics"], v and v["dups"], v and v["images"], v and v["crops_sel"], au)
    (out_dir / "data.json").write_text(json.dumps(data, ensure_ascii=False, indent=1))
    data = json.loads((out_dir / "data.json").read_text())  # claves normalizadas a texto
    report.review_sheet(data, out_dir)
    summary = report.build_summary(data, out_dir)
    (out_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    html = report.render(out_dir)
    ff.log(f"Listo en {time.time() - t0:.0f} s")
    return {"report": str(html), "summary": str(out_dir / "summary.json"), "dir": str(out_dir)}
