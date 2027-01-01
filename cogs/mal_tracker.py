import os
import json
import asyncio
import time
import re
import html
import unicodedata
import aiohttp
from io import BytesIO
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands, tasks
from discord import app_commands
from cogs.config_cog import get_config

from cogs.mal_visual import (
    COR_ANIME, COR_MANGA,
    recortar_e_comprimir_avatar, comprimir_capa,
    gerar_imagem_lote, gerar_imagem_cabecalho,
)
from cogs.mal_easter_eggs import EasterEggManager, EventoEasterEgg
from cogs.utils.conclusao_utils import ROTULO_CARD_ABANDONO
from database.mal_repo import (
    ProgressoUpsert, carregar_avatar, carregar_capa, carregar_cards_pendentes, carregar_estado_sync,
    carregar_filtros, carregar_fonte, carregar_progresso_mensal, carregar_snapshots,
    carregar_todos_usuarios, carregar_usuarios, conectar_mu, conta_do_discord, criar_baseline_progresso,
    descartar_cards_vencidos, dono_da_conta, enfileirar_cards, fonte_cadastrada, guilds_do_usuario,
    marcar_sync_concluido, registrar_verificacao, remover_cards_pendentes, remover_itens,
    salvar_avatar, salvar_capa, salvar_formatos, salvar_progresso_mensal_em_lote, salvar_snapshots_em_lote,
    salvar_usuario, trocar_dono,
)
from utils.erros import erros
from utils.mal_api import mal_get
from utils.mal_comum import (
    BRASILIA, FONTE_ANILIST, FONTE_MAL, ROTULOS_ANIME, ROTULOS_MANGA, STATUS_ANIME, STATUS_MANGA,
    TODOS_STATUS_ANIME, TODOS_STATUS_MANGA, formato_do_anilist, nome_fonte, url_perfil,
)
from views.mal_views import (
    MalEntradaView, MalFiltroToggleConfirmView, MalFiltrosView, MalListaView,
    MalRelatorioConfirmView, MalSairConfirmView, MalStatusView,
)

# ══════════════════════════════════════════════
#  ⚙️  CONFIGURAÇÕES — edite aqui
# ══════════════════════════════════════════════

MAL_CLIENT_ID: str = os.getenv("MAL_CLIENT_ID", "")

# Itens buscados no loop horário (detecção de mudanças recentes)
LIMITE_LOOP: int = 30

# Itens por página na sincronização completa inicial
LIMITE_PAGINA: int = 100

# Itens conferidos pelo comando /mal_corrigir (últimas atualizações do usuário,
# usadas para achar itens que foram removidos da lista).
LIMITE_CORRECAO: int = 100

# Folga ao decidir se um item novo é posterior à última verificação do usuário.
FOLGA_VERIFICACAO = timedelta(minutes=5)

# Pausa entre um usuário e outro da mesma fonte no ciclo (segundos). As fontes rodam em
# paralelo; dentro de cada uma é um usuário por vez, para respeitar o limite da API.
PAUSA_USUARIO: float = 0.3

# Espera por resposta do MAL (segundos). No ciclo é curta: o normal é 0,3 s, e às vezes a API
# deixa uma requisição pendurada, o que seguraria a fila toda. Páginas do sync completo são maiores.
TIMEOUT_MAL_CICLO: int = 12
TIMEOUT_MAL_SYNC: int = 45

# Maior espera aceita quando o AniList responde 429 (ele informa quanto esperar, até 1 min).
ESPERA_MAX_ANILIST: int = 65

# Pausa entre páginas na sincronização completa (segundos)
PAUSA_PAGINACAO: float = 180.0  # 5 minutos (MyAnimeList)

# Pausa entre páginas na sincronização completa para usuários do AniList.
# O limite do AniList (~90 req/min) é bem mais folgado que o do MAL.
PAUSA_PAGINACAO_ANILIST: float = 30.0

# Intervalo mínimo entre sincronizações de favoritos por usuário.
# (Sem uso no momento: a fonte de favoritos — Jikan — foi descontinuada.
# Mantido para quando uma nova fonte for implementada.)
COOLDOWN_FAVORITOS = timedelta(days=7)

# Quantas atualizações de um mesmo usuário entram em uma única imagem
# antes de continuar em uma nova mensagem.
ITENS_POR_IMAGEM: int = 2

# Cogs que pagam recompensas por conclusão de anime e são conferidos ANTES de montar os cards
# (Fase 1.5 do monitorar_loop): (nome do cog, método que confere/paga e devolve as pagas).
# Cada dict devolvido precisa ter: discord_id, guild_id, titulo, recompensa, origem,
# mal_username e mal_id. Para uma nova fonte de recompensa, basta somar uma linha aqui e
# garantir que o cog tenha `anunciar_pagas` (ver Fase 2.5).
# O dict pode trazer "tipo" ("anime" por padrão, ou "manga"): ele entra na chave do cache de
# recompensas, porque o mesmo mal_id existe em anime e em mangá.
# Esses métodos devolvem também dicts com evento="abandonada" (o usuário dropou o item e a
# quest/pedido/raid/roleta foi abandonada sozinha): não têm recompensa e servem só para o card
# de "Dropou" mostrar o emoji da origem (ver _abandonos_ciclo).
COGS_DE_RECOMPENSA: tuple[tuple[str, str], ...] = (
    ("QuestCog",      "conferir_quests"),   # anime: quests pessoais, pedidos da guilda e roleta
    ("RaidCog",       "conferir_raids"),    # anime: raid mensal
    ("MangaQuestCog", "conferir_quests"),   # mangá: quests pessoais e pedidos da guilda
    ("MangaRaidCog",  "conferir_raids"),    # mangá: raid mensal
)

# Quem anuncia (card próprio) as recompensas que ficaram sem card de "Completou":
# (tipo, é_raid) -> nome do cog que pagou. Todos têm `anunciar_pagas`.
COG_ANUNCIANTE: dict[tuple[str, bool], str] = {
    ("anime", False): "QuestCog",
    ("anime", True):  "RaidCog",
    ("manga", False): "MangaQuestCog",
    ("manga", True):  "MangaRaidCog",
}

# ══════════════════════════════════════════════

MAL_API_BASE = "https://api.myanimelist.net/v2"

# ── AniList ───────────────────────────────────
ANILIST_URL        = "https://graphql.anilist.co"
ANILIST_POR_PAGINA = 50  # máximo permitido por página pela API do AniList

ANILIST_QUERY = """
query ($name: String, $type: MediaType, $page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    mediaList(userName: $name, type: $type, sort: UPDATED_TIME_DESC) {
      status
      score(format: POINT_10)
      progress
      progressVolumes
      updatedAt
      media {
        id
        idMal
        title { romaji english }
        coverImage { large }
        episodes
        duration
        chapters
        format
        countryOfOrigin
      }
    }
  }
}
"""

# ──────────────────────────────────────────────
#  Helper Discord — avatar
# ──────────────────────────────────────────────
#
# Compressão/recorte de avatares e capas vive em cogs/mal_visual.py
# (importado no topo deste arquivo).

def bytes_para_file(img_bytes: bytes, username: str) -> discord.File:
    buffer = BytesIO(img_bytes)
    buffer.seek(0)
    return discord.File(buffer, filename=f"avatar_{username}.png")


def bytes_para_file_do_avatar(img_bytes: bytes, username: str) -> discord.File:
    buffer = BytesIO(img_bytes)
    buffer.seek(0)
    return discord.File(buffer, filename=f"avatar_{username}.jpg")


# ──────────────────────────────────────────────
#  Utilitários da API do MAL
# ──────────────────────────────────────────────
#
# A geração dos cards (gerar_imagem_lote, gerar_imagem_cabecalho) e o
# tratamento de imagens vivem em cogs/mal_visual.py.

def _duracao_min_do_node(node: dict) -> int:
    """
    Extrai average_episode_duration (segundos, só existe pra anime) de um
    node da API do MAL e converte pra minutos arredondados. Retorna 0 se
    ausente/zero (mangá, ou duração desconhecida) — usado pelo /mal_mensal
    pra normalizar pontuação de episódios por duração real.
    """
    segundos = node.get("average_episode_duration")
    if not segundos:
        return 0
    return round(segundos / 60)


# ──────────────────────────────────────────────
#  Utilitários da API do AniList
# ──────────────────────────────────────────────

def _formatos(itens: list[dict]) -> dict[str, str]:
    """{ item_id: formato } dos mangás cuja resposta trouxe o formato."""
    return {str(i["node"]["id"]): i["node"]["media_type"] for i in itens if i["node"].get("media_type")}


def _normalizar_anilist(entry: dict, tipo: str) -> dict:
    """
    Converte uma entrada de mediaList do AniList para o formato
    { "node": {...}, "list_status": {...} } que a API do MAL devolve, para que
    todo o restante do cog (_processar_itens, snapshots, progresso mensal,
    cards, filtros) funcione sem saber de onde veio o dado.
    """
    anime = tipo == "anime"
    st = entry.get("status")
    status = {
        "CURRENT":   "watching" if anime else "reading",
        # No MAL, quem está reassistindo/relendo mantém status="completed" com
        # is_rewatching/is_rereading=True. Espelhar isso evita que o fim de uma
        # releitura seja lido como "completou agora" (o que dispararia o easter
        # egg do Shingo e contaria como conclusão nova no progresso mensal).
        "REPEATING": "completed",
        "PLANNING":  "plan_to_watch" if anime else "plan_to_read",
        "COMPLETED": "completed",
        "DROPPED":   "dropped",
        "PAUSED":    "on_hold",
    }.get(st, "completed")

    ts = entry.get("updatedAt") or 0
    ls = {
        "status":     status,
        "score":      entry.get("score") or 0,
        "updated_at": datetime.fromtimestamp(ts, timezone.utc).isoformat() if ts else "",
    }

    m = entry["media"]
    t = m.get("title") or {}
    node = {
        # idMal quando existe (compartilha cache de capa e easter eggs com o MAL);
        # senão prefixo "al-" para nunca colidir com IDs do MAL.
        "id":    m.get("idMal") or f"al-{m['id']}",
        "title": t.get("romaji") or t.get("english") or "?",
        "main_picture": {"medium": (m.get("coverImage") or {}).get("large")},
    }

    if anime:
        ls["num_episodes_watched"] = entry.get("progress") or 0
        ls["is_rewatching"]        = st == "REPEATING"
        node["num_episodes"]       = m.get("episodes") or 0
        # AniList: minutos → MAL: segundos (_duracao_min_do_node converte de volta)
        node["average_episode_duration"] = (m.get("duration") or 0) * 60
    else:
        ls["num_chapters_read"] = entry.get("progress") or 0
        ls["num_volumes_read"]  = entry.get("progressVolumes") or 0
        ls["is_rereading"]      = st == "REPEATING"
        node["num_chapters"]    = m.get("chapters") or 0
        node["media_type"]      = formato_do_anilist(m.get("format"), m.get("countryOfOrigin"))

    return {"node": node, "list_status": ls}


MU_API = "https://api.mangaupdates.com/v1"
MU_VALIDADE = timedelta(hours=12)


def _normalizar_titulo(titulo: str) -> str:
    texto = unicodedata.normalize("NFKC", html.unescape(titulo or "")).casefold()
    return re.sub(r"[\W_]+", "", texto)


