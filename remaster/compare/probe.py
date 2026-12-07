"""Ficha técnica de cada archivo (ffprobe) y detección de imágenes de Blu-ray.

Admite también archivos de solo audio (.flac, .ac3, .dts, .mka…): se comparan sus
pistas con las de los vídeos, aunque no entren en la comparativa de imagen.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import bluray, ff

VIDEO_EXT = {".mkv", ".mp4", ".m4v", ".avi", ".mov", ".ts", ".m2ts", ".mts", ".webm",
             ".wmv", ".mpg", ".mpeg", ".iso", ".vob", ".divx"}
AUDIO_EXT = {".flac", ".wav", ".w64", ".ac3", ".eac3", ".ec3", ".dts", ".dtshd", ".thd", ".truehd",
             ".mka", ".m4a", ".aac", ".mp3", ".opus", ".ogg", ".mlp", ".aiff", ".aif"}
MEDIA_EXT = VIDEO_EXT | AUDIO_EXT


def is_bluray(path: Path) -> bool:
    """True si es una carpeta BDMV o una imagen de disco UDF (aunque se llame .mkv)."""
    if path.is_dir():
        return (path / "BDMV").is_dir() or path.name == "BDMV"
    try:
        with open(path, "rb") as f:
            head = f.read(4)
            if head[:4] == b"\x1aE\xdf\xa3":  # cabecera EBML = MKV de verdad
                return False
            f.seek(32768)
            vrs = f.read(2048 * 8)
        return b"BEA01" in vrs or b"NSR02" in vrs or b"NSR03" in vrs
    except OSError:
        return False


def _unicode_variant(p: Path) -> Path | None:
    """Busca el archivo aunque el nombre venga en otra normalización Unicode (NFC/NFD).

    macOS y algunos discos de red guardan «à» como «a» + acento combinado; al copiar y
    pegar el nombre puede llegar de la otra forma y no coincidir byte a byte.
    """
    import unicodedata
    for form in ("NFC", "NFD"):
        q = Path(unicodedata.normalize(form, str(p)))
        if q.exists():
            return q
    parent = p.parent
    if parent.is_dir():
        want = unicodedata.normalize("NFC", p.name)
        for c in parent.iterdir():
            if unicodedata.normalize("NFC", c.name) == want:
                return c
    return None


def collect(paths: list[str]) -> list[Path]:
    """Expande carpetas (un nivel) y filtra vídeos. Ignora ._*, informes y extras pequeños."""
    out: list[Path] = []
    for p in map(Path, paths):
        p = p.expanduser()
        if p.is_dir() and not is_bluray(p):
            for c in sorted(p.iterdir()):
                if c.name.startswith(".") or c.name.startswith("._"):
                    continue
                if c.is_file() and c.suffix.lower() in AUDIO_EXT and c.stat().st_size > 1024 * 1024:
                    out.append(c)
                elif c.is_file() and c.stat().st_size > 200 * 1024 * 1024:
                    # Imágenes de Blu-ray a veces sin extensión o con nombre truncado.
                    if c.suffix.lower() in VIDEO_EXT or is_bluray(c):
                        out.append(c)
                elif c.is_dir() and is_bluray(c):
                    out.append(c)
        elif p.exists():
            out.append(p)
        elif (alt := _unicode_variant(p)) is not None:
            out.append(alt)
        else:
            raise SystemExit(f"No existe: {p}" + (" (¿está montado el disco de red?)"
                                                  if str(p).startswith("/Volumes/") else ""))
    return out


@dataclass
class Source:
    key: str
    path: str
    name: str
    input: str  # lo que se le pasa a ffmpeg (ruta o bluray:ruta)
    bluray: bool
    size: int
    duration: float = 0.0
    fps: float = 23.976
    fps_str: str = ""
    width: int = 0
    height: int = 0
    codec: str = ""
    profile: str = ""
    pix_fmt: str = ""
    bit_depth: int = 8
    hdr: str = "SDR"  # SDR, HDR10, HDR10+DV, DV, HLG
    color_primaries: str = ""
    mastering_max_nits: float | None = None
    video_bitrate: float | None = None
    video_bitrate_estimated: bool = False
    frames: int | None = None
    title: str = ""
    audio: list[dict] = field(default_factory=list)
    subtitles: list[dict] = field(default_factory=list)
    chapters: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def has_video(self) -> bool:
        return bool(self.width and self.height)

    @property
    def is_hdr(self) -> bool:
        return self.hdr in ("HDR10", "HDR10+DV", "HLG")

    def to_dict(self) -> dict:
        return asdict(self)


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _tag(tags: dict, *names):
    for n in names:
        for k, v in (tags or {}).items():
            if k == n or k.startswith(n + "-"):
                return v
    return None


def _rate(s: str) -> float:
    if not s or s == "0/0":
        return 0.0
    if "/" in s:
        a, b = s.split("/")
        return float(a) / float(b) if float(b) else 0.0
    return float(s)


def probe(path: Path, key: str) -> Source:
    br = is_bluray(path)
    inp, bd_dur, bd_note, bd_langs = str(path), None, "", {}
    if br:
        inp, bd_dur, bd_note, bd_langs = bluray.resolve(path)
    size = sum(f.stat().st_size for f in path.rglob("*") if f.is_file()) if path.is_dir() else path.stat().st_size
    src = Source(key=key, path=str(path), name=path.name, input=inp or "", bluray=br, size=size)
    if br and not inp:
        src.warnings.append(bd_note)
        return src
    r = ff.run([ff.FFPROBE, "-v", "error", "-show_format", "-show_streams", "-show_chapters",
                "-of", "json", inp])
    try:
        data = json.loads(r.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    if not data.get("streams"):
        src.warnings.append("ffprobe no pudo leer el archivo: " + (r.stderr or "")[-300:].strip())
        return src
    fmt = data.get("format", {})
    src.duration = _num(fmt.get("duration")) or 0.0
    src.title = (fmt.get("tags") or {}).get("title", "") or ""
    if bd_dur:
        src.duration = bd_dur
        src.title = src.title or bd_note
    elif br:
        # La duración real es la de la playlist que elige libbluray (la película).
        info = ff.run([ff.FFPROBE, "-v", "info", inp]).stderr or ""
        sel = re.search(r"selected (\d+)\.mpls", info)
        if sel:
            dm = re.search(rf"playlist {sel.group(1)}\.mpls \((\d+):(\d+):(\d+)\)", info)
            if dm:
                h, mi, s = map(int, dm.groups())
                src.duration = h * 3600 + mi * 60 + s
            src.title = src.title or f"Blu-ray, playlist {sel.group(1)}.mpls"
    src.chapters = len(data.get("chapters") or [])
    v = next((s for s in data["streams"] if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")), None)
    audio_bps = 0.0
    n_audio = 0
    for s in data["streams"]:
        t = dict(s.get("tags") or {})
        if bd_langs and t.get("language", "und") == "und":
            try:
                pid = int(str(s.get("id", "")), 16)
            except ValueError:
                pid = None
            if pid in bd_langs:
                t["language"] = bd_langs[pid]  # idioma sacado de la playlist del disco
        if s.get("codec_type") == "audio":
            bps = _num(s.get("bit_rate")) or _num(_tag(t, "BPS"))
            audio_bps += bps or 0
            disp = s.get("disposition") or {}
            bits = s.get("bits_per_raw_sample") or s.get("bits_per_sample")
            src.audio.append({
                "index": n_audio,  # se lee con -map 0:a:<index>
                "lang": t.get("language", "und"), "codec": s.get("codec_name", ""),
                "profile": s.get("profile", "") if s.get("profile") not in (None, "unknown") else "",
                "channels": s.get("channels"), "layout": s.get("channel_layout", "") or "",
                "sample_rate": _num(s.get("sample_rate")),
                "bits": int(bits) if str(bits or "").isdigit() and int(bits) else None,
                "bitrate": bps, "title": t.get("title", ""),
                "default": bool(disp.get("default")), "comment": bool(disp.get("comment")),
            })
            n_audio += 1
        elif s.get("codec_type") == "subtitle":
            src.subtitles.append({"index": len(src.subtitles),  # -map 0:s:<index>
                                  "lang": t.get("language", "und"), "codec": s.get("codec_name", ""),
                                  "title": t.get("title", ""),
                                  "forced": bool((s.get("disposition") or {}).get("forced")),
                                  "default": bool((s.get("disposition") or {}).get("default"))})
    if not v:
        if not src.audio:
            src.warnings.append("Sin pistas de vídeo ni de audio.")
        return src
    t = v.get("tags") or {}
    src.codec = v.get("codec_name", "")
    src.profile = v.get("profile", "") or ""
    src.width, src.height = int(v.get("width") or 0), int(v.get("height") or 0)
    src.pix_fmt = v.get("pix_fmt", "") or ""
    m = re.search(r"(\d+)(le|be)$", src.pix_fmt)
    src.bit_depth = int(m.group(1)) if m and "p" in src.pix_fmt else (10 if "10" in src.pix_fmt else 8)
    src.fps_str = v.get("avg_frame_rate") or v.get("r_frame_rate") or ""
    src.fps = _rate(src.fps_str) or _rate(v.get("r_frame_rate", "")) or 23.976
    src.color_primaries = v.get("color_primaries", "") or ""
    trc = v.get("color_transfer", "") or ""
    side = [d.get("side_data_type", "") for d in (v.get("side_data_list") or [])]
    dv = any("DOVI" in x or "Dolby Vision" in x for x in side)
    if trc == "smpte2084":
        src.hdr = "HDR10+DV" if dv else "HDR10"
    elif trc == "arib-std-b67":
        src.hdr = "HLG"
    elif dv:
        src.hdr = "DV"
        src.warnings.append("Dolby Vision sin capa HDR10: los colores de las capturas pueden salir mal.")
    fr = _tag(t, "NUMBER_OF_FRAMES")
    src.frames = int(fr) if fr and str(fr).isdigit() else None
    vb = _num(v.get("bit_rate")) or _num(_tag(t, "BPS"))
    if vb:
        src.video_bitrate = vb
    elif src.duration:
        total = _num(fmt.get("bit_rate")) or (size * 8 / src.duration)
        src.video_bitrate = max(total - audio_bps, 0) if not br else None
        src.video_bitrate_estimated = True
    if src.is_hdr:
        src.mastering_max_nits = _mastering(inp)
    return src


def _mastering(inp: str) -> float | None:
    r = ff.run([ff.FFPROBE, "-v", "error", "-select_streams", "v:0", "-read_intervals", "%+#1",
                "-show_frames", "-show_entries", "frame=side_data_list", "-of", "json", inp])
    try:
        frames = json.loads(r.stdout or "{}").get("frames", [])
    except json.JSONDecodeError:
        return None
    for fr in frames:
        for sd in fr.get("side_data_list", []) or []:
            ml = sd.get("max_luminance")
            if ml:
                a, _, b = str(ml).partition("/")
                try:
                    return float(a) / float(b or 1)
                except ValueError:
                    return None
    return None


def probe_all(paths: list[Path]) -> list[Source]:
    out = []
    for i, p in enumerate(paths):
        key = f"v{i + 1}"
        ff.log(f"Ficha técnica {key}: {p.name}")
        out.append(probe(p, key))
    return out
