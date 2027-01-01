"""
Utilitários compartilhados pelos três módulos de mangá:
  - manga_quest.py   (quest pessoal: /manga_aleatorio)
  - manga_pedido.py  (pedido da guilda de mangá, a cada 4~6h)
  - manga_raid.py    (raid mensal de mangá)

Reaproveita de anime_utils tudo que não depende do tipo de mídia (banco, sessão HTTP, avisos
no Discord, registro do MAL, formatação, card em Components V2, capa à direita). Aqui ficam só
as partes que mudam para mangá: query do AniList (type: MANGA, volumes no lugar de episódios),
recompensa/prazo, checagem de prequel, os dados do card (`_dados_card_manga`), o embed base
(ainda usado pela raid) e a classe MangaUtils (que herda de AnimeUtils).

O card em si é o mesmo do anime (`_container_quest` de anime_utils): o dict de dados do mangá
já traz os rótulos "Volumes" / "Leitura estimada". A capa fica à direita do texto e vem do
`capa_png` (preenchido com `await util.capa_quadrada(dados["capa"])`, método herdado do
AnimeUtils); para enviar/editar a mensagem use `_anexos` de anime_utils.

Modificadores de sorteio (gênero da semana / década sazonal): ver cogs/utils/modificadores.py.
"""
import asyncio
import math
import random
import sqlite3

import aiohttp
import discord

from cogs.utils.anime_utils import (
    ANILIST_URL,
    AUMENTO_POR_RECUSA,
    BANNER_PEDIDO,
    BANNER_QUEST,
    COR_EMBED,
    DB_PATH,
    MULT_MAR_DE_LAMA,
    POR_PAGINA,
    RELACOES_EXIGIDAS,
    SQL_GRAFIAS_DA_CONTA,
    TABLE,
    AnimeUtils,
    _agora,
    _container_quest,
    _fmt_minutos,
    _mult_mar_de_lama,
    _mult_nota,
    _ordem_ponderada,
    _sem_emoji,
    _slot_extra,
    _status_do_snapshot,
)
from utils.erros import ErroServicoExterno

# ----------------------------- CONFIGURAÇÃO -----------------------------
TIPO_MAL = "manga"                       # valor da coluna `tipo` em mal_snapshots para mangás
STATUS_IGNORADOS_MANGA = {"plan_to_read"}  # fora da equação: pode ser recomendado

# Banners do card de mangá. Por enquanto reaproveitam os de anime; para ter arte própria,
# coloque os arquivos em assets/ e troque aqui (ex.: "quest_manga.png", "pedido_manga.png").
BANNER_QUEST_MANGA = BANNER_QUEST
BANNER_PEDIDO_MANGA = BANNER_PEDIDO

# Quantas quests de mangá aceitas (em andamento) cada usuário pode ter ao mesmo tempo por
# servidor. Contagem SEPARADA da de anime (tabela própria). A raid não conta aqui.
# Quem compra o item "Slot extra de quest" na loja ganha +1 (ver _max_quests_manga).
MAX_QUESTS_ATIVAS_MANGA = 2

# Preço por VOLUME (um volume ~ 30 min de leitura, mais ou menos um episódio e meio).
# O multiplicador cata-lixo, o "mar de lama" e o aumento por recusa continuam valendo por cima.
FLINGERS_POR_VOLUME = 150
FLINGERS_ONE_SHOT = 150                   # one-shot não tem volume: valor fixo

# Só para exibir no card ("leitura estimada"); não entra na recompensa.
MINUTOS_POR_VOLUME = 30
MINUTOS_ONE_SHOT = 20

# Prazo: DIAS_POR_VOLUME por volume, entre o mínimo e o máximo.
PRAZO_MINIMO_DIAS = 15
PRAZO_MAXIMO_DIAS = 180
DIAS_POR_VOLUME = 5

ONE_SHOT = "ONE_SHOT"
FORMATOS = {"MANGA": "Mangá", "ONE_SHOT": "One-shot"}

# Piso de popularidade (nº de usuários com o mangá na lista do AniList).
# Se não houver resultado com o piso, o sorteio tenta de novo sem ele.
POPULARIDADE_MIN_MANGA = {"MANGA": 5000, "ONE_SHOT": 1500}

# duração -> (mínimo, máximo) de volumes, ambos inclusivos (só formato MANGA)
DURACOES_MANGA = {
    "curto":       (1, 5),
    "medio":       (6, 15),
    "longo":       (16, 30),
    "muito_longo": (31, 100000),
}

