"""Los modelos con que el PASO `separate` del pipeline puede separar.

No es el catalogo de la pestaña «Separar» (`msst_models.toml`): aquel es un
banco de pruebas con cualquier modelo de MSST; este es la lista corta de los
que el pipeline sabe meter en un proyecto de REAPER, cada uno atado a un
backend (local o MVSep) y a la forma de sus salidas.

La forma es lo que importa aguas abajo:

  * `("me",)`: un fondo unico, musica y efectos juntos (BS-Roformer).
    En REAPER, una pista «M&E» por idioma.
  * `("music", "effects")`: fondo partido en dos (BandIt Plus). En REAPER,
    dos pistas por idioma, sin mezclar — se ajustan por separado. Complica
    el montaje: por eso BS-Roformer es el de uso normal y BandIt Plus se
    reserva para cortes concretos.

El modelo por defecto de cada backend lo fija el perfil de serie; la UI y
`remaster run --sep-model` dejan elegir otro por ejecucion. Que modelo
gano las pruebas en esta serie: SH1984/pruebas-separacion.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Fondos posibles, en el orden en que salen como pistas.
BED_ME = "me"
BED_MUSIC = "music"
BED_EFFECTS = "effects"


@dataclass(frozen=True)
class SepModel:
    id: str
    backend: str  # "local" | "mvsep"
    label: str
    beds: tuple[str, ...]
    note: str = ""
    # local: con que se ejecuta. "audio_separator" usa `model_filename`;
    # "msst" llama a inference.py con el modelo `msst_id` del catalogo.
    engine: str = ""
    model_filename: str = ""
    msst_id: str = ""
    # mvsep: lo que se manda a la API.
    sep_type: str = ""
    add_opts: dict[str, str] = field(default_factory=dict)

    def cache_params(self) -> dict:
        """Lo que, si cambia, obliga a volver a separar."""
        params: dict = {"model": self.id, "beds": list(self.beds)}
        if self.backend == "local":
            params.update(engine=self.engine, model_filename=self.model_filename, msst_id=self.msst_id)
        else:
            params.update(sep_type=self.sep_type, add_opts=dict(sorted(self.add_opts.items())))
        return params

    def as_dict(self) -> dict:
        return {
            "id": self.id, "backend": self.backend, "label": self.label,
            "beds": list(self.beds), "note": self.note,
        }


SEP_MODELS: tuple[SepModel, ...] = (
    # ------------------------------------------------------------- local
    SepModel(
        id="bs_roformer_viperx", backend="local",
        label="🥇 BS-Roformer (viperx) — voz / M&E",
        beds=(BED_ME,),
        note="El de uso normal: voz + M&E, lo que encaja en el montaje. Deja algo de efectos en la voz. Unas 4 veces la duracion del audio (medido).",
        engine="audio_separator",
        model_filename="model_bs_roformer_ep_317_sdr_12.9755.ckpt",
    ),
    SepModel(
        id="bandit_plus", backend="local",
        label="🥈 BandIt Plus — voz / musica / efectos",
        beds=(BED_MUSIC, BED_EFFECTS),
        note="Separa mejor los efectos, pero en tres pistas: complica el montaje. Para cortes concretos. Solo CPU: unas 2,5 veces la duracion del audio.",
        engine="msst",
        msst_id="bandit_plus",
    ),
    # ------------------------------------------------------------- mvsep
    SepModel(
        id="mvsep_bs_roformer_124", backend="mvsep",
        label="🥇 BS-Roformer 124 bands (ver. 2026.07) — voz / M&E",
        beds=(BED_ME,),
        note="El de uso normal: voz + M&E, lo que encaja en el montaje. Deja algo de efectos en la voz (−22 dB de media).",
        sep_type="40", add_opts={"add_opt1": "171", "add_opt2": "2"},
    ),
    SepModel(
        id="mvsep_bandit_plus", backend="mvsep",
        label="🥈 BandIt Plus — voz / musica / efectos",
        beds=(BED_MUSIC, BED_EFFECTS),
        note="Separa mejor los efectos (probado en s03e05), pero en tres pistas: complica el montaje. Para cortes concretos.",
        sep_type="36",
    ),
    SepModel(
        id="mvsep_bs_roformer_2025_07", backend="mvsep",
        label="BS-Roformer ver. 2025.07 — voz / M&E",
        beds=(BED_ME,),
        note="El que se usaba antes de las pruebas de dic. 2026.",
        sep_type="40", add_opts={"add_opt1": "81", "add_opt2": "2"},
    ),
)

BY_ID: dict[str, SepModel] = {m.id: m for m in SEP_MODELS}


class SepModelError(ValueError):
    pass


def find_sep_model(model_id: str, backend: str | None = None) -> SepModel:
    model = BY_ID.get(model_id)
    if model is None:
        known = ", ".join(m.id for m in SEP_MODELS if backend in (None, m.backend))
        raise SepModelError(f"modelo de separacion desconocido: {model_id!r}. Opciones: {known}")
    if backend and model.backend != backend:
        raise SepModelError(
            f"{model_id!r} es del backend {model.backend!r}, no de {backend!r}"
        )
    return model


def models_for(backend: str) -> list[SepModel]:
    return [m for m in SEP_MODELS if m.backend == backend]
