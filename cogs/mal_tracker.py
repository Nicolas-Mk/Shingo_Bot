import os
import json
import sqlite3
import asyncio
import traceback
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
BRASILIA     = timezone(timedelta(hours=-3))

# ── AniList ───────────────────────────────────
FONTE_MAL     = "mal"
FONTE_ANILIST = "anilist"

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
      }
    }
  }
}
"""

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

# ──────────────────────────────────────────────
#  Persistência — usuários
# ──────────────────────────────────────────────

def carregar_usuarios(guild_id: int) -> list[str]:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT username FROM mal_usuarios WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()
    return [r[0] for r in rows]


def carregar_todos_usuarios() -> list[str]:
    """Retorna lista deduplicada de todos os usernames monitorados em qualquer guild."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT DISTINCT username FROM mal_usuarios")
        rows = c.fetchall()
    return [r[0] for r in rows]


def salvar_usuario(
    guild_id: int,
    username: str,
    fonte: str = FONTE_MAL,
    discord_id: int | None = None,
):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT OR IGNORE INTO mal_usuarios (guild_id, username, fonte, discord) "
            "VALUES (?, ?, ?, ?)",
            (guild_id, username, fonte, discord_id)
        )
        conn.commit()

def fonte_cadastrada(username: str) -> str | None:
    """
    Retorna a fonte ('mal' ou 'anilist') com que o username foi cadastrado em
    qualquer guild (comparação case-insensitive), ou None se ainda não existe.
    """
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT fonte FROM mal_usuarios WHERE LOWER(username) = LOWER(?) LIMIT 1",
            (username,)
        )
        row = c.fetchone()
    return row[0] if row else None


def carregar_fonte(username: str) -> str:
    """Fonte do usuário; assume 'mal' se ele não estiver cadastrado."""
    return fonte_cadastrada(username) or FONTE_MAL


NOMES_FONTE = {FONTE_MAL: "MyAnimeList", FONTE_ANILIST: "AniList"}


def nome_fonte(fonte: str) -> str:
    """Nome de exibição da fonte ('MyAnimeList' / 'AniList')."""
    return NOMES_FONTE.get(fonte, "MyAnimeList")


def url_perfil(username: str, fonte: str) -> str:
    """Link do perfil público do usuário na plataforma correta."""
    if fonte == FONTE_ANILIST:
        return f"https://anilist.co/user/{username}"
    return f"https://myanimelist.net/profile/{username}"


def carregar_fontes(guild_id: int) -> dict[str, str]:
    """Retorna { username: fonte } dos usuários da guild (uma consulta só)."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT username, fonte FROM mal_usuarios WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()
    return {r[0]: r[1] for r in rows}


def remover_usuario(guild_id: int, username: str):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "DELETE FROM mal_usuarios WHERE guild_id = ? AND username = ?",
            (guild_id, username)
        )
        # Limpa snapshots apenas se o usuário não estiver em nenhuma outra guild
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM mal_usuarios WHERE username = ?", (username,))
        if c.fetchone()[0] == 0:
            conn.execute("DELETE FROM mal_snapshots WHERE username = ?", (username,))
            print(f"[MAL Tracker] Snapshots de '{username}' removidos (sem guilds restantes).")
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — avatares
# ──────────────────────────────────────────────

def carregar_avatar(username: str) -> bytes | None:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT icon FROM mal_avatares WHERE username = ?", (username,))
        row = c.fetchone()
    return row[0] if row else None


def salvar_avatar(username: str, icon_bytes: bytes):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT OR REPLACE INTO mal_avatares (username, icon, tamanho, atualizado_em) "
            "VALUES (?, ?, ?, ?)",
            (username, icon_bytes, len(icon_bytes), datetime.now(timezone.utc).isoformat())
        )
        conn.commit()


def bytes_para_file(img_bytes: bytes, username: str) -> discord.File:
    buffer = BytesIO(img_bytes)
    buffer.seek(0)
    return discord.File(buffer, filename=f"avatar_{username}.png")

# ──────────────────────────────────────────────
#  Persistência — capas de anime/mangá (cache local)
# ──────────────────────────────────────────────

def _garantir_tabela_capas(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mal_capas (
            item_id        TEXT NOT NULL,
            tipo           TEXT NOT NULL,
            imagem         BLOB NOT NULL,
            atualizado_em  TEXT NOT NULL,
            PRIMARY KEY (item_id, tipo)
        )
        """
    )


def carregar_capa(item_id: str, tipo: str) -> bytes | None:
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_capas(conn)
        c = conn.cursor()
        c.execute(
            "SELECT imagem FROM mal_capas WHERE item_id = ? AND tipo = ?",
            (item_id, tipo)
        )
        row = c.fetchone()
    return row[0] if row else None


def salvar_capa(item_id: str, tipo: str, imagem_bytes: bytes):
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_capas(conn)
        conn.execute(
            "INSERT OR REPLACE INTO mal_capas (item_id, tipo, imagem, atualizado_em) "
            "VALUES (?, ?, ?, ?)",
            (item_id, tipo, imagem_bytes, datetime.now(timezone.utc).isoformat())
        )
        conn.commit()

# ──────────────────────────────────────────────
#  Persistência — filtros
# ──────────────────────────────────────────────

def carregar_filtros(guild_id: int) -> dict[str, list[str]]:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT tipo, status FROM mal_filtros WHERE guild_id = ?", (guild_id,))
        rows = c.fetchall()

    if not rows:
        return {"anime": list(TODOS_STATUS_ANIME), "manga": list(TODOS_STATUS_MANGA)}

    resultado: dict[str, list[str]] = {"anime": [], "manga": []}
    for tipo, status in rows:
        if tipo in resultado:
            resultado[tipo].append(status)
    return resultado


def toggle_filtro(guild_id: int, tipo: str, status: str) -> bool:
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM mal_filtros WHERE guild_id = ?", (guild_id,))
        if c.fetchone()[0] == 0:
            for s in TODOS_STATUS_ANIME:
                conn.execute("INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, 'anime', ?)", (guild_id, s))
            for s in TODOS_STATUS_MANGA:
                conn.execute("INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, 'manga', ?)", (guild_id, s))
            conn.commit()

        c.execute(
            "SELECT 1 FROM mal_filtros WHERE guild_id = ? AND tipo = ? AND status = ?",
            (guild_id, tipo, status)
        )
        ativo = c.fetchone() is not None

        if ativo:
            conn.execute(
                "DELETE FROM mal_filtros WHERE guild_id = ? AND tipo = ? AND status = ?",
                (guild_id, tipo, status)
            )
            habilitado = False
        else:
            conn.execute(
                "INSERT OR IGNORE INTO mal_filtros (guild_id, tipo, status) VALUES (?, ?, ?)",
                (guild_id, tipo, status)
            )
            habilitado = True

        conn.commit()
    return habilitado


# ──────────────────────────────────────────────
#  Persistência — snapshots (por username, sem guild_id)
# ──────────────────────────────────────────────

