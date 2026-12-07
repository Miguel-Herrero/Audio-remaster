"""Lectura de Blu-ray sin libbluray: montar la imagen y leer la playlist principal.

Con libbluray (ffmpeg de Linux) se usa el protocolo bluray: directamente. Sin él
(ffmpeg de Homebrew), en macOS se monta la imagen con hdiutil, se busca la playlist
más larga en BDMV/PLAYLIST y se leen sus clips .m2ts (con concat: si son varios).
También vale pasar una carpeta de disco ya montada o copiada (con BDMV dentro).
"""
from __future__ import annotations

import atexit
import plistlib
import struct
import subprocess
import sys
from pathlib import Path

from . import ff

_mounted: list[str] = []


def _detach_all():
    for mp in _mounted:
        subprocess.run(["hdiutil", "detach", mp, "-quiet"], capture_output=True)


atexit.register(_detach_all)


def mount_image(path: Path) -> Path | None:
    """Monta una imagen de disco (UDF) en macOS, en solo lectura y sin abrir Finder."""
    if sys.platform != "darwin":
        return None
    r = subprocess.run(["hdiutil", "attach", "-readonly", "-nobrowse", "-noverify", "-plist",
                        "-imagekey", "diskimage-class=CRawDiskImage", str(path)],
                       capture_output=True)
    if r.returncode != 0:
        ff.log(f"  aviso: hdiutil no pudo montar {path.name}: {r.stderr.decode('utf-8', 'replace')[-200:]}")
        return None
    try:
        info = plistlib.loads(r.stdout)
    except Exception:
        return None
    for ent in info.get("system-entities", []):
        mp = ent.get("mount-point")
        if mp:
            _mounted.append(mp)
            return Path(mp)
    return None


AUDIO_CODING = {0x03, 0x04, 0x80, 0x81, 0x82, 0x83, 0x84, 0x85, 0x86, 0xA1, 0xA2}
PG_CODING = {0x90, 0x91}
TEXT_CODING = {0x92}


def _stn_languages(b: bytes, stn: int) -> dict[int, str]:
    """Idiomas por PID de la tabla STN de un PlayItem (audio y subtítulos)."""
    langs: dict[int, str] = {}
    counts = b[stn + 4: stn + 11]  # vídeo, audio, PG, IG, audio sec., vídeo sec., PiP PG
    pos = stn + 16
    for group, n in enumerate(counts[:4]):  # basta con vídeo, audio, PG e IG (van en orden)
        for _ in range(n):
            e_len = b[pos]
            entry = b[pos + 1: pos + 1 + e_len]
            pos += 1 + e_len
            a_len = b[pos]
            attr = b[pos + 1: pos + 1 + a_len]
            pos += 1 + a_len
            if not entry or not attr:
                continue
            etype = entry[0]
            if etype == 1:
                pid = struct.unpack(">H", entry[1:3])[0]
            elif etype in (2, 4):
                pid = struct.unpack(">H", entry[3:5])[0]
            elif etype == 3:
                pid = struct.unpack(">H", entry[2:4])[0]
            else:
                continue
            coding = attr[0]
            lang = None
            if coding in AUDIO_CODING and len(attr) >= 5:
                lang = attr[2:5]
            elif coding in PG_CODING and len(attr) >= 4:
                lang = attr[1:4]
            elif coding in TEXT_CODING and len(attr) >= 5:
                lang = attr[2:5]
            if lang:
                code = lang.decode("ascii", "replace").strip().lower()
                if code.isalpha():
                    langs[pid] = code
    return langs


def parse_mpls(path: Path) -> tuple[float, list[str], dict[int, str]]:
    """(duración en s, clips, idiomas por PID) de una playlist .mpls."""
    b = path.read_bytes()
    if b[:4] != b"MPLS":
        return 0.0, [], {}
    pl_start = struct.unpack(">I", b[8:12])[0]
    n_items = struct.unpack(">H", b[pl_start + 6: pl_start + 8])[0]
    pos = pl_start + 10
    clips, dur, langs = [], 0.0, {}
    for i in range(n_items):
        length = struct.unpack(">H", b[pos: pos + 2])[0]
        clip = b[pos + 2: pos + 7].decode("ascii", "replace")
        multi_angle = bool(b[pos + 12] & 0x10)
        t_in, t_out = struct.unpack(">II", b[pos + 14: pos + 22])
        clips.append(clip)
        dur += max(t_out - t_in, 0) / 45000.0
        if i == 0:
            stn = pos + 34
            if multi_angle:
                stn += 2 + (b[pos + 34] - 1) * 10
            try:
                langs = _stn_languages(b, stn)
            except (IndexError, struct.error):
                langs = {}
        pos += 2 + length
    return dur, clips, langs


def main_playlist(root: Path) -> tuple[str, float, str, dict[int, str]] | None:
    """(entrada para ffmpeg, duración, nombre de playlist, idiomas por PID) de la película."""
    bdmv = root / "BDMV" if (root / "BDMV").is_dir() else root
    pl_dir, st_dir = bdmv / "PLAYLIST", bdmv / "STREAM"
    best = None
    for mpls in sorted(pl_dir.glob("*.mpls")):
        try:
            dur, clips, langs = parse_mpls(mpls)
        except (struct.error, OSError, IndexError):
            continue
        if not clips or len(set(clips)) < len(clips):  # playlists trampa con clips repetidos
            continue
        files = [st_dir / f"{c}.m2ts" for c in clips]
        if not all(f.exists() for f in files):
            continue
        if best is None or dur > best[1]:
            best = (files, dur, mpls.name, langs)
    if not best:
        return None
    files, dur, name, langs = best
    inp = str(files[0]) if len(files) == 1 else "concat:" + "|".join(str(f) for f in files)
    return inp, dur, name, langs


def resolve(path: Path) -> tuple[str | None, float | None, str, dict[int, str]]:
    """Entrada de ffmpeg para un Blu-ray (imagen o carpeta): (input, duración, nota, idiomas por PID)."""
    if "bluray" in ff.protocols():
        langs = {}
        if path.is_dir():  # con carpeta se pueden leer los idiomas aunque haya libbluray
            mp = main_playlist(path)
            langs = mp[3] if mp else {}
        return f"bluray:{path}", None, "", langs
    root = path if path.is_dir() else mount_image(path)
    if root is None:
        return None, None, ("Imagen de Blu-ray: este ffmpeg no tiene libbluray y no pude montarla. "
                            "Móntala en el Finder y pasa la carpeta del disco, o usa un ffmpeg con libbluray."), {}
    mp = main_playlist(root)
    if not mp:
        return None, None, "No encontré la playlist principal (BDMV/PLAYLIST).", {}
    inp, dur, name, langs = mp
    return inp, dur, f"Blu-ray leído sin libbluray: playlist {name}", langs
