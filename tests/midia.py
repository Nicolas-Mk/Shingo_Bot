"""Títulos falsos do AniList e diferenças entre anime e mangá, para testar os dois com o mesmo código."""
import importlib
from types import SimpleNamespace as NS

from tests.base import iso, sql

TIPOS = ("anime", "manga")


def titulo(mal_id: int, tipo: str = "anime", **mudar) -> dict:
    return {
        "idMal": mal_id, "title": {"english": f"Titulo {mal_id}", "romaji": "r"},
        "format": "TV" if tipo == "anime" else "MANGA", "status": "FINISHED",
        "episodes": 12, "duration": 24, "volumes": 5, "chapters": 30, "averageScore": 80,
        "popularity": 1000, "genres": [], "tags": [], "startDate": {"year": 2010},
        "coverImage": {"large": None, "extraLarge": None}, "siteUrl": "https://exemplo",
        "description": "", "studios": {"nodes": []}, "staff": {"edges": []}, **mudar,
    }


def modulo(tipo: str, nome: str):
    return importlib.import_module(f"cogs.{tipo}_{nome}")


def classe_com(mod, atributo: str):
    return next(c for c in vars(mod).values() if isinstance(c, type) and atributo in vars(c))


def quantidade(tipo: str) -> str:
    return "minutos" if tipo == "anime" else "volumes"


def na_lista(tipo: str, mal_id: int, status: str, quando: str | None = None, usuario: str = "conta"):
    """Põe o título na lista do MAL do usuário, como o tracker faz."""
    sql("INSERT OR REPLACE INTO mal_snapshots (username, tipo, item_id, snapshot, updated_at) VALUES (?, ?, ?, ?, ?)",
        usuario, tipo, str(mal_id), f'{{"status": "{status}"}}', quando or iso())


def util(**extra):
    async def capa(_):
        return None
    return NS(capa_quadrada=capa, **extra)
