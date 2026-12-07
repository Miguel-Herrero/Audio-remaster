"""Genera data.json, summary.json (resumen compacto para Claude), review.jpg e index.html.

Además del informe de imagen de video-compare, aquí se arma la recomendación
unificada: con qué vídeo quedarse, qué pista de cada idioma y qué archivos
sobran.
"""
from __future__ import annotations

import datetime as dt
import json
import re
from importlib import resources
from pathlib import Path

from PIL import Image, ImageDraw

from . import __version__


def short_label(name: str, n: int = 46) -> str:
    stem = re.sub(r"\.(mkv|mp4|m4v|avi|iso|ts|m2ts|mov|flac|ac3|dts|mka|wav|eac3|thd|m4a)$", "", name, flags=re.I)
    stem = stem.replace(".", " ").replace("_", " ")
    return stem if len(stem) <= n else stem[: n - 1] + "…"


def build_plan(sources: list[dict], metrics: dict, audio: dict | None) -> dict:
    """Recomendación automática: vídeo, audio por idioma y archivos prescindibles.

    Es orientativa: la elección entre doblajes distintos depende del oído (y de
    si es el doblaje original), así que esos casos se enseñan como alternativas,
    no se deciden.
    """
    by_key = {s["key"]: s for s in sources}
    videos = [s for s in sources if s.get("width")]
    if metrics:
        best_video = min(metrics, key=lambda k: metrics[k].get("rank", 99))
    else:
        best_video = max(videos, key=lambda s: s["width"] * s["height"])["key"] if videos else None
    needs: dict[str, list[str]] = {s["key"]: [] for s in sources}
    if best_video:
        needs[best_video].append("el mejor vídeo")
    langs_out = []
    tracks = {t["id"]: t for t in (audio or {}).get("tracks", [])}
    for g in (audio or {}).get("groups", []):
        best = tracks[g["best"]]
        needs[best["key"]].append(f"audio {g['name'].lower()}")
        alternatives = []
        for dub in g["dubs"]:
            if g["best"] in dub:
                continue
            top = tracks[dub[0]]  # las pistas de cada doblaje ya vienen ordenadas por calidad
            alternatives.append({"track": top["id"], "key": top["key"], "desc": top.get("desc", ""),
                                 "members": dub})
            needs[top["key"]].append(f"otra versión del audio {g['name'].lower()}")
        langs_out.append({
            "lang": g["lang"], "name": g["name"], "track": best["id"], "key": best["key"],
            "desc": best.get("desc", ""), "reasons": g["reasons"], "remux": g.get("remux"),
            "alternatives": alternatives,
            "same_file_as_video": best["key"] == best_video,
        })
    files = []
    for s in sources:
        need = sorted(set(needs[s["key"]]), key=needs[s["key"]].index)
        files.append({"key": s["key"], "size": s["size"], "keep": bool(need), "for": need})
    return {"video": best_video, "languages": langs_out, "files": files,
            "freed_bytes": sum(f["size"] for f in files if not f["keep"]),
            "needs_remux": any(not l["same_file_as_video"] for l in langs_out)}


def build_data(name, sources, crops, sync, edits, metrics, dups, images, crops_sel, audio=None) -> dict:
    srcs = [dict(s.to_dict(), label=short_label(s.name), crop=(crops or {}).get(s.key),
                 has_video=s.has_video) for s in sources]
    return {
        "name": name,
        "created": dt.datetime.now().isoformat(timespec="seconds"),
        "tool_version": __version__,
        "ref": sync["ref"] if sync else (audio or {}).get("ref"),
        "sources": srcs,
        "points": [{"i": i, "t": p["t"], "m": {k: {"corr": m["corr"], "offset": m["offset"]}
                                                for k, m in p["m"].items()}}
                   for i, p in enumerate(sync["points"])] if sync else [],
        "images": images or {"full": {}, "crops": {}},
        "crops_sel": crops_sel or [],
        "metrics": metrics or {},
        "edits": edits or {},
        "duplicates": dups or [],
        "audio": audio,
        "plan": build_plan(srcs, metrics or {}, audio),
    }


def _gb(b):
    return round(b / 1e9, 2)


