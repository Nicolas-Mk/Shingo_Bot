import asyncio
import aiohttp
import json
import os
import sqlite3
import statistics

import discord
from discord.ext import commands
from discord import app_commands
from database.mal_repo import carregar_usuarios
from utils.erros import erros
from utils.mal_api import mal_get


MAL_CLIENT_ID: str = os.getenv("MAL_CLIENT_ID", "")
MAL_API_BASE        = "https://api.myanimelist.net/v2"
ANILIST_API_BASE    = "https://graphql.anilist.co"

# Constantes do pseudomean (média bayesiana). Ajuste conforme preferir.
PSEUDOMEAN_PRIOR = 6.5   # nota "esperada" quando há pouca informação
PSEUDOMEAN_PESO  = 14    # quantas notas "fictícias" a prior vale

STATUS_LABEL_ANIME = {
    "watching":      "Assistindo",
    "completed":     "Completou",
    "on_hold":       "Em pausa",
    "dropped":       "Dropou",
    "plan_to_watch": "Quer assistir",
}

STATUS_LABEL_MANGA = {
    "reading":      "Lendo",
    "completed":    "Completou",
    "on_hold":      "Em pausa",
    "dropped":      "Dropou",
    "plan_to_read": "Quer ler",
}

# Tradução dos valores do campo "source" do MAL/AniList (material de origem do anime)
SOURCE_LABELS = {
    "original":      "Original",
    "manga":         "Mangá",
    "4_koma_manga":  "Mangá 4-koma",
    "web_manga":     "Web Mangá",
    "digital_manga": "Mangá Digital",
    "novel":         "Novel",
    "light_novel":   "Light Novel",
    "visual_novel":  "Visual Novel",
    "game":          "Jogo",
    "card_game":     "Card Game",
    "book":          "Livro",
    "picture_book":  "Livro Ilustrado",
    "radio":         "Rádio",
    "music":         "Música",
    "web_novel":     "Web Novel",
    "mixed_media":   "Mixed Media",
    "doujinshi":     "Doujinshi",
    "anime":         "Anime",
    "other":         "Outro",
}


# ──────────────────────────────────────────────────────────────────
#  Helpers de banco
# ──────────────────────────────────────────────────────────────────

def _buscar_entradas_locais(item_id: str, tipo: str, usuarios: list[str]) -> dict[str, dict]:
    """
    Retorna { username: snapshot_dict } para todos os usuários que têm
    o item_id na tabela mal_snapshots.
    """
    if not usuarios:
        return {}
    placeholders = ",".join("?" * len(usuarios))
    with sqlite3.connect("usuarios.db") as conn:
        rows = conn.execute(
            f"SELECT username, snapshot FROM mal_snapshots "
            f"WHERE tipo = ? AND item_id = ? AND username IN ({placeholders})",
            [tipo, item_id, *usuarios],
        ).fetchall()
    result = {}
    for username, snap_json in rows:
        try:
            result[username] = json.loads(snap_json)
        except Exception as e:
            erros.registrar(e, "ao ler o snapshot de um usuário")
    return result


def _estatisticas_footer(entradas: dict[str, dict]) -> str:
    """
    Monta o texto do footer:
    Pseudomean: X • Mean: X • Std: X • Scores: N • Completed: N
    """
    notas = [e.get("score", 0) for e in entradas.values() if e.get("score", 0) > 0]
    completos = sum(1 for e in entradas.values() if e.get("status") == "completed")

    if not notas:
        return f"Scores: 0 • Completed: {completos}"

    n = len(notas)
    mean = sum(notas) / n
    std = statistics.pstdev(notas)  # desvio padrão populacional
    pseudomean = (sum(notas) + PSEUDOMEAN_PRIOR * PSEUDOMEAN_PESO) / (n + PSEUDOMEAN_PESO)

    return (
        f"Pseudomean: {pseudomean:.3f} • Mean: {mean:.3f} • Std: {std:.3f} "
        f"• Scores: {n} • Completed: {completos}"
    )


# ──────────────────────────────────────────────────────────────────
#  Helpers de formatação — linhas extras do embed (formato, nota,
#  estúdio/autor, ano e fonte)
# ──────────────────────────────────────────────────────────────────