def usuario_tem_snapshots(username: str) -> bool:
    """Verifica se o usuário já teve sua lista completa sincronizada."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT COUNT(*) FROM mal_snapshots WHERE username = ?",
            (username,)
        )
        return c.fetchone()[0] > 0


def carregar_snapshots(username: str, tipo: str) -> dict[str, tuple[str, str]]:
    """
    Retorna { item_id: (snapshot_json, updated_at) } para o usuário/tipo.
    Snapshots são compartilhados entre guilds — um usuário tem apenas uma cópia
    de sua lista, independente de quantos servidores ele está monitorado.
    """
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT item_id, snapshot, updated_at FROM mal_snapshots "
            "WHERE username = ? AND tipo = ?",
            (username, tipo)
        )
        rows = c.fetchall()
    return {row[0]: (row[1], row[2]) for row in rows}


def salvar_snapshots_em_lote(
    username: str,
    tipo: str,
    itens: list[tuple[str, str, str]]  # [(item_id, snapshot_json, updated_at), ...]
):
    """
    Upsert em lote. guild_id propositalmente ausente — snapshots são globais por username.

    Usa INSERT ... ON CONFLICT DO UPDATE (em vez de INSERT OR REPLACE) e
    deliberadamente NÃO inclui `is_favorite` no SET: REPLACE apagava e
    recriava a linha inteira, resetando is_favorite pra 0 toda vez que
    qualquer campo de progresso mudava. Com upsert seletivo, is_favorite
    fica intocado aqui — quem escreve nele é atualizar_favoritos_db.

    IMPORTANTE: assume que existe uma constraint UNIQUE/PRIMARY KEY em
    (username, tipo, item_id) em mal_snapshots.
    """
    if not itens:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            """
            INSERT INTO mal_snapshots (username, tipo, item_id, snapshot, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(username, tipo, item_id) DO UPDATE SET
                snapshot   = excluded.snapshot,
                updated_at = excluded.updated_at
            """,
            [(username, tipo, item_id, snap, upd) for item_id, snap, upd in itens]
        )
        conn.commit()


def remover_itens(username: str, tipo: str, item_ids: list[str]):
    """
    Remove itens que o usuário apagou da própria lista: apaga a linha em
    mal_snapshots E em mal_progresso_mensal (senão o progresso do item
    removido continuaria contando no /mal_mensal). Se o usuário recolocar o
    mesmo título depois, ele entra como item novo, do zero.
    """
    if not item_ids:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            "DELETE FROM mal_snapshots WHERE username = ? AND tipo = ? AND item_id = ?",
            [(username, tipo, item_id) for item_id in item_ids],
        )
        conn.executemany(
            "DELETE FROM mal_progresso_mensal WHERE username = ? AND tipo = ? AND item_id = ?",
            [(username, tipo, item_id) for item_id in item_ids],
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — progresso mensal (tabela própria)
# ──────────────────────────────────────────────
#
# Guardado separado de mal_snapshots (que representa só o estado ATUAL do
# item no MAL). Cada linha acumula o progresso feito num item DENTRO do mês
# corrente (mes_referencia); o acumulador reinicia sozinho assim que o item
# é tocado de novo num mês diferente do salvo — então progresso parcial
# (sem terminar o anime/mangá) também conta, não só conclusões.

def carregar_progresso_mensal(username: str, tipo: str) -> dict[str, dict]:
    """Retorna { item_id: {watched_at, mes_referencia, episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min} }."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT item_id, watched_at, mes_referencia, episodios_mes, "
            "capitulos_mes, volumes_mes, completou_mes, duracao_ep_min "
            "FROM mal_progresso_mensal WHERE username = ? AND tipo = ?",
            (username, tipo)
        )
        rows = c.fetchall()

    resultado: dict[str, dict] = {}
    for item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min in rows:
        resultado[item_id] = {
            "watched_at":     watched_at or "",
            "mes_referencia": mes_ref or "",
            "episodios_mes":  ep_mes or 0,
            "capitulos_mes":  cap_mes or 0,
            "volumes_mes":    vol_mes or 0,
            "completou_mes":  comp_mes or 0,
            "duracao_ep_min": dur_min or 0,
        }
    return resultado


# [(item_id, watched_at, mes_referencia, episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min), ...]
# duracao_ep_min: duração média do episódio em minutos (0 = desconhecida/não aplicável a mangá).
# Diferente dos outros campos, NÃO é um acumulador mensal — é um atributo do
# próprio anime, então é sempre sobrescrito com o valor mais recente conhecido
# (não reinicia quando o mês vira).
ProgressoUpsert = tuple[str, str, str, int, int, int, int, int]


def salvar_progresso_mensal_em_lote(username: str, tipo: str, itens: list[ProgressoUpsert]):
    if not itens:
        return
    with sqlite3.connect("usuarios.db") as conn:
        conn.executemany(
            """
            INSERT INTO mal_progresso_mensal
                (username, tipo, item_id, watched_at, mes_referencia,
                 episodios_mes, capitulos_mes, volumes_mes, completou_mes, duracao_ep_min)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(username, tipo, item_id) DO UPDATE SET
                watched_at     = excluded.watched_at,
                mes_referencia = excluded.mes_referencia,
                episodios_mes  = excluded.episodios_mes,
                capitulos_mes  = excluded.capitulos_mes,
                volumes_mes    = excluded.volumes_mes,
                completou_mes  = excluded.completou_mes,
                duracao_ep_min = excluded.duracao_ep_min
            """,
            [
                (username, tipo, item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min)
                for item_id, watched_at, mes_ref, ep_mes, cap_mes, vol_mes, comp_mes, dur_min in itens
            ]
        )
        conn.commit()


# ──────────────────────────────────────────────
#  Persistência — favoritos
# ──────────────────────────────────────────────
#
# A fonte de favoritos (Jikan) foi descontinuada, então hoje NADA chama
# estas funções. Elas ficam aqui, prontas, para quando uma nova fonte de
# dados for implementada: basta obter um set[str] de anime_ids e chamar
# atualizar_favoritos_db(username, ids).

def carregar_ultima_sync_favoritos(username: str) -> datetime | None:
    """Retorna o timestamp (UTC) da última sincronização de favoritos, ou None se nunca rodou."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            "SELECT favoritos_sync_em FROM mal_usuarios_meta WHERE username = ?",
            (username,)
        )
        row = c.fetchone()
    if not row or not row[0]:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except Exception:
        return None


def salvar_ultima_sync_favoritos(username: str, quando: datetime):
    with sqlite3.connect("usuarios.db") as conn:
        conn.execute(
            "INSERT INTO mal_usuarios_meta (username, favoritos_sync_em) VALUES (?, ?) "
            "ON CONFLICT(username) DO UPDATE SET favoritos_sync_em = excluded.favoritos_sync_em",
            (username, quando.isoformat())
        )
        conn.commit()


def _garantir_tabela_favoritos_lote(conn: sqlite3.Connection):
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS mal_favoritos_lote_meta (
            id             INTEGER PRIMARY KEY CHECK (id = 1),
            ultimo_lote_em TEXT NOT NULL
        )
        """
    )


def carregar_ultimo_lote_favoritos() -> datetime | None:
    """
    Timestamp (UTC) do início da última rodada de sincronização de favoritos
    (todos os usuários). Controle de lote único, diferente de
    carregar_ultima_sync_favoritos (por usuário, gravado só em caso de sucesso).
    """
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_favoritos_lote(conn)
        c = conn.cursor()
        c.execute("SELECT ultimo_lote_em FROM mal_favoritos_lote_meta WHERE id = 1")
        row = c.fetchone()
    if not row:
        return None
    try:
        return datetime.fromisoformat(row[0])
    except Exception:
        return None