def _hms(s):
    s = int(round(s or 0))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def build_summary(data: dict, out_dir: Path) -> dict:
    """Resumen compacto: lo que Claude necesita leer para decidir, sin el detalle completo."""
    srcs = []
    for s in data["sources"]:
        srcs.append({
            "key": s["key"], "file": s["name"], "size_gb": _gb(s["size"]),
            "video": (f'{s["width"]}x{s["height"]} {s["codec"]} {s["bit_depth"]}bit {s["hdr"]}'
                      + (f' ({s["mastering_max_nits"]:.0f} nits)' if s.get("mastering_max_nits") else ""))
            if s.get("width") else None,
            "fps": round(s["fps"], 3) if s.get("width") else None, "duration": _hms(s["duration"]),
            "video_mbps": round(s["video_bitrate"] / 1e6, 1) if s.get("video_bitrate") else None,
            "bluray_image": s["bluray"], "title_tag": s["title"] or None,
            "subtitles": [f'{x["lang"]} {x["codec"]}' + (f' «{x["title"]}»' if x.get("title") else "")
                          for x in s["subtitles"]],
            "warnings": s["warnings"] or None,
        })
    met = {k: {kk: (round(v, 4) if isinstance(v, float) else v) for kk, v in m.items()
               if kk in ("rank", "score", "detail_rel", "grain_rel", "blockiness", "bpp", "flags")}
           for k, m in data["metrics"].items()}
    edits = {k: {"matched": e["matched"], "total": e["total"], "net_seconds": e["net"],
                 "same_master_as_ref": e["same_master"],
                 "changes": [f'{_hms(x["from"])}–{_hms(x["to"])}: {x["delta"]:+.1f}s' for x in e["segments"]]}
             for k, e in data["edits"].items()}
    audio = None
    if data.get("audio"):
        def line(t):
            m = t.get("m") or {}
            bits = [t.get("desc") or t["codec"]]
            if t.get("title"):
                bits.append(f'«{t["title"]}»')
            if m.get("lufs") is not None:
                bits.append(f'{m["lufs"]} LUFS')
            if m.get("bandwidth_hz"):
                bits.append(f'hasta {m["bandwidth_hz"] / 1000:.1f} kHz')
            if t["commentary"]:
                bits.append("comentarios")
            return " · ".join(bits) + ("" if not m.get("flags") else " ⚠ " + "; ".join(m["flags"]))
        audio = {
            "tracks": {t["id"]: line(t) for t in data["audio"]["tracks"]},
            "by_language": [{
                "language": g["name"], "ranking": g["ranking"], "best": g["best"],
                "mixes": g["mixes"], "dubs": g["dubs"],
                "pairs": [f'{p["a"]} ~ {p["b"]}: {p["relation"]} ({p["corr"]})' for p in g["pairs"]],
                "remux": g.get("remux"),
            } for g in data["audio"]["groups"]],
            "mappings": data["audio"].get("mappings"),
        }
    return {
        "name": data["name"], "report_dir": str(out_dir), "reference": data["ref"],
        "sources": srcs, "metrics": met, "edits_vs_reference": edits,
        "identical_video_groups": data["duplicates"],
        "audio": audio,
        "plan": data["plan"],
        "review_image": "review.jpg" if data["images"]["full"] else None,
        "verdict_file": "verdict.json",
        "notes": [
            "HDR convertido a SDR (hable) para las capturas: el brillo absoluto no es el de una tele HDR.",
            "metrics.score es orientativo: el grano real de película sube el detalle; mira review.jpg.",
            "edits: desfase de cada versión respecto a la referencia; un salto = metraje añadido/quitado.",
            "audio: medido en 6 fragmentos de 30 s, no en la película entera. «misma mezcla» = mismo audio "
            "aunque cambie el códec; «mismo doblaje, otra mezcla» = mismas voces con otra mezcla o máster.",
        ],
    }


def review_sheet(data: dict, out_dir: Path, cell_w: int = 480) -> Path | None:
    """Hoja única para revisión visual: recortes de detalle y 2 fotogramas completos."""
    if not data["images"]["full"]:
        return None
    keys = [s["key"] for s in data["sources"] if s.get("width")]
    labels = {s["key"]: f'{s["key"]} · {s["width"]}x{s["height"]} {s["hdr"]}' for s in data["sources"]}
    img_dir = out_dir / "img"
    rows = []
    for c in data["crops_sel"]:
        rows.append(("c", data["images"]["crops"].get(str(c["point"])) or data["images"]["crops"].get(c["point"])))
    fulls = sorted(data["images"]["full"].keys(), key=lambda x: int(x))
    picks = []
    for i in (fulls[1:2] + fulls[len(fulls) // 2: len(fulls) // 2 + 1]) if fulls else []:
        if i not in picks:
            picks.append(i)
    for i in picks:
        rows.append(("f", data["images"]["full"][i]))
    cells = []
    for kind, files in rows:
        if not files:
            continue
        h = int(cell_w * 9 / 16) if kind == "c" else int(cell_w / 2.2)
        cells.append((h, files))
    header = 26
    W = cell_w * len(keys)
    H = header + sum(h for h, _ in cells)
    sheet = Image.new("RGB", (W, max(H, header + 10)), (16, 16, 16))
    d = ImageDraw.Draw(sheet)
    for j, k in enumerate(keys):
        d.text((j * cell_w + 8, 6), labels[k], fill=(240, 240, 240))
    y = header
    for h, files in cells:
        for j, k in enumerate(keys):
            f = files.get(k)
            if not f:
                continue
            im = Image.open(img_dir / f).convert("RGB")
            im.thumbnail((cell_w, h), Image.LANCZOS)
            sheet.paste(im, (j * cell_w + (cell_w - im.width) // 2, y + (h - im.height) // 2))
        y += h
    out = out_dir / "review.jpg"
    sheet.save(out, quality=85)
    return out


def render(out_dir: Path) -> Path:
    data = json.loads((out_dir / "data.json").read_text())
    vpath = out_dir / "verdict.json"
    data["verdict"] = json.loads(vpath.read_text()) if vpath.exists() else None
    tpl = resources.files("remaster.compare").joinpath("template.html").read_text(encoding="utf-8")
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    html = tpl.replace("/*__DATA__*/null", payload).replace("__TITLE__", _esc(data["name"]))
    out = out_dir / "index.html"
    out.write_text(html, encoding="utf-8")
    return out


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