def _campos_extra_anime(dados_mal: dict, extra_al: dict) -> list[tuple[str, str]]:
    """
    Monta os campos (label/valor) da grade de dados do anime, no estilo
    AniSearch: Episódios, Formato, Nota, Estúdio, Ano, Fonte.
    Prioriza dados do MAL e usa o AniList como fallback quando algo faltar.
    Só inclui campos cujo valor foi encontrado.
    """
    campos: list[tuple[str, str]] = []

    num_eps = dados_mal.get("num_episodes")
    if num_eps:
        campos.append(("Episódios", str(num_eps)))

    formato = (dados_mal.get("media_type") or extra_al.get("format") or "").upper().replace("_", " ")
    if formato:
        campos.append(("Formato", formato))

    nota = dados_mal.get("mean")
    if not nota and extra_al.get("averageScore"):
        nota = round(extra_al["averageScore"] / 10, 2)
    if nota:
        campos.append(("Nota MAL", f"{nota}/10"))

    estudios = dados_mal.get("studios") or []
    nome_estudio = ", ".join(s.get("name", "") for s in estudios[:2] if s.get("name"))
    if not nome_estudio:
        estudios_al = (extra_al.get("studios") or {}).get("nodes") or []
        nome_estudio = ", ".join(s.get("name", "") for s in estudios_al[:2] if s.get("name"))
    if nome_estudio:
        campos.append(("Estúdio", nome_estudio))

    ano = (dados_mal.get("start_season") or {}).get("year")
    if not ano:
        ano = (extra_al.get("startDate") or {}).get("year")
    if ano:
        campos.append(("Ano", str(ano)))

    fonte_raw = (dados_mal.get("source") or extra_al.get("source") or "").lower()
    fonte = SOURCE_LABELS.get(fonte_raw, fonte_raw.replace("_", " ").title() if fonte_raw else None)
    if fonte:
        campos.append(("Fonte", fonte))

    return campos


def _campos_extra_manga(dados_mal: dict, extra_al: dict) -> list[tuple[str, str]]:
    """
    Monta os campos (label/valor) da grade de dados do mangá, no estilo
    AniSearch: Capítulos, Formato, Nota, Autor, Ano.
    """
    campos: list[tuple[str, str]] = []

    num_caps = dados_mal.get("num_chapters")
    if num_caps:
        campos.append(("Capítulos", str(num_caps)))

    formato = (dados_mal.get("media_type") or extra_al.get("format") or "").upper().replace("_", " ")
    if formato:
        campos.append(("Formato", formato))

    nota = dados_mal.get("mean")
    if not nota and extra_al.get("averageScore"):
        nota = round(extra_al["averageScore"] / 10, 2)
    if nota:
        campos.append(("Nota MAL", f"{nota}/10"))

    autores = dados_mal.get("authors") or []
    nomes_autores = ", ".join(
        filter(None, (
            f"{a.get('node', {}).get('first_name', '')} {a.get('node', {}).get('last_name', '')}".strip()
            for a in autores[:2]
        ))
    )
    if nomes_autores:
        campos.append(("Autor", nomes_autores))

    serializacoes = dados_mal.get("serialization") or []
    nome_revista = ", ".join(
        s.get("node", {}).get("name", "") for s in serializacoes[:2] if s.get("node", {}).get("name")
    )
    if nome_revista:
        campos.append(("Revista", nome_revista))

    ano = None
    start_date = dados_mal.get("start_date")
    if start_date:
        ano = start_date.split("-")[0]
    if not ano:
        ano = (extra_al.get("startDate") or {}).get("year")
    if ano:
        campos.append(("Ano", str(ano)))

    return campos


def _cor_da_capa(extra_al: dict, padrao: int) -> int:
    """
    Cor primária da capa, fornecida pelo AniList em coverImage.color (ex.:
    "#f1a14d"). Se não houver, usa a cor padrão do comando.
    """
    cor = (extra_al.get("coverImage") or {}).get("color")
    if cor:
        try:
            return int(cor.lstrip("#"), 16)
        except ValueError:
            pass
    return padrao


# ────────────────────────────────────────────────────────────────
#  Helpers de listagem (uma única coluna por status)
# ────────────────────────────────────────────────────────────────

