"""Nomes e valores fixos do acompanhamento de listas (MAL/AniList): fontes, status e fuso."""
from datetime import timedelta, timezone

BRASILIA = timezone(timedelta(hours=-3))

FONTE_MAL     = "mal"
FONTE_ANILIST = "anilist"

NOMES_FONTE = {FONTE_MAL: "MyAnimeList", FONTE_ANILIST: "AniList"}


def nome_fonte(fonte: str) -> str:
    """Nome de exibição da fonte ('MyAnimeList' / 'AniList')."""
    return NOMES_FONTE.get(fonte, "MyAnimeList")


def url_perfil(username: str, fonte: str) -> str:
    """Link do perfil público do usuário na plataforma correta."""
    if fonte == FONTE_ANILIST:
        return f"https://anilist.co/user/{username}"
    return f"https://myanimelist.net/profile/{username}"


def formato_do_anilist(formato: str | None, pais: str | None) -> str | None:
    """Formato de mangá do AniList com o nome que o MAL usa. O AniList só separa
    manhwa, manhua e light novel pelo país de origem."""
    if formato == "NOVEL":
        return "light_novel" if pais == "JP" else "novel"
    if formato == "MANGA":
        return {"KR": "manhwa", "CN": "manhua", "TW": "manhua"}.get(pais, "manga")
    return formato.lower() if formato else None


TODOS_STATUS_ANIME = ["watching", "completed", "on_hold", "dropped", "plan_to_watch"]
TODOS_STATUS_MANGA = ["reading",  "completed", "on_hold", "dropped", "plan_to_read"]

STATUS_ANIME = {
    "watching":      ("watching", "Assistindo"),
    "completed":     ("completed", "Completou"),
    "on_hold":       ("on_hold",  "Pausou"),
    "dropped":       ("dropped",  "Dropou"),
    "plan_to_watch": ("plan",     "Planeja assistir"),
}

STATUS_MANGA = {
    "reading":      ("reading",  "Lendo"),
    "completed":    ("completed", "Completou"),
    "on_hold":      ("on_hold",  "Pausou"),
    "dropped":      ("dropped",  "Dropou"),
    "plan_to_read": ("plan",     "Planeja ler"),
}

ROTULOS_ANIME = {
    "watching":      "Assistindo",
    "completed":     "Completou",
    "on_hold":       "Em pausa",
    "dropped":       "Dropou",
    "plan_to_watch": "Planeja assistir",
}

ROTULOS_MANGA = {
    "reading":      "Lendo",
    "completed":    "Completou",
    "on_hold":      "Em pausa",
    "dropped":      "Dropou",
    "plan_to_read": "Planeja ler",
}