def marcar_inicio_lote_favoritos(quando: datetime):
    with sqlite3.connect("usuarios.db") as conn:
        _garantir_tabela_favoritos_lote(conn)
        conn.execute(
            "INSERT INTO mal_favoritos_lote_meta (id, ultimo_lote_em) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET ultimo_lote_em = excluded.ultimo_lote_em",
            (quando.isoformat(),)
        )
        conn.commit()


def atualizar_favoritos_db(username: str, ids_favoritos: set[str]):
    """
    Atualiza is_favorite em mal_snapshots para o usuário:
      - 1 para os item_ids presentes em ids_favoritos
      - 0 para todos os outros animes do usuário
    """
    with sqlite3.connect("usuarios.db") as conn:
        if ids_favoritos:
            placeholders = ",".join("?" * len(ids_favoritos))
            conn.execute(
                f"UPDATE mal_snapshots SET is_favorite = 1 "
                f"WHERE username = ? AND tipo = 'anime' AND item_id IN ({placeholders})",
                (username, *ids_favoritos),
            )
            conn.execute(
                f"UPDATE mal_snapshots SET is_favorite = 0 "
                f"WHERE username = ? AND tipo = 'anime' AND item_id NOT IN ({placeholders})",
                (username, *ids_favoritos),
            )
        else:
            conn.execute(
                "UPDATE mal_snapshots SET is_favorite = 0 WHERE username = ? AND tipo = 'anime'",
                (username,),
            )
        conn.commit()


# ──────────────────────────────────────────────
#  Helper Discord — avatar
# ──────────────────────────────────────────────
#
# Compressão/recorte de avatares e capas vive em cogs/mal_visual.py
# (importado no topo deste arquivo).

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

    return {"node": node, "list_status": ls}


# ──────────────────────────────────────────────
#  Cog principal
# ──────────────────────────────────────────────


# ──────────────────────────────────────────────
#  Interfaces administrativas — Components V2
# ──────────────────────────────────────────────

class MalEntradaView(discord.ui.LayoutView):
    """Resposta visual V2 para o cadastro de um perfil do MyAnimeList."""

    def __init__(self, username: str, titulo: str, descricao: str, sucesso: bool, sincronizando: bool = False, fonte: str = FONTE_MAL, discord_id: int | None = None):
        super().__init__(timeout=180)
        link_perfil = url_perfil(username, fonte)
        nome_plataforma = nome_fonte(fonte)
        cor = 0x2E9D62 if sucesso else 0xD64545
        container = discord.ui.Container(
            discord.ui.TextDisplay(f"# {'✅' if sucesso else '⚠️'} {titulo}"),
            discord.ui.TextDisplay(descricao),
            accent_color=cor,
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"**Perfil ({nome_plataforma}):** [{username}]({link_perfil})"))
        if sucesso:
            if discord_id:
                container.add_item(discord.ui.TextDisplay(
                    f"**Dono da conta:** <@{discord_id}>"
                ))
            if sincronizando:
                container.add_item(discord.ui.TextDisplay(
                    "🔄 **Sincronização inicial em andamento**\n"
                    "A lista completa está sendo importada em segundo plano. "
                    "As notificações começam depois que essa sincronização terminar."
                ))
            else:
                container.add_item(discord.ui.TextDisplay(
                    "📡 Este perfil já possuía dados sincronizados e será incluído "
                    "nas próximas verificações do monitoramento."
                ))
            container.add_item(discord.ui.TextDisplay(
                "🖼️ Para personalizar a foto exibida nos cards, use `/mal_avatar`."
            ))
            linha = discord.ui.ActionRow()
            linha.add_item(discord.ui.Button(
                label=f"Abrir perfil no {nome_plataforma}",
                style=discord.ButtonStyle.link,
                url=link_perfil,
                emoji="🔗",
            ))
            container.add_item(linha)
        self.add_item(container)




class MalSairConfirmView(discord.ui.LayoutView):
    """Confirmação V2 para remover um perfil do monitoramento da guild."""

    def __init__(self, cog, guild_id: int, username: str, owner_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.guild_id = guild_id
        self.username = username
        self.owner_id = owner_id
        container = discord.ui.Container(
            discord.ui.TextDisplay("# ⚠️ Confirmar remoção"),
            discord.ui.TextDisplay(
                f"Você está prestes a remover **{username}** da lista de monitoramento deste servidor.\n"
                "Essa ação interrompe o acompanhamento nesta guild. Os dados compartilhados e snapshots "
                "só são removidos conforme as regras de persistência já existentes."
            ),
            accent_color=0xD69E36,
        )
        container.add_item(discord.ui.Separator())
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(label="Confirmar remoção", style=discord.ButtonStyle.danger, emoji="🗑️")
        cancelar = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary, emoji="↩️")
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem iniciou esta remoção pode confirmar ou cancelar.", ephemeral=True
            )
            return False
        return True

    async def _confirmar(self, interaction: discord.Interaction):
        # Revalida a associação antes de excluir: o perfil pode ter sido removido
        # por outro administrador enquanto esta confirmação estava aberta.
        usuarios_atuais = carregar_usuarios(self.guild_id)
        username_atual = next(
            (u for u in usuarios_atuais if u.lower() == self.username.lower()),
            None,
        )
        if username_atual is None:
            resultado = discord.ui.LayoutView(timeout=60)
            resultado.add_item(discord.ui.Container(
                discord.ui.TextDisplay("# ⚠️ Perfil não encontrado"),
                discord.ui.TextDisplay(
                    "Este perfil já não está cadastrado no monitoramento desta guild."
                ),
                accent_color=0xD69E36,
            ))
            await interaction.response.edit_message(view=resultado)
            return

        remover_usuario(self.guild_id, username_atual)
        resultado = discord.ui.LayoutView(timeout=60)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# ✅ Perfil removido"),
            discord.ui.TextDisplay(
                f"**{self.username}** não faz mais parte do monitoramento deste servidor."
            ),
            accent_color=0x2E9D62,
        )
        resultado.add_item(container)
        await interaction.response.edit_message(view=resultado)
        print(f"[MAL Tracker] '{self.username}' removido por {interaction.user} na guild {self.guild_id}.")

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Remoção cancelada"),
            discord.ui.TextDisplay(f"**{self.username}** continua na lista de monitoramento."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)


