"""Idioma de cada pista de audio, normalizado para poder agrupar.

Las etiquetas vienen como sea: «spa», «es», «esp», «Spanish»… y el castellano y
el latino comparten código. El título de la pista suele decir cuál es
(«Castellano 2.0», «Latino DTS»), así que se mira también. Agrupar mal aquí
mezclaría doblajes distintos en la misma comparación, que es justo lo que hay
que evitar.
"""
from __future__ import annotations

import re

# Código normalizado → nombre que se enseña.
NAMES = {
    "spa": "Castellano",
    "spa-lat": "Español latino",
    "cat": "Catalán",
    "eus": "Euskera",
    "glg": "Gallego",
    "eng": "Inglés",
    "fra": "Francés",
    "deu": "Alemán",
    "ita": "Italiano",
    "por": "Portugués",
    "jpn": "Japonés",
    "rus": "Ruso",
    "zho": "Chino",
    "kor": "Coreano",
    "und": "Sin idioma",
}

_ALIASES = {
    "es": "spa", "esp": "spa", "spa": "spa", "spanish": "spa", "español": "spa", "espanol": "spa",
    "castellano": "spa", "castilian": "spa",
    "ca": "cat", "cat": "cat", "catalan": "cat", "català": "cat",
    "eu": "eus", "eus": "eus", "baq": "eus", "basque": "eus", "euskera": "eus",
    "gl": "glg", "glg": "glg", "galician": "glg", "gallego": "glg",
    "en": "eng", "eng": "eng", "english": "eng", "inglés": "eng", "ingles": "eng",
    "fr": "fra", "fra": "fra", "fre": "fra", "french": "fra",
    "de": "deu", "deu": "deu", "ger": "deu", "german": "deu",
    "it": "ita", "ita": "ita", "italian": "ita",
    "pt": "por", "por": "por", "portuguese": "por",
    "ja": "jpn", "jpn": "jpn", "japanese": "jpn",
    "ru": "rus", "rus": "rus", "russian": "rus",
    "zh": "zho", "zho": "zho", "chi": "zho", "chinese": "zho",
    "ko": "kor", "kor": "kor", "korean": "kor",
    "und": "und", "": "und", "unk": "und", "mis": "und", "zxx": "und",
}

_LATINO = re.compile(r"\b(latino|latin[oa]?\s*americano|lat|mexican[oa]?|neutro|es-?419|es-?mx)\b", re.I)
_CASTILIAN = re.compile(r"\b(castellano|castilian|españa|espana|es-?es|spain)\b", re.I)
_COMMENTARY = re.compile(r"\b(comentario|comentarios|commentary|commentaries)\b", re.I)


def normalize(lang: str | None, title: str | None = "") -> str:
    """Código de grupo para una pista: «spa», «spa-lat», «eng», … o «und»."""
    raw = (lang or "").strip().lower().replace("_", "-")
    base = raw.split("-")[0]
    code = _ALIASES.get(raw) or _ALIASES.get(base) or (base if len(base) == 3 and base.isalpha() else "und")
    title = title or ""
    if code == "und":
        # Sin etiqueta: a veces el título lo dice todo.
        if _LATINO.search(title):
            return "spa-lat"
        if _CASTILIAN.search(title) or re.search(r"\bespañol\b|\bspanish\b", title, re.I):
            return "spa"
        if re.search(r"\b(english|inglés|ingles)\b", title, re.I):
            return "eng"
        return "und"
    if code == "spa":
        region = raw.split("-")[1] if "-" in raw else ""
        if region in ("419", "mx", "ar", "co", "cl", "us", "lat") or (
                _LATINO.search(title) and not _CASTILIAN.search(title)):
            return "spa-lat"
    return code


def name(code: str) -> str:
    return NAMES.get(code, code)


def is_commentary(title: str | None, disposition_comment: bool = False) -> bool:
    return disposition_comment or bool(_COMMENTARY.search(title or ""))