def _limitar_valor(linhas: list[str], limite: int = 1024) -> str:
    """Junta as linhas respeitando um limite de caracteres."""
    texto = "\n".join(linhas)
    if len(texto) <= limite:
        return texto

    mantidas: list[str] = []
    tamanho = 0
    for i, linha in enumerate(linhas):
        sufixo = f"\n… e mais {len(linhas) - i}"
        if tamanho + len(linha) + 1 + len(sufixo) > limite:
            return "\n".join(mantidas) + sufixo
        mantidas.append(linha)
        tamanho += len(linha) + 1
    return "\n".join(mantidas)


def _linhas_por_status(
    entradas: dict[str, dict],
    labels: dict[str, str],
    status_ativo: str,
    campo_progresso: str,
    prefixo_progresso: str,
) -> dict[str, list[str]]:
    """
    Agrupa os membros por status e devolve as linhas já formatadas:
    `username` — EP 12 · **9/10**
    """
    por_status: dict[str, list[str]] = {}
    for username, entrada in sorted(entradas.items(), key=lambda x: x[0].lower()):
        status = entrada.get("status", "")
        score  = entrada.get("score", 0)
        prog   = entrada.get(campo_progresso, 0)

        linha = f"`{username}`"
        detalhes = []
        if status == status_ativo and prog:
            detalhes.append(f"{prefixo_progresso} {prog}")
        if score and score > 0:
            detalhes.append(f"**{score}/10**")
        if detalhes:
            linha += f" — {' · '.join(detalhes)}"

        por_status.setdefault(labels.get(status, status), []).append(linha)
    return por_status


# Configuração de cada tipo (usada pelos comandos /mal_anime e /mal_manga)
_CONFIG = {
    "anime": {
        "labels":    STATUS_LABEL_ANIME,
        "ativo":     "watching",
        "campo":     "num_episodes_watched",
        "prefixo":   "EP",
        "campos":    _campos_extra_anime,
        "cor":       0x2E51A2,
        "url":       "https://myanimelist.net/anime/",
        "este":      "este anime",
        "nao_achou": "Nenhum anime encontrado para",
        "vazio":     "Nenhum membro da lista assistiu ou tem este anime na lista.",
    },
    "manga": {
        "labels":    STATUS_LABEL_MANGA,
        "ativo":     "reading",
        "campo":     "num_chapters_read",
        "prefixo":   "Cap",
        "campos":    _campos_extra_manga,
        "cor":       0x4E0D0D,
        "url":       "https://myanimelist.net/manga/",
        "este":      "este mangá",
        "nao_achou": "Nenhum mangá encontrado para",
        "vazio":     "Nenhum membro da lista leu ou tem este mangá na lista.",
    },
}


# ──────────────────────────────────────────────────────────────────
#  Helpers de API — MyAnimeList (fonte primária)
# ──────────────────────────────────────────────────────────────────

async def _buscar_anime(session: aiohttp.ClientSession, query: str) -> list[dict]:
    url    = f"{MAL_API_BASE}/anime"
    params = {
        "q": query,
        "limit": 8,
        "fields": "id,title,main_picture,num_episodes,media_type,mean,studios{name},start_season{year},source",
    }
    try:
        async with mal_get(session, url, params=params, timeout=aiohttp.ClientTimeout(total=15), comando=True) as resp:
            if resp.status == 200:
                return (await resp.json()).get("data", [])
    except Exception as e:
        erros.registrar(e, f"Erro ao buscar anime '{query}' no MAL")
    return []


async def _buscar_manga(session: aiohttp.ClientSession, query: str) -> list[dict]:
    url    = f"{MAL_API_BASE}/manga"
    params = {
        "q": query,
        "limit": 8,
        "fields": "id,title,main_picture,num_chapters,media_type,mean,authors{first_name,last_name},start_date,serialization{name}",
    }
    try:
        async with mal_get(session, url, params=params, timeout=aiohttp.ClientTimeout(total=15), comando=True) as resp:
            if resp.status == 200:
                return (await resp.json()).get("data", [])
    except Exception as e:
        erros.registrar(e, f"Erro ao buscar manga '{query}' no MAL")
    return []


async def _buscar_detalhes_anime(session: aiohttp.ClientSession, anime_id: int) -> dict:
    try:
        async with mal_get(
            session, f"{MAL_API_BASE}/anime/{anime_id}",
            params={
                "fields": "id,title,main_picture,num_episodes,media_type,mean,studios{name},start_season{year},source",
            },
            timeout=aiohttp.ClientTimeout(total=15), comando=True,
        ) as resp:
            if resp.status == 200:
                return await resp.json()
    except Exception as e:
        erros.registrar(e, f"Erro ao buscar detalhes do anime {anime_id} no MAL")
    return {}