class MalFiltrosView(discord.ui.LayoutView):
    """Painel V2 para alternar filtros sem alterar o esquema do SQLite."""

    def __init__(self, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Este painel foi aberto por outro administrador. Use `/mal_filtros` para abrir o seu.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        filtros = carregar_filtros(self.guild_id)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 🎛️ Filtros de status — MAL Tracker"),
            discord.ui.TextDisplay(
                "Clique nos botões para ativar ou desativar os status que entram "
                "nos relatórios desta guild. Verde indica ativo; cinza indica inativo."
            ),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        configuracoes = (
            ("anime", "🎬 Anime", ROTULOS_ANIME),
            ("manga", "📚 Mangá", ROTULOS_MANGA),
        )

        for tipo, titulo, rotulos in configuracoes:
            container.add_item(discord.ui.TextDisplay(f"## {titulo}"))
            linha = discord.ui.ActionRow()

            for status, label in rotulos.items():
                ativo = status in filtros[tipo]
                botao = discord.ui.Button(
                    label=label,
                    style=discord.ButtonStyle.success if ativo else discord.ButtonStyle.secondary,
                    emoji="🟢" if ativo else "⚪",
                    custom_id=f"mal:filtro:{self.guild_id}:{tipo}:{status}",
                )

                async def alternar(
                    interaction: discord.Interaction,
                    tipo_atual=tipo,
                    status_atual=status,
                ):
                    toggle_filtro(self.guild_id, tipo_atual, status_atual)
                    await interaction.response.edit_message(
                        view=MalFiltrosView(self.guild_id, self.owner_id)
                    )

                botao.callback = alternar
                linha.add_item(botao)

            container.add_item(linha)
            container.add_item(discord.ui.Separator())

        container.add_item(
            discord.ui.TextDisplay(
                "-# As alterações são gravadas imediatamente no banco atual. "
                "O comando `/mal_filtro_toggle` continua disponível."
            )
        )
        self.add_item(container)



class MalListaView(discord.ui.LayoutView):
    """Lista pública e paginada dos usuários MAL monitorados nesta guild."""

    ITENS_POR_PAGINA = 10

    def __init__(self, guild_id: int, pagina: int = 0):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.pagina = max(0, pagina)
        self._montar()

    def _montar(self):
        usuarios = carregar_usuarios(self.guild_id)
        total = len(usuarios)
        total_paginas = max(1, (total + self.ITENS_POR_PAGINA - 1) // self.ITENS_POR_PAGINA)
        self.pagina = min(self.pagina, total_paginas - 1)

        inicio = self.pagina * self.ITENS_POR_PAGINA
        fim = inicio + self.ITENS_POR_PAGINA
        usuarios_pagina = usuarios[inicio:fim]
        fontes = carregar_fontes(self.guild_id)

        if usuarios_pagina:
            linhas = [
                f"**{indice}.** [{username}]({url_perfil(username, fontes.get(username, FONTE_MAL))})"
                f" · {nome_fonte(fontes.get(username, FONTE_MAL))}"
                for indice, username in enumerate(usuarios_pagina, start=inicio + 1)
            ]
            descricao = "\n".join(linhas)
        else:
            descricao = "Nenhum usuário está sendo monitorado nesta guild. Use `/mal_entrar` para adicionar um perfil."

        container = discord.ui.Container(
            discord.ui.TextDisplay("# 📋 Usuários monitorados"),
            discord.ui.TextDisplay(descricao),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        if total:
            rodape = (
                f"**{total}** usuário(s) monitorado(s) · "
                f"Página **{self.pagina + 1}/{total_paginas}**"
            )
        else:
            rodape = "Nenhum usuário cadastrado"

        container.add_item(discord.ui.TextDisplay(f"-# {rodape}"))

        controles = discord.ui.ActionRow()

        anterior = discord.ui.Button(
            label="Anterior",
            emoji="◀️",
            style=discord.ButtonStyle.secondary,
            disabled=(self.pagina == 0 or total == 0),
            custom_id=f"mal:lista:anterior:{self.guild_id}:{self.pagina}",
        )

        async def ir_anterior(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina - 1)
            )

        anterior.callback = ir_anterior
        controles.add_item(anterior)

        indicador = discord.ui.Button(
            label=f"{self.pagina + 1}/{total_paginas}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        controles.add_item(indicador)

        proximo = discord.ui.Button(
            label="Próxima",
            emoji="▶️",
            style=discord.ButtonStyle.secondary,
            disabled=(self.pagina >= total_paginas - 1 or total == 0),
            custom_id=f"mal:lista:proxima:{self.guild_id}:{self.pagina}",
        )

        async def ir_proxima(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina + 1)
            )

        proximo.callback = ir_proxima
        controles.add_item(proximo)

        atualizar = discord.ui.Button(
            label="Atualizar",
            emoji="🔄",
            style=discord.ButtonStyle.primary,
            custom_id=f"mal:lista:atualizar:{self.guild_id}:{self.pagina}",
        )

        async def atualizar_lista(interaction: discord.Interaction):
            # Reconsulta o banco para refletir entradas e remoções recentes.
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina)
            )

        atualizar.callback = atualizar_lista
        controles.add_item(atualizar)

        container.add_item(controles)
        self.add_item(container)