# Só mangás FINALIZADOS entram (não dá para dar Completed em algo ainda em publicação).
# $status é enviado como "FINISHED" em todas as buscas.
# startDate { year } serve para o modificador sazonal (década) no sorteio ponderado.
# coverImage { extraLarge } alimenta a capa do card (o Pillow reduz a imagem).
QUERY_MANGA = """
query ($ids: [Int], $format: MediaFormat, $status: MediaStatus, $minVol: Int, $maxVol: Int, $minPop: Int, $maxPop: Int, $minScore: Int, $genre: String, $startMin: FuzzyDateInt, $startMax: FuzzyDateInt, $page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    media(
      type: MANGA
      format: $format
      status: $status
      volumes_greater: $minVol
      volumes_lesser: $maxVol
      idMal_not_in: $ids
      popularity_greater: $minPop
      popularity_lesser: $maxPop
      averageScore_greater: $minScore
      genre: $genre
      startDate_greater: $startMin
      startDate_lesser: $startMax
      sort: POPULARITY_DESC
      isAdult: false
    ) {
      id
      idMal
      title { romaji english }
      format
      chapters
      volumes
      averageScore
      popularity
      genres
      startDate { year }
      tags { name rank }
      siteUrl
      coverImage { large extraLarge }
      relations {
        edges {
          relationType
          node { idMal type }
        }
      }
    }
  }
}
"""


# ------------------------------- CÁLCULOS ------------------------------
def _volumes_do(manga: dict) -> int:
    """Volumes cobrados do mangá (one-shot vale 1; a recompensa dele é FLINGERS_ONE_SHOT)."""
    if manga.get("format") == ONE_SHOT:
        return 1
    return manga.get("volumes") or 1


def _minutos_leitura(formato: str, volumes: int) -> int:
    por_vol = MINUTOS_ONE_SHOT if formato == ONE_SHOT else MINUTOS_POR_VOLUME
    return volumes * por_vol


def _prazo_dias(volumes: int) -> int:
    return min(PRAZO_MAXIMO_DIAS, max(PRAZO_MINIMO_DIAS, volumes * DIAS_POR_VOLUME))


def _calcular_oferta_manga(manga: dict, recusas: int) -> tuple[int, int, int, float]:
    """(volumes, recompensa, prazo_dias, mult_nota) de um mangá sorteado."""
    volumes = _volumes_do(manga)
    base = FLINGERS_ONE_SHOT if manga["format"] == ONE_SHOT else volumes * FLINGERS_POR_VOLUME
    mult_nota = _mult_nota(manga["averageScore"])
    recompensa = round(
        base * mult_nota * _mult_mar_de_lama(manga) * (AUMENTO_POR_RECUSA ** recusas)
    )
    return volumes, recompensa, _prazo_dias(volumes), mult_nota


# ------------------------------- BANCO ---------------------------------
# Tabelas (ver manga_migration.sql): manga_quests, manga_quest_recusas,
# manga_pedidos_guilda, manga_pedido_agenda, manga_raids, manga_raid_participantes.

def _ids_lidos(username: str) -> tuple[list[int], int, str | None]:
    """
    Retorna (ids_excluidos, total_na_lista, ultima_atualizacao) da lista de MANGÁ.
    Função bloqueante: chame via asyncio.to_thread.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"SELECT item_id, snapshot, updated_at FROM {TABLE} "
            f"WHERE username IN ({SQL_GRAFIAS_DA_CONTA}) AND tipo = ?",
            (username, username, TIPO_MAL),
        ).fetchall()
    conn.close()

    ids = []
    ultima = None
    for item_id, snapshot, updated_at in rows:
        if updated_at and (ultima is None or updated_at > ultima):
            ultima = updated_at
        if _status_do_snapshot(snapshot) in STATUS_IGNORADOS_MANGA:
            continue
        try:
            ids.append(int(item_id))
        except (TypeError, ValueError):
            continue
    return ids, len(rows), ultima


def _raids_ativas_manga(discord_id: int, guild_id: int) -> list[tuple]:
    """Raids de mangá em andamento do usuário: (titulo, mal_id, recompensa, expira_em)."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT r.titulo, r.mal_id, r.recompensa, p.expira_em "
            "FROM manga_raid_participantes p JOIN manga_raids r ON r.id = p.raid_id "
            "WHERE p.discord_id = ? AND p.guild_id = ? AND p.status = 'aceita' "
            "AND p.expira_em > ? ORDER BY p.entrou_em",
            (discord_id, guild_id, _agora()),
        ).fetchall()
    conn.close()
    return rows