async def _buscar_detalhes_manga(session: aiohttp.ClientSession, manga_id: int) -> dict:
    try:
        async with mal_get(
            session, f"{MAL_API_BASE}/manga/{manga_id}",
            params={
                "fields": "id,title,main_picture,num_chapters,media_type,mean,authors{first_name,last_name},start_date,serialization{name}",
            },
            timeout=aiohttp.ClientTimeout(total=15), comando=True,
        ) as resp:
            if resp.status == 200:
                return await resp.json()
    except Exception as e:
        erros.registrar(e, f"Erro ao buscar detalhes do manga {manga_id} no MAL")
    return {}


# ──────────────────────────────────────────────────────────────────
#  Helpers de API — AniList (fallback de nome/detalhes + banner)
# ──────────────────────────────────────────────────────────────────
#
# Usados quando o MAL falha ou não retorna resultado, e também para
# buscar o banner (o MAL não expõe esse campo). O AniList expõe o
# campo `idMal`, que é o mesmo ID usado nas listas do MAL — por isso
# conseguimos usar o resultado dele e ainda casar corretamente com as
# entradas salvas em mal_snapshots (que são indexadas por ID do MAL).

_ANILIST_SEARCH_QUERY = """
query ($search: String, $type: MediaType) {
  Page(perPage: 8) {
    media(search: $search, type: $type) {
      idMal
      title { romaji english }
      coverImage { medium }
      episodes
      chapters
    }
  }
}
"""

_ANILIST_DETAIL_QUERY = """
query ($idMal: Int, $type: MediaType) {
  Media(idMal: $idMal, type: $type) {
    idMal
    title { romaji english }
    coverImage { medium }
    episodes
    chapters
  }
}
"""

# Query complementar: banner + campos extras (usada como fallback e
# sempre chamada para pegar o banner, já que o MAL não tem esse campo)
_ANILIST_EXTRA_QUERY = """
query ($idMal: Int, $type: MediaType) {
  Media(idMal: $idMal, type: $type) {
    bannerImage
    coverImage { color }
    format
    averageScore
    startDate { year }
    source
    studios(isMain: true) { nodes { name } }
  }
}
"""