class MalStatusView(discord.ui.LayoutView):
    """Painel V2 de diagnóstico do monitoramento MAL."""

    def __init__(self, cog: "MalTrackerCog", guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Este painel foi aberto por outro administrador. Use `/mal_status` para abrir o seu.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        usuarios = carregar_usuarios(self.guild_id)
        total_anime = 0
        total_manga = 0
        linhas_usuarios = []
        fontes = carregar_fontes(self.guild_id)

        for username in usuarios:
            snaps_anime = carregar_snapshots(username, "anime")
            snaps_manga = carregar_snapshots(username, "manga")
            total_anime += len(snaps_anime)
            total_manga += len(snaps_manga)

            if username in self.cog._sync_em_andamento:
                situacao = "⏳ sincronizando lista completa"
            else:
                situacao = f"🎬 {len(snaps_anime)} animes · 📚 {len(snaps_manga)} mangás"
            plataforma = nome_fonte(fontes.get(username, FONTE_MAL))
            linhas_usuarios.append(f"• **{username}** ({plataforma}) — {situacao}")

        proxima = self.cog.monitorar_loop.next_iteration
        proxima_str = f"<t:{int(proxima.timestamp())}:R>" if proxima else "Não agendado"
        loop_status = "🟢 Em execução" if self.cog.monitorar_loop.is_running() else "🔴 Parado"

        canal_id = get_config(self.guild_id, "canal_mal")
        canal_str = f"<#{canal_id}>" if canal_id else "Não configurado"

        if linhas_usuarios:
            limite = 12
            usuarios_str = "\n".join(linhas_usuarios[:limite])
            if len(linhas_usuarios) > limite:
                usuarios_str += f"\n-# E mais {len(linhas_usuarios) - limite} usuário(s)."
        else:
            usuarios_str = "Nenhum usuário monitorado nesta guild."

        texto = (
            "# 📊 MAL Tracker — Status administrativo\n"
            f"**Monitoramento:** {loop_status}\n"
            f"**Próxima verificação:** {proxima_str}\n"
            f"**Canal de relatórios:** {canal_str}\n\n"
            "## Visão geral\n"
            f"**Usuários monitorados:** {len(usuarios)}\n"
            f"**Snapshots de anime:** {total_anime}\n"
            f"**Snapshots de mangá:** {total_manga}\n"
            f"**Sincronizações em andamento:** {len(self.cog._sync_em_andamento)}\n\n"
            "## Usuários desta guild\n"
            f"{usuarios_str}"
        )

        container = discord.ui.Container(
            discord.ui.TextDisplay(texto),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        linha = discord.ui.ActionRow()
        atualizar = discord.ui.Button(
            label="Atualizar painel",
            style=discord.ButtonStyle.primary,
            emoji="🔄",
            custom_id=f"mal:status:atualizar:{self.guild_id}",
        )

        async def atualizar_painel(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalStatusView(self.cog, self.guild_id, self.owner_id)
            )

        atualizar.callback = atualizar_painel
        linha.add_item(atualizar)
        container.add_item(linha)
        container.add_item(
            discord.ui.TextDisplay(
                "-# Os números de snapshots são lidos do banco existente; "
                "nenhuma tabela ou registro é criado por este painel."
            )
        )
        self.add_item(container)



class MalRelatorioConfirmView(discord.ui.LayoutView):
    """Confirmação V2 para executar manualmente a coleta e o envio do relatório."""

    def __init__(self, cog, guild_id: int, owner_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem abriu este painel pode confirmar ou cancelar o relatório.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 📊 Gerar relatório MAL"),
            discord.ui.TextDisplay(
                "Esta ação executará uma verificação manual dos perfis desta guild "
                "e enviará as atualizações encontradas no canal configurado."
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "**O que vai acontecer?**\n"
                "- Consultar as listas monitoradas desta guild.\n"
                "- Comparar os dados com os snapshots existentes.\n"
                "- Enviar os cards e imagens PNG pelo fluxo atual.\n\n"
                "A fiscalização automática não será alterada."
            ),
            accent_color=0x2E51A2,
        )
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(
            label="Executar relatório",
            style=discord.ButtonStyle.success,
            emoji="📨",
        )
        cancelar = discord.ui.Button(
            label="Cancelar",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def _confirmar(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        mudancas = await self.cog._coletar_mudancas(self.guild_id)
        if not mudancas:
            resultado = discord.ui.LayoutView(timeout=60)
            resultado.add_item(discord.ui.Container(
                discord.ui.TextDisplay("# ✅ Verificação concluída"),
                discord.ui.TextDisplay(
                    "Nenhuma atualização nova foi encontrada desde a última verificação."
                ),
                accent_color=0x2E9D62,
            ))
            await interaction.followup.send(view=resultado, ephemeral=True)
            return

        canal_id = get_config(self.guild_id, "canal_mal")
        canal = self.cog.bot.get_channel(canal_id) if canal_id else None
        if canal is None:
            resultado = discord.ui.LayoutView(timeout=60)
            resultado.add_item(discord.ui.Container(
                discord.ui.TextDisplay("# ⚠️ Canal não configurado"),
                discord.ui.TextDisplay(
                    "Não encontrei o canal de relatórios desta guild. "
                    "Configure-o usando `/config_canal` e tente novamente."
                ),
                accent_color=0xD69E36,
            ))
            await interaction.followup.send(view=resultado, ephemeral=True)
            return

        total = await self.cog._enviar_relatorio(canal, mudancas)
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ✅ Relatório enviado"),
            discord.ui.TextDisplay(
                f"Foram enviadas **{total} atualização(ões)** para "
                f"{canal.mention}."
            ),
            accent_color=0x2E9D62,
        ))
        await interaction.followup.send(view=resultado, ephemeral=True)

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Relatório cancelado"),
            discord.ui.TextDisplay("Nenhuma verificação manual foi iniciada."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)


class MalFiltroToggleConfirmView(discord.ui.LayoutView):
    """Confirma uma alteração individual de filtro, mantendo a função SQLite original."""

    def __init__(
        self,
        guild_id: int,
        owner_id: int,
        tipo: str,
        status_real: str,
        label: str,
    ):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.tipo = tipo
        self.status_real = status_real
        self.label = label
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem abriu este painel pode alterar este filtro.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        filtros = carregar_filtros(self.guild_id)
        ativo = self.status_real in filtros[self.tipo]
        estado = "ATIVO" if ativo else "INATIVO"
        acao = "desativar" if ativo else "ativar"
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 🎛️ Alterar filtro de monitoramento"),
            discord.ui.TextDisplay(
                f"**Categoria:** {'Anime' if self.tipo == 'anime' else 'Mangá'}\n"
                f"**Status:** {self.label}\n"
                f"**Estado atual:** {'🟢' if ativo else '⚪'} {estado}"
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"Confirme para **{acao}** este status nos relatórios desta guild. "
                "A alteração será salva imediatamente."
            ),
            accent_color=0x2E51A2,
        )
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(
            label=f"Confirmar {'desativação' if ativo else 'ativação'}",
            style=discord.ButtonStyle.success,
            emoji="✔️",
        )
        cancelar = discord.ui.Button(
            label="Cancelar",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def _confirmar(self, interaction: discord.Interaction):
        habilitado = toggle_filtro(self.guild_id, self.tipo, self.status_real)
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay(
                "# ✅ Filtro ativado" if habilitado else "# ⚪ Filtro desativado"
            ),
            discord.ui.TextDisplay(
                f"O status **{self.label}** de "
                f"**{'Anime' if self.tipo == 'anime' else 'Mangá'}** foi "
                f"{'habilitado' if habilitado else 'desabilitado'} nesta guild."
            ),
            accent_color=0x2E9D62 if habilitado else 0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)
        print(
            f"[MAL Tracker] Status '{self.status_real}' ({self.tipo}) "
            f"{'habilitado' if habilitado else 'desabilitado'} por "
            f"{interaction.user} na guild {self.guild_id}."
        )

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Alteração cancelada"),
            discord.ui.TextDisplay("O filtro permaneceu com a configuração anterior."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)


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
        # Cache de mudanças do ciclo atual: { username: {"anime": [...], "manga": [...]} }
        # Populado UMA VEZ por usuário antes de processar qualquer guild,
        # para que guilds múltiplas recebam exatamente o mesmo conjunto de mudanças.
        self._cache_mudancas_ciclo: dict[str, dict[str, list[dict]]] = {}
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
        campos = "list_status,main_picture,num_episodes,average_episode_duration" if tipo == "anime" else "list_status,main_picture,num_chapters,num_volumes"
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
        for tentativa in range(1, TENTATIVAS + 1):
            try:
                async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=45)) as resp:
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
                print(f"[MAL Tracker] Exceção ao buscar {tipo}list de '{username}': {e!r}")
                return None

        print(f"[MAL Tracker] ❌ {tipo}list de '{username}': todas as {TENTATIVAS} tentativas falharam.")
        return None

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
                async with session.post(
                    ANILIST_URL, json=payload, timeout=aiohttp.ClientTimeout(total=30)
                ) as resp:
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
        except asyncio.TimeoutError:
            print(f"[MAL Tracker] Timeout no AniList ({tipo}list de '{username}').")
            return None
        except Exception as e:
            print(f"[MAL Tracker] Exceção no AniList ({tipo}list de '{username}'): {e}")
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
            async with session.get(
                url, params={"fields": "title,main_picture"},
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status != 200:
                    print(f"[MAL Tracker] ⚠️  Info de {tipo}/{item_id} indisponível (HTTP {resp.status}).")
                    return generico, None
                dados = await resp.json()
                foto = dados.get("main_picture") or {}
                return dados.get("title") or generico, foto.get("medium") or foto.get("large")
        except Exception as e:
            print(f"[MAL Tracker] ⚠️  Não consegui buscar info de {tipo}/{item_id}: {e!r}")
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

    async def _sincronizar_lista_completa(self, username: str, tipo: str):
        """
        Percorre todas as páginas da lista do usuário e persiste snapshots.
        Pausa entre cada página para respeitar o rate limit da fonte
        (PAUSA_PAGINACAO no MAL, PAUSA_PAGINACAO_ANILIST no AniList).
        Não gera relatório — serve apenas para popular o banco.
        """
        fonte = carregar_fonte(username)
        pausa = PAUSA_PAGINACAO_ANILIST if fonte == FONTE_ANILIST else PAUSA_PAGINACAO

        print(f"[MAL Tracker] 🔄 Iniciando sync completo de '{username}' ({tipo}, {fonte})...")
        offset = 0
        total  = 0

        while True:
            pagina = await self._buscar_lista(username, tipo, limite=LIMITE_PAGINA, offset=offset, fonte=fonte)

            if pagina is None:
                print(f"[MAL Tracker] ⚠️  Sync de '{username}' ({tipo}) interrompido na página offset={offset}.")
                break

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

            # Baseline zerado na tabela de progresso mensal — o histórico de
            # antes de o bot existir não conta como progresso "do mês"; o
            # loop horário é quem vai preencher os acumuladores dali pra frente.
            # duracao_ep_min já entra preenchida (quando disponível) mesmo no
            # baseline — não é um acumulador, é só um atributo do anime.
            upserts_progresso = [
                (str(item["node"]["id"]), "", "", 0, 0, 0, 0, _duracao_min_do_node(item["node"]))
                for item in pagina
            ]
            salvar_progresso_mensal_em_lote(username, tipo, upserts_progresso)
            total  += len(pagina)
            offset += len(pagina)

            print(f"[MAL Tracker]    '{username}' ({tipo}): {total} itens sincronizados...")

            if len(pagina) < LIMITE_PAGINA:
                break  # Última página

            # Pausa antes da próxima página para não estourar o rate limit
            print(f"[MAL Tracker]    Aguardando {pausa:.0f}s antes da próxima página...")
            await asyncio.sleep(pausa)

        print(f"[MAL Tracker] ✅ Sync completo de '{username}' ({tipo}): {total} itens.")

    async def _sincronizar_usuario_completo(self, username: str):
        """
        Dispara a sincronização completa de anime + manga para um usuário.
        Idempotente: não faz nada se o usuário já tiver snapshots.
        Usa _sync_em_andamento para evitar execuções paralelas.
        """
        if username in self._sync_em_andamento:
            print(f"[MAL Tracker] Sync de '{username}' já em andamento, pulando.")
            return
        if usuario_tem_snapshots(username):
            print(f"[MAL Tracker] '{username}' já tem snapshots. Sync completo não necessário.")
            return

        self._sync_em_andamento.add(username)
        try:
            await self._sincronizar_lista_completa(username, "anime")
            await self._sincronizar_lista_completa(username, "manga")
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
            icon = recortar_e_comprimir_avatar(img_bytes, username)
            salvar_avatar(username, icon)
            return True
        except Exception as e:
            print(f"[MAL Tracker] ⚠️  Não consegui usar o avatar do Discord para '{username}': {e}")
            return False

    async def _baixar_bytes(self, session: aiohttp.ClientSession, url: str) -> bytes | None:
        try:
            async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                if resp.status != 200:
                    print(f"[MAL Tracker] ⚠️  Download falhou (HTTP {resp.status}) para {url}")
                    return None
                return await resp.read()
        except Exception as e:
            print(f"[MAL Tracker] ⚠️  Erro ao baixar {url}: {e}")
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
            comprimido = comprimir_capa(img_bytes)
        except Exception as e:
            print(f"[MAL Tracker] ❌ Erro ao comprimir capa {tipo}/{item_id}: {e}")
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

        NOTA (limitação conhecida e aceita): como isso reinicia por item, se
        um item específico for atualizado entre 00:00 e 12:00 do dia 1º (já
        no mês novo) ANTES do /mal_mensal gerar o relatório do mês anterior,
        o total daquele item pro mês anterior já terá sido perdido/zerado.
        Na prática costuma afetar no máximo 1-2 itens por usuário, só quando
        a pessoa mexe na lista bem na virada do mês.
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
                    agora_utc = datetime.now(timezone.utc)
                    dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                    diferenca_seg = (agora_utc - dt).total_seconds()
                except Exception as e:
                    print(f"[MAL Tracker] [{username}] ⚠️  Erro ao interpretar updated_at='{updated_at}' de '{titulo}' ({tipo}/{item_id}): {e}. Item NÃO reportado.")
                    continue
                if diferenca_seg <= 3600:
                    print(f"[MAL Tracker] [{username}] ➕ Novo item detectado: '{titulo}' ({tipo}/{item_id}) status={status_val} — adicionado ao relatório.")
                    novas.append(self._montar_entrada(titulo, item_id, status, updated_at, tipo, capa_url, total_unidades))
                else:
                    # Item novo, mas com updated_at fora da janela de 1h — provavelmente o loop
                    # atrasou (reinício do bot, hospedagem lenta, etc.) e a mudança real já
                    # tinha acontecido há mais tempo. Fica registrado no banco (upsert acima),
                    # mas não é reportado no chat. Logamos para não ficar um "sumiço" silencioso.
                    print(
                        f"[MAL Tracker] [{username}] ⏭️  '{titulo}' ({tipo}/{item_id}) é novo mas updated_at "
                        f"tem {diferenca_seg/60:.0f} min (> 60 min) — fora da janela do loop horário, NÃO reportado."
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
    ) -> tuple[dict[str, list[dict]], list[EventoEasterEgg]]:
        """
        Busca os itens recentes de um usuário, compara com os snapshots do banco
        e persiste as atualizações. Retorna (mudanças brutas, eventos_easter_egg):
          - mudanças brutas, sem filtro de guild, para que cada guild aplique
            seus próprios filtros depois;
          - eventos de easter egg (ver EasterEggManager, cogs/mal_easter_eggs.py)
            disparados neste ciclo — cada easter egg registrado decide por
            conta própria se aplica a anime, mangá ou ambos.

        Chamado UMA VEZ por usuário por ciclo — garante que todas as guilds
        recebem o mesmo conjunto de mudanças/eventos antes de qualquer snapshot
        ser atualizado.
        """
        if username in self._sync_em_andamento:
            print(f"[MAL Tracker] '{username}' em sync inicial, pulando loop horário.")
            return {}, []

        snaps_anime = carregar_snapshots(username, "anime")
        snaps_manga = carregar_snapshots(username, "manga")
        progresso_anime = carregar_progresso_mensal(username, "anime")
        progresso_manga = carregar_progresso_mensal(username, "manga")

        # Resolve a fonte uma única vez por usuário (evita 2 consultas ao banco).
        fonte = carregar_fonte(username)
        itens_anime = await self._buscar_lista(username, "anime", limite=LIMITE_LOOP, fonte=fonte)
        itens_manga = await self._buscar_lista(username, "manga", limite=LIMITE_LOOP, fonte=fonte)

        if itens_anime is None:
            print(f"[MAL Tracker] [{username}] ⚠️  Falha ao buscar animelist neste ciclo — nenhuma atualização de anime será detectada agora (ver erro acima).")
        if itens_manga is None:
            print(f"[MAL Tracker] [{username}] ⚠️  Falha ao buscar mangalist neste ciclo — nenhuma atualização de mangá será detectada agora (ver erro acima).")

        # Passa todos os status — queremos detectar tudo aqui; o filtro é aplicado
        # por guild depois em _filtrar_mudancas_para_guild.
        todos_status = TODOS_STATUS_ANIME + TODOS_STATUS_MANGA

        novas_anime, upserts_anime, upserts_progresso_anime, eventos_anime = self._processar_itens(
            itens_anime or [], snaps_anime, progresso_anime, "anime", todos_status, username=username
        )
        novas_manga, upserts_manga, upserts_progresso_manga, eventos_manga = self._processar_itens(
            itens_manga or [], snaps_manga, progresso_manga, "manga", todos_status, username=username
        )

        # Itens que o usuário apagou da lista (só quando a busca deu certo —
        # None = falha de API, nunca pode virar "tudo foi removido").
        # Cada item removido vira um card "Desfakelistou" no relatório.
        if itens_anime is not None:
            removidos_anime = self._detectar_removidos(itens_anime, snaps_anime, username, "anime")
            novas_anime.extend(await self._montar_entradas_removidos(removidos_anime, "anime"))
            remover_itens(username, "anime", removidos_anime)
        if itens_manga is not None:
            removidos_manga = self._detectar_removidos(itens_manga, snaps_manga, username, "manga")
            novas_manga.extend(await self._montar_entradas_removidos(removidos_manga, "manga"))
            remover_itens(username, "manga", removidos_manga)

        # Persiste snapshots e progresso mensal DEPOIS de processar — todas as
        # guilds já leram o estado anterior correto neste ponto (chamadas
        # sequenciais no loop).
        salvar_snapshots_em_lote(username, "anime", upserts_anime)
        salvar_snapshots_em_lote(username, "manga", upserts_manga)
        salvar_progresso_mensal_em_lote(username, "anime", upserts_progresso_anime)
        salvar_progresso_mensal_em_lote(username, "manga", upserts_progresso_manga)

        novas_anime.sort(key=lambda x: x["updated_at"])
        novas_manga.sort(key=lambda x: x["updated_at"])

        total = len(novas_anime) + len(novas_manga)
        if total:
            print(f"[MAL Tracker] '{username}': {len(novas_anime)} anime, {len(novas_manga)} mangá detectados.")

        eventos_easter_egg = eventos_anime + eventos_manga
        return {"anime": novas_anime, "manga": novas_manga}, eventos_easter_egg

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

        Trabalha em cópias: o cache de mudanças é compartilhado entre guilds, e a
        recompensa só vale para a guild em que a quest foi aceita. Também marca a quest como
        `exibida`, para ela não ser anunciada de novo à parte no fim do ciclo.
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
                    quest["exibida"] = True
                    item = {**item, "recompensa": quest["recompensa"],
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

    async def _coletar_mudancas(self, guild_id: int) -> dict[str, dict[str, list[dict]]]:
        """
        Aplica os filtros desta guild sobre o cache de mudanças do ciclo atual.
        A detecção já foi feita antes por _detectar_mudancas_usuario.
        """
        resultado: dict[str, dict[str, list[dict]]] = {}
        usuarios = carregar_usuarios(guild_id)
        filtros  = carregar_filtros(guild_id)

        if not usuarios:
            print(f"[MAL Tracker] Guild {guild_id}: nenhum usuário monitorado.")
            return resultado

        for usuario in usuarios:
            mudancas_brutas = self._cache_mudancas_ciclo.get(usuario)
            if not mudancas_brutas:
                continue
            total_bruto = len(mudancas_brutas.get("anime", [])) + len(mudancas_brutas.get("manga", []))
            filtrado = self._filtrar_mudancas_para_guild(mudancas_brutas, filtros, contexto=f"{usuario}@guild:{guild_id}")
            if filtrado:
                total_filtrado = len(filtrado.get("anime", [])) + len(filtrado.get("manga", []))
                if total_filtrado < total_bruto:
                    print(f"[MAL Tracker] [{usuario}@guild:{guild_id}] {total_bruto - total_filtrado} de {total_bruto} mudança(s) descartada(s) pelos filtros da guild.")
                resultado[usuario] = self._anexar_recompensas(filtrado, usuario, guild_id)
            elif total_bruto:
                print(f"[MAL Tracker] [{usuario}@guild:{guild_id}] todas as {total_bruto} mudança(s) foram descartadas pelos filtros da guild — nada será reportado.")

        return resultado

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
            if item["tipo"] == "anime":
                if item["status"] == "watching" or item.get("rewatching"):
                    ep = item.get("episodios", 0)
                    progresso = f"EP {ep} de {total}" if total > 0 else f"EP {ep}"
                    detalhes.append(f"Reassistindo · {progresso}" if item.get("rewatching") else progresso)
            else:
                if item["status"] == "reading" or item.get("rereading"):
                    cap = item.get("capitulos", 0)
                    progresso = f"Cap {cap} de {total}" if total > 0 else f"Cap {cap}"
                    detalhes.append(f"Relendo · {progresso}" if item.get("rereading") else progresso)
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

    async def _montar_item_visual(self, item: dict) -> dict:
        """Converte uma entrada de mudança em dados prontos para o card (com capa já baixada)."""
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
                    print(f"[MAL Tracker] ⚠️  Não consegui obter o selo da quest: {e}")

        return {
            "icone":     icone,
            "label":     label,
            "titulo":    item["titulo"],
            "meta":      self._formatar_meta(item),
            "timestamp": self._formatar_timestamp(item),
            "capa":      capa_bytes,
            "selo":      selo,
        }

    async def _gerar_arquivos_usuario(self, usuario: str, dados: dict[str, list[dict]]) -> list[tuple[discord.File, tuple[int, int, int]]]:
        """
        Gera as imagens (uma para cada lote de até ITENS_POR_IMAGEM atividades)
        para um único usuário, misturando anime e mangá em ordem cronológica.
        Se o usuário tiver mais de ITENS_POR_IMAGEM atualizações, gera múltiplas
        imagens — cada uma vira uma mensagem separada depois.

        Retorna pares (arquivo, cor) — a cor é usada para colorir a borda do
        embed que envolve a imagem (ver _enviar_relatorio).
        """
        combinados = []
        for item in dados.get("anime", []):
            combinados.append(item)
        for item in dados.get("manga", []):
            combinados.append(item)
        combinados.sort(key=lambda x: x.get("updated_at", ""))

        if not combinados:
            return []

        # Avatar só do cache (definido via /mal_avatar); None → placeholder no card.
        avatar_bytes = carregar_avatar(usuario)

        arquivos: list[tuple[discord.File, tuple[int, int, int]]] = []
        lotes = [combinados[i:i + ITENS_POR_IMAGEM] for i in range(0, len(combinados), ITENS_POR_IMAGEM)]

        for indice, lote in enumerate(lotes, start=1):
            itens_visuais = [await self._montar_item_visual(item) for item in lote]

            tem_manga = any(i["tipo"] == "manga" for i in lote)
            tem_anime = any(i["tipo"] == "anime" for i in lote)
            plataforma = nome_fonte(carregar_fonte(usuario))
            if tem_anime and tem_manga:
                cor = COR_ANIME
                subtitulo = f"{plataforma} · Anime & Mangá"
            elif tem_manga:
                cor = COR_MANGA
                subtitulo = f"{plataforma} · Mangá"
            else:
                cor = COR_ANIME
                subtitulo = f"{plataforma} · Anime"

            if len(lotes) > 1:
                subtitulo += f" ({indice}/{len(lotes)})"

            png_bytes = gerar_imagem_lote(usuario, avatar_bytes, itens_visuais, cor, subtitulo)
            buffer = BytesIO(png_bytes)
            buffer.seek(0)
            sufixo = f"_{indice}" if len(lotes) > 1 else ""
            arquivos.append((discord.File(buffer, filename=f"mal_{usuario}{sufixo}.png"), cor))

        return arquivos

    async def _enviar_relatorio(self, canal: discord.TextChannel, mudancas: dict) -> int:
        """
        Envia o relatório: um card de cabeçalho (no mesmo estilo visual dos cards
        de atualização) seguido de uma mensagem por lote de até ITENS_POR_IMAGEM
        atualizações de cada usuário, como anexo de imagem direto (sem embed).
        """
        if not mudancas:
            return 0

        agora = datetime.now(BRASILIA).strftime("%d/%m/%Y %H:%M")
        total_itens = sum(len(v["anime"]) + len(v["manga"]) for v in mudancas.values())

        cabecalho_png = gerar_imagem_cabecalho(total_itens, len(mudancas), agora)
        buffer = BytesIO(cabecalho_png)
        buffer.seek(0)
        await canal.send(file=discord.File(buffer, filename="mal_cabecalho.png"))

        for usuario, dados in mudancas.items():
            try:
                arquivos = await self._gerar_arquivos_usuario(usuario, dados)
            except Exception as e:
                print(f"[MAL Tracker] ❌ Erro ao gerar imagens de '{usuario}': {e}")
                traceback.print_exc()
                continue

            for arquivo, _cor in arquivos:
                try:
                    await canal.send(file=arquivo)
                except Exception as e:
                    print(f"[MAL Tracker] ❌ Erro ao enviar imagem '{arquivo.filename}' de '{usuario}' no canal #{canal}: {e}")
                    traceback.print_exc()
                await asyncio.sleep(0.3)

        return total_itens

    # ──────────────────────────────────────────
    #  Loop principal
    # ──────────────────────────────────────────

    @tasks.loop(hours=1)
    async def monitorar_loop(self):
        await self.bot.wait_until_ready()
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
        todos_usuarios = carregar_todos_usuarios()
        self._cache_mudancas_ciclo = {}
        self._cache_eventos_easter_eggs = {}
        for username in todos_usuarios:
            try:
                mudancas, eventos = await self._detectar_mudancas_usuario(username)
                self._cache_mudancas_ciclo[username] = mudancas
                self._cache_eventos_easter_eggs[username] = eventos
            except Exception as e:
                print(f"[MAL Tracker] ❌ Erro ao detectar mudanças de '{username}' — usuário pulado neste ciclo: {e}")
                traceback.print_exc()
                self._cache_mudancas_ciclo[username] = {}
                self._cache_eventos_easter_eggs[username] = []

            await asyncio.sleep(0.3)  # pausa de cortesia pro rate limit da API do MAL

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
                print(f"[MAL Tracker] ❌ Erro ao conferir {nome_cog} antes do relatório: {e}")
                traceback.print_exc()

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

                mudancas = await self._coletar_mudancas(guild.id)
                if mudancas:
                    await self._enviar_relatorio(canal, mudancas)
                    total_anime = sum(len(v["anime"]) for v in mudancas.values())
                    total_manga = sum(len(v["manga"]) for v in mudancas.values())
                    print(f"[MAL Tracker] ✅ {guild.name}: {total_anime} anime, {total_manga} mangá — {len(mudancas)} usuário(s).")
                else:
                    print(f"[MAL Tracker] Guild '{guild.name}': nenhuma atualização.")

                # Easter eggs (ver cogs/mal_easter_eggs.py) — disparam
                # independente dos filtros de status da guild, em todo
                # servidor onde o usuário estiver monitorado.
                for usuario in carregar_usuarios(guild.id):
                    for evento in self._cache_eventos_easter_eggs.get(usuario, []):
                        await self._easter_eggs.enviar(canal, evento)
            except Exception as e:
                print(f"[MAL Tracker] ❌ Erro ao processar guild '{guild.name}': {e}")
                traceback.print_exc()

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
                    print(f"[MAL Tracker] ❌ Erro ao anunciar recompensas sem card ({nome_cog}): {e}")
                    traceback.print_exc()

        # Fim do ciclo: snapshots atualizados e relatório já postado. Avisa os outros cogs
        # (QuestCog, RaidCog, MangaQuestCog e MangaRaidCog conferem agora, para a recompensa
        # sair junto com o card de atualização em vez de esperar o relógio próprio deles).
        self.bot.dispatch("mal_ciclo_concluido")

    @monitorar_loop.error
    async def monitorar_loop_error(self, error: Exception):
        """
        Rede de segurança final: se qualquer exceção ainda assim escapar de todos
        os try/except acima e chegar aqui, o discord.py PARA o tasks.loop
        silenciosamente (sem reagendar sozinho). Logamos bem alto pra isso nunca
        passar despercebido, e reiniciamos o loop manualmente pra não deixar o
        monitoramento morto até o próximo restart do bot.
        """
        print(f"[MAL Tracker] 🚨 ERRO FATAL no monitorar_loop — o loop seria interrompido: {error}")
        traceback.print_exc()
        if not self.monitorar_loop.is_running():
            print("[MAL Tracker] 🔁 Reiniciando monitorar_loop automaticamente após o erro fatal.")
            self.monitorar_loop.restart()

    @monitorar_loop.before_loop
    async def antes_do_loop(self):
        await self.bot.wait_until_ready()
        print("[MAL Tracker] Boot — verificando usuários sem sync completo...")
        todos = carregar_todos_usuarios()
        # Dispara sync completo em background para quem ainda não tem snapshots.
        # Cada sync pode levar horas (rate limiting), então roda como task separada.
        for username in todos:
            if not usuario_tem_snapshots(username):
                asyncio.create_task(self._sincronizar_usuario_completo(username))
            else:
                print(f"[MAL Tracker] '{username}' já sincronizado.")
        print("[MAL Tracker] Primeiro relatório em 1 hora.")

    # ──────────────────────────────────────────
    #  Comandos — cadastro
    # ──────────────────────────────────────────

    @app_commands.command(name="mal_entrar", description="Adiciona seu usuário do MAL ou do AniList ao monitoramento.")
    @app_commands.describe(
        username="Nome de usuário no MAL/AniList",
        fonte="Onde sua lista está hospedada (padrão: MyAnimeList)",
        usuario="Dono da conta no Discord (padrão: você)",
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

        salvar_usuario(guild_id, username, fonte, discord_id)
        await self._avatar_padrao_do_discord(username, dono)

        # Se for a primeira vez deste username em qualquer guild, dispara sync completo.
        sincronizando = not usuario_tem_snapshots(username)
        if sincronizando:
            asyncio.create_task(self._sincronizar_usuario_completo(username))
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
            icon_comprimido = recortar_e_comprimir_avatar(img_bytes, username_real)
        except Exception as e:
            print(f"[MAL Tracker] ❌ Erro ao processar imagem enviada para '{username_real}': {e}")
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