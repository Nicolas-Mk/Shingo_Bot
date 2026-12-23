"""Filtros de ano/gênero dos rankings. Fica em cogs/ (não é um cog)."""
import sqlite3

from discord import app_commands

# valor = nome do gênero no AniList (o Discord aceita no máximo 25 opções)
GENEROS = [
    app_commands.Choice(name=nome, value=valor)
    for nome, valor in [
        ("Ação", "Action"), ("Aventura", "Adventure"), ("Comédia", "Comedy"),
        ("Drama", "Drama"), ("Ecchi", "Ecchi"), ("Fantasia", "Fantasy"),
        ("Terror", "Horror"), ("Garotas Mágicas", "Mahou Shoujo"), ("Mecha", "Mecha"),
        ("Música", "Music"), ("Mistério", "Mystery"), ("Psicológico", "Psychological"),
        ("Romance", "Romance"), ("Ficção Científica", "Sci-Fi"),
        ("Slice of Life", "Slice of Life"), ("Esportes", "Sports"),
        ("Sobrenatural", "Supernatural"), ("Suspense", "Thriller"),
    ]
]


def ids_filtrados(tipo: str, ano: int | None, genero: str | None) -> set[str]:
    """ids que batem com os filtros. tipo = 'anime' ou 'manga'. Bloqueante."""
    if tipo not in ("anime", "manga"):
        raise ValueError(tipo)

    sql = f"SELECT i.{tipo}_id FROM mal_{tipo}_info i WHERE 1 = 1"
    params = []
    if ano is not None:
        sql += " AND i.ano = ?"
        params.append(ano)
    if genero is not None:
        sql += f"""
            AND EXISTS (
                SELECT 1 FROM mal_{tipo}_generos r
                JOIN mal_generos g ON g.id = r.genero_id
                WHERE r.{tipo}_id = i.{tipo}_id AND g.nome = ?
            )
        """
        params.append(genero)

    with sqlite3.connect("usuarios.db") as conn:
        return {str(r[0]) for r in conn.execute(sql, params)}


async def setup(bot):
    """Não registra nada; evita erro se o bot carregar todos os arquivos de cogs/."""