def _max_quests_manga(discord_id: int, guild_id: int) -> int:
    """Limite de quests de MANGÁ ativas deste usuário (base + slot extra da loja). Bloqueante."""
    return MAX_QUESTS_ATIVAS_MANGA + _slot_extra(discord_id, guild_id)


# ------------------------- CARD EM COMPONENTS V2 -----------------------
# O card do mangá é o mesmo do anime (`_container_quest` de anime_utils): texto à esquerda,
# capa à direita (Section + Thumbnail com o `capa_png`), linha, botões e rodapé, sem o banner
# do AniList. O que muda é o dict de dados, que traz os rótulos "Volumes" e "Leitura estimada".
# Os arquivos (banner + capa) são enviados com `_anexos` de anime_utils.

def _dados_card_manga(manga: dict, volumes: int, recompensa: int, prazo: int,
                      mult_nota: float = 1.0, recusas: int = 0,
                      filtros: list[str] | None = None, custo: int = 0, mods=None) -> dict:
    """Converte o mangá do AniList + oferta calculada no dict que alimenta o card.
    A capa pronta para o Thumbnail ("capa_png") é preenchida pelo chamador, com
    `await util.capa_quadrada(dados["capa"])`, porque envolve baixar a imagem."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    romaji = manga["title"]["romaji"]
    nota = manga["averageScore"]
    formato = manga["format"]

    vols_txt = "1 (one-shot)" if formato == ONE_SHOT else f"{volumes}"
    if manga.get("chapters"):
        vols_txt += f" (~{manga['chapters']} caps)"

    bonus = []
    if mult_nota > 1:
        bonus.append(f"Cata-lixo (nota {nota}): ×{mult_nota:.2f}")
    if _mult_mar_de_lama(manga) > 1:
        bonus.append(f"Mar de lama (título longo + isekai + fantasia): ×{MULT_MAR_DE_LAMA:.2f}")
    if recusas:
        bonus.append(f"{recusas} recusa(s) seguida(s): ×{AUMENTO_POR_RECUSA ** recusas:.2f}")

    modificadores = []
    if mods:
        modificadores = [_sem_emoji(a) for a in (mods.avisos(manga) or [])]

    return {
        "titulo": titulo,
        "romaji": romaji if romaji and romaji != titulo else None,
        "link_mal": f"https://myanimelist.net/manga/{manga['idMal']}",
        "link_anilist": manga.get("siteUrl"),
        # URL da capa (extraLarge quando houver; o Pillow reduz)
        "capa": ((manga.get("coverImage") or {}).get("extraLarge")
                 or (manga.get("coverImage") or {}).get("large")),
        "formato": FORMATOS.get(formato, formato),
        "episodios": vols_txt,
        "rotulo_episodios": "Volumes",
        "tempo": _fmt_minutos(_minutos_leitura(formato, volumes)),
        "rotulo_tempo": "Leitura estimada",
        "nota": f"{nota}/100" if nota else "Sem nota",
        "recompensa": recompensa,
        "prazo": prazo,
        "bonus": bonus,
        "modificadores": modificadores,
        "filtros": [_sem_emoji(f) for f in (filtros or [])],
        "custo": custo,
        "generos": ", ".join((manga.get("genres") or [])[:5]),
    }


def _dados_card_lite_manga(titulo: str, mal_id: int, formato: str, volumes: int,
                           recompensa: int, prazo: int) -> dict:
    """
    Versão reduzida do dict do card, montada só com o que o banco guarda (usada para
    reconstruir um pedido da guilda depois de reiniciar o bot: sem capa, nota, gêneros etc.).
    """
    return {
        "titulo": titulo,
        "link_mal": f"https://myanimelist.net/manga/{mal_id}",
        "formato": FORMATOS.get(formato, formato),
        "episodios": "1 (one-shot)" if formato == ONE_SHOT else f"{volumes}",
        "rotulo_episodios": "Volumes",
        "tempo": _fmt_minutos(_minutos_leitura(formato, volumes)),
        "rotulo_tempo": "Leitura estimada",
        "recompensa": recompensa,
        "prazo": prazo,
    }


def _container_quest_manga(d: dict, **kwargs) -> discord.ui.Container:
    """
    Card do mangá (Container). É o mesmo card do anime (`_container_quest`, em anime_utils):
    banner do bot > [título + informações | capa à direita] > linha > botões > rodapé.
    Aceita os mesmos argumentos: banner, cor, rodape, acoes, extras.
    """
    return _container_quest(d, **kwargs)


def _view_estatica_manga(d: dict, **kwargs) -> discord.ui.LayoutView:
    """View só de exibição (sem botões) com o card: usada nos estados finais da mensagem."""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(_container_quest_manga(d, **kwargs))
    return view


# ------------------------------ EMBED ----------------------------------
def _embed_quest_manga(manga: dict, volumes: int, recompensa: int, prazo: int,
                       ultima: str | None, mult_nota: float = 1.0, recusas: int = 0,
                       filtros: list[str] | None = None, custo: int = 0,
                       rerolls: int = 0, total_rerolls: int = 0, mods=None) -> discord.Embed:
    """Embed base da quest de mangá (formato antigo). A raid ainda reaproveita e troca título/cor/rodapé.
    A quest pessoal e o pedido da guilda agora usam o card Components V2 (`_dados_card_manga`).
    `mods` (opcional): modificadores do sorteio; mostra os que este mangá cumpre."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    romaji = manga["title"]["romaji"]
    nota = manga["averageScore"]
    link_mal = f"https://myanimelist.net/manga/{manga['idMal']}"
    minutos = _minutos_leitura(manga["format"], volumes)

    embed = discord.Embed(title=f"📖 Quest: {titulo}", url=link_mal, color=COR_EMBED)
    if romaji and romaji != titulo:
        embed.description = f"*{romaji}*"
    vols_txt = "1 (one-shot)" if manga["format"] == ONE_SHOT else f"{volumes}"
    if manga.get("chapters"):
        vols_txt += f" (~{manga['chapters']} caps)"
    embed.add_field(name="Formato", value=FORMATOS.get(manga["format"], manga["format"]), inline=True)
    embed.add_field(name="Volumes", value=vols_txt, inline=True)
    embed.add_field(name="Leitura estimada", value=_fmt_minutos(minutos), inline=True)
    embed.add_field(name="Nota (AniList)", value=f"{nota}/100" if nota else "Sem nota", inline=True)
    embed.add_field(name="🏆 Recompensa", value=f"**{recompensa:,}** flingers".replace(",", "."), inline=True)
    embed.add_field(name="⏳ Prazo", value=f"{prazo} dias", inline=True)

    bonus = []
    if mult_nota > 1:
        bonus.append(f"⭐ Cata-lixo (nota {nota}): ×{mult_nota:.2f}")
    if _mult_mar_de_lama(manga) > 1:
        bonus.append(f"🌊 Mar de lama (título longo + isekai + fantasia): ×{MULT_MAR_DE_LAMA:.2f}")
    if recusas:
        bonus.append(f"📈 {recusas} recusa(s) seguida(s): ×{AUMENTO_POR_RECUSA ** recusas:.2f}")
    if bonus:
        embed.add_field(name="Bônus", value="\n".join(bonus), inline=False)

    if mods:
        avisos = mods.avisos(manga)
        if avisos:
            embed.add_field(name="🎲 Modificadores do sorteio", value="\n".join(avisos), inline=False)

    if filtros:
        embed.add_field(
            name="💸 Filtros pagos",
            value="\n".join(filtros) + f"\nCusto: **{custo}** flingers",
            inline=False,
        )

    if manga.get("genres"):
        embed.add_field(name="Gêneros", value=", ".join(manga["genres"][:5]), inline=False)
    embed.add_field(
        name="Links",
        value=f"[MyAnimeList]({link_mal}) • [AniList]({manga['siteUrl']})",
        inline=False,
    )
    if manga["coverImage"]["large"]:
        embed.set_thumbnail(url=manga["coverImage"]["large"])

    rodape = "Aceite e marque como Completed no MAL para receber."
    if ultima:
        rodape += f" • lista sincronizada em {ultima[:10]}"
    if rerolls:
        rodape += f" • rerolls: {rerolls}/{total_rerolls}"
    embed.set_footer(text=rodape)
    return embed


