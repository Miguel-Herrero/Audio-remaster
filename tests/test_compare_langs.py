"""Agrupación por idioma de las pistas (remaster/compare/langs.py).

Agrupar mal mete doblajes distintos en la misma comparación: el castellano y
el latino comparten código «spa» y solo el título los separa.
"""

from __future__ import annotations

import pytest

from remaster.compare.langs import is_commentary, name, normalize


@pytest.mark.parametrize("lang,title,expected", [
    ("spa", "", "spa"),
    ("es", "", "spa"),
    ("esp", "Castellano DTS", "spa"),
    ("spa", "Latino 2.0", "spa-lat"),
    ("spa", "Español (Latino)", "spa-lat"),
    ("es-419", "", "spa-lat"),
    ("es-ES", "", "spa"),
    ("spa", "Castellano 2.0 (no latino)", "spa"),
    ("und", "Castellano AC3", "spa"),
    ("und", "Latino", "spa-lat"),
    ("und", "English DTS", "eng"),
    ("", "", "und"),
    ("eng", "", "eng"),
    ("en", "Commentary", "eng"),
    ("ger", "", "deu"),
    ("fre", "", "fra"),
    ("ita", "DTS iTA", "ita"),
    ("hun", "", "hun"),
])
def test_normalize(lang, title, expected):
    assert normalize(lang, title) == expected


def test_names_are_in_spanish():
    assert name("spa") == "Castellano"
    assert name("spa-lat") == "Español latino"
    assert name("xyz") == "xyz"


def test_commentary_by_title_or_disposition():
    assert is_commentary("Comentarios del director")
    assert is_commentary("Audio Commentary")
    assert is_commentary("", True)
    assert not is_commentary("Castellano DTS")