class MalTrackerCog(commands.Cog):
    """Monitora listas de anime e mangá (MyAnimeList ou AniList) e envia relatórios horários."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._session: aiohttp.ClientSession | None = None
        # Sessão separada para o AniList (a do MAL envia o header X-MAL-CLIENT-ID).
        self._session_al: aiohttp.ClientSession | None = None
        # Conjunto de usernames com sincronização completa em andamento,
        # para evitar disparar múltiplas tarefas paralelas para o mesmo usuário.
        self._sync_em_andamento: set[str] = set()
        # Tasks de sync por username: permite cancelar quando o usuário sai (e a
        # referência forte impede o asyncio de descartar a task no meio).
        self._tasks_sync: dict[str, asyncio.Task] = {}
        # Um ciclo por vez: o loop horário e o /mal_relatorio usam os mesmos caches
        # e snapshots, então nunca podem rodar juntos.
        self._lock_ciclo = asyncio.Lock()
        # Manager central de easter eggs (ver cogs/mal_easter_eggs.py). O cog
        # não conhece nenhum easter egg específico — só delega a detecção e
        # o envio a esta instância, que despacha para quem estiver registrado.
        self._easter_eggs = EasterEggManager()
        # Cache de eventos de easter egg detectados no ciclo atual:
        # { username: [EventoEasterEgg, ...] } — normalmente terá no máximo
        # 1 evento por usuário, mas fica como lista para suportar múltiplos
        # easter eggs (ou o mesmo disparando mais de uma vez) no mesmo ciclo.
        self._cache_eventos_easter_eggs: dict[str, list[EventoEasterEgg]] = {}
        # Recompensas pagas no ciclo atual (ver monitorar_loop, "Fase 1.5"; fontes em
        # COGS_DE_RECOMPENSA: quests pessoais/guilda/roleta e raids):
        # { (username_minúsculo, tipo, item_id, guild_id): {..., "exibida": bool} }.
        # A recompensa é juntada ao card de "Completou" do próprio item; "exibida"
        # marca as que ganharam card, para anunciar à parte só as que sobrarem.
        # (O nome `_quests_ciclo` foi mantido; ele agora também guarda as raids.)
        self._quests_ciclo: dict[tuple[str, str, str, int], dict] = {}
        # Abandonos automáticos do ciclo atual (item dropado com quest/pedido/raid/roleta ativa),
        # mesma chave de _quests_ciclo: o card de "Dropou" mostra o emoji da origem.
        self._abandonos_ciclo: dict[tuple[str, str, str, int], dict] = {}
        self.monitorar_loop.start()

    def cog_unload(self):
        self.monitorar_loop.cancel()
        for username in list(self._tasks_sync):
            self.cancelar_sync(username)
        if self._session and not self._session.closed:
            asyncio.create_task(self._session.close())
        if self._session_al and not self._session_al.closed:
            asyncio.create_task(self._session_al.close())

    # ──────────────────────────────────────────
    #  Sessão HTTP
    # ──────────────────────────────────────────

    async def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={"X-MAL-CLIENT-ID": MAL_CLIENT_ID}
            )
        return self._session

    async def _get_session_anilist(self) -> aiohttp.ClientSession:
        if self._session_al is None or self._session_al.closed:
            self._session_al = aiohttp.ClientSession()
        return self._session_al

    # ──────────────────────────────────────────
    #  Buscas na API — página única
    # ──────────────────────────────────────────

    async def _buscar_lista(
        self,
        username: str,
        tipo: str,          # "anime" ou "manga"
        limite: int = LIMITE_LOOP,
        offset: int = 0,
        fonte: str | None = None,   # "mal" / "anilist"; None = consulta o banco
    ) -> list[dict] | None:
        """
        Busca uma página da animelist ou mangalist. Retorna None em caso de erro.
        Para usuários do AniList, o resultado já vem convertido para o formato
        da API do MAL, então o restante do cog não precisa saber a diferença.
        """
        if fonte is None:
            fonte = carregar_fonte(username)
        if fonte == FONTE_ANILIST:
            return await self._buscar_lista_anilist(username, tipo, limite, offset)

        session = await self._get_session()
        endpoint = "animelist" if tipo == "anime" else "mangalist"
        url = f"{MAL_API_BASE}/users/{username}/{endpoint}"
        # main_picture é necessário para gerar os cards com a capa do anime/mangá;
        # num_episodes/num_chapters é o total da obra, usado para exibir "EP 15 de 24".
        # average_episode_duration (segundos) só existe pra anime — usado pelo
        # /mal_mensal pra normalizar a pontuação de episódios por duração real.
        campos = "list_status,main_picture,num_episodes,average_episode_duration" if tipo == "anime" else "list_status,main_picture,num_chapters,num_volumes,media_type"
        params = {
            "fields": campos,
            "sort":   "list_updated_at",
            "limit":  limite,
            "offset": offset,
            # Sem isso, a API omite silenciosamente da resposta qualquer item
            # marcado como nsfw=gray ou nsfw=black — mesmo títulos só PG-13/R+
            # (ex: Apocalypse Hotel, Lycoris Recoil, Sayonara Lara, Prison
            # School, Kanashimi no Belladonna). O item nunca aparece em
            # nenhuma página, pra nenhum usuário, e nunca entra em
            # mal_snapshots — confirmado via debug manual em 2026-09.
            "nsfw": "true",
        }
        TENTATIVAS = 3
        timeout = aiohttp.ClientTimeout(total=TIMEOUT_MAL_CICLO if limite <= LIMITE_LOOP else TIMEOUT_MAL_SYNC)
        for tentativa in range(1, TENTATIVAS + 1):
            try:
                async with mal_get(session, url, params=params, timeout=timeout) as resp:
                    if resp.status == 200:
                        return (await resp.json()).get("data", [])
                    if resp.status == 403:
                        print(f"[MAL Tracker] ⚠️  Lista de '{username}' ({tipo}) é privada.")
                        return None
                    if resp.status in (429, 500, 502, 503, 504):
                        raise aiohttp.ClientError(f"HTTP {resp.status}")
                    print(f"[MAL Tracker] Erro {resp.status} ao buscar {tipo}list de '{username}'.")
                    return None
            except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                print(f"[MAL Tracker] Tentativa {tentativa}/{TENTATIVAS} falhou para '{username}' ({tipo}): {e!r}")
                if tentativa < TENTATIVAS:
                    await asyncio.sleep(2 ** tentativa * 2)
            except Exception as e:
                erros.registrar(e, f"Exceção ao buscar {tipo}list de '{username}'")
                return None

        print(f"[MAL Tracker] ❌ {tipo}list de '{username}': todas as {TENTATIVAS} tentativas falharam.")
        return None

    async def _post_anilist(self, session: aiohttp.ClientSession, payload: dict) -> aiohttp.ClientResponse:
        """POST no AniList. Se o limite por minuto estourou (429), espera o que ele pedir e tenta mais uma vez."""
        timeout = aiohttp.ClientTimeout(total=30)
        resp = await session.post(ANILIST_URL, json=payload, timeout=timeout)
        if resp.status != 429:
            return resp
        espera = resp.headers.get("Retry-After", "")
        espera = min(int(espera), ESPERA_MAX_ANILIST) if espera.isdecimal() else ESPERA_MAX_ANILIST
        resp.release()
        print(f"[MAL Tracker] Limite do AniList atingido, esperando {espera}s.")
        await asyncio.sleep(espera)
        return await session.post(ANILIST_URL, json=payload, timeout=timeout)

    async def _buscar_lista_anilist(
        self, username: str, tipo: str, limite: int, offset: int
    ) -> list[dict] | None:
        """
        Equivalente a _buscar_lista para o AniList (GraphQL), devolvendo itens
        já normalizados para o formato { node, list_status } do MAL.

        O AniList limita perPage a 50, mas o sync completo pede LIMITE_PAGINA
        (100) por vez — então este método junta quantas páginas internas forem
        necessárias para entregar até `limite` itens a partir de `offset`.
        """
        session = await self._get_session_anilist()

        primeira = offset // ANILIST_POR_PAGINA + 1
        n_paginas = -(-limite // ANILIST_POR_PAGINA)  # ceil
        itens: list[dict] = []
        try:
            for pagina in range(primeira, primeira + n_paginas):
                payload = {
                    "query": ANILIST_QUERY,
                    "variables": {
                        "name":    username,
                        "type":    tipo.upper(),
                        "page":    pagina,
                        "perPage": ANILIST_POR_PAGINA,
                    },
                }
                async with await self._post_anilist(session, payload) as resp:
                    corpo = await resp.json(content_type=None)
                    if resp.status != 200 or corpo.get("errors"):
                        msg = ""
                        if corpo.get("errors"):
                            msg = corpo["errors"][0].get("message", "")
                        print(f"[MAL Tracker] ⚠️  AniList erro {resp.status} ao buscar {tipo}list de '{username}': {msg}")
                        return None

                page = corpo["data"]["Page"]
                itens.extend(_normalizar_anilist(e, tipo) for e in page["mediaList"])
                if not page["pageInfo"]["hasNextPage"]:
                    break
        except asyncio.TimeoutError as e:
            erros.registrar(e, f"Timeout no AniList ({tipo}list de '{username}').")
            return None
        except Exception as e:
            erros.registrar(e, f"Exceção no AniList ({tipo}list de '{username}')")
            return None

        return itens[:limite]

    async def _buscar_info_item(self, item_id: str, tipo: str) -> tuple[str, str | None]:
        """
        Título e URL da capa de um item pelo ID, para o card de itens removidos da
        lista (que não vêm mais da API da lista do usuário). IDs numéricos vão pra
        API do MAL; IDs "al-123" (sem idMal) vão pro AniList. Nunca levanta exceção:
        em caso de falha devolve um título genérico e capa None.
        """
        generico = f"{'Anime' if tipo == 'anime' else 'Mangá'} #{item_id}"
        try:
            if item_id.startswith("al-"):
                session = await self._get_session_anilist()
                payload = {
                    "query": (
                        "query ($id: Int, $type: MediaType) { Media(id: $id, type: $type) "
                        "{ title { romaji english } coverImage { large } } }"
                    ),
                    "variables": {"id": int(item_id[3:]), "type": tipo.upper()},
                }
                async with session.post(
                    ANILIST_URL, json=payload, timeout=aiohttp.ClientTimeout(total=20)
                ) as resp:
                    corpo = await resp.json(content_type=None)
                    media = (corpo.get("data") or {}).get("Media")
                    if resp.status != 200 or not media:
                        return generico, None
                    t = media.get("title") or {}
                    return (t.get("romaji") or t.get("english") or generico,
                            (media.get("coverImage") or {}).get("large"))

            session = await self._get_session()
            url = f"{MAL_API_BASE}/{tipo}/{item_id}"
            async with mal_get(
                session, url, params={"fields": "title,main_picture"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    print(f"[MAL Tracker] ⚠️  Info de {tipo}/{item_id} indisponível (HTTP {resp.status}).")
                    return generico, None
                dados = await resp.json()
                foto = dados.get("main_picture") or {}
                return dados.get("title") or generico, foto.get("medium") or foto.get("large")
        except Exception as e:
            erros.registrar(e, f"Não consegui buscar info de {tipo}/{item_id}")
            return generico, None

    async def _montar_entradas_removidos(self, item_ids: list[str], tipo: str) -> list[dict]:
        """Entradas de relatório ("Desfakelistou") para itens que saíram da lista do usuário."""
        agora = datetime.now(timezone.utc).isoformat()
        entradas: list[dict] = []
        for item_id in item_ids:
            titulo, capa_url = await self._buscar_info_item(item_id, tipo)
            entradas.append({
                "titulo":         titulo,
                "item_id":        item_id,
                "status":         "removido",
                "score":          0,
                "updated_at":     agora,
                "tipo":           tipo,
                "so_nota":        False,
                "nota_anterior":  None,
                "capa_url":       capa_url,
                "total_unidades": 0,
                "removido":       True,
            })
            await asyncio.sleep(0.3)   # cortesia pro rate limit da API do MAL
        return entradas

    # ──────────────────────────────────────────
    #  Sincronização completa (paginada, com rate limiting)
    # ──────────────────────────────────────────

    async def _sincronizar_lista_completa(self, username: str, tipo: str) -> bool:
        """
        Percorre todas as páginas da lista do usuário e persiste snapshots.
        Retorna True (e marca o sync como concluído) só se chegou ao fim da lista;
        se for interrompido, o próximo ciclo do loop tenta de novo.
        Pausa entre cada página para respeitar o rate limit da fonte
        (PAUSA_PAGINACAO no MAL, PAUSA_PAGINACAO_ANILIST no AniList).
        Não gera relatório — serve apenas para popular o banco.
        """
        inicio = datetime.now(timezone.utc)
        fonte = carregar_fonte(username)
        pausa = PAUSA_PAGINACAO_ANILIST if fonte == FONTE_ANILIST else PAUSA_PAGINACAO

        print(f"[MAL Tracker] 🔄 Iniciando sync completo de '{username}' ({tipo}, {fonte})...")
        offset = 0
        total  = 0

        while True:
            pagina = await self._buscar_lista(username, tipo, limite=LIMITE_PAGINA, offset=offset, fonte=fonte)

            if pagina is None:
                print(f"[MAL Tracker] ⚠️  Sync de '{username}' ({tipo}) interrompido na página offset={offset} — nova tentativa no próximo ciclo.")
                return False

            if not pagina:
                break  # Lista esgotada

            upserts = [
                (
                    str(item["node"]["id"]),
                    self._snapshot(item["list_status"], tipo),
                    item["list_status"].get("updated_at", ""),
                )
                for item in pagina
            ]
            salvar_snapshots_em_lote(username, tipo, upserts)
            if tipo == "manga":
                salvar_formatos(_formatos(pagina))

            # Baseline zerado na tabela de progresso mensal — o histórico de
            # antes de o bot existir não conta como progresso "do mês"; o
            # loop horário é quem vai preencher os acumuladores dali pra frente.
            # duracao_ep_min já entra preenchida (quando disponível) mesmo no
            # baseline — não é um acumulador, é só um atributo do anime.
            criar_baseline_progresso(username, tipo, [
                (str(item["node"]["id"]), _duracao_min_do_node(item["node"]))
                for item in pagina
            ])
            total  += len(pagina)
            offset += len(pagina)

            print(f"[MAL Tracker]    '{username}' ({tipo}): {total} itens sincronizados...")

            if len(pagina) < LIMITE_PAGINA:
                break  # Última página

            # Pausa antes da próxima página para não estourar o rate limit
            print(f"[MAL Tracker]    Aguardando {pausa:.0f}s antes da próxima página...")
            await asyncio.sleep(pausa)

        marcar_sync_concluido(username, tipo, inicio)
        print(f"[MAL Tracker] ✅ Sync completo de '{username}' ({tipo}): {total} itens.")
        return True

    def _iniciar_sync(self, username: str):
        """Dispara o sync em background, se já não houver um rodando para o usuário."""
        if username in self._tasks_sync:
            return
        task = asyncio.create_task(self._sincronizar_usuario_completo(username))
        self._tasks_sync[username] = task

        def ao_terminar(t: asyncio.Task):
            if self._tasks_sync.get(username) is t:
                del self._tasks_sync[username]

        task.add_done_callback(ao_terminar)
        erros.vigiar(task, f"sync inicial de '{username}'")

    def cancelar_sync(self, username: str):
        """Interrompe o sync de quem saiu, para não gravar snapshots órfãos."""
        task = self._tasks_sync.pop(username, None)
        if task:
            task.cancel()

    async def _sincronizar_usuario_completo(self, username: str):
        """
        Sincroniza as listas (anime/mangá) cujo sync inicial ainda não terminou.
        Chame via _iniciar_sync, que evita execuções paralelas.
        """
        self._sync_em_andamento.add(username)
        try:
            for tipo in ("anime", "manga"):
                if tipo not in carregar_estado_sync(username):
                    await self._sincronizar_lista_completa(username, tipo)
        finally:
            self._sync_em_andamento.discard(username)

    # ──────────────────────────────────────────
    #  Imagens (capas)
    # ──────────────────────────────────────────
    #
    # Avatares: não há mais download automático (a fonte era o Jikan).
    # O avatar vem apenas do cache em mal_avatares, preenchido via
    # /mal_avatar; sem ele, o card usa o placeholder cinza.
    
    async def _avatar_padrao_do_discord(self, username: str, membro: discord.abc.User) -> bool:
        """
        Define o avatar do card a partir da foto do Discord, só se o usuário ainda
        não tiver avatar salvo (nunca sobrescreve um definido via /mal_avatar).
        Retorna True se salvou. Falhas são só logadas: o cadastro não depende disso.
        """
        if carregar_avatar(username) is not None:
            return False
        try:
            # replace(format="png") também converte avatares animados (gif) em imagem estática
            img_bytes = await membro.display_avatar.replace(format="png", size=256).read()
            icon = await asyncio.to_thread(recortar_e_comprimir_avatar, img_bytes, username)
            salvar_avatar(username, icon)
            return True
        except Exception as e:
            erros.registrar(e, f"Não consegui usar o avatar do Discord para '{username}'")
            return False

    async def _baixar_bytes(self, session: aiohttp.ClientSession, url: str) -> bytes | None:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    print(f"[MAL Tracker] ⚠️  Download falhou (HTTP {resp.status}) para {url}")
                    return None
                return await resp.read()
        except Exception as e:
            erros.registrar(e, f"Erro ao baixar {url}")
            return None

    async def _obter_capa_bytes(self, item_id: str, tipo: str, url: str | None) -> bytes | None:
        """Retorna os bytes JPEG já comprimidos da capa (anime/mangá), usando cache local."""
        # O cache vem primeiro: itens removidos da lista não têm mais URL de capa,
        # mas a capa pode já estar guardada de quando o item apareceu num card.
        cache = carregar_capa(item_id, tipo)
        if cache:
            return cache

        if not url:
            return None

        # Capas hospedadas no AniList usam a sessão sem headers: o
        # X-MAL-CLIENT-ID não deve ser enviado a um servidor de terceiros.
        if "anilist.co" in url:
            session = await self._get_session_anilist()
        else:
            session = await self._get_session()
        img_bytes = await self._baixar_bytes(session, url)
        if not img_bytes:
            return None

        try:
            comprimido = await asyncio.to_thread(comprimir_capa, img_bytes)
        except Exception as e:
            erros.registrar(e, f"Erro ao comprimir capa {tipo}/{item_id}")
            return None

        salvar_capa(item_id, tipo, comprimido)
        return comprimido

    # ──────────────────────────────────────────
    #  Lógica de comparação
    # ──────────────────────────────────────────

    def _snapshot(self, status: dict, tipo: str) -> str:
        base = {"status": status.get("status"), "score": status.get("score")}
        if tipo == "anime":
            base["num_episodes_watched"] = status.get("num_episodes_watched")
            base["is_rewatching"]        = status.get("is_rewatching")
        else:
            base["num_chapters_read"] = status.get("num_chapters_read")
            base["num_volumes_read"]  = status.get("num_volumes_read")
            base["is_rereading"]      = status.get("is_rereading")
        return json.dumps(base, sort_keys=True)

    # ──────────────────────────────────────────
    #  Progresso mensal (tabela mal_progresso_mensal)
    # ──────────────────────────────────────────

    def _mes_chave(self, timestamp: str) -> str:
        """Retorna 'YYYY-MM' a partir de um timestamp ISO (ou do mês atual em UTC se inválido/vazio)."""
        if timestamp:
            try:
                dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
                return dt.strftime("%Y-%m")
            except Exception:
                pass
        return datetime.now(timezone.utc).strftime("%Y-%m")

    def _atualizar_progresso_mensal(
        self,
        registro_progresso_anterior: dict | None,
        delta_episodios: int,
        delta_capitulos: int,
        delta_volumes: int,
        completou_agora: bool,
        updated_at: str,
    ) -> tuple[str, str, int, int, int, int]:
        """
        Calcula os novos valores de (watched_at, mes_referencia, episodios_mes,
        capitulos_mes, volumes_mes, completou_mes) para a linha do item em
        mal_progresso_mensal. `registro_progresso_anterior` vem de
        carregar_progresso_mensal() (ou None se o item ainda não tem linha lá).

        Se o mês do evento (derivado de updated_at) for igual ao mes_referencia
        já salvo, ACUMULA sobre o que já existia. Caso contrário (mês virou,
        ou item nunca teve progresso), REINICIA o acumulador a partir de 0 —
        ou seja, é o próprio ato de detectar um novo progresso num mês novo
        que "fecha" o mês anterior daquele item específico.

        O mês anterior não se perde: cada gravação também vai para
        mal_progresso_historico (ver salvar_progresso_mensal_em_lote).
        """
        mes_evento = self._mes_chave(updated_at)

        if registro_progresso_anterior and registro_progresso_anterior.get("mes_referencia") == mes_evento:
            base_ep   = registro_progresso_anterior.get("episodios_mes", 0)
            base_cap  = registro_progresso_anterior.get("capitulos_mes", 0)
            base_vol  = registro_progresso_anterior.get("volumes_mes", 0)
            base_comp = registro_progresso_anterior.get("completou_mes", 0)
        else:
            base_ep = base_cap = base_vol = base_comp = 0

        episodios_mes = base_ep + max(0, delta_episodios)
        capitulos_mes = base_cap + max(0, delta_capitulos)
        volumes_mes   = base_vol + max(0, delta_volumes)
        completou_mes = 1 if (base_comp == 1 or completou_agora) else 0

        watched_at = updated_at or datetime.now(timezone.utc).isoformat()

        return watched_at, mes_evento, episodios_mes, capitulos_mes, volumes_mes, completou_mes

    def _processar_itens(
        self,
        itens: list[dict],
        snapshots_db: dict[str, tuple[str, str]],    # { item_id: (snap_json, updated_at) } — mal_snapshots
        progresso_db: dict[str, dict],                # { item_id: {mes_referencia, episodios_mes, ...} } — mal_progresso_mensal
        tipo: str,
        status_permitidos: list[str],              # filtros já resolvidos pela guild
        primeira_vez: bool = False,                # True = usuário sem snapshots ainda
        username: str = "",                        # apenas para contexto nos logs
        desde: datetime | None = None,             # última verificação bem-sucedida desta lista
    ) -> tuple[list[dict], list[tuple[str, str, str]], list[ProgressoUpsert], list[EventoEasterEgg]]:
        """
        Compara itens da API contra snapshots do banco.

        Retorna:
          - mudanças detectadas (para o relatório desta guild)
          - upserts de mal_snapshots a persistir
          - upserts de mal_progresso_mensal a persistir
          - eventos de easter egg (ver EasterEggManager, em
            cogs/mal_easter_eggs.py) disparados neste lote — cada easter
            egg registrado decide por conta própria, a partir do snapshot
            anterior x atual de cada item, se deve disparar. Este método
            não conhece nenhum easter egg específico; só delega a decisão.
        """
        # Item novo só é reportado se foi mexido depois da última verificação. A folga cobre
        # diferença de relógio com a API e não duplica nada: depois de visto, o item já tem snapshot.
        agora_utc = datetime.now(timezone.utc)
        limite_novos = (desde - FOLGA_VERIFICACAO) if desde else agora_utc - timedelta(hours=1)

        novas:             list[dict]                 = []
        upserts:            list[tuple[str, str, str]] = []
        upserts_progresso:  list[ProgressoUpsert]       = []
        eventos_easter_egg:  list[EventoEasterEgg]      = []

        for item in itens:
            item_id    = str(item["node"]["id"])
            titulo     = item["node"]["title"]
            capa_url   = item["node"].get("main_picture", {}).get("medium") or item["node"].get("main_picture", {}).get("large")
            if tipo == "anime":
                total_unidades = item["node"].get("num_episodes") or 0
            else:
                total_unidades = item["node"].get("num_chapters") or 0
            status     = item["list_status"]
            snap_atual = self._snapshot(status, tipo)
            updated_at = status.get("updated_at", "")
            status_val = status.get("status", "")

            # Duração do episódio (minutos) — só existe pra anime. Não é um
            # acumulador mensal, então sempre usa o valor mais recente vindo
            # da API; se por algum motivo a API não trouxer desta vez, cai
            # pro último valor já conhecido em vez de zerar.
            registro_anterior     = snapshots_db.get(item_id)
            registro_progresso_anterior = progresso_db.get(item_id)
            duracao_min = _duracao_min_do_node(item["node"]) if tipo == "anime" else 0
            if not duracao_min and registro_progresso_anterior:
                duracao_min = registro_progresso_anterior.get("duracao_ep_min", 0)

            # ── Item novo (usuário com sync completo, mas item não estava na lista antes)
            if registro_anterior is None:
                upserts.append((item_id, snap_atual, updated_at))

                if primeira_vez:
                    # Baseline da sincronização inicial — não conta como progresso do mês.
                    upserts_progresso.append((item_id, "", "", 0, 0, 0, 0, duracao_min))
                    continue

                # Item genuinamente novo na lista (já sincronizada) — o "anterior"
                # é a linha de base (0 ou o que já estiver em mal_progresso_mensal,
                # ex.: item que saiu dos 50 mais recentes e voltou), então o
                # progresso já registrado no MAL conta pro mês do updated_at.
                # Isso vale independente da janela de 1h do loop ou dos filtros
                # de status desta guild (que só afetam o relatório horário de
                # novidades, não as estatísticas mensais cumulativas).
                ep_atual  = status.get("num_episodes_watched", 0) if tipo == "anime" else 0
                cap_atual = status.get("num_chapters_read", 0)    if tipo == "manga" else 0
                vol_atual = status.get("num_volumes_read", 0)     if tipo == "manga" else 0
                completou_agora = status_val == "completed"
                watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes = self._atualizar_progresso_mensal(
                    registro_progresso_anterior, ep_atual, cap_atual, vol_atual, completou_agora, updated_at
                )
                upserts_progresso.append((item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, duracao_min))

                # Nota: itens "novos" pro banco (primeira vez que aparecem nos 50
                # mais recentes) não são avaliados por nenhum easter egg — não
                # temos como confirmar que a transição pra "completed" aconteceu
                # agora e não há muito tempo atrás, então preferimos não arriscar
                # um falso disparo. Os easter eggs só são avaliados na
                # comparação de snapshot anterior x atual, mais abaixo.

                if not updated_at:
                    print(f"[MAL Tracker] [{username}] '{titulo}' ({tipo}/{item_id}) é novo na lista mas sem updated_at — não reportado.")
                    continue
                if status_val not in status_permitidos:
                    print(f"[MAL Tracker] [{username}] '{titulo}' ({tipo}/{item_id}) é novo (status={status_val}) mas fora dos status permitidos nesta checagem — não reportado.")
                    continue
                try:
                    dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    recente = dt >= limite_novos
                except Exception as e:
                    erros.registrar(e, f"[{username}] ⚠️  Erro ao interpretar updated_at='{updated_at}' de '{titulo}' ({tipo}/{item_id}). Item NÃO reportado.")
                    continue
                if recente:
                    print(f"[MAL Tracker] [{username}] ➕ Novo item detectado: '{titulo}' ({tipo}/{item_id}) status={status_val} — adicionado ao relatório.")
                    novas.append(self._montar_entrada(titulo, item_id, status, updated_at, tipo, capa_url, total_unidades))
                else:
                    # Novo pro banco, mas mexido antes da última verificação (ex.: item antigo
                    # que voltou aos mais recentes). Fica registrado (upsert acima), sem card.
                    print(
                        f"[MAL Tracker] [{username}] ⏭️  '{titulo}' ({tipo}/{item_id}) é novo mas updated_at "
                        f"({updated_at}) é anterior à última verificação — NÃO reportado."
                    )
                continue

            snap_anterior, _ = registro_anterior

            if snap_anterior == snap_atual:
                continue

            # Algo mudou
            ant = json.loads(snap_anterior)
            atu = json.loads(snap_atual)

            campos_progresso = [
                "status", "num_episodes_watched", "is_rewatching",
                "num_chapters_read", "num_volumes_read", "is_rereading"
            ]
            so_nota = (
                ant.get("score") != atu.get("score") and
                all(ant.get(k) == atu.get(k) for k in campos_progresso if k in ant or k in atu)
            )

            upserts.append((item_id, snap_atual, updated_at))

            # Progresso mensal: soma o delta de episódios (anime) ou capítulos/
            # volumes (mangá) entre o snapshot anterior e o atual — independente
            # dos filtros de status da guild (que só afetam o relatório horário).
            if tipo == "anime":
                delta_ep, delta_cap, delta_vol = atu.get("num_episodes_watched", 0) - ant.get("num_episodes_watched", 0), 0, 0
            else:
                delta_ep = 0
                delta_cap = atu.get("num_chapters_read", 0) - ant.get("num_chapters_read", 0)
                delta_vol = atu.get("num_volumes_read", 0) - ant.get("num_volumes_read", 0)
            completou_agora = atu.get("status") == "completed" and ant.get("status") != "completed"

            # 🎉 Easter eggs: cada um registrado em EasterEggManager decide,
            # a partir da comparação snapshot anterior x atual deste item
            # específico, se deve disparar — este método não sabe (nem
            # precisa saber) que easter eggs existem. Isso evita falso
            # positivo em itens "novos" pro banco (onde não sabemos o estado
            # real anterior) e é avaliado independente dos filtros de status
            # da guild (assim como o progresso mensal): é uma reação do bot
            # ao evento em si, não uma notificação de atualização de lista.
            # Para adicionar um novo easter egg, ver cogs/mal_easter_eggs.py
            # — nada aqui precisa mudar.
            eventos_easter_egg.extend(
                self._easter_eggs.detectar(tipo, item_id, ant, atu, completou_agora, username=username)
            )

            watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes = self._atualizar_progresso_mensal(
                registro_progresso_anterior, delta_ep, delta_cap, delta_vol, completou_agora, updated_at
            )
            upserts_progresso.append((item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, duracao_min))

            if so_nota or status_val in status_permitidos:
                nota_anterior = ant.get("score") if so_nota else None
                print(
                    f"[MAL Tracker] [{username}] 🔄 Mudança detectada: '{titulo}' ({tipo}/{item_id}) "
                    f"status={status_val} so_nota={so_nota} snapshot_anterior={snap_anterior} → snapshot_atual={snap_atual} "
                    f"— adicionado ao relatório."
                )
                novas.append(self._montar_entrada(
                    titulo, item_id, status, updated_at, tipo, capa_url, total_unidades,
                    so_nota=so_nota, nota_anterior=nota_anterior
                ))
            else:
                print(
                    f"[MAL Tracker] [{username}] ⏭️  '{titulo}' ({tipo}/{item_id}) mudou (status={status_val}) "
                    f"mas está fora dos status permitidos nesta checagem — NÃO reportado (snapshot atualizado no banco)."
                )

        return novas, upserts, upserts_progresso, eventos_easter_egg

    def _detectar_removidos(
        self,
        itens: list[dict],
        snapshots_db: dict[str, tuple[str, str]],   # { item_id: (snap_json, updated_at) }
        username: str,
        tipo: str,
        limite: int = LIMITE_LOOP,                   # tamanho da página que gerou `itens`
    ) -> list[str]:
        """
        Descobre quais snapshots foram removidos da lista do usuário, usando
        só a página recente já buscada (a API vem ordenada por updated_at
        decrescente):

          - Página incompleta (len(itens) < limite): a lista INTEIRA foi
            devolvida, então todo snapshot ausente foi removido.
          - Página cheia: seja `corte` o updated_at do item mais antigo da
            página. Um snapshot ausente cujo updated_at seja ESTRITAMENTE
            maior que `corte` só pode ter sido removido (se tivesse sido
            alterado, teria updated_at novo e apareceria na página). Os de
            updated_at <= corte ficam fora da janela: não dá pra afirmar
            nada, então são mantidos.

        Quem chama deve só usar isto quando a busca deu certo (não None).
        """
        def _dt(ts: str):
            try:
                return datetime.fromisoformat(ts.replace("Z", "+00:00"))
            except Exception:
                return None

        # Resposta vazia com snapshots no banco é suspeita (lista zerada de
        # propósito é raríssimo; resposta vazia por falha da API é mais
        # provável) — não apaga nada às cegas.
        if not itens and snapshots_db:
            print(
                f"[MAL Tracker] [{username}] ⚠️  {tipo}list veio vazia, mas há "
                f"{len(snapshots_db)} snapshots — remoção NÃO aplicada (resposta suspeita)."
            )
            return []

        ids_api = {str(i["node"]["id"]) for i in itens}
        pagina_cheia = len(itens) >= limite

        corte = None
        if pagina_cheia:
            datas = [_dt(i["list_status"].get("updated_at", "") or "") for i in itens]
            datas = [d for d in datas if d]
            if not datas:
                return []          # sem updated_at, não há como provar nada
            corte = min(datas)

        removidos: list[str] = []
        for item_id, (_snap, upd) in snapshots_db.items():
            if item_id in ids_api:
                continue
            if pagina_cheia:
                dt = _dt(upd or "")
                if dt is None or dt <= corte:
                    continue       # fora da janela: não dá pra afirmar
            removidos.append(item_id)

        if removidos:
            print(f"[MAL Tracker] [{username}] 🗑️  {len(removidos)} {tipo}(s) removido(s) da lista: {removidos}")
        return removidos

    def _montar_entrada(
        self,
        titulo: str,
        item_id: str,
        status: dict,
        updated_at: str,
        tipo: str,
        capa_url: str | None,
        total_unidades: int = 0,
        so_nota: bool = False,
        nota_anterior: int | None = None,
    ) -> dict:
        entrada = {
            "titulo":        titulo,
            "item_id":       item_id,
            "status":        status.get("status", ""),
            "score":         status.get("score", 0),
            "updated_at":    updated_at,
            "tipo":          tipo,
            "so_nota":       so_nota,
            "nota_anterior": nota_anterior,
            "capa_url":      capa_url,
            "total_unidades": total_unidades,  # total de episódios (anime) ou capítulos (mangá); 0 = desconhecido/em lançamento
        }
        if tipo == "anime":
            entrada["episodios"]  = status.get("num_episodes_watched", 0)
            entrada["rewatching"] = status.get("is_rewatching", False)
        else:
            entrada["capitulos"] = status.get("num_chapters_read", 0)
            entrada["volumes"]   = status.get("num_volumes_read", 0)
            entrada["rereading"] = status.get("is_rereading", False)
        return entrada

    async def _detectar_mudancas_usuario(
        self, username: str
    ) -> list[EventoEasterEgg]:
        """
        Busca os itens recentes de um usuário, compara com os snapshots do banco
        e persiste as atualizações. As mudanças vão para a fila de cards de cada guild
        do usuário (já com os filtros dela), de onde _coletar_mudancas as lê.

        Retorna os eventos de easter egg (ver EasterEggManager, cogs/mal_easter_eggs.py)
        disparados neste ciclo — cada easter egg registrado decide por conta própria se
        aplica a anime, mangá ou ambos.
        """
        # Lista sem sync inicial concluído não é comparada: todo item antigo pareceria
        # novo e contaria inteiro no mês. (Re)dispara o sync e segue só com a outra.
        estado = carregar_estado_sync(username)
        pendentes = [t for t in ("anime", "manga") if t not in estado]
        if pendentes:
            print(f"[MAL Tracker] '{username}': sync inicial pendente ({', '.join(pendentes)}), lista(s) pulada(s) neste ciclo.")
            self._iniciar_sync(username)
            if len(pendentes) == 2:
                return []

        snaps_anime = carregar_snapshots(username, "anime")
        snaps_manga = carregar_snapshots(username, "manga")
        progresso_anime = carregar_progresso_mensal(username, "anime")
        progresso_manga = carregar_progresso_mensal(username, "manga")

        # Resolve a fonte uma única vez por usuário (evita 2 consultas ao banco).
        fonte = carregar_fonte(username)
        inicio = datetime.now(timezone.utc)

        async def buscar(tipo: str) -> list[dict] | None:
            if tipo not in estado:
                return None
            return await self._buscar_lista(username, tipo, limite=LIMITE_LOOP, fonte=fonte)

        itens_anime, itens_manga = await asyncio.gather(buscar("anime"), buscar("manga"))

        if itens_anime is None and "anime" in estado:
            print(f"[MAL Tracker] [{username}] ⚠️  Falha ao buscar animelist neste ciclo — nenhuma atualização de anime será detectada agora (ver erro acima).")
        if itens_manga is None and "manga" in estado:
            print(f"[MAL Tracker] [{username}] ⚠️  Falha ao buscar mangalist neste ciclo — nenhuma atualização de mangá será detectada agora (ver erro acima).")

        # Passa todos os status — queremos detectar tudo aqui; o filtro é aplicado
        # por guild depois em _filtrar_mudancas_para_guild.
        todos_status = TODOS_STATUS_ANIME + TODOS_STATUS_MANGA

        novas_anime, upserts_anime, upserts_progresso_anime, eventos_anime = self._processar_itens(
            itens_anime or [], snaps_anime, progresso_anime, "anime", todos_status, username=username,
            desde=estado.get("anime"),
        )
        novas_manga, upserts_manga, upserts_progresso_manga, eventos_manga = self._processar_itens(
            itens_manga or [], snaps_manga, progresso_manga, "manga", todos_status, username=username,
            desde=estado.get("manga"),
        )

        # Itens que o usuário apagou da lista (só quando a busca deu certo —
        # None = falha de API, nunca pode virar "tudo foi removido").
        # Cada item removido vira um card "Desfakelistou" no relatório.
        removidos_anime: list[str] = []
        if itens_anime is not None:
            removidos_anime = self._detectar_removidos(itens_anime, snaps_anime, username, "anime")
            novas_anime.extend(await self._montar_entradas_removidos(removidos_anime, "anime"))
        removidos_manga: list[str] = []
        if itens_manga is not None:
            removidos_manga = self._detectar_removidos(itens_manga, snaps_manga, username, "manga")
            novas_manga.extend(await self._montar_entradas_removidos(removidos_manga, "manga"))

        novas_anime.sort(key=lambda x: x["updated_at"])
        novas_manga.sort(key=lambda x: x["updated_at"])

        # Daqui até o fim não há await, e a fila vem ANTES dos snapshots: se o bot cair ou
        # o banco falhar no meio, a mudança é detectada de novo em vez de sumir.
        self._enfileirar_mudancas(username, {"anime": novas_anime, "manga": novas_manga})
        remover_itens(username, "anime", removidos_anime)
        remover_itens(username, "manga", removidos_manga)
        salvar_snapshots_em_lote(username, "anime", upserts_anime)
        salvar_snapshots_em_lote(username, "manga", upserts_manga)
        salvar_progresso_mensal_em_lote(username, "anime", upserts_progresso_anime)
        salvar_progresso_mensal_em_lote(username, "manga", upserts_progresso_manga)
        salvar_formatos(_formatos(itens_manga or []))

        # Só quando a busca deu certo: após uma falha, o próximo ciclo cobre o intervalo todo.
        if itens_anime is not None:
            registrar_verificacao(username, "anime", inicio)
        if itens_manga is not None:
            registrar_verificacao(username, "manga", inicio)

        total = len(novas_anime) + len(novas_manga)
        if total:
            print(f"[MAL Tracker] '{username}': {len(novas_anime)} anime, {len(novas_manga)} mangá detectados.")

        return eventos_anime + eventos_manga

    def _enfileirar_mudancas(self, username: str, mudancas: dict[str, list[dict]]):
        """Aplica os filtros de cada guild do usuário e põe o que passou na fila de cards."""
        if not mudancas["anime"] and not mudancas["manga"]:
            return
        por_guild: dict[int, list[dict]] = {}
        for guild_id in guilds_do_usuario(username):
            if not get_config(guild_id, "canal_mal"):
                continue   # sem canal não há relatório; não acumula
            filtrado = self._filtrar_mudancas_para_guild(
                mudancas, carregar_filtros(guild_id), contexto=f"{username}@guild:{guild_id}"
            )
            por_guild[guild_id] = filtrado.get("anime", []) + filtrado.get("manga", [])
        enfileirar_cards(username, por_guild)

    def _filtrar_mudancas_para_guild(
        self,
        mudancas_brutas: dict[str, list[dict]],
        filtros: dict[str, list[str]],
        contexto: str = "",  # "usuario@guild_id", só para log
    ) -> dict[str, list[dict]]:
        """
        Aplica os filtros de status da guild sobre as mudanças brutas de um usuário.
        Trocas de nota (so_nota=True) e itens removidos da lista ("Desfakelistou")
        sempre passam, independente do filtro.
        """
        def filtrar(itens: list[dict], tipo: str) -> list[dict]:
            permitidos = set(filtros.get(tipo, []))
            passou = [
                item for item in itens
                if item.get("so_nota") or item.get("removido") or item.get("status") in permitidos
            ]
            descartados = [item for item in itens if item not in passou]
            for item in descartados:
                print(
                    f"[MAL Tracker] [{contexto}] ⏭️  '{item.get('titulo')}' ({tipo}) status={item.get('status')} "
                    f"descartado pelo filtro de status desta guild (permitidos: {sorted(permitidos)})."
                )
            return passou

        anime_filtrado = filtrar(mudancas_brutas.get("anime", []), "anime")
        manga_filtrado = filtrar(mudancas_brutas.get("manga", []), "manga")

        if not anime_filtrado and not manga_filtrado:
            return {}
        return {"anime": anime_filtrado, "manga": manga_filtrado}

    def _anexar_recompensas(
        self,
        mudancas: dict[str, list[dict]],
        usuario: str,
        guild_id: int,
    ) -> dict[str, list[dict]]:
        """
        Marca, nos itens de anime e mangá que concluíram uma quest/roleta/pedido da guilda/raid neste
        ciclo, a recompensa (`recompensa`) e a origem (`origem_quest`), para o card de
        "Completou" mostrar "+X flingers" ao lado da nota e o emoji da origem.

        A recompensa só vale para a guild em que a quest foi aceita. O item leva junto o
        registro da quest (`quest_paga`), que _enviar_relatorio marca como `exibida` só depois
        de o card sair: se o envio falhar, a recompensa é anunciada à parte no fim do ciclo.
        """
        if not self._quests_ciclo and not self._abandonos_ciclo:
            return mudancas

        novos: dict[str, list[dict]] = {}
        for tipo in ("anime", "manga"):
            lista = []
            for item in mudancas.get(tipo, []):
                chave = (usuario.lower(), tipo, str(item["item_id"]), guild_id)
                quest = self._quests_ciclo.get(chave)
                if quest and item.get("status") == "completed":
                    item = {**item, "recompensa": quest["recompensa"], "quest_paga": quest,
                            "origem_quest": quest.get("origem")}
                else:
                    # dropou um item que tinha quest/pedido/raid/roleta: ela foi abandonada
                    # sozinha e o card de "Dropou" mostra o emoji da origem (sem recompensa)
                    abandono = self._abandonos_ciclo.get(chave)
                    if abandono and item.get("status") == "dropped":
                        item = {**item, "abandonado": True,
                                "origem_quest": abandono.get("origem")}
                lista.append(item)
            novos[tipo] = lista
        return {**mudancas, **novos}

    def _coletar_mudancas(self, guild_id: int) -> dict[str, dict[str, list[dict]]]:
        """
        Cards a enviar nesta guild, por usuário: os detectados neste ciclo e os que não
        puderam ser enviados em ciclos anteriores.
        """
        resultado: dict[str, dict[str, list[dict]]] = {}
        for usuario, item in carregar_cards_pendentes(guild_id):
            resultado.setdefault(usuario, {"anime": [], "manga": []})[item["tipo"]].append(item)
        return {
            usuario: self._anexar_recompensas(mudancas, usuario, guild_id)
            for usuario, mudancas in resultado.items()
        }

    # ──────────────────────────────────────────
    #  Formatação do relatório (cards visuais)
    # ──────────────────────────────────────────

    def _formatar_meta(self, item: dict) -> str:
        """Monta o texto de detalhes (episódio/capítulo, nota, recompensa) de um item."""
        detalhes: list[str] = []
        total = item.get("total_unidades") or 0

        if item.get("removido"):
            return "Removido da lista"

        if item.get("so_nota"):
            nota_ant = item.get("nota_anterior")
            if nota_ant is not None:
                detalhes.append(f"Nota: {nota_ant}/10 → {item['score']}/10")
            else:
                detalhes.append(f"Nota: {item['score']}/10")
        else:
            anime = item["tipo"] == "anime"
            atual = item.get("episodios" if anime else "capitulos", 0)
            relendo = item.get("rewatching" if anime else "rereading")

            progresso = f"{'EP' if anime else 'Cap'} {atual}"
            # mangá em lançamento não tem total: usa o último capítulo publicado
            total = total or item.get("ultimo_cap") or 0
            if total > 0:
                progresso += f" de {total}"

            if item["status"] == "dropped" or (item["status"] == "on_hold" and not relendo):
                if atual:
                    detalhes.append(progresso)
            elif relendo:
                detalhes.append(f"{'Reassistindo' if anime else 'Relendo'} · {progresso}")
            elif item["status"] in ("watching", "reading"):
                detalhes.append(progresso)

            if item["score"] > 0:
                detalhes.append(f"Nota: {item['score']}/10")

        # Quest/roleta/pedido da guilda/raid concluído com este item: recompensa ao lado da nota
        if item.get("recompensa"):
            detalhes.append(f"+{item['recompensa']} flingers")

        # Dropou um item com quest/pedido/raid/roleta ativa: avisa que ela foi abandonada
        if item.get("abandonado"):
            detalhes.append(ROTULO_CARD_ABANDONO.get(item.get("origem_quest") or "pessoal", "Quest abandonada"))

        return " · ".join(detalhes)

    def _formatar_timestamp(self, item: dict) -> str:
        if not item.get("updated_at"):
            return ""
        try:
            dt = datetime.fromisoformat(item["updated_at"].replace("Z", "+00:00"))
            return dt.astimezone(BRASILIA).strftime("%H:%M")
        except Exception:
            return ""

    async def _id_mu_via_mangabaka(self, session, item_id: str, timeout) -> int | None:
        """Converte o ID do MAL/AniList no ID do MangaUpdates usando o MangaBaka."""
        if item_id.startswith("al-"):
            url = f"https://api.mangabaka.org/v1/source/anilist/{item_id[3:]}"
        else:
            url = f"https://api.mangabaka.org/v1/source/my-anime-list/{item_id}"

        def procurar(dado):
            if isinstance(dado, dict):
                fonte = dado.get("manga_updates")
                if isinstance(fonte, dict) and fonte.get("id"):
                    return fonte["id"]
                dado = list(dado.values())
            if isinstance(dado, list):
                for filho in dado:
                    achado = procurar(filho)
                    if achado:
                        return achado
            return None

        try:
            async with session.get(url, timeout=timeout) as resp:
                resp.raise_for_status()
                mu_id = procurar(await resp.json())
            if mu_id is None:
                print(f"[MAL Tracker] MangaBaka sem ID do MangaUpdates para {item_id}.")
                return None
            # O ID costuma vir em base 36 (o mesmo da URL do MangaUpdates)
            return mu_id if isinstance(mu_id, int) else int(mu_id, 36)
        except Exception as e:
            erros.registrar(e, f"MangaBaka falhou para {item_id}")
            return None

    async def _obter_ultimo_capitulo(self, item_id: str, titulo: str) -> int | None:
        """Capítulo mais recente no MangaUpdates, com cache de MU_VALIDADE."""
        with conectar_mu() as conn:
            row = conn.execute(
                "SELECT series_id, ultimo, consultado_em FROM mu_capitulos WHERE item_id = ?",
                (item_id,),
            ).fetchone()
        series_id, ultimo, consultado = row or (None, None, None)
        agora = datetime.now(timezone.utc)
        if consultado and agora - datetime.fromisoformat(consultado) < MU_VALIDADE:
            return ultimo

        try:
            session = await self._get_session_anilist()  # sessão sem o header do MAL
            timeout = aiohttp.ClientTimeout(total=15)

            if series_id is None:
                series_id = await self._id_mu_via_mangabaka(session, item_id, timeout)

            if series_id is None:
                async with session.post(
                    f"{MU_API}/series/search", json={"search": titulo}, timeout=timeout
                ) as resp:
                    resp.raise_for_status()
                    resultados = (await resp.json()).get("results", [])

                alvo = _normalizar_titulo(titulo)
                for r in resultados:
                    rec = r.get("record", {})
                    nomes = (rec.get("title"), r.get("hit_title"))
                    if rec.get("type") != "Novel" and any(
                        _normalizar_titulo(n) == alvo for n in nomes
                    ):
                        series_id = rec.get("series_id")
                        break
                await asyncio.sleep(1)

            if series_id is not None:
                async with session.get(f"{MU_API}/series/{series_id}", timeout=timeout) as resp:
                    resp.raise_for_status()
                    ultimo = (await resp.json()).get("latest_chapter") or None
        except Exception as e:
            erros.registrar(e, f"MangaUpdates falhou para '{titulo}'")
            return ultimo  # usa o valor antigo, se houver

        if not ultimo:
            print(f"[MAL Tracker] Sem último capítulo para '{titulo}' (item {item_id}, série MU {series_id}).")

        with conectar_mu() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO mu_capitulos VALUES (?, ?, ?, ?)",
                (item_id, series_id, ultimo, agora.isoformat()),
            )
        return ultimo

    async def _montar_item_visual(self, item: dict) -> dict:
        """Converte uma entrada de mudança em dados prontos para o card (com capa já baixada)."""
        if (item["tipo"] == "manga" and not item.get("total_unidades")
                and not item.get("so_nota") and not item.get("removido")
                and (item["status"] == "reading" or item.get("rereading")
                     or (item["status"] in ("dropped", "on_hold") and item.get("capitulos")))):
            ultimo = await self._obter_ultimo_capitulo(item["item_id"], item["titulo"])
            if ultimo and ultimo >= item.get("capitulos", 0):
                item = {**item, "ultimo_cap": ultimo}

        if item.get("removido"):
            icone, label = "removed", "Desfakelistou"
        elif item.get("so_nota"):
            icone, label = "note", "Atualizou nota"
        elif item["tipo"] == "anime":
            icone, label = STATUS_ANIME.get(item["status"], ("note", item["status"]))
        else:
            icone, label = STATUS_MANGA.get(item["status"], ("note", item["status"]))

        capa_bytes = await self._obter_capa_bytes(item["item_id"], item["tipo"], item.get("capa_url"))

        # Emoji da origem da recompensa (wheel = roleta, quest = pessoal/guilda, raid = raid),
        # vindo do QuestCog (que delega ao util de conclusão), desenhado na borda direita da linha,
        # alinhado com a linha de nota. Aparece quando o card traz recompensa (item concluído) ou
        # abandono automático (item dropado). Sem nenhum dos dois, não há selo.
        selo = None
        if item.get("recompensa") or item.get("abandonado"):
            quest_cog = self.bot.get_cog("QuestCog")
            if quest_cog is not None:
                try:
                    selo = await quest_cog.selo_da_origem(item.get("origem_quest"))
                except Exception as e:
                    erros.registrar(e, "Não consegui obter o selo da quest")

        return {
            "icone":     icone,
            "label":     label,
            "titulo":    item["titulo"],
            "meta":      self._formatar_meta(item),
            "timestamp": self._formatar_timestamp(item),
            "capa":      capa_bytes,
            "selo":      selo,
        }

    async def _gerar_imagem_atividades(
        self, usuario: str, avatar_bytes: bytes | None, lote: list[dict], sufixo_subtitulo: str = ""
    ) -> bytes:
        """Gera o PNG de um lote de até ITENS_POR_IMAGEM atividades de um usuário."""
        itens_visuais = [await self._montar_item_visual(item) for item in lote]

        tem_manga = any(i["tipo"] == "manga" for i in lote)
        tem_anime = any(i["tipo"] == "anime" for i in lote)
        plataforma = nome_fonte(carregar_fonte(usuario))
        if tem_anime and tem_manga:
            cor, rotulo = COR_ANIME, "Anime & Mangá"
        elif tem_manga:
            cor, rotulo = COR_MANGA, "Mangá"
        else:
            cor, rotulo = COR_ANIME, "Anime"

        # Em thread: desenhar o card é pesado e travaria o bot inteiro enquanto roda.
        return await asyncio.to_thread(
            gerar_imagem_lote, usuario, avatar_bytes, itens_visuais, cor,
            f"{plataforma} · {rotulo}{sufixo_subtitulo}",
        )

    async def _enviar_cabecalho(self, canal: discord.TextChannel, mudancas: dict, total_itens: int):
        """Card de abertura do relatório. É só decorativo: se falhar, os cards seguem sem ele."""
        try:
            agora = datetime.now(BRASILIA).strftime("%d/%m/%Y %H:%M")
            png = await asyncio.to_thread(gerar_imagem_cabecalho, total_itens, len(mudancas), agora)
            await canal.send(file=discord.File(BytesIO(png), filename="mal_cabecalho.png"))
        except discord.Forbidden:
            raise
        except Exception as e:
            erros.registrar(e, f"Erro ao enviar o cabeçalho no canal #{canal}")

    async def _enviar_relatorio(self, canal: discord.TextChannel, mudancas: dict) -> int:
        """
        Envia o relatório: um card de cabeçalho (no mesmo estilo visual dos cards
        de atualização) seguido de uma mensagem por lote de até ITENS_POR_IMAGEM
        atualizações de cada usuário (anime e mangá misturados, em ordem cronológica).

        Cada lote sai da fila de pendentes só depois de enviado; o que falhar é tentado
        de novo no próximo ciclo. Retorna quantas atualizações foram enviadas.
        """
        total_itens = sum(len(v["anime"]) + len(v["manga"]) for v in mudancas.values())
        enviados = 0
        cabecalho_tentado = False

        for usuario, dados in mudancas.items():
            itens = sorted(dados["anime"] + dados["manga"], key=lambda x: x.get("updated_at", ""))
            lotes = [itens[i:i + ITENS_POR_IMAGEM] for i in range(0, len(itens), ITENS_POR_IMAGEM)]
            # Avatar só do cache (definido via /mal_avatar); None → placeholder no card.
            avatar_bytes = carregar_avatar(usuario)

            for indice, lote in enumerate(lotes, start=1):
                varios = len(lotes) > 1
                try:
                    png = await self._gerar_imagem_atividades(
                        usuario, avatar_bytes, lote, f" ({indice}/{len(lotes)})" if varios else ""
                    )
                    # Só depois de haver um card pronto: evita um cabeçalho sozinho no canal.
                    if not cabecalho_tentado:
                        cabecalho_tentado = True
                        await self._enviar_cabecalho(canal, mudancas, total_itens)
                    nome = f"mal_{usuario}{f'_{indice}' if varios else ''}.png"
                    await canal.send(file=discord.File(BytesIO(png), filename=nome))
                except discord.Forbidden:
                    raise   # sem permissão no canal: os demais lotes falhariam igual
                except Exception as e:
                    erros.registrar(e, f"Erro ao gerar/enviar card de '{usuario}' no canal #{canal} — nova tentativa no próximo ciclo")
                    continue

                for item in lote:
                    if item.get("quest_paga"):
                        item["quest_paga"]["exibida"] = True
                remover_cards_pendentes([item["pendente_id"] for item in lote])
                enviados += len(lote)
                await asyncio.sleep(0.3)

        return enviados

    # ──────────────────────────────────────────
    #  Loop principal
    # ──────────────────────────────────────────

    @tasks.loop(hours=1)
    async def monitorar_loop(self):
        await self.bot.wait_until_ready()
        async with self._lock_ciclo:
            await self._executar_ciclo(carregar_todos_usuarios())

    @property
    def ciclo_em_andamento(self) -> bool:
        return self._lock_ciclo.locked()

    async def verificar_guild(self, guild_id: int) -> int | None:
        """
        Verificação manual (/mal_relatorio) dos perfis de uma guild. Retorna quantas
        atualizações foram enviadas nela, ou None se o envio falhou.
        """
        async with self._lock_ciclo:
            totais = await self._executar_ciclo(carregar_usuarios(guild_id))
        return totais.get(guild_id)

    async def _executar_ciclo(self, usuarios: list[str]) -> dict[int, int]:
        """
        Ciclo completo (detecção → recompensas → relatórios) para `usuarios`. Chame
        sempre com _lock_ciclo. Todas as guilds são percorridas mesmo na verificação
        manual: a detecção atualiza os snapshots, que são globais, então quem não
        recebesse a mudança agora não a receberia mais.

        Retorna { guild_id: atualizações enviadas }; guild cujo envio falhou fica de fora.
        """
        totais: dict[int, int] = {}
        print(f"[MAL Tracker] Verificando atualizações... ({datetime.now().strftime('%H:%M:%S')})")

        # ── Fase 1: detecção — uma chamada por usuário único, sem duplicar ────
        # Todos os snapshots são lidos ANTES de qualquer gravação, garantindo
        # que guilds múltiplas vejam o mesmo "estado anterior".
        #
        # IMPORTANTE: cada usuário é processado dentro de seu próprio try/except.
        # Sem isso, um erro num único usuário (API do MAL fora do ar, resposta
        # malformada, timeout, etc.) derrubaria o loop inteiro — o discord.py
        # NÃO reagenda um tasks.loop automaticamente depois de uma exceção não
        # tratada, então ISSO faria o bot parar de mandar relatório pra TODO
        # MUNDO, silenciosamente, até reiniciar. É o suspeito nº 1 de usuários
        # "sumindo" do relatório sem nenhum erro visível.
        descartar_cards_vencidos()
        self._cache_eventos_easter_eggs = {}
        por_fonte: dict[str, list[str]] = {}
        for username in usuarios:
            por_fonte.setdefault(carregar_fonte(username), []).append(username)

        async def detectar(da_fonte: list[str]):
            for username in da_fonte:
                try:
                    self._cache_eventos_easter_eggs[username] = await self._detectar_mudancas_usuario(username)
                except Exception as e:
                    erros.registrar(e, f"Erro ao detectar mudanças de '{username}' — usuário pulado neste ciclo")
                    self._cache_eventos_easter_eggs[username] = []
                await asyncio.sleep(PAUSA_USUARIO)

        # MAL e AniList são APIs diferentes, com limites separados: uma não espera a outra
        inicio_deteccao = time.monotonic()
        await asyncio.gather(*[detectar(da_fonte) for da_fonte in por_fonte.values()])
        print(f"[MAL Tracker] {len(usuarios)} usuário(s) verificado(s) em {time.monotonic() - inicio_deteccao:.0f}s.")

        # ── Fase 1.5: recompensas — paga ANTES de montar os cards ────────────
        # Com os snapshots já atualizados, cada cog de COGS_DE_RECOMPENSA (quests e raids, anime e mangá)
        # confere e paga as conclusões (DM incluída). A recompensa é juntada ao card de
        # "Completou" do próprio item (ver _anexar_recompensas), em vez de uma imagem separada.
        # Falha aqui nunca derruba o relatório: no pior caso, as recompensas são pagas e
        # anunciadas pelo próprio cog (evento no fim do ciclo / rede de segurança).
        self._quests_ciclo = {}
        self._abandonos_ciclo = {}
        recompensas_colididas: list[dict] = []   # mesmo usuário+anime+guild em duas origens no ciclo
        pagas_ciclo: list[dict] = []
        for nome_cog, metodo in COGS_DE_RECOMPENSA:
            cog_recompensa = self.bot.get_cog(nome_cog)
            if cog_recompensa is None:
                continue
            try:
                pagas_ciclo.extend(await getattr(cog_recompensa, metodo)())
            except Exception as e:
                erros.registrar(e, f"Erro ao conferir {nome_cog} antes do relatório")

        for q in pagas_ciclo:
            chave = (str(q["mal_username"]).lower(), q.get("tipo") or "anime",
                     str(q["mal_id"]), q["guild_id"])
            if q.get("evento") == "abandonada":
                # item dropado: a quest/pedido/raid/roleta já foi abandonada pelo cog e a DM foi
                # enviada; aqui só guardamos para o card de "Dropou" mostrar o emoji da origem
                self._abandonos_ciclo.setdefault(chave, q)
                continue
            registro = {**q, "exibida": False}
            if chave in self._quests_ciclo:
                recompensas_colididas.append(registro)   # sem card junto: vira card próprio na Fase 2.5
            else:
                self._quests_ciclo[chave] = registro

        # ── Fase 2: relatório — cada guild filtra e envia ────────────────────
        async def processar_guild(guild):
            try:
                canal_id = get_config(guild.id, "canal_mal")
                if not canal_id:
                    print(f"[MAL Tracker] Guild '{guild.name}': canal_mal não configurado, pulando.")
                    return

                canal = self.bot.get_channel(canal_id)
                if canal is None:
                    print(f"[MAL Tracker] ⚠️  Canal {canal_id} não encontrado na guild {guild.name}.")
                    return

                mudancas = self._coletar_mudancas(guild.id)
                if mudancas:
                    total = sum(len(v["anime"]) + len(v["manga"]) for v in mudancas.values())
                    enviados = await self._enviar_relatorio(canal, mudancas)
                    if enviados:
                        totais[guild.id] = enviados
                    print(f"[MAL Tracker] {'✅' if enviados == total else '⚠️ '} {guild.name}: {enviados} de {total} atualização(ões) enviada(s) — {len(mudancas)} usuário(s).")
                else:
                    totais[guild.id] = 0
                    print(f"[MAL Tracker] Guild '{guild.name}': nenhuma atualização.")

                # Easter eggs (ver cogs/mal_easter_eggs.py) — disparam
                # independente dos filtros de status da guild, em todo
                # servidor onde o usuário estiver monitorado.
                for usuario in carregar_usuarios(guild.id):
                    for evento in self._cache_eventos_easter_eggs.get(usuario, []):
                        await self._easter_eggs.enviar(canal, evento)
            except Exception as e:
                erros.registrar(e, f"Erro ao processar guild '{guild.name}'")

        await asyncio.gather(*[processar_guild(guild) for guild in self.bot.guilds])

        # ── Fase 2.5: recompensas que ficaram sem card ───────────────────────
        # Recompensa paga cujo item não entrou em nenhum relatório (status filtrado pela guild,
        # canal sem configuração, colisão de origens etc.): anuncia à parte, com o card próprio
        # de conclusão. Cada origem é anunciada pelo cog que a pagou (raid → RaidCog; o resto
        # → QuestCog).
        sobras = [q for q in self._quests_ciclo.values() if not q["exibida"]] + recompensas_colididas
        if sobras:
            por_cog: dict[str, list[dict]] = {}
            for q in sobras:
                chave_cog = (q.get("tipo") or "anime", q.get("origem") == "raid")
                por_cog.setdefault(COG_ANUNCIANTE[chave_cog], []).append(q)
            for nome_cog, grupo in por_cog.items():
                cog_anuncio = self.bot.get_cog(nome_cog)
                if cog_anuncio is None:
                    continue
                try:
                    await cog_anuncio.anunciar_pagas(grupo)
                except Exception as e:
                    erros.registrar(e, f"Erro ao anunciar recompensas sem card ({nome_cog})")

        # Fim do ciclo: snapshots atualizados e relatório já postado. Avisa os outros cogs
        # (QuestCog, RaidCog, MangaQuestCog e MangaRaidCog conferem agora, para a recompensa
        # sair junto com o card de atualização em vez de esperar o relógio próprio deles).
        self.bot.dispatch("mal_ciclo_concluido")
        return totais

    @monitorar_loop.error
    async def monitorar_loop_error(self, error: Exception):
        """
        Rede de segurança final: se qualquer exceção ainda assim escapar de todos
        os try/except acima e chegar aqui, o discord.py PARA o tasks.loop
        silenciosamente (sem reagendar sozinho). Logamos bem alto pra isso nunca
        passar despercebido, e reiniciamos o loop manualmente pra não deixar o
        monitoramento morto até o próximo restart do bot.
        """
        erros.registrar(error, "erro fatal no monitorar_loop (reinicia em 60s)")
        # Sem checar is_running(): o discord.py chama este handler com a task ainda viva,
        # então ele é sempre True aqui. A pausa evita reinícios em sequência se o erro persistir.
        await asyncio.sleep(60)
        print("[MAL Tracker] 🔁 Reiniciando monitorar_loop automaticamente após o erro fatal.")
        self.monitorar_loop.restart()

    @monitorar_loop.before_loop
    async def antes_do_loop(self):
        await self.bot.wait_until_ready()
        print("[MAL Tracker] Boot — verificando usuários sem sync completo...")
        todos = carregar_todos_usuarios()
        # Dispara sync completo em background para quem ainda não terminou o seu.
        # Cada sync pode levar horas (rate limiting), então roda como task separada.
        for username in todos:
            if len(carregar_estado_sync(username)) < 2:
                self._iniciar_sync(username)
            else:
                print(f"[MAL Tracker] '{username}' já sincronizado.")

    # ──────────────────────────────────────────
    #  Comandos — cadastro
    # ──────────────────────────────────────────

    @staticmethod
    def _texto_segunda_conta(dono: discord.abc.User, conta: str, proprio: bool) -> str:
        if not proprio:
            return f"{dono.mention} já tem a conta **{conta}** cadastrada neste servidor. Nada foi alterado."
        return (
            f"Você já tem a conta **{conta}** cadastrada neste servidor. Nada foi alterado.\n\n"
            "• **Está cadastrando a conta de outra pessoa?** Use o comando de novo e mencione o dono "
            "no campo `usuario`.\n"
            f"• **{conta} não é sua?** Peça a um administrador para corrigir com `/mal_vincular`."
        )

    @app_commands.command(name="mal_entrar", description="Adiciona seu usuário do MAL ou do AniList ao monitoramento.")
    @app_commands.describe(
        username="Nome de usuário no MAL/AniList",
        fonte="Onde sua lista está hospedada (padrão: MyAnimeList)",
        usuario="Dono da conta no Discord. Preencha se a conta NÃO for sua (padrão: você)",
    )
    @app_commands.choices(fonte=[
        app_commands.Choice(name="MyAnimeList", value=FONTE_MAL),
        app_commands.Choice(name="AniList",     value=FONTE_ANILIST),
    ])
    async def mal_entrar(
        self,
        interaction: discord.Interaction,
        username: str,
        fonte: str = FONTE_MAL,
        usuario: discord.Member | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        username = username.strip()

        if not username:
            await interaction.followup.send(
                view=MalEntradaView("(vazio)", "Nome de usuário inválido", "Informe seu nome de usuário.", False),
                ephemeral=True,
            )
            return

        # Se ninguém foi mencionado, a conta é de quem executou o comando.
        dono = usuario or interaction.user
        if dono.bot:
            await interaction.followup.send(
                view=MalEntradaView(
                    username,
                    "Usuário inválido",
                    "Não é possível vincular uma conta a um bot.",
                    False,
                    fonte=fonte,
                ),
                ephemeral=True,
            )
            return
        discord_id = dono.id

        usuarios = carregar_usuarios(guild_id)
        username_existente = next((u for u in usuarios if u.lower() == username.lower()), None)
        if username_existente:
            await interaction.followup.send(
                view=MalEntradaView(
                    username_existente,
                    "Perfil já cadastrado",
                    "Este perfil já está na lista de monitoramento desta comunidade. Nenhuma alteração foi feita.",
                    False,
                    fonte=carregar_fonte(username_existente),
                ),
                ephemeral=True,
            )
            return

        async def recusar_segunda_conta(conta: str):
            await interaction.followup.send(
                view=MalEntradaView(
                    username,
                    "Só é permitida uma conta por pessoa",
                    self._texto_segunda_conta(dono, conta, proprio=dono.id == interaction.user.id),
                    False,
                    fonte=fonte,
                ),
                ephemeral=True,
            )

        conta_atual = conta_do_discord(guild_id, discord_id)
        if conta_atual:
            await recusar_segunda_conta(conta_atual)
            return

        # Snapshots e avatares são chaveados só por username: o mesmo nome em
        # fontes diferentes (MAL x AniList) misturaria os dados. Bloqueia.
        fonte_existente = fonte_cadastrada(username)
        if fonte_existente and fonte_existente != fonte:
            await interaction.followup.send(
                view=MalEntradaView(
                    username,
                    "Nome de usuário já em uso por outra fonte",
                    f"Já existe um perfil chamado **{username}** monitorado via **{nome_fonte(fonte_existente)}**. "
                    "Para evitar mistura de dados, o mesmo nome não pode ser usado em fontes diferentes.",
                    False,
                    fonte=fonte_existente,
                ),
                ephemeral=True,
            )
            return

        # Valida que a lista existe e é pública antes de gravar o cadastro.
        teste = await self._buscar_lista(username, "anime", limite=1, fonte=fonte)
        if teste is None:
            nome_plataforma = nome_fonte(fonte)
            await interaction.followup.send(
                view=MalEntradaView(
                    username,
                    "Não foi possível validar o perfil",
                    f"Não consegui acessar a lista. Confira a grafia do usuário e se a lista do {nome_plataforma} está pública.",
                    False,
                    fonte=fonte,
                ),
                ephemeral=True,
            )
            return

        if not salvar_usuario(guild_id, username, fonte, discord_id):
            # Outro cadastro (da pessoa ou da conta) entrou durante a validação acima.
            await recusar_segunda_conta(conta_do_discord(guild_id, discord_id) or username)
            return
        await self._avatar_padrao_do_discord(username, dono)

        # Se for a primeira vez deste username em qualquer guild, dispara sync completo.
        sincronizando = len(carregar_estado_sync(username)) < 2
        if sincronizando:
            self._iniciar_sync(username)
        titulo = "Perfil adicionado ao monitoramento"
        descricao = "O cadastro foi salvo com sucesso."

        await interaction.followup.send(
            view=MalEntradaView(
                username, titulo, descricao, True, sincronizando,
                fonte=fonte, discord_id=discord_id,
            ),
            ephemeral=True,
        )
        print(
            f"[MAL Tracker] '{username}' ({fonte}) adicionado por {interaction.user} "
            f"na guild {guild_id} (discord_id={discord_id})."
        )

    async def mal_sair_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        """Sugere apenas perfis cadastrados na guild em que o comando foi usado."""
        if interaction.guild_id is None:
            return []

        termo = current.casefold().strip()
        usuarios = carregar_usuarios(interaction.guild_id)
        correspondencias = [
            usuario for usuario in usuarios
            if termo in usuario.casefold()
        ]
        return [
            app_commands.Choice(name=usuario[:100], value=usuario)
            for usuario in correspondencias[:25]
        ]

    @app_commands.command(name="mal_sair", description="Remove um perfil do monitoramento desta guild.")
    @app_commands.describe(username="Pesquise e selecione um perfil cadastrado nesta guild")
    @app_commands.autocomplete(username=mal_sair_autocomplete)
    async def mal_sair(self, interaction: discord.Interaction, username: str):
        guild_id = interaction.guild_id
        if guild_id is None:
            await interaction.response.send_message(
                "Este comando só pode ser usado dentro de um servidor.",
                ephemeral=True,
            )
            return

        # Validação final no banco: nunca aceita um username de outra guild.
        usuarios = carregar_usuarios(guild_id)
        username_real = next(
            (u for u in usuarios if u.lower() == username.lower()),
            None,
        )

        if username_real is None:
            view = discord.ui.LayoutView(timeout=60)
            view.add_item(discord.ui.Container(
                discord.ui.TextDisplay("# ⚠️ Perfil não encontrado"),
                discord.ui.TextDisplay(
                    "Esse perfil não está cadastrado no monitoramento desta guild. "
                    "Pesquise novamente entre as sugestões disponíveis."
                ),
                accent_color=0xD69E36,
            ))
            await interaction.response.send_message(view=view, ephemeral=True)
            return

        view = MalSairConfirmView(self, guild_id, username_real, interaction.user.id)
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(
        name="mal_vincular",
        description="[Admin] Troca o dono (usuário do Discord) de uma conta já monitorada."
    )
    @app_commands.describe(
        username="Conta do MAL/AniList cadastrada neste servidor",
        usuario="Novo dono da conta no Discord",
    )
    @app_commands.autocomplete(username=mal_sair_autocomplete)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def mal_vincular(self, interaction: discord.Interaction, username: str, usuario: discord.Member):
        guild_id = interaction.guild_id

        async def responder(texto: str):
            await interaction.response.send_message(
                texto, ephemeral=True, allowed_mentions=discord.AllowedMentions.none()
            )

        if usuario.bot:
            await responder("⚠️ Não é possível vincular uma conta a um bot.")
            return
        nome = username.strip().lower()
        conta = next((u for u in carregar_usuarios(guild_id) if u.lower() == nome), None)
        if conta is None:
            await responder(f"⚠️ `{username}` não está cadastrado neste servidor. Confira o nome com `/mal_lista`.")
            return
        anterior = dono_da_conta(guild_id, conta)
        if anterior == usuario.id:
            await responder(f"ℹ️ **{conta}** já está vinculada a {usuario.mention}.")
            return
        if not trocar_dono(guild_id, conta, usuario.id):
            outra = conta_do_discord(guild_id, usuario.id, exceto=conta)
            await responder(f"⚠️ {usuario.mention} já tem a conta **{outra}** neste servidor, e o limite é uma "
                            "por pessoa. Nada foi alterado.")
            return

        de = f"<@{anterior}>" if anterior else "ninguém"
        await responder(
            f"✅ **{conta}** agora está vinculada a {usuario.mention} (antes: {de}).\n"
            "A lista, o progresso e a foto dos cards continuam os mesmos; para trocar a foto, use "
            "`/mal_avatar`. Quests e raids já aceitas continuam com quem aceitou."
        )
        print(f"[MAL Tracker] '{conta}' vinculada a {usuario.id} (antes: {anterior}) por {interaction.user} "
              f"na guild {guild_id}.")

    @app_commands.command(name="mal_lista", description="Mostra todos os usuários sendo monitorados.")
    async def mal_lista(self, interaction: discord.Interaction):
        usuarios = carregar_usuarios(interaction.guild_id)
        if not usuarios:
            await interaction.response.send_message(
                "📋 Nenhum usuário na lista ainda. Use `/mal_entrar` para se adicionar!",
                ephemeral=True,
            )
            return

        view = MalListaView(interaction.guild_id)
        await interaction.response.send_message(view=view)


    @app_commands.command(
        name="mal_avatar",
        description="Define manualmente o avatar de um usuário monitorado, enviando uma imagem."
    )
    @app_commands.describe(
        username="Nome de usuário monitorado (MAL ou AniList; precisa já estar na lista)",
        imagem="Imagem para usar como avatar (png, jpg, webp...)"
    )
    async def mal_avatar(
        self,
        interaction: discord.Interaction,
        username: str,
        imagem: discord.Attachment,
    ):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        usuarios = carregar_usuarios(guild_id)

        # Resolve para a grafia exata já cadastrada (case-insensitive),
        # pra usar a mesma chave que o resto do código usa em mal_avatares.
        username_real = next((u for u in usuarios if u.lower() == username.lower()), None)
        if username_real is None:
            await interaction.followup.send(
                f"⚠️ `{username}` não está na lista de monitorados desta guild. "
                f"Use `/mal_entrar` primeiro, ou confira o nome com `/mal_lista`.",
                ephemeral=True
            )
            return

        if not (imagem.content_type or "").startswith("image/"):
            await interaction.followup.send(
                "❌ O arquivo enviado não parece ser uma imagem.", ephemeral=True
            )
            return

        if imagem.size > 8 * 1024 * 1024:
            await interaction.followup.send(
                "❌ Imagem muito grande (máximo 8 MB).", ephemeral=True
            )
            return

        try:
            img_bytes = await imagem.read()
            icon_comprimido = await asyncio.to_thread(recortar_e_comprimir_avatar, img_bytes, username_real)
        except Exception as e:
            erros.registrar(e, f"Erro ao processar imagem enviada para '{username_real}'")
            await interaction.followup.send(
                "❌ Não consegui processar essa imagem. Tente outro arquivo (png, jpg ou webp).",
                ephemeral=True
            )
            return

        salvar_avatar(username_real, icon_comprimido)

        preview_buffer = BytesIO(icon_comprimido)
        preview_buffer.seek(0)
        arquivo_preview = discord.File(preview_buffer, filename=f"avatar_{username_real}.jpg")

        view = discord.ui.LayoutView(timeout=180)
        container = discord.ui.Container(
            discord.ui.Section(
                discord.ui.TextDisplay("# 🖼️ Avatar atualizado"),
                discord.ui.TextDisplay(
                    f"O avatar de **{username_real}** foi atualizado com sucesso.\n"
                    f"Alteração realizada por {interaction.user.mention}."
                ),
                accessory=discord.ui.Thumbnail(
                    media=discord.UnfurledMediaItem(url=f"attachment://avatar_{username_real}.jpg")
                ),
            ),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            "A nova imagem já está salva e será utilizada nos próximos cards e relatórios."
        ))
        row = discord.ui.ActionRow()
        fonte_real = carregar_fonte(username_real)
        row.add_item(discord.ui.Button(
            label=f"Abrir perfil no {nome_fonte(fonte_real)}",
            style=discord.ButtonStyle.link,
            url=url_perfil(username_real, fonte_real),
            emoji="🔗",
        ))
        container.add_item(row)
        view.add_item(container)

        await interaction.followup.send(view=view, file=arquivo_preview, ephemeral=True)
        print(f"[MAL Tracker] Avatar de '{username_real}' definido manualmente por {interaction.user} na guild {guild_id}.")

    # ──────────────────────────────────────────
    #  Comandos — filtros (admin)
    # ──────────────────────────────────────────

    @app_commands.command(
        name="mal_filtros",
        description="[Admin] Exibe os status atualmente ativos no monitoramento."
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_filtros(self, interaction: discord.Interaction):
        view = MalFiltrosView(interaction.guild_id, interaction.user.id)
        await interaction.response.send_message(view=view, ephemeral=True)


    @app_commands.command(
        name="mal_filtro_toggle",
        description="[Admin] Abre uma confirmação para alterar um filtro de status."
    )
    @app_commands.describe(tipo="Anime ou mangá", status="Status a alternar")
    @app_commands.choices(
        tipo=[
            app_commands.Choice(name="Anime", value="anime"),
            app_commands.Choice(name="Mangá", value="manga"),
        ],
        status=[
            app_commands.Choice(name="Assistindo / Lendo",     value="watching_reading"),
            app_commands.Choice(name="Completou",              value="completed"),
            app_commands.Choice(name="Em pausa",               value="on_hold"),
            app_commands.Choice(name="Dropou",                 value="dropped"),
            app_commands.Choice(name="Planeja assistir / ler", value="plan_to"),
        ]
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_filtro_toggle(self, interaction: discord.Interaction, tipo: str, status: str):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Este comando só pode ser usado dentro de um servidor.",
                ephemeral=True,
            )
            return

        mapa = {
            "watching_reading": {"anime": "watching",      "manga": "reading"},
            "completed":        {"anime": "completed",     "manga": "completed"},
            "on_hold":          {"anime": "on_hold",       "manga": "on_hold"},
            "dropped":          {"anime": "dropped",       "manga": "dropped"},
            "plan_to":          {"anime": "plan_to_watch", "manga": "plan_to_read"},
        }
        status_real = mapa[status][tipo]
        rotulos = ROTULOS_ANIME if tipo == "anime" else ROTULOS_MANGA
        label = rotulos.get(status_real, status_real)

        view = MalFiltroToggleConfirmView(
            interaction.guild_id,
            interaction.user.id,
            tipo,
            status_real,
            label,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    # ──────────────────────────────────────────
    #  Comandos — admin
    # ──────────────────────────────────────────

    @app_commands.command(
        name="mal_relatorio",
        description="[Admin] Abre o painel para gerar um relatório MAL manual."
    )
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_relatorio(self, interaction: discord.Interaction):
        if interaction.guild_id is None:
            await interaction.response.send_message(
                "Este comando só pode ser usado dentro de um servidor.",
                ephemeral=True,
            )
            return

        view = MalRelatorioConfirmView(
            self,
            interaction.guild_id,
            interaction.user.id,
        )
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(name="mal_status", description="[Admin] Mostra o status atual do monitoramento MAL.")
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_status(self, interaction: discord.Interaction):
        view = MalStatusView(self, interaction.guild_id, interaction.user.id)
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(
        name="mal_corrigir",
        description="[Admin] Remove do banco itens que o usuário apagou da lista (confere as últimas 100 atualizações)."
    )
    @app_commands.describe(username="Perfil monitorado nesta guild a ser corrigido")
    @app_commands.autocomplete(username=mal_sair_autocomplete)
    @app_commands.checks.has_permissions(administrator=True)
    async def mal_corrigir(self, interaction: discord.Interaction, username: str):
        guild_id = interaction.guild_id
        if guild_id is None:
            await interaction.response.send_message(
                "Este comando só pode ser usado dentro de um servidor.",
                ephemeral=True,
            )
            return

        usuarios = carregar_usuarios(guild_id)
        username_real = next((u for u in usuarios if u.lower() == username.lower()), None)
        if username_real is None:
            await interaction.response.send_message(
                f"⚠️ `{username}` não está na lista de monitorados desta guild. "
                f"Confira o nome com `/mal_lista`.",
                ephemeral=True,
            )
            return

        if username_real in self._sync_em_andamento:
            await interaction.response.send_message(
                f"⏳ **{username_real}** ainda está na sincronização inicial. "
                "Tente de novo quando ela terminar.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        fonte = carregar_fonte(username_real)
        removidos_por_tipo: dict[str, list[str]] = {}
        falhas: list[str] = []

        for tipo in ("anime", "manga"):
            itens = await self._buscar_lista(
                username_real, tipo, limite=LIMITE_CORRECAO, fonte=fonte
            )
            if itens is None:
                falhas.append(tipo)
                continue

            snapshots = carregar_snapshots(username_real, tipo)
            removidos = self._detectar_removidos(
                itens, snapshots, username_real, tipo, limite=LIMITE_CORRECAO
            )
            remover_itens(username_real, tipo, removidos)
            removidos_por_tipo[tipo] = removidos

        total = sum(len(v) for v in removidos_por_tipo.values())

        partes: list[str] = []
        for tipo, rotulo, caminho in (
            ("anime", "🎬 Anime", "anime"),
            ("manga", "📚 Mangá", "manga"),
        ):
            if tipo not in removidos_por_tipo:
                continue
            ids = removidos_por_tipo[tipo]
            if not ids:
                continue
            if fonte == FONTE_MAL:
                links = ", ".join(
                    f"[{i}](https://myanimelist.net/{caminho}/{i})" for i in ids[:20]
                )
            else:
                links = ", ".join(f"`{i}`" for i in ids[:20])
            if len(ids) > 20:
                links += f" e mais {len(ids) - 20}"
            partes.append(f"**{rotulo}:** {links}")

        if total:
            titulo = "# ✅ Banco corrigido"
            corpo = (
                f"Foram removidos **{total} item(ns)** de **{username_real}** "
                f"que não existem mais na lista do {nome_fonte(fonte)}.\n\n"
                + "\n".join(partes)
                + "\n\nO progresso mensal desses itens também foi apagado."
            )
            cor = 0x2E9D62
        else:
            titulo = "# ✅ Nada para corrigir"
            corpo = (
                f"Conferi as últimas **{LIMITE_CORRECAO}** atualizações de **{username_real}** "
                "e não encontrei itens removidos."
            )
            cor = 0x2E51A2

        if falhas:
            corpo += (
                "\n\n⚠️ Não consegui consultar: "
                + ", ".join("anime" if f == "anime" else "mangá" for f in falhas)
                + " (lista privada ou API indisponível). Nada foi alterado nessa parte."
            )
            if not total:
                cor = 0xD69E36

        view = discord.ui.LayoutView(timeout=60)
        container = discord.ui.Container(
            discord.ui.TextDisplay(titulo),
            discord.ui.TextDisplay(corpo),
            accent_color=cor,
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(
            f"-# Só itens atualizados recentemente (dentro das últimas {LIMITE_CORRECAO} atualizações) "
            "podem ser provados como removidos."
        ))
        view.add_item(container)
        await interaction.followup.send(view=view, ephemeral=True)
        print(
            f"[MAL Tracker] /mal_corrigir '{username_real}' por {interaction.user} "
            f"na guild {guild_id}: {total} item(ns) removido(s), falhas={falhas}."
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(MalTrackerCog(bot))