# ------------------------------ CLASSE ---------------------------------
class MangaUtils(AnimeUtils):
    """
    Herda de AnimeUtils (iniciar/fechar, dm, canal, avisar_canal, capa_quadrada,
    _sortear_com_piso) e troca só o que é específico de mangá: query, checagem de prequel,
    validação e o sorteio.
    Uso igual ao AnimeUtils: self.util = MangaUtils(bot); iniciar() no cog_load, fechar() no unload.
    """

    # Contagem de "plan to read" no sorteio ponderado (peso: PESO_POR_PLAN, em anime_utils).
    # Para desligar só no mangá, use: STATUS_PLAN = None e _contagem_plan retornando {}.
    TIPO_PLAN = TIPO_MAL            # "manga"
    STATUS_PLAN = "plan_to_read"

    async def consulta(self, variables: dict) -> dict:
        """Uma página da busca de mangá (mesma política de retry do AnimeUtils.consulta)."""
        ultimo_erro: Exception | None = None
        for tentativa in range(1, 4):
            try:
                async with self.session.post(
                    ANILIST_URL,
                    json={"query": QUERY_MANGA, "variables": variables},
                    timeout=aiohttp.ClientTimeout(total=20),
                ) as resp:
                    if resp.status == 429:
                        try:
                            espera = int(float(resp.headers.get("Retry-After", 5)))
                        except ValueError:
                            espera = 5
                        ultimo_erro = RuntimeError("AniList em rate limit")
                        await asyncio.sleep(espera)
                        continue
                    if resp.status >= 500:
                        ultimo_erro = RuntimeError(f"AniList HTTP {resp.status}")
                        await asyncio.sleep(1.5 * tentativa)
                        continue
                    if resp.status >= 400:
                        raise ErroServicoExterno(f"AniList HTTP {resp.status}")
                    body = await resp.json()
                    if "errors" in body:
                        raise ErroServicoExterno(body["errors"])
                    return body["data"]["Page"]
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo_erro = e
                await asyncio.sleep(1.5 * tentativa)
        raise ErroServicoExterno(f"AniList indisponível: {ultimo_erro!r}")

    @staticmethod
    def prequel_pendente(manga: dict, vistos: set[int]) -> bool:
        """True se o mangá tem prequel/série principal (de MANGÁ) que o usuário não leu.
        Relações com anime (ADAPTATION etc.) não contam."""
        edges = (manga.get("relations") or {}).get("edges") or []
        for edge in edges:
            if edge["relationType"] not in RELACOES_EXIGIDAS:
                continue
            node = edge["node"]
            if node.get("type") != "MANGA":
                continue
            id_mal = node.get("idMal")
            if id_mal is None:
                continue  # não dá pra verificar, deixa passar
            if id_mal not in vistos:
                return True
        return False

    def _escolher(self, media: list[dict], vistos: set[int], descartes: dict,
                  contagem: dict[int, int] | None = None, mods=None,
                  somente_unicos: bool = False):
        """Primeiro mangá válido da lista (ordem aleatória ponderada por plan_to_read e pelos
        modificadores `mods`) ou None.
        `somente_unicos` existe só para casar com a assinatura que o AnimeUtils._sortear_com_piso
        usa; a prioridade de títulos únicos vale apenas para anime, então aqui é ignorado.
        (A chave 'sem_duracao' do dict de descartes, herdada do anime, conta 'sem volumes'.)"""
        for manga in _ordem_ponderada(media, contagem or {}, mods):
            if manga.get("idMal") is None:
                descartes["sem_idMal"] += 1
                continue
            if manga.get("format") != ONE_SHOT and not manga.get("volumes"):
                descartes["sem_duracao"] += 1
                continue
            if self.prequel_pendente(manga, vistos):
                descartes["prequel_nao_visto"] += 1
                continue
            return manga
        return None

    async def sortear(self, ids: list[int], formato: str, min_vols: int, max_vols: int,
                      genero: str | None = None, inicio_data: int | None = None,
                      fim_data: int | None = None, excluir: list[int] | None = None,
                      mods=None, dropados: set[int] = frozenset()):
        """
        Retorna o mangá sorteado ou None. Mesma lógica do AnimeUtils.sortear, mas com
        volumes, só FINALIZADOS e piso de popularidade de POPULARIDADE_MIN_MANGA.
        One-shot não filtra volumes (muitos vêm sem contagem no AniList).
        `dropados`: lidos pela metade, não liberam a sequência (ver AnimeUtils.sortear).
        `mods`: modificadores semanal/sazonal (ver cogs/utils/modificadores.py).
        """
        vistos = set(ids) - dropados
        base = {
            "ids": ids + (excluir or []),
            "format": formato,
            "status": "FINISHED",
            "perPage": POR_PAGINA,
        }
        if formato != ONE_SHOT:
            base["minVol"] = min_vols - 1   # volumes_greater = "maior que"
            base["maxVol"] = max_vols + 1   # volumes_lesser  = "menor que"
        if genero:
            base["genre"] = genero
        if inicio_data is not None:
            base["startMin"] = inicio_data
        if fim_data is not None:
            base["startMax"] = fim_data

        for piso in dict.fromkeys((POPULARIDADE_MIN_MANGA.get(formato, 0), 0)):
            manga = await self._sortear_com_piso(base, piso, vistos, formato, min_vols, max_vols, mods)
            if manga:
                return manga
        return None


async def setup(bot):
    """Sem cog aqui. O setup vazio só evita erro se o seu loader carregar todo arquivo da pasta."""
    pass