async def _anilist_query(session: aiohttp.ClientSession, query: str, variables: dict) -> dict:
    try:
        async with session.post(
            ANILIST_API_BASE,
            json={"query": query, "variables": variables},
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            if resp.status == 200:
                payload = await resp.json()
                return payload.get("data") or {}
    except Exception as e:
        erros.registrar(e, "Erro ao consultar AniList")
    return {}


def _anilist_media_to_node(media: dict, tipo: str) -> dict | None:
    """
    Converte um objeto 'media' retornado pelo AniList para o mesmo formato
    de 'node' usado nas respostas do MAL (id, title, main_picture, num_episodes/num_chapters).
    Retorna None se não houver idMal, já que sem ele não conseguimos casar
    com as entradas locais dos usuários.
    """
    id_mal = media.get("idMal")
    if not id_mal:
        return None

    title_obj = media.get("title") or {}
    titulo = title_obj.get("english") or title_obj.get("romaji")
    if not titulo:
        return None

    node = {
        "id": id_mal,
        "title": titulo,
        "main_picture": {"medium": (media.get("coverImage") or {}).get("medium")},
    }
    if tipo == "anime":
        node["num_episodes"] = media.get("episodes")
    else:
        node["num_chapters"] = media.get("chapters")
    return node


async def _buscar_anime_anilist(session: aiohttp.ClientSession, query: str) -> list[dict]:
    data   = await _anilist_query(session, _ANILIST_SEARCH_QUERY, {"search": query, "type": "ANIME"})
    medias = (data.get("Page") or {}).get("media") or []
    nodes  = []
    for m in medias:
        node = _anilist_media_to_node(m, "anime")
        if node:
            nodes.append({"node": node})
    return nodes


async def _buscar_manga_anilist(session: aiohttp.ClientSession, query: str) -> list[dict]:
    data   = await _anilist_query(session, _ANILIST_SEARCH_QUERY, {"search": query, "type": "MANGA"})
    medias = (data.get("Page") or {}).get("media") or []
    nodes  = []
    for m in medias:
        node = _anilist_media_to_node(m, "manga")
        if node:
            nodes.append({"node": node})
    return nodes


async def _buscar_detalhes_anime_anilist(session: aiohttp.ClientSession, mal_id: int) -> dict:
    data  = await _anilist_query(session, _ANILIST_DETAIL_QUERY, {"idMal": mal_id, "type": "ANIME"})
    media = data.get("Media")
    if not media:
        return {}
    return _anilist_media_to_node(media, "anime") or {}


async def _buscar_detalhes_manga_anilist(session: aiohttp.ClientSession, mal_id: int) -> dict:
    data  = await _anilist_query(session, _ANILIST_DETAIL_QUERY, {"idMal": mal_id, "type": "MANGA"})
    media = data.get("Media")
    if not media:
        return {}
    return _anilist_media_to_node(media, "manga") or {}


async def _buscar_extra_anilist(session: aiohttp.ClientSession, mal_id: int, tipo: str) -> dict:
    """
    Busca dados complementares no AniList a partir do ID do MAL: banner,
    formato, nota, ano, fonte e estúdio principal. Chamada sempre (não só
    como fallback) porque o banner só existe no AniList.
    """
    media_type = "ANIME" if tipo == "anime" else "MANGA"
    data = await _anilist_query(session, _ANILIST_EXTRA_QUERY, {"idMal": mal_id, "type": media_type})
    return data.get("Media") or {}


# ────────────────────────────────────────────────────────────────
#  Cog
# ────────────────────────────────────────────────────────────────

class MalLookupCog(commands.Cog):
    """Busca o status de um anime/mangá específico para todos os membros monitorados."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None

    def cog_unload(self):
        if self._session and not self._session.closed:
            asyncio.create_task(self._session.close())

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"X-MAL-CLIENT-ID": MAL_CLIENT_ID}
            )
        return self._session

    # ──────────────────────────────────────────
    #  Autocomplete
    # ──────────────────────────────────────────

    async def _autocomplete_anime(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if len(current) < 2:
            return []
        try:
            session    = await self._get_session()
            resultados = await _buscar_anime(session, current)
            if not resultados:
                resultados = await _buscar_anime_anilist(session, current)
            return [
                app_commands.Choice(
                    name=item["node"]["title"][:90],
                    value=str(item["node"]["id"]),
                )
                for item in resultados
            ][:25]
        except Exception as e:
            erros.registrar(e, "autocomplete de anime")
            return []

    async def _autocomplete_manga(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        if len(current) < 2:
            return []
        try:
            session    = await self._get_session()
            resultados = await _buscar_manga(session, current)
            if not resultados:
                resultados = await _buscar_manga_anilist(session, current)
            return [
                app_commands.Choice(
                    name=item["node"]["title"][:90],
                    value=str(item["node"]["id"]),
                )
                for item in resultados
            ][:25]
        except Exception as e:
            erros.registrar(e, "autocomplete de mangá")
            return []

    # ──────────────────────────────────────────
    #  Resolução do item (MAL 1ª barreira / AniList 2ª barreira)
    # ──────────────────────────────────────────

    async def _resolver(self, session: aiohttp.ClientSession, valor: str, tipo: str):
        """
        Retorna (item_id, titulo, capa_url, dados_mal) ou None se nada for
        encontrado. `valor` é o ID (vindo do autocomplete) ou um texto livre.
        """
        if tipo == "anime":
            f_det, f_det_al = _buscar_detalhes_anime, _buscar_detalhes_anime_anilist
            f_busca, f_busca_al = _buscar_anime, _buscar_anime_anilist
            chave, rotulo = "num_episodes", "Anime"
        else:
            f_det, f_det_al = _buscar_detalhes_manga, _buscar_detalhes_manga_anilist
            f_busca, f_busca_al = _buscar_manga, _buscar_manga_anilist
            chave, rotulo = "num_chapters", "Mangá"

        if valor.isdecimal():
            item_id   = int(valor)
            dados_mal = await f_det(session, item_id)
            titulo    = dados_mal.get("title")
            capa_url  = (dados_mal.get("main_picture") or {}).get("medium")

            if not titulo:
                dados_al = await f_det_al(session, item_id)
                titulo   = dados_al.get("title")
                capa_url = capa_url or (dados_al.get("main_picture") or {}).get("medium")
                dados_mal.setdefault(chave, dados_al.get(chave))

            if not titulo:
                titulo = f"{rotulo} #{item_id}"
            return item_id, titulo, capa_url, dados_mal

        resultados = await f_busca(session, valor)
        if not resultados:
            resultados = await f_busca_al(session, valor)
        if not resultados:
            return None

        primeiro = resultados[0]["node"]
        return (
            primeiro["id"],
            primeiro["title"],
            (primeiro.get("main_picture") or {}).get("medium"),
            primeiro,  # já traz mean/studios/etc. quando vem do MAL
        )

    # ──────────────────────────────────────────
    #  Montagem da resposta
    # ──────────────────────────────────────────

    async def _responder(self, interaction: discord.Interaction, valor_busca: str, tipo: str):
        await interaction.response.defer()

        cfg      = _CONFIG[tipo]
        guild_id = interaction.guild_id
        usuarios = carregar_usuarios(guild_id)

        if not usuarios:
            await interaction.followup.send(
                "Nenhum usuário monitorado neste servidor. Use `/mal_entrar` para se adicionar.",
                ephemeral=True,
            )
            return

        session   = await self._get_session()
        resolvido = await self._resolver(session, valor_busca, tipo)
        if not resolvido:
            await interaction.followup.send(
                f"{cfg['nao_achou']} **{valor_busca}**.", ephemeral=True
            )
            return
        item_id, titulo, capa_url, dados_mal = resolvido

        # Dados complementares: banner, cor da capa e fallback de campos (AniList)
        extra_al   = await _buscar_extra_anilist(session, item_id, tipo)
        banner_url = extra_al.get("bannerImage")
        cor        = _cor_da_capa(extra_al, cfg["cor"])

        entradas   = _buscar_entradas_locais(str(item_id), tipo, usuarios)
        por_status = _linhas_por_status(
            entradas, cfg["labels"], cfg["ativo"], cfg["campo"], cfg["prefixo"]
        )
        campos     = cfg["campos"](dados_mal, extra_al)
        rodape     = _estatisticas_footer(entradas)
        mal_url    = f"{cfg['url']}{item_id}"

        embed = discord.Embed(title=titulo, url=mal_url, color=cor)
        if capa_url:
            embed.set_thumbnail(url=capa_url)
        if banner_url:
            embed.set_image(url=banner_url)

        # Grade de dados (Episódios/Capítulos, Formato, Nota, Estúdio/Autor, Ano, ...)
        for label, valor in campos:
            embed.add_field(name=label, value=valor, inline=True)

        if por_status:
            for status_label, linhas in por_status.items():
                embed.add_field(name=status_label, value=_limitar_valor(linhas), inline=False)
        else:
            embed.add_field(
                name="Nenhuma entrada encontrada",
                value=cfg["vazio"],
                inline=False,
            )

        embed.set_footer(text=rodape)
        await interaction.followup.send(embed=embed)
        print(f"[MAL Lookup] {interaction.user} buscou {tipo} '{titulo}' na guild {guild_id}.")

    # ──────────────────────────────────────────
    #  /mal_anime
    # ──────────────────────────────────────────

    @app_commands.command(
        name="mal_anime",
        description="Veja o status e notas de todos os membros para um anime específico."
    )
    @app_commands.describe(anime="Nome do anime para buscar")
    @app_commands.autocomplete(anime=_autocomplete_anime)
    async def mal_anime(self, interaction: discord.Interaction, anime: str):
        await self._responder(interaction, anime, "anime")

    # ──────────────────────────────────────────
    #  /mal_manga
    # ──────────────────────────────────────────

    @app_commands.command(
        name="mal_manga",
        description="Veja o status e notas de todos os membros para um mangá específico."
    )
    @app_commands.describe(manga="Nome do mangá para buscar")
    @app_commands.autocomplete(manga=_autocomplete_manga)
    async def mal_manga(self, interaction: discord.Interaction, manga: str):
        await self._responder(interaction, manga, "manga")


async def setup(bot: commands.Bot):
    await bot.add_cog(MalLookupCog(bot))