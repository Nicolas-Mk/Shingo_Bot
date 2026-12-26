"""
Títulos de animes e mangás pelo id do MAL, com cache no banco (mal_titulos).

A API do MAL só entrega um título por requisição e exige pausas: 50 títulos levam uns 13 s.
Por isso o que não está no cache vem do AniList, 50 por requisição, e depois da resposta o
título do MAL (que às vezes é escrito de outro jeito) substitui o provisório em segundo plano.
"""
import asyncio
import os
import sqlite3
from contextlib import closing

import aiohttp

from utils.erros import ErroServicoExterno, erros
from utils.mal_api import mal_get

DB_PATH = "usuarios.db"
MAL_API_BASE = "https://api.myanimelist.net/v2"
ANILIST_URL = "https://graphql.anilist.co"
LOTE_ANILIST = 50           # máximo por página
MAL_SIMULTANEAS = 3         # limites para não ser bloqueado pela API do MAL
MAL_PAUSA = 0.5

_QUERY = """
query ($ids: [Int], $tipo: MediaType) {
  Page(perPage: 50) {
    media(idMal_in: $ids, type: $tipo) { idMal title { romaji english } }
  }
}
"""

_em_troca: set[tuple[str, str]] = set()   # (tipo, item_id) já sendo buscados no MAL


def _ler_cache(tipo: str, ids: list[str]) -> dict[str, tuple[str, str]]:
    """{item_id: (titulo, fonte)}. Bloqueante."""
    if not ids:
        return {}
    marcas = ",".join("?" * len(ids))
    with closing(sqlite3.connect(DB_PATH)) as conn:
        rows = conn.execute(
            f"SELECT item_id, titulo, fonte FROM mal_titulos WHERE tipo = ? AND item_id IN ({marcas})",
            (tipo, *ids),
        ).fetchall()
    return {r[0]: (r[1], r[2]) for r in rows}


def _salvar_cache(tipo: str, titulos: dict[str, str], fonte: str):
    """Bloqueante. Um título do AniList nunca substitui um do MAL."""
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as conn, conn:
        conn.executemany(
            "INSERT INTO mal_titulos (tipo, item_id, titulo, fonte) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(tipo, item_id) DO UPDATE SET titulo = excluded.titulo, fonte = excluded.fonte "
            "WHERE excluded.fonte = 'mal'",
            [(tipo, i, t, fonte) for i, t in titulos.items()],
        )


async def _guardar(tipo: str, titulos: dict[str, str], fonte: str):
    """O cache é só um atalho: se não gravar, o comando segue com o que já buscou."""
    if not titulos:
        return
    try:
        await asyncio.to_thread(_salvar_cache, tipo, titulos, fonte)
    except sqlite3.Error as e:
        erros.registrar(e, "ao guardar títulos no cache")


async def _buscar_anilist(tipo: str, ids: list[str]) -> dict[str, str]:
    """Títulos em lote. Em falha, devolve o que conseguiu."""
    titulos: dict[str, str] = {}
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            for n in range(0, len(ids), LOTE_ANILIST):
                variaveis = {"ids": [int(i) for i in ids[n:n + LOTE_ANILIST]], "tipo": tipo.upper()}
                async with session.post(ANILIST_URL, json={"query": _QUERY, "variables": variaveis}) as resp:
                    if resp.status != 200:
                        raise ErroServicoExterno(f"AniList respondeu HTTP {resp.status}")
                    dados = await resp.json()
                for m in dados["data"]["Page"]["media"]:
                    nome = m["title"].get("romaji") or m["title"].get("english")
                    if nome:
                        titulos[str(m["idMal"])] = nome
    except Exception as e:
        erros.registrar(e, "ao buscar títulos em lote no AniList", tipo=tipo)
    return titulos


async def _buscar_mal(tipo: str, ids: list[str], comando: bool = False) -> dict[str, str]:
    """Títulos um a um no MAL. Os que falharem ficam de fora."""
    titulos: dict[str, str] = {}
    vagas = asyncio.Semaphore(MAL_SIMULTANEAS)
    headers = {"X-MAL-CLIENT-ID": os.getenv("MAL_CLIENT_ID", "")}

    async with aiohttp.ClientSession(headers=headers) as session:
        async def buscar(item_id: str):
            async with vagas:
                try:
                    async with mal_get(session, f"{MAL_API_BASE}/{tipo}/{item_id}", params={"fields": "title"},
                                       timeout=aiohttp.ClientTimeout(total=8), comando=comando) as resp:
                        if resp.status != 200:
                            raise ErroServicoExterno(f"MAL respondeu HTTP {resp.status}")
                        nome = (await resp.json()).get("title")
                        if nome:
                            titulos[item_id] = nome
                except Exception as e:
                    erros.registrar(e, "ao buscar título no MAL", tipo=tipo, item=item_id)
                await asyncio.sleep(MAL_PAUSA)

        await asyncio.gather(*[buscar(i) for i in ids])
    return titulos


async def _trocar_provisorios(tipo: str, ids: list[str]):
    """Busca no MAL o título definitivo dos que estão com o do AniList."""
    ids = [i for i in ids if (tipo, i) not in _em_troca]
    chaves = {(tipo, i) for i in ids}
    _em_troca.update(chaves)
    try:
        await _guardar(tipo, await _buscar_mal(tipo, ids), "mal")
    finally:
        _em_troca.difference_update(chaves)


async def obter_titulos(tipo: str, ids: list[str]) -> dict[str, str]:
    """
    {item_id: título}; tipo = 'anime' ou 'manga'. Item sem título em lugar nenhum fica de fora.
    """
    cache = await asyncio.to_thread(_ler_cache, tipo, ids)
    titulos = {i: t for i, (t, _) in cache.items()}
    provisorios = [i for i, (_, fonte) in cache.items() if fonte != "mal"]

    faltam = [i for i in ids if i not in titulos]
    if faltam:
        novos = await _buscar_anilist(tipo, faltam)
        await _guardar(tipo, novos, "anilist")
        titulos.update(novos)
        provisorios += novos

        faltam = [i for i in faltam if i not in novos]
        if faltam:
            do_mal = await _buscar_mal(tipo, faltam, comando=True)
            await _guardar(tipo, do_mal, "mal")
            titulos.update(do_mal)

    if provisorios:
        erros.vigiar(asyncio.create_task(_trocar_provisorios(tipo, provisorios)), "ao trocar títulos provisórios")
    return titulos
