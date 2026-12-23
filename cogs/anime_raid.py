"""
Raid mensal por votação (pool): durante o ciclo do mês os usuários sugerem animes para a pool
(`/raid_anime_adicionar`, custa POOL_CUSTO_ADICIONAR flingers) e o bot adiciona POOL_BOT_ITENS animes
sorteados pelos critérios RAID_* (os mesmos de antes). Todo dia às POOL_HORA_MSG o bot posta no canal
do MAL Tracker a pool atual, com um menu para votar. O 1º voto de cada usuário no ciclo é grátis;
o 2º custa VOTO_CUSTO_2, o 3º VOTO_CUSTO_3 e cada voto seguinte custa VOTO_MULT vezes o anterior
(0, 1.000, 5.000, 25.000, 125.000...). Os votos podem ir todos no mesmo anime.

CICLO: começa no dia RAID_DIA_INICIO às RAID_HORA_INICIO (fuso RAID_TZ) e termina no mesmo
momento do mês seguinte. Quando o ciclo acaba, o anime mais votado (empate = sorteio) vira a raid
do mês: o card sai como sempre (inscrições por RAID_DIAS_INSCRICAO dias, prazo individual para
concluir) e uma nova pool abre, com novos sorteios do bot. A mensagem da pool antiga vira o
resultado final.

Tabelas próprias: anime_raid_pool, anime_raid_pool_itens, anime_raid_pool_votos (criadas pela
migration V015_raid_pool) e as já existentes anime_raids / anime_raid_participantes. A raid não ocupa vaga de MAX_QUESTS_ATIVAS nem mexe no cooldown.

Conclusão da raid: o fluxo é o mesmo das quests. O MAL Tracker chama `conferir_raids` antes de
montar os cards e junta a recompensa ao card de "Completou" (emoji de aplicativo "raid"; se não
existir no portal, usa o "quest"). Só o que não ganhar card de atualização é anunciado à parte por
`anunciar_pagas`, com o card de conclusão de cogs/utils/conclusao_utils.py.
"""
import asyncio
import random
import sqlite3
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    ANILIST_URL,
    ARQ_CAPA,
    CHAVE_CANAL_MAL,
    DB_PATH,
    INTERVALO_FALLBACK_MIN,
    POR_PAGINA,
    REGISTRO_COL_GUILD,
    REGISTRO_COL_USERNAME,
    REGISTRO_TABELA,
    STATUS_IGNORADOS,
    TABLE,
    AnimeUtils,
    _agora,
    _anexos,
    _banner_existe,
    _calcular_oferta,
    _canal_mal,
    _container_quest,
    _dados_card,
    _dados_card_lite,
    _fmt_data,
    _fmt_flingers,
    _ids_vistos,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _status_do_snapshot,
    _usuario_registrado,
    _view_estatica,
)
from cogs.utils.conclusao_utils import CardsConclusao, texto_abandono

# ----------------------------- CONFIGURAÇÃO -----------------------------
COR_RAID = 0xE74C3C
COR_RAID_ENCERRADA = 0x95A5A6
BANNER_RAID = "raid_guilda.png"  # fica em assets/ (ver ASSETS_DIR em anime_utils)
RAID_TZ = "America/Sao_Paulo"
RAID_DIA_INICIO = 1             # dia do mês em que o ciclo vira (use de 1 a 28)
RAID_HORA_INICIO = 12           # hora (0-23, no fuso RAID_TZ) em que o ciclo vira nesse dia
RAID_DIAS_INSCRICAO = 2         # inscrições da raid abertas por esses dias a partir da virada do ciclo
RAID_INSCRICAO_MIN_HORAS = 24   # se o bot atrasar, as inscrições duram pelo menos isso a partir de agora
RAID_RETRY_MIN = 30             # se algo falhar (AniList, canal...), tenta de novo em tantos minutos
INTERVALO_RAID_MIN = 5          # de quanto em quanto tempo o loop confere pool/raid
RAID_FORMATO = "TV"
RAID_EP_MIN, RAID_EP_MAX = 10, 40
RAID_NOTA_MIN = 70              # nota do AniList ESTRITAMENTE acima disso (só sorteio do bot)
RAID_POPULARIDADE_MIN = 1000   # nº de usuários com o anime na lista do AniList (só sorteio do bot)
RAID_POPULARIDADE_MAX = 50000    # teto de popularidade (None = sem teto) (só sorteio do bot)
RAID_MAX_FRACAO_VISTOS = 0.5    # sorteio do bot: só entra se menos de 50% do servidor já viu
RAID_MIN_ENTRIES = 400            # só quem tem pelo menos isso de anime (fora do plan to watch) conta como referência
                                # em "o servidor já viu/leu"; contas com poucas entries ficam de fora da conta
RAID_ANO_MIN = 1990             # ano de estreia mínimo, inclusive (None = sem limite) (só sorteio do bot)
RAID_ANO_MAX = 2000             # ano de estreia máximo, inclusive (None = sem limite) (só sorteio do bot)
RAID_MAX_PAGINAS = 6            # páginas de 50 candidatos baixadas do AniList
RAID_MULT = 1.5                 # multiplicador da recompensa (1.0 = igual às quests)
CHAVE_MODULO_RAID = "modulo_raid_ativo"   # mesmo esquema do módulo de pedidos
CUSTOM_ID_BOTAO = "anime_raid:participar"

# ---- Pool / votação ----
POOL_CUSTO_ADICIONAR = 3000     # flingers para sugerir um anime
POOL_BOT_ITENS = 2              # quantos animes o bot sorteia para cada pool
POOL_MAX_ITENS = 25             # máximo de animes na pool (limite do menu do Discord)
POOL_MAX_POR_USUARIO = None     # máx. de animes que cada usuário pode sugerir por ciclo (None = sem limite)
POOL_HORA_MSG = 12              # hora (0-23, no fuso RAID_TZ) da mensagem diária com a pool
POOL_EP_MIN, POOL_EP_MAX = RAID_EP_MIN, RAID_EP_MAX   # faixa de episódios aceita nas sugestões dos usuários
POOL_PERMITIR_SEQUENCIAS = False  # False = sugestão com prequel/série principal é recusada
VOTO_CUSTO_2 = 1000             # custo do 2º voto do usuário no ciclo (o 1º é grátis)
VOTO_CUSTO_3 = 5000             # custo do 3º voto
VOTO_MULT = 5                   # do 4º voto em diante: custo anterior x isto
CUSTOM_ID_SELECT = "anime_raid_pool:votar"
CUSTOM_ID_MEUS_VOTOS = "anime_raid_pool:meus_votos"

QUERY_ANIME_POR_MAL = """
query ($idMal: Int) {
  Media(idMal: $idMal, type: ANIME) {
    id
    idMal
    title { romaji english }
    format
    status
    episodes
    duration
    averageScore
    popularity
    isAdult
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
"""

QUERY_BUSCA = """
query ($busca: String, $formato: MediaFormat) {
  Page(page: 1, perPage: 25) {
    media(search: $busca, type: ANIME, format: $formato, isAdult: false, sort: SEARCH_MATCH) {
      idMal
      title { romaji english }
      status
      episodes
      startDate { year }
    }
  }
}
"""


# ------------------------------- BANCO ---------------------------------
# anime_raid_pool: aberta -> encerrada (fim_em = fim da votação). UNIQUE (guild_id, mes).
# anime_raid_pool_itens: animes da pool (origem 'usuario' | 'bot'). anime_raid_pool_votos: 1 linha por voto.
# anime_raids: aberta -> encerrada. anime_raids.expira_em = fim das INSCRIÇÕES da raid.
# anime_raid_participantes: aceita -> completa | vencida | abandonada (prazo individual).

def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


# ---- Ciclo ----
def _chave_ciclo(agora: datetime | None = None) -> str:
    """
    Chave 'AAAA-MM' do ciclo em andamento. O ciclo do mês M vai de RAID_DIA_INICIO/M às
    RAID_HORA_INICIO até o mesmo momento de M+1; antes disso ainda vale o ciclo anterior.
    """
    agora = agora or datetime.now(ZoneInfo(RAID_TZ))
    ref = agora - timedelta(days=RAID_DIA_INICIO - 1, hours=RAID_HORA_INICIO)
    return ref.strftime("%Y-%m")


def _limites_ciclo(chave: str) -> tuple[datetime, datetime]:
    """(início, fim) do ciclo 'AAAA-MM', no fuso da raid."""
    tz = ZoneInfo(RAID_TZ)
    ano, mes = (int(x) for x in chave.split("-"))
    prox_ano, prox_mes = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    inicio = datetime(ano, mes, RAID_DIA_INICIO, RAID_HORA_INICIO, tzinfo=tz)
    fim = datetime(prox_ano, prox_mes, RAID_DIA_INICIO, RAID_HORA_INICIO, tzinfo=tz)
    return inicio, fim


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _fim_ciclo_iso(chave: str) -> str:
    return _iso_utc(_limites_ciclo(chave)[1])


def _fim_inscricoes_iso() -> str:
    """Fim das inscrições da raid publicada na virada do ciclo (nunca menos de RAID_INSCRICAO_MIN_HORAS)."""
    inicio, _ = _limites_ciclo(_chave_ciclo())
    agora = datetime.now(ZoneInfo(RAID_TZ))
    fim = max(inicio + timedelta(days=RAID_DIAS_INSCRICAO),
              agora + timedelta(hours=RAID_INSCRICAO_MIN_HORAS))
    return _iso_utc(fim)


def _fim_inscricoes_manual_iso() -> str:
    """Raid publicada na mão (comando admin): janela contada a partir de agora."""
    return (datetime.now(timezone.utc) + timedelta(days=RAID_DIAS_INSCRICAO)).isoformat(timespec="seconds")


# ---- Custos ----
def _custo_voto(n: int) -> int:
    """Custo do n-ésimo voto do usuário no ciclo (n começa em 1): 0, 1.000, 5.000, 25.000, 125.000..."""
    if n <= 1:
        return 0
    if n == 2:
        return VOTO_CUSTO_2
    return VOTO_CUSTO_3 * VOTO_MULT ** (n - 3)


def _txt_precos() -> str:
    return (f"1º voto grátis • 2º: {_fmt_flingers(VOTO_CUSTO_2)} • 3º: {_fmt_flingers(VOTO_CUSTO_3)} • "
            f"depois ×{VOTO_MULT} a cada voto • sugerir anime: /raid_anime_adicionar "
            f"({_fmt_flingers(POOL_CUSTO_ADICIONAR)} flingers)")


# ---- Referência do servidor (sorteio do bot) ----
def _contagem_vistos(guild_id: int) -> tuple[Counter, int, int]:
    """
    (quantos usuários do servidor já viram cada mal_id, total de usuários que contam, usuários ignorados).
    Tudo menos plan to watch conta como visto. Só entram na conta os usuários com pelo menos
    RAID_MIN_ENTRIES entries assim: quem tem pouca coisa na lista não é referência, porque a maioria
    dos títulos ele não vai ter visto de qualquer jeito. Quem tem lista mas ficou abaixo do mínimo
    vai para o 3º valor (ignorados); quem nunca sincronizou a lista não entra em nenhum dos dois.
    Bloqueante: use asyncio.to_thread.
    """
    contagem: Counter = Counter()
    total = 0
    ignorados = 0
    with sqlite3.connect(DB_PATH) as conn:
        if REGISTRO_TABELA:
            usernames = [r[0] for r in conn.execute(
                f"SELECT DISTINCT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
                f"WHERE {REGISTRO_COL_GUILD} = ?", (guild_id,)
            ).fetchall()]
        else:
            usernames = [r[0] for r in conn.execute(
                f"SELECT DISTINCT username FROM {TABLE} WHERE tipo = 'anime'"
            ).fetchall()]

        for username in usernames:
            rows = conn.execute(
                f"SELECT item_id, snapshot FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = 'anime'", (username,)
            ).fetchall()
            if not rows:
                continue  # lista nunca sincronizada: não entra na conta
            consumidos = []
            for item_id, snapshot in rows:
                if _status_do_snapshot(snapshot) in STATUS_IGNORADOS:
                    continue
                try:
                    consumidos.append(int(item_id))
                except (TypeError, ValueError):
                    continue
            if len(consumidos) < RAID_MIN_ENTRIES:
                ignorados += 1
                continue  # poucas entries: não serve de referência
            total += 1
            contagem.update(consumidos)
    conn.close()
    return contagem, total, ignorados


def _mal_ids_raids(guild_id: int) -> list[int]:
    """mal_ids de raids anteriores do servidor (não repetir)."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM anime_raids WHERE guild_id = ?", (guild_id,)
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


# ---- Pool ----
def _guildas_ativas() -> list[tuple[int, int]]:
    """(guild_id, canal_id) com canal_mal configurado e módulo da raid ativo."""
    ativas = []
    with closing(_db()) as conn:
        canais = conn.execute(
            "SELECT guild_id, CAST(valor AS INTEGER) FROM guild_config WHERE chave = ?",
            (CHAVE_CANAL_MAL,),
        ).fetchall()
        for guild_id, canal_id in canais:
            if not canal_id:
                continue
            modulo = conn.execute(
                "SELECT valor FROM guild_config WHERE guild_id = ? AND chave = ?",
                (guild_id, CHAVE_MODULO_RAID),
            ).fetchone()
            if modulo is not None and int(modulo[0]) == 0:
                continue
            ativas.append((guild_id, canal_id))
    return ativas


def _guildas_com_pool(mes: str) -> set[int]:
    """Servidores que já têm pool (de qualquer status) neste ciclo."""
    with closing(_db()) as conn:
        rows = conn.execute("SELECT guild_id FROM anime_raid_pool WHERE mes = ?", (mes,)).fetchall()
    return {r[0] for r in rows}


def _criar_pool_db(guild_id: int, canal_id: int, mes: str, fim_em: str,
                   itens: list[dict]) -> int | None:
    """Cria a pool do ciclo com os itens do bot. None se o servidor já tinha pool neste ciclo."""
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM anime_raid_pool WHERE guild_id = ? AND mes = ?",
                        (guild_id, mes)).fetchone():
            return None
        agora = _agora()
        cur = conn.execute(
            "INSERT INTO anime_raid_pool (guild_id, canal_id, mes, status, criada_em, fim_em) "
            "VALUES (?, ?, ?, 'aberta', ?, ?)", (guild_id, canal_id, mes, agora, fim_em),
        )
        pool_id = cur.lastrowid
        for it in itens:
            conn.execute(
                "INSERT OR IGNORE INTO anime_raid_pool_itens "
                "(pool_id, mal_id, titulo, formato, episodios, nota, popularidade, origem, "
                " adicionado_por, adicionado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (pool_id, it["mal_id"], it["titulo"], it["formato"], it["episodios"], it["nota"],
                 it["popularidade"], it["origem"], it["adicionado_por"], agora),
            )
        conn.commit()
        return pool_id
    finally:
        conn.close()


def _pool_aberta(guild_id: int) -> dict | None:
    """Pool com votação em andamento (status aberta e dentro do prazo) do servidor, ou None."""
    with closing(_db()) as conn:
        row = conn.execute(
            "SELECT * FROM anime_raid_pool WHERE guild_id = ? AND status = 'aberta' AND fim_em > ? "
            "ORDER BY id DESC LIMIT 1", (guild_id, _agora()),
        ).fetchone()
    return dict(row) if row else None


def _pools_vencidas() -> list[dict]:
    """Pools ainda 'aberta' cujo ciclo acabou: precisam ser apuradas."""
    with closing(_db()) as conn:
        rows = conn.execute(
            "SELECT * FROM anime_raid_pool WHERE status = 'aberta' AND fim_em <= ?", (_agora(),)
        ).fetchall()
    return [dict(r) for r in rows]


def _pools_para_postar(hoje: str) -> list[dict]:
    """Pools abertas que ainda não tiveram a mensagem de `hoje` (AAAA-MM-DD, fuso da raid)."""
    with closing(_db()) as conn:
        rows = conn.execute(
            "SELECT * FROM anime_raid_pool WHERE status = 'aberta' AND fim_em > ? "
            "AND (ultima_msg_dia IS NULL OR ultima_msg_dia != ?)", (_agora(), hoje),
        ).fetchall()
    return [dict(r) for r in rows]


def _itens_pool(pool_id: int) -> list[dict]:
    """Itens da pool com a contagem de votos de cada um."""
    with closing(_db()) as conn:
        rows = conn.execute(
            "SELECT i.id, i.mal_id, i.titulo, i.formato, i.episodios, i.nota, i.popularidade, "
            "i.origem, i.adicionado_por, COUNT(v.id) AS votos "
            "FROM anime_raid_pool_itens i LEFT JOIN anime_raid_pool_votos v ON v.item_id = i.id "
            "WHERE i.pool_id = ? GROUP BY i.id ORDER BY i.id", (pool_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def _registrar_msg_pool(pool_id: int, msg_id: int, dia: str) -> int | None:
    """Guarda a mensagem do dia e devolve o id da anterior (para apagar), se houver."""
    conn = _db()
    try:
        row = conn.execute("SELECT ultima_msg_id FROM anime_raid_pool WHERE id = ?",
                           (pool_id,)).fetchone()
        conn.execute("UPDATE anime_raid_pool SET ultima_msg_id = ?, ultima_msg_dia = ? WHERE id = ?",
                     (msg_id, dia, pool_id))
        conn.commit()
        return row["ultima_msg_id"] if row else None
    finally:
        conn.close()


def _marcar_pool_encerrada(pool_id: int):
    with closing(_db()) as conn:
        conn.execute("UPDATE anime_raid_pool SET status = 'encerrada' WHERE id = ?", (pool_id,))
        conn.commit()


def _forcar_fim_pool(guild_id: int) -> dict | None:
    """Admin: encerra a votação da pool aberta agora (fim_em = agora). Devolve a pool ou None."""
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT * FROM anime_raid_pool WHERE guild_id = ? AND status = 'aberta' "
            "ORDER BY id DESC LIMIT 1", (guild_id,),
        ).fetchone()
        if not row:
            return None
        conn.execute("UPDATE anime_raid_pool SET fim_em = ? WHERE id = ?", (_agora(), row["id"]))
        conn.commit()
        pool = dict(row)
        pool["fim_em"] = _agora()
        return pool
    finally:
        conn.close()


def _escolher_vencedor(pool_id: int, itens: list[dict]) -> dict:
    """Item mais votado. Empate (inclusive 0 voto para todos): sorteio, estável para a mesma pool."""
    topo = max(i["votos"] for i in itens)
    empatados = [i for i in itens if i["votos"] == topo]
    return random.Random(pool_id).choice(empatados)


def _item_de_anime(a: dict, origem: str, por: int | None) -> dict:
    return {
        "mal_id": int(a["idMal"]),
        "titulo": a["title"]["english"] or a["title"]["romaji"],
        "formato": a.get("format"),
        "episodios": a.get("episodes"),
        "nota": a.get("averageScore"),
        "popularidade": a.get("popularity"),
        "origem": origem,
        "adicionado_por": por,
    }


def _adicionar_item_db(guild_id: int, discord_id: int, item: dict, custo: int) -> str:
    """
    Cobra `custo` flingers e põe o anime na pool aberta. Tudo numa transação: se algo falhar,
    nada é cobrado. Retorna "ok", "sem_pool", "pool_cheia", "duplicado", "limite_usuario" ou "sem_saldo".
    """
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pool = conn.execute(
            "SELECT id FROM anime_raid_pool WHERE guild_id = ? AND status = 'aberta' AND fim_em > ? "
            "ORDER BY id DESC LIMIT 1", (guild_id, _agora()),
        ).fetchone()
        if not pool:
            return "sem_pool"
        pid = pool["id"]
        if conn.execute("SELECT COUNT(*) FROM anime_raid_pool_itens WHERE pool_id = ?",
                        (pid,)).fetchone()[0] >= POOL_MAX_ITENS:
            return "pool_cheia"
        if conn.execute("SELECT 1 FROM anime_raid_pool_itens WHERE pool_id = ? AND mal_id = ?",
                        (pid, item["mal_id"])).fetchone():
            return "duplicado"
        if POOL_MAX_POR_USUARIO is not None and conn.execute(
            "SELECT COUNT(*) FROM anime_raid_pool_itens WHERE pool_id = ? AND adicionado_por = ?",
            (pid, discord_id),
        ).fetchone()[0] >= POOL_MAX_POR_USUARIO:
            return "limite_usuario"
        cur = conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (custo, discord_id, guild_id, custo),
        )
        if cur.rowcount != 1:
            return "sem_saldo"
        conn.execute(
            "INSERT INTO anime_raid_pool_itens "
            "(pool_id, mal_id, titulo, formato, episodios, nota, popularidade, origem, "
            " adicionado_por, adicionado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pid, item["mal_id"], item["titulo"], item["formato"], item["episodios"], item["nota"],
             item["popularidade"], item["origem"], item["adicionado_por"], _agora()),
        )
        conn.commit()
        return "ok"
    finally:
        conn.close()


def _info_voto(guild_id: int, discord_id: int, item_id: int) -> dict | None:
    """
    Situação do próximo voto do usuário: {pool_id, titulo (None se o item não está na pool),
    n (votos já dados), custo (do próximo)}. None se não há votação aberta.
    """
    with closing(_db()) as conn:
        pool = conn.execute(
            "SELECT id FROM anime_raid_pool WHERE guild_id = ? AND status = 'aberta' AND fim_em > ? "
            "ORDER BY id DESC LIMIT 1", (guild_id, _agora()),
        ).fetchone()
        if not pool:
            return None
        item = conn.execute(
            "SELECT titulo FROM anime_raid_pool_itens WHERE id = ? AND pool_id = ?",
            (item_id, pool["id"]),
        ).fetchone()
        n = conn.execute(
            "SELECT COUNT(*) FROM anime_raid_pool_votos WHERE pool_id = ? AND discord_id = ?",
            (pool["id"], discord_id),
        ).fetchone()[0]
    return {"pool_id": pool["id"], "titulo": item["titulo"] if item else None,
            "n": n, "custo": _custo_voto(n + 1)}


def _votar_db(guild_id: int, discord_id: int, item_id: int,
              custo_esperado: int | None) -> tuple[str, dict | None]:
    """
    Registra um voto e cobra o custo, numa transação. `custo_esperado` é o que o usuário viu na
    confirmação: se o custo real mudou (voto dado em outro lugar), nada é cobrado.
    Retorna ("ok", {titulo, n, custo, proximo}) ou (motivo, info): "sem_pool", "item_invalido",
    "custo_mudou" (info={"custo"}), "sem_saldo" (info={"custo"}).
    """
    conn = _db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pool = conn.execute(
            "SELECT id FROM anime_raid_pool WHERE guild_id = ? AND status = 'aberta' AND fim_em > ? "
            "ORDER BY id DESC LIMIT 1", (guild_id, _agora()),
        ).fetchone()
        if not pool:
            return "sem_pool", None
        pid = pool["id"]
        item = conn.execute(
            "SELECT titulo FROM anime_raid_pool_itens WHERE id = ? AND pool_id = ?", (item_id, pid)
        ).fetchone()
        if not item:
            return "item_invalido", None
        n = conn.execute(
            "SELECT COUNT(*) FROM anime_raid_pool_votos WHERE pool_id = ? AND discord_id = ?",
            (pid, discord_id),
        ).fetchone()[0]
        custo = _custo_voto(n + 1)
        if custo_esperado is not None and custo != custo_esperado:
            return "custo_mudou", {"custo": custo}
        if custo:
            cur = conn.execute(
                "UPDATE usuarios SET flingers = flingers - ? "
                "WHERE id = ? AND guild_id = ? AND flingers >= ?",
                (custo, discord_id, guild_id, custo),
            )
            if cur.rowcount != 1:
                return "sem_saldo", {"custo": custo}
        conn.execute(
            "INSERT INTO anime_raid_pool_votos (pool_id, item_id, discord_id, custo, votado_em) "
            "VALUES (?, ?, ?, ?, ?)", (pid, item_id, discord_id, custo, _agora()),
        )
        conn.commit()
        return "ok", {"titulo": item["titulo"], "n": n + 1, "custo": custo,
                      "proximo": _custo_voto(n + 2)}
    finally:
        conn.close()


def _resumo_votos(pool_id: int, discord_id: int) -> tuple[int, list[tuple[str, int]]]:
    """(votos dados pelo usuário no ciclo, [(titulo, votos neste titulo)])."""
    with closing(_db()) as conn:
        rows = conn.execute(
            "SELECT i.titulo, COUNT(*) FROM anime_raid_pool_votos v "
            "JOIN anime_raid_pool_itens i ON i.id = v.item_id "
            "WHERE v.pool_id = ? AND v.discord_id = ? GROUP BY i.id ORDER BY COUNT(*) DESC",
            (pool_id, discord_id),
        ).fetchall()
    detalhe = [(r[0], r[1]) for r in rows]
    return sum(q for _, q in detalhe), detalhe


def _limpar_pool_do_ciclo(guild_id: int, mes: str) -> list[tuple[int, int]]:
    """SÓ PARA TESTES: apaga a pool do ciclo (itens e votos). Retorna [(canal_id, message_id)]."""
    conn = _db()
    try:
        rows = conn.execute(
            "SELECT id, canal_id, ultima_msg_id FROM anime_raid_pool WHERE guild_id = ? AND mes = ?",
            (guild_id, mes),
        ).fetchall()
        for r in rows:
            conn.execute("DELETE FROM anime_raid_pool_votos WHERE pool_id = ?", (r["id"],))
            conn.execute("DELETE FROM anime_raid_pool_itens WHERE pool_id = ?", (r["id"],))
            conn.execute("DELETE FROM anime_raid_pool WHERE id = ?", (r["id"],))
        conn.commit()
        return [(r["canal_id"], r["ultima_msg_id"]) for r in rows if r["ultima_msg_id"]]
    finally:
        conn.close()


# ---- Raids ----
def _registrar_raid(guild_id: int, canal_id: int, message_id: int, mes: str, anime: dict,
                    minutos: int, recompensa: int, prazo: int, expira_em: str
                    ) -> list[tuple[int, int]]:
    """Registra a raid e encerra as anteriores ainda abertas. Retorna [(canal_id, message_id)]."""
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        anteriores = conn.execute(
            "SELECT canal_id, message_id FROM anime_raids WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        ).fetchall()
        conn.execute(
            "UPDATE anime_raids SET status = 'encerrada' WHERE guild_id = ? AND status = 'aberta'",
            (guild_id,),
        )
        conn.execute(
            "INSERT INTO anime_raids "
            "(guild_id, canal_id, message_id, mes, mal_id, titulo, formato, minutos, recompensa, "
            " prazo_dias, status, criada_em, expira_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberta', ?, ?)",
            (guild_id, canal_id, message_id, mes, anime["idMal"], titulo, anime["format"],
             minutos, recompensa, prazo, _agora(), expira_em),
        )
        conn.commit()
        return anteriores
    finally:
        conn.close()


def _raids_para_encerrar() -> list[tuple[int, int]]:
    """Raids abertas cujas inscrições acabaram: marca como encerradas e devolve [(canal_id, message_id)]."""
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id FROM anime_raids "
            "WHERE status = 'aberta' AND expira_em <= ?", (_agora(),)
        ).fetchall()
        for rid, _, _ in rows:
            conn.execute("UPDATE anime_raids SET status = 'encerrada' WHERE id = ?", (rid,))
        conn.commit()
        return [(c, m) for _, c, m in rows]
    finally:
        conn.close()


def _dados_raid_db(message_id: int) -> tuple | None:
    """(titulo, mal_id, formato, minutos, recompensa, prazo_dias) da raid desta mensagem, ou None.
    Serve para reconstruir o card quando a raid é encerrada."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT titulo, mal_id, formato, minutos, recompensa, prazo_dias "
            "FROM anime_raids WHERE message_id = ?", (message_id,)
        ).fetchone()
    conn.close()
    return tuple(row) if row else None


def _limpar_raids_do_mes(guild_id: int, mes: str) -> list[tuple[int, int, tuple]]:
    """
    SÓ PARA TESTES: apaga as raids do mês (e os participantes delas) deste servidor, para
    poder publicar de novo e para o anime sorteado voltar ao pool. Não estorna flingers já
    pagos. Retorna [(canal_id, message_id, dados)] das mensagens para o bot encerrar
    (`dados` = titulo, mal_id, formato, minutos, recompensa, prazo_dias, lidos antes de apagar).
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        rows = conn.execute(
            "SELECT id, canal_id, message_id, titulo, mal_id, formato, minutos, recompensa, "
            "prazo_dias FROM anime_raids WHERE guild_id = ? AND mes = ?",
            (guild_id, mes),
        ).fetchall()
        for r in rows:
            conn.execute("DELETE FROM anime_raid_participantes WHERE raid_id = ?", (r[0],))
            conn.execute("DELETE FROM anime_raids WHERE id = ?", (r[0],))
        conn.commit()
        return [(r[1], r[2], tuple(r[3:])) for r in rows]
    finally:
        conn.close()


def _raid_aberta(message_id: int) -> int | None:
    """mal_id da raid com inscrições abertas ligada a esta mensagem (None se encerrada)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id FROM anime_raids "
            "WHERE message_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, _agora()),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _participar_raid_db(message_id: int, discord_id: int, guild_id: int,
                        mal_username: str) -> tuple[str, dict | None]:
    """
    Inscreve o usuário na raid (só enquanto as inscrições estiverem abertas).
    NÃO olha MAX_QUESTS_ATIVAS nem cooldown (tabela própria).
    Retorna ("ok", info) ou (motivo, None): "indisponivel" ou "repetida".
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute(
            "SELECT id, titulo, recompensa, prazo_dias FROM anime_raids "
            "WHERE message_id = ? AND guild_id = ? AND status = 'aberta' AND expira_em > ?",
            (message_id, guild_id, _agora()),
        ).fetchone()
        if not r:
            return "indisponivel", None
        rid, titulo, recompensa, prazo = r

        if conn.execute(
            "SELECT 1 FROM anime_raid_participantes WHERE raid_id = ? AND discord_id = ?",
            (rid, discord_id),
        ).fetchone():
            return "repetida", None

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "INSERT INTO anime_raid_participantes "
            "(raid_id, discord_id, guild_id, mal_username, status, entrou_em, expira_em) "
            "VALUES (?, ?, ?, ?, 'aceita', ?, ?)",
            (rid, discord_id, guild_id, mal_username, agora_iso, expira),
        )
        conn.commit()
        return "ok", {"titulo": titulo, "recompensa": recompensa, "expira": expira}
    finally:
        conn.close()


def _verificar_raids() -> tuple[list[dict], list[dict], list[dict]]:
    """
    Confere os participantes de raids (mesma lógica do _verificar_quests do anime_quest.py):
    completou dentro do prazo individual -> credita os flingers; prazo estourado -> vencida.
    As pagas trazem mal_username, mal_id e origem='raid' (usados pelo MAL Tracker para juntar a
    recompensa ao card de "Completou" e pelo card de conclusão).
    Dropado depois de entrar (e dentro do prazo): a participação vira 'abandonada' sozinha e
    sai em `abandonadas` (dicts com evento="abandonada").
    Bloqueante: use asyncio.to_thread.
    """
    pagas, vencidas, abandonadas = [], [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        parts = conn.execute(
            "SELECT p.id, p.discord_id, p.guild_id, p.mal_username, r.mal_id, r.titulo, "
            "r.recompensa, p.entrou_em, p.expira_em "
            "FROM anime_raid_participantes p JOIN anime_raids r ON r.id = p.raid_id "
            "WHERE p.status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (pid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             entrou_em, expira_em) in parts:
            row = conn.execute(
                f"SELECT snapshot, updated_at FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = 'anime' AND item_id = ?",
                (username, int(mal_id)),
            ).fetchone()

            completo, dropado, atualizado = False, False, None
            if row:
                snapshot, atualizado = row
                status_lista = _status_do_snapshot(snapshot)
                completo = status_lista == "completed"
                dropado = status_lista == "dropped"
                # ignora "completed"/"dropped" anteriores à entrada do usuário na raid
                if atualizado and entrou_em and atualizado < entrou_em:
                    completo = dropado = False
            no_prazo = not (expira_em and atualizado and atualizado > expira_em)

            if completo and no_prazo:
                cur = conn.execute(
                    "UPDATE anime_raid_participantes SET status = 'completa', concluida_em = ? "
                    "WHERE id = ? AND status = 'aceita'", (agora, pid)
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    continue
                cur = conn.execute(
                    "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                    (recompensa, discord_id, guild_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    print(f"[AnimeRaid] Participação {pid}: usuário {discord_id} não encontrado "
                          f"na guild {guild_id}, flingers não creditados")
                    continue
                conn.commit()
                pagas.append({"discord_id": discord_id, "guild_id": guild_id,
                              "titulo": titulo, "recompensa": recompensa,
                              "mal_username": username, "mal_id": mal_id, "origem": "raid"})

            elif dropado and no_prazo:
                # o item foi dropado depois de entrar na raid: abandona sozinho
                cur = conn.execute(
                    "UPDATE anime_raid_participantes SET status = 'abandonada' "
                    "WHERE id = ? AND status = 'aceita'",
                    (pid,),
                )
                conn.commit()
                if cur.rowcount == 1:
                    abandonadas.append({"discord_id": discord_id, "guild_id": guild_id,
                                        "titulo": titulo, "origem": "raid",
                                        "mal_username": username, "mal_id": mal_id,
                                        "tipo": "anime", "evento": "abandonada"})

            elif expira_em and agora > expira_em:
                cur = conn.execute(
                    "UPDATE anime_raid_participantes SET status = 'vencida' "
                    "WHERE id = ? AND status = 'aceita'", (pid,)
                )
                conn.commit()
                if cur.rowcount == 1:
                    vencidas.append({"discord_id": discord_id, "titulo": titulo})
    finally:
        conn.close()
    return pagas, vencidas, abandonadas


# ------------------------------ CARD (V2) ------------------------------
def _fmt_anos(ano_min: int | None, ano_max: int | None) -> str:
    """Texto da faixa de estreia: 'qualquer ano', 'até 2000', 'a partir de 1990' ou '1990–2000'."""
    if ano_min is not None and ano_max is not None:
        return f"{ano_min}–{ano_max}" if ano_min != ano_max else str(ano_min)
    if ano_max is not None:
        return f"até {ano_max}"
    if ano_min is not None:
        return f"a partir de {ano_min}"
    return "qualquer ano"


def _dados_raid(anime: dict, minutos: int, recompensa: int, prazo: int, mult_nota: float) -> dict:
    """Dict do card da raid (mesmo formato das quests). A capa ("capa_png") é preenchida depois."""
    d = _dados_card(anime, minutos, recompensa, prazo, mult_nota)
    d["titulo"] = f"RAID do mês: {d['titulo']}"
    if RAID_MULT != 1:
        d["bonus"].append(f"Raid do mês: ×{RAID_MULT:.2f}")
    return d


def _extras_raid(anime: dict, fim_iso: str, nao_viu_pct: float | None,
                 votacao: str | None = None) -> list[str]:
    """Linhas extras do card: resultado da votação, popularidade, % que ainda não viu e fim das inscrições."""
    linhas = []
    if votacao:
        linhas.append(votacao)
    if anime.get("popularity"):
        linhas.append(f"**Popularidade:** {anime['popularity']:,}".replace(",", ".") + " usuários")
    if nao_viu_pct is not None:
        linhas.append(f"**Ainda não viram:** {nao_viu_pct:.0f}% do servidor")
    fim_ts = int(datetime.fromisoformat(fim_iso).timestamp())
    linhas.append(f"**Inscrições:** até <t:{fim_ts}:f> (<t:{fim_ts}:R>)")
    return ["\n".join(linhas)]


def _rodape_raid() -> str:
    return (f"Anime escolhido por votação • inscrições por {RAID_DIAS_INSCRICAO} dias • "
            "não ocupa vaga de quest • sem limite de participantes")


def _view_raid(cog: "RaidCog", d: dict, extras: list[str], rodape: str,
               banner: str | None = BANNER_RAID) -> discord.ui.LayoutView:
    """
    View da raid com inscrições abertas: card + botão "Participar". O botão tem custom_id fixo
    e é tratado por `cog._clicou_raid`, então continua valendo após reiniciar o bot (ver cog_load).
    """
    botao = discord.ui.Button(
        label="Participar da raid", style=discord.ButtonStyle.danger,
        emoji="⚔️", custom_id=CUSTOM_ID_BOTAO,
    )
    botao.callback = cog._clicou_raid
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(_container_quest(
        d, banner=banner, cor=COR_RAID, rodape=rodape,
        acoes=discord.ui.ActionRow(botao), extras=extras,
    ))
    return view


# ------------------------- CARD DA POOL (V2) ---------------------------
def _linhas_pool(itens: list[dict], destaque: int | None = None, compacto: bool = False) -> str:
    """Lista da pool ordenada por votos (empate: ordem de entrada)."""
    linhas = []
    for pos, it in enumerate(sorted(itens, key=lambda x: (-x["votos"], x["id"])), 1):
        titulo = discord.utils.escape_markdown(it["titulo"][:45])
        rot = "voto" if it["votos"] == 1 else "votos"
        linha = f"**{pos}.** {titulo} — **{it['votos']}** {rot}"
        if destaque == it["id"]:
            linha = "🏆 " + linha
        if not compacto:
            autor = f"<@{it['adicionado_por']}>" if it.get("adicionado_por") else "o bot"
            nota = f"nota {it['nota']}" if it.get("nota") else "sem nota"
            linha += f"\n-# {it.get('episodios') or '?'} eps • {nota} • sugerido por {autor}"
        linhas.append(linha)
    return "\n".join(linhas)


def _view_pool(cog: "RaidCog", pool: dict, itens: list[dict], *, banner: str | None = BANNER_RAID,
               aberta: bool = True, destaque: int | None = None) -> discord.ui.LayoutView:
    """
    Card da pool. Aberta: lista + menu de votação + botão "Meus votos". Encerrada (aberta=False):
    só o resultado final, sem componentes. Menu e botão têm custom_id fixo e são tratados por
    `cog._selecionou_pool` / `cog._meus_votos`, então valem após reiniciar o bot (ver cog_load).
    """
    card = discord.ui.Container(
        accent_colour=discord.Colour(COR_RAID if aberta else COR_RAID_ENCERRADA)
    )
    if banner and _banner_existe(banner):
        card.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{banner}")))

    if aberta:
        fim_ts = int(datetime.fromisoformat(pool["fim_em"]).timestamp())
        cabecalho = (
            "### Votação da raid do mês\n"
            "Escolha o anime da próxima raid. Quando a votação fechar, o mais votado vira a raid.\n"
            f"**Votação encerra:** <t:{fim_ts}:f> (<t:{fim_ts}:R>)"
        )
    else:
        cabecalho = "### Votação da raid encerrada\nResultado final:"
    card.add_item(discord.ui.TextDisplay(cabecalho))

    lista = _linhas_pool(itens, destaque) if itens else ""
    if len(lista) > 3300:   # limite de texto da mensagem em Components V2
        lista = _linhas_pool(itens, destaque, compacto=True)
    card.add_item(discord.ui.TextDisplay(
        lista or "*A pool está vazia. Use `/raid_anime_adicionar` para sugerir um anime.*"
    ))

    card.add_item(discord.ui.Separator())
    if aberta:
        if itens:
            opcoes = [
                discord.SelectOption(
                    label=it["titulo"][:100],
                    value=str(it["id"]),
                    description=f"{it['votos']} voto(s) • {it.get('episodios') or '?'} eps"[:100],
                )
                for it in sorted(itens, key=lambda x: (-x["votos"], x["id"]))[:POOL_MAX_ITENS]
            ]
            menu = discord.ui.Select(
                custom_id=CUSTOM_ID_SELECT, placeholder="Escolha um anime para votar",
                min_values=1, max_values=1, options=opcoes,
            )
            menu.callback = cog._selecionou_pool
            card.add_item(discord.ui.ActionRow(menu))
        botao = discord.ui.Button(
            label="Meus votos", style=discord.ButtonStyle.secondary,
            emoji="🗳️", custom_id=CUSTOM_ID_MEUS_VOTOS,
        )
        botao.callback = cog._meus_votos
        card.add_item(discord.ui.ActionRow(botao))
        card.add_item(discord.ui.TextDisplay(f"-# {_txt_precos()}"))
    else:
        card.add_item(discord.ui.TextDisplay("-# O anime vencedor virou a raid do mês."))

    view = discord.ui.LayoutView(timeout=None)
    view.add_item(card)
    return view


# --------------------------- MODAL / CONFIRMAÇÃO ---------------------------
class RaidUsuarioMalModal(discord.ui.Modal, title="Participar da raid"):
    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "RaidCog", message: discord.Message):
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._participar_raid(interaction, self.message, self.usuario.value.strip())


class ConfirmarVotoView(discord.ui.View):
    """Confirmação (mensagem só da pessoa) para votos que custam flingers."""

    def __init__(self, cog: "RaidCog", user_id: int, item_id: int, custo: int):
        super().__init__(timeout=60)
        self.cog = cog
        self.user_id = user_id
        self.item_id = item_id
        self.custo = custo

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return interaction.user.id == self.user_id

    @discord.ui.button(label="Confirmar voto", style=discord.ButtonStyle.danger, emoji="🗳️")
    async def confirmar(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.defer()
        texto = await self.cog._executar_voto(interaction.guild_id, self.user_id, self.item_id, self.custo)
        await interaction.edit_original_response(content=texto, view=None)
        await self.cog._atualizar_msg_pool(interaction.guild_id)

    @discord.ui.button(label="Cancelar", style=discord.ButtonStyle.secondary)
    async def cancelar(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="Voto cancelado. Nada foi cobrado.", view=None)

    async def on_timeout(self):
        self.stop()


# -------------------------------- COG ----------------------------------
class RaidCog(commands.Cog):
    """Raid mensal: pool de animes votada pelo servidor; o mais votado vira a raid."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = AnimeUtils(bot)
        self.cards = CardsConclusao(bot)          # card de conclusão (cogs/utils/conclusao_utils.py)
        self.view_raid: discord.ui.LayoutView | None = None
        self.view_pool: discord.ui.LayoutView | None = None
        self._raid_retry: dict[object, float] = {}   # chave -> timestamp da próxima tentativa
        self._lock_verificacao = asyncio.Lock()   # uma conferência de raids por vez
        self._lock_msg_pool = asyncio.Lock()      # uma edição da mensagem da pool por vez

    async def cog_load(self):
        await self.util.iniciar()
        # views persistentes: só precisam conter os componentes com os mesmos custom_id; os das
        # mensagens antigas continuam valendo após reiniciar (a mensagem real vem em interaction.message)
        self.view_raid = _view_raid(self, {"titulo": "Raid"}, [], "", banner=None)
        self.bot.add_view(self.view_raid)
        molde = [{"id": 0, "titulo": "Pool", "votos": 0, "episodios": 0, "nota": None,
                  "adicionado_por": None}]
        self.view_pool = _view_pool(self, {"fim_em": _agora()}, molde, banner=None)
        self.bot.add_view(self.view_pool)
        self.raids_mensais.start()
        self.verificar_raids_fallback.start()

    async def cog_unload(self):
        self.raids_mensais.cancel()
        self.verificar_raids_fallback.cancel()
        await self.util.fechar()

    # ---- Verificação das raids ----
    # Igual às quests: roda logo depois de cada ciclo do MAL Tracker, com a rede de segurança
    # (INTERVALO_FALLBACK_MIN) para o caso do tracker estar descarregado ou travado.
    # O MAL Tracker também chama `conferir_raids` ANTES de montar os cards, para juntar a
    # recompensa ao card de "Completou"; o que sobrar sem card passa por `anunciar_pagas`.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    async def verificar_raids_fallback(self):
        await self._rodar_verificacao()

    @verificar_raids_fallback.before_loop
    async def _antes_da_verificacao(self):
        await self.bot.wait_until_ready()

    async def _rodar_verificacao(self):
        pagas = await self.conferir_raids()
        await self.anunciar_pagas(pagas)

    async def conferir_raids(self) -> list[dict]:
        """
        Confere e paga as raids concluídas (com DM), mas NÃO anuncia no canal: devolve as pagas
        para quem chamou decidir onde mostrar (o MAL Tracker junta ao card de "Completou").
        """
        # lock: evita duas conferências ao mesmo tempo (tracker + evento + rede de segurança)
        async with self._lock_verificacao:
            return await self._conferir()

    async def _conferir(self) -> list[dict]:
        """Paga as raids concluídas, avisa por DM e devolve as pagas (sem anunciar no canal)."""
        try:
            pagas, vencidas, abandonadas = await asyncio.to_thread(_verificar_raids)
        except Exception as e:
            print(f"[AnimeRaid] Erro na verificação: {e}")
            return []
        for q in pagas:
            print(f"[AnimeRaid] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"⚔️ **Raid concluída!** Você completou **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
        for q in vencidas:
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da raid **{q['titulo']}** acabou. Fica para a próxima!"
            )
        for q in abandonadas:
            print(f"[Abandono] {q['discord_id']} dropou '{q['titulo']}' (raid): abandonada automaticamente")
            await self.util.dm(q["discord_id"], texto_abandono(q))
        # a lista traz também os eventos "abandonada" (campo `evento`): o MAL Tracker usa
        # para mostrar o emoji da raid no card de "Dropou"; anunciar_pagas ignora eles
        return pagas + abandonadas

    async def anunciar_pagas(self, pagas: list[dict]):
        """Anuncia no canal (card próprio) as raids pagas que não foram juntadas a outro card."""
        for q in pagas:
            if q.get("evento", "paga") != "paga":
                continue  # abandono não tem card de conclusão
            await self.cards.anunciar(q, self.util.avisar_canal)

    # ---- Loop: encerra inscrições, apura pools, abre pools, posta a mensagem do dia ----
    @tasks.loop(minutes=INTERVALO_RAID_MIN)
    async def raids_mensais(self):
        agora_ts = time.time()

        # 1) fecha as raids cujas inscrições acabaram (tira o botão da mensagem)
        try:
            for canal_id, msg_id in await asyncio.to_thread(_raids_para_encerrar):
                await self._marcar_raid_encerrada(canal_id, msg_id)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao encerrar raids: {e}")

        # 2) apura as pools cujo ciclo acabou: o mais votado vira a raid
        try:
            vencidas = await asyncio.to_thread(_pools_vencidas)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao ver pools vencidas: {e}")
            vencidas = []
        for pool in vencidas:
            chave = ("fechar", pool["guild_id"])
            if self._raid_retry.get(chave, 0) > agora_ts:
                continue
            canal_id = await asyncio.to_thread(_canal_mal, pool["guild_id"]) or pool["canal_id"]
            try:
                status = await self._fechar_pool(pool, canal_id)
            except Exception as e:
                print(f"[AnimeRaid] Erro ao apurar pool (guild {pool['guild_id']}): {e}")
                status = "falhou"
            if status == "falhou":
                self._raid_retry[chave] = agora_ts + RAID_RETRY_MIN * 60

        # 3) abre a pool do ciclo atual nos servidores que ainda não têm
        try:
            ativas = await asyncio.to_thread(_guildas_ativas)
            ciclo = _chave_ciclo()
            com_pool = await asyncio.to_thread(_guildas_com_pool, ciclo)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao ver pools do ciclo: {e}")
            return
        fim_iso = _fim_ciclo_iso(ciclo)
        for guild_id, canal_id in ativas:
            if guild_id in com_pool:
                continue
            chave = ("criar", guild_id)
            if self._raid_retry.get(chave, 0) > agora_ts:
                continue
            try:
                ok = await self._criar_pool(guild_id, canal_id, ciclo, fim_iso)
            except Exception as e:
                print(f"[AnimeRaid] Erro ao criar pool (guild {guild_id}): {e}")
                ok = False
            if not ok:
                self._raid_retry[chave] = agora_ts + RAID_RETRY_MIN * 60

        # 4) mensagem diária da pool (a partir das POOL_HORA_MSG, uma por dia)
        local = datetime.now(ZoneInfo(RAID_TZ))
        if local.hour < POOL_HORA_MSG:
            return
        hoje = local.strftime("%Y-%m-%d")
        ids_ativos = {g for g, _ in ativas}
        try:
            pools = await asyncio.to_thread(_pools_para_postar, hoje)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao ver pools para postar: {e}")
            return
        for pool in pools:
            if pool["guild_id"] not in ids_ativos:
                continue
            chave = ("postar", pool["guild_id"])
            if self._raid_retry.get(chave, 0) > agora_ts:
                continue
            try:
                ok = await self._postar_pool(pool, hoje)
            except Exception as e:
                print(f"[AnimeRaid] Erro ao postar pool (guild {pool['guild_id']}): {e}")
                ok = False
            if not ok:
                self._raid_retry[chave] = agora_ts + RAID_RETRY_MIN * 60

    @raids_mensais.before_loop
    async def _antes_das_raids(self):
        await self.bot.wait_until_ready()

    # ---- AniList ----
    async def _anilist(self, query: str, variables: dict, *, tentativas: int = 3,
                       timeout: float = 20) -> dict | None:
        """POST no AniList. Devolve `data` (ou None se a mídia não existe). Repete em 429/5xx/timeout."""
        ultimo: Exception | None = None
        for t in range(1, tentativas + 1):
            try:
                async with self.util.session.post(
                    ANILIST_URL, json={"query": query, "variables": variables},
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    if resp.status == 404:
                        return None
                    if resp.status == 429:
                        try:
                            espera = int(float(resp.headers.get("Retry-After", 5)))
                        except ValueError:
                            espera = 5
                        ultimo = RuntimeError("AniList em rate limit")
                        await asyncio.sleep(espera)
                        continue
                    if resp.status >= 500:
                        ultimo = RuntimeError(f"AniList HTTP {resp.status}")
                        await asyncio.sleep(1.5 * t)
                        continue
                    if resp.status >= 400:
                        raise RuntimeError(f"AniList HTTP {resp.status}")
                    body = await resp.json()
                    if body.get("errors"):
                        raise RuntimeError(body["errors"])
                    return body["data"]
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo = e
                await asyncio.sleep(1.5 * t)
        raise RuntimeError(f"AniList indisponível: {ultimo!r}")

    async def _anilist_anime(self, mal_id: int) -> dict | None:
        """Anime completo (mesmos campos do sorteio) pelo id do MAL, ou None se não existir."""
        data = await self._anilist(QUERY_ANIME_POR_MAL, {"idMal": mal_id})
        return (data or {}).get("Media")

    # ---- Sorteio do bot ----
    async def _avaliar_raid(self, guild_id: int, *, nota_min: int | None = None,
                            pop_min: int | None = None, pop_max: int | None = None,
                            ep_min: int | None = None, ep_max: int | None = None,
                            max_vistos: float | None = None,
                            ano_min: int | None = None, ano_max: int | None = None,
                            paginas: int | None = None,
                            ignorar_historico: bool = False,
                            permitir_sequencias: bool = False) -> dict:
        """
        Aplica os critérios da raid e devolve o resultado completo (usado pelo sorteio dos itens
        do bot e pelo /anime_raid_teste). Parâmetros None usam as constantes RAID_*.

        Nota, popularidade, nº de episódios, ano de estreia e "já foi raid" são filtrados pelo
        próprio AniList (por isso os candidatos já chegam filtrados). Aqui ficam as regras que
        dependem do servidor: prequel pendente e fração do servidor que já viu.
        """
        nota_min = RAID_NOTA_MIN if nota_min is None else nota_min
        pop_min = RAID_POPULARIDADE_MIN if pop_min is None else pop_min
        pop_max = RAID_POPULARIDADE_MAX if pop_max is None else pop_max   # None = sem teto
        ep_min = RAID_EP_MIN if ep_min is None else ep_min
        ep_max = RAID_EP_MAX if ep_max is None else ep_max
        max_vistos = RAID_MAX_FRACAO_VISTOS if max_vistos is None else max_vistos
        paginas = RAID_MAX_PAGINAS if paginas is None else paginas
        ano_min = RAID_ANO_MIN if ano_min is None else ano_min   # None = sem limite
        ano_max = RAID_ANO_MAX if ano_max is None else ano_max   # None = sem limite

        contagem, total, ignorados = await asyncio.to_thread(_contagem_vistos, guild_id)
        excluir = [] if ignorar_historico else await asyncio.to_thread(_mal_ids_raids, guild_id)
        base = {
            "ids": excluir,
            "format": RAID_FORMATO,
            "minEp": ep_min - 1,   # episodes_greater = "maior que"
            "maxEp": ep_max + 1,   # episodes_lesser  = "menor que"
            "minPop": pop_min,
            "minScore": nota_min,
            "perPage": POR_PAGINA,
        }
        if pop_max is not None:
            base["maxPop"] = pop_max   # popularity_lesser = "menor que"
        if ano_min is not None:
            # startDate_greater é exclusivo e FuzzyDateInt é YYYYMMDD: > ano*10000 - 1 = a partir de 01/01
            # do ano (e ainda pega datas só com o ano, que viram YYYY0000)
            base["startMin"] = ano_min * 10000 - 1
        if ano_max is not None:
            # startDate_lesser é exclusivo e FuzzyDateInt é YYYYMMDD: < (ano+1)0000 = até 31/12 do ano
            base["startMax"] = (ano_max + 1) * 10000
        candidatos: list[dict] = []
        for pagina in range(1, paginas + 1):
            resp = await self.util.consulta({**base, "page": pagina})
            candidatos.extend(resp["media"])
            if not resp["pageInfo"]["hasNextPage"]:
                break

        validos: list[tuple[dict, float | None]] = []
        quase: list[tuple[dict, float]] = []   # descartados só por serem muito vistos
        descartes = {"dados_incompletos": 0, "prequel_pendente": 0, "muito_visto": 0}
        for a in candidatos:
            if a.get("idMal") is None or not a.get("duration") or not a.get("episodes"):
                descartes["dados_incompletos"] += 1
                continue
            # sequência: nem todos conseguem começar sem ver o prequel
            if not permitir_sequencias and self.util.prequel_pendente(a, set()):
                descartes["prequel_pendente"] += 1
                continue
            fracao_vista = (contagem[a["idMal"]] / total) if total else None
            if fracao_vista is not None and fracao_vista >= max_vistos:
                descartes["muito_visto"] += 1
                quase.append((a, fracao_vista * 100))
                continue
            nao_viu = (1 - fracao_vista) * 100 if fracao_vista is not None else None
            validos.append((a, nao_viu))

        return {
            "params": {
                "nota_min": nota_min, "pop_min": pop_min, "pop_max": pop_max, "ep_min": ep_min,
                "ep_max": ep_max, "max_vistos": max_vistos, "ano_min": ano_min, "ano_max": ano_max,
                "paginas": paginas,
                "ignorar_historico": ignorar_historico,
                "permitir_sequencias": permitir_sequencias,
            },
            "candidatos": len(candidatos),
            "total_usuarios": total,
            "ignorados": ignorados,
            "historico": len(excluir),
            "descartes": descartes,
            "validos": validos,
            "quase": quase,
        }

    # ---- Pool: criação, mensagem diária, apuração ----
    async def _criar_pool(self, guild_id: int, canal_id: int, mes: str, fim_iso: str) -> bool:
        """Abre a pool do ciclo com os animes sorteados pelo bot. Lança exceção se o AniList falhar."""
        r = await self._avaliar_raid(guild_id)
        print(f"[AnimeRaid] guild {guild_id}: {r['candidatos']} candidatos, "
              f"{len(r['validos'])} válidos, {r['total_usuarios']} usuários na conta "
              f"({r['ignorados']} ignorados por poucas entries), descartes: {r['descartes']}")
        validos = r["validos"]
        escolhidos = random.sample(validos, min(POOL_BOT_ITENS, len(validos)))
        itens = [_item_de_anime(a, "bot", None) for a, _ in escolhidos]
        pool_id = await asyncio.to_thread(_criar_pool_db, guild_id, canal_id, mes, fim_iso, itens)
        if pool_id is None:
            return True   # outra execução já criou
        if len(itens) < POOL_BOT_ITENS:
            print(f"[AnimeRaid] só {len(itens)} anime(s) do bot couberam nos critérios (guild {guild_id})")
        print(f"[AnimeRaid] pool {mes} aberta (guild {guild_id}) com {len(itens)} item(ns) do bot")
        return True

    async def _postar_pool(self, pool: dict, hoje: str) -> bool:
        """Posta a mensagem do dia com a pool atual e apaga a do dia anterior."""
        canal = await self.util.canal(pool["canal_id"])
        if canal is None:
            print(f"[AnimeRaid] canal {pool['canal_id']} inacessível (guild {pool['guild_id']})")
            return False
        itens = await asyncio.to_thread(_itens_pool, pool["id"])
        view = _view_pool(self, pool, itens)
        try:
            msg = await canal.send(
                view=view, allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_RAID, {}),
            )
        except discord.HTTPException as e:
            print(f"[AnimeRaid] não consegui postar a pool em {pool['canal_id']}: {e}")
            return False
        antiga = await asyncio.to_thread(_registrar_msg_pool, pool["id"], msg.id, hoje)
        if antiga:
            try:
                await canal.get_partial_message(antiga).delete()
            except (discord.HTTPException, AttributeError):
                pass
        return True

    async def _atualizar_msg_pool(self, guild_id: int):
        """Reedita a última mensagem da pool com os votos/itens atuais."""
        async with self._lock_msg_pool:
            try:
                pool = await asyncio.to_thread(_pool_aberta, guild_id)
                if not pool or not pool.get("ultima_msg_id"):
                    return
                canal = await self.util.canal(pool["canal_id"])
                if canal is None:
                    return
                msg = await canal.fetch_message(pool["ultima_msg_id"])
                itens = await asyncio.to_thread(_itens_pool, pool["id"])
                nomes = {a.filename for a in msg.attachments}
                view = _view_pool(self, pool, itens,
                                  banner=BANNER_RAID if BANNER_RAID in nomes else None)
                await msg.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                pass

    async def _encerrar_msg_pool(self, pool: dict, itens: list[dict], destaque: int):
        """Troca a última mensagem da pool pelo resultado final (cinza, sem componentes)."""
        if not pool.get("ultima_msg_id"):
            return
        canal = await self.util.canal(pool["canal_id"])
        if canal is None:
            return
        try:
            msg = await canal.fetch_message(pool["ultima_msg_id"])
            nomes = {a.filename for a in msg.attachments}
            view = _view_pool(self, pool, itens, aberta=False, destaque=destaque,
                              banner=BANNER_RAID if BANNER_RAID in nomes else None)
            await msg.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    async def _fechar_pool(self, pool: dict, canal_id: int, *, manual: bool = False) -> str:
        """
        Apura a pool e publica a raid com o vencedor. Retorna "ok", "vazia" (sem itens: nada a
        publicar, a pool é encerrada) ou "falhou" (tenta de novo no próximo ciclo do loop).
        """
        itens = await asyncio.to_thread(_itens_pool, pool["id"])
        if not itens:
            print(f"[AnimeRaid] pool {pool['mes']} sem itens (guild {pool['guild_id']}): sem raid")
            await asyncio.to_thread(_marcar_pool_encerrada, pool["id"])
            return "vazia"

        vencedor = _escolher_vencedor(pool["id"], itens)
        anime = await self._anilist_anime(vencedor["mal_id"])
        if anime is None:
            print(f"[AnimeRaid] AniList não achou o mal_id {vencedor['mal_id']} (guild {pool['guild_id']})")
            return "falhou"

        contagem, total, _ = await asyncio.to_thread(_contagem_vistos, pool["guild_id"])
        nao_viu = (1 - contagem[anime["idMal"]] / total) * 100 if total else None
        autor = (f" (sugerido por <@{vencedor['adicionado_por']}>)" if vencedor.get("adicionado_por")
                 else " (sugerido pelo bot)")
        votacao = f"**Escolhido pela votação:** {vencedor['votos']} voto(s){autor}"
        fim = _fim_inscricoes_manual_iso() if manual else _fim_inscricoes_iso()

        ok = await self._publicar_raid(
            pool["guild_id"], canal_id, _chave_ciclo(), anime, nao_viu, fim, votacao
        )
        if not ok:
            return "falhou"
        await asyncio.to_thread(_marcar_pool_encerrada, pool["id"])
        await self._encerrar_msg_pool(pool, itens, vencedor["id"])
        return "ok"

    # ---- Raid ----
    async def _card_raid(self, anime: dict, minutos: int, recompensa: int, prazo: int,
                         mult_nota: float, fim_iso: str, nao_viu: float | None,
                         votacao: str | None = None) -> tuple[dict, list[str]]:
        """Dados do card (já com a capa baixada e reduzida) + linhas extras."""
        d = _dados_raid(anime, minutos, recompensa, prazo, mult_nota)
        d["capa_png"] = await self.util.capa_quadrada(d.get("capa"))
        return d, _extras_raid(anime, fim_iso, nao_viu, votacao)

    async def _publicar_raid(self, guild_id: int, canal_id: int, mes: str, anime: dict,
                             nao_viu: float | None, fim_iso: str, votacao: str | None) -> bool:
        """Publica a raid do anime vencedor. `fim_iso` = fim das inscrições."""
        canal = await self.util.canal(canal_id)
        if canal is None:
            print(f"[AnimeRaid] canal {canal_id} inacessível (guild {guild_id})")
            return False

        minutos, recompensa, prazo, mult_nota = _calcular_oferta(anime, 0)
        recompensa = round(recompensa * RAID_MULT)
        d, extras = await self._card_raid(
            anime, minutos, recompensa, prazo, mult_nota, fim_iso, nao_viu, votacao
        )
        view = _view_raid(self, d, extras, _rodape_raid())

        try:
            msg = await canal.send(
                view=view, allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_RAID, d),
            )
        except discord.HTTPException as e:
            print(f"[AnimeRaid] não consegui postar em {canal_id}: {e}")
            return False

        anteriores = await asyncio.to_thread(
            _registrar_raid, guild_id, canal_id, msg.id, mes, anime,
            minutos, recompensa, prazo, fim_iso
        )
        print(f"[AnimeRaid] publicada (guild {guild_id}): {anime['idMal']} '{d['titulo']}'")
        for canal_ant, msg_ant in anteriores:
            await self._marcar_raid_encerrada(canal_ant, msg_ant)
        return True

    async def _marcar_raid_encerrada(self, canal_id: int, message_id: int, dados: tuple | None = None):
        """
        Troca o card por uma versão cinza, sem botão. Reconstruído a partir do banco (`dados` =
        titulo, mal_id, formato, minutos, recompensa, prazo_dias); os anexos da mensagem (banner e
        capa) são mantidos pelo Discord, então a edição não reenvia arquivos.
        """
        canal = await self.util.canal(canal_id)
        if canal is None:
            return
        if dados is None:
            dados = await asyncio.to_thread(_dados_raid_db, message_id)
        if dados is None:
            return  # sem como reconstruir o card; deixa a mensagem como está
        try:
            msg = await canal.fetch_message(message_id)
            titulo, mal_id, formato, minutos, recompensa, prazo = dados
            d = _dados_card_lite(titulo, mal_id, formato, minutos, recompensa, prazo)
            d["titulo"] = f"RAID do mês: {titulo}"
            nomes = {a.filename for a in msg.attachments}
            if ARQ_CAPA in nomes:
                d["capa_png"] = b"1"   # só sinaliza que a capa já está anexada na mensagem
            view = _view_estatica(
                d,
                banner=BANNER_RAID if BANNER_RAID in nomes else None,
                cor=COR_RAID_ENCERRADA,
                rodape="Inscrições encerradas. Quem entrou ainda pode concluir dentro do prazo.",
            )
            await msg.edit(view=view)
        except discord.HTTPException:
            pass

    # ---- Votação ----
    async def _executar_voto(self, guild_id: int, discord_id: int, item_id: int,
                             custo_esperado: int | None) -> str:
        """Registra o voto (cobrando se for o caso) e devolve o texto da resposta."""
        resultado, info = await asyncio.to_thread(
            _votar_db, guild_id, discord_id, item_id, custo_esperado
        )
        if resultado == "ok":
            cobrado = (f"Foram cobrados **{_fmt_flingers(info['custo'])}** flingers. "
                       if info["custo"] else "Esse foi grátis. ")
            return (f"🗳️ Voto em **{info['titulo']}** registrado! {cobrado}"
                    f"Você já deu **{info['n']}** voto(s) neste ciclo; o próximo custa "
                    f"**{_fmt_flingers(info['proximo'])}** flingers.")
        if resultado == "sem_pool":
            return "⌛ A votação já encerrou."
        if resultado == "item_invalido":
            return "⚠️ Esse anime não está mais na pool. Use a mensagem mais recente."
        if resultado == "custo_mudou":
            return (f"⚠️ O custo do seu próximo voto mudou para **{_fmt_flingers(info['custo'])}** "
                    "flingers (você votou de outro lugar). Escolha de novo para confirmar.")
        return (f"💸 Você não tem flingers suficientes: esse voto custa "
                f"**{_fmt_flingers(info['custo'])}**.")

    async def _selecionou_pool(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        try:
            item_id = int(interaction.data["values"][0])
        except (KeyError, IndexError, ValueError, TypeError):
            await interaction.followup.send("⚠️ Opção inválida.", ephemeral=True)
            return
        try:
            await self._votar(interaction, item_id)
        finally:
            # reedita a mensagem: atualiza as contagens e limpa a seleção do menu
            await self._atualizar_msg_pool(interaction.guild_id)

    async def _votar(self, interaction: discord.Interaction, item_id: int):
        guild_id = interaction.guild_id
        discord_id = interaction.user.id

        async def responder(texto: str, **kw):
            await interaction.followup.send(texto, ephemeral=True, **kw)

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        info = await asyncio.to_thread(_info_voto, guild_id, discord_id, item_id)
        if info is None:
            await responder("⌛ A votação já encerrou.")
            return
        if info["titulo"] is None:
            await responder("⚠️ Esse anime não está mais na pool. Use a mensagem mais recente.")
            return

        if info["custo"] == 0:
            await responder(await self._executar_voto(guild_id, discord_id, item_id, 0))
            return
        view = ConfirmarVotoView(self, discord_id, item_id, info["custo"])
        await responder(
            f"Esse será seu **{info['n'] + 1}º voto** neste ciclo e custa "
            f"**{_fmt_flingers(info['custo'])}** flingers. Votar em **{info['titulo']}**?",
            view=view,
        )

    async def _meus_votos(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        pool = await asyncio.to_thread(_pool_aberta, interaction.guild_id)
        if pool is None:
            await interaction.followup.send("⌛ A votação já encerrou.", ephemeral=True)
            return
        n, detalhe = await asyncio.to_thread(_resumo_votos, pool["id"], interaction.user.id)
        linhas = [f"🗳️ Você deu **{n}** voto(s) neste ciclo."]
        linhas += [f"• {discord.utils.escape_markdown(t)}: **{q}**" for t, q in detalhe]
        linhas.append(f"Seu próximo voto custa **{_fmt_flingers(_custo_voto(n + 1))}** flingers.")
        await interaction.followup.send("\n".join(linhas), ephemeral=True)

    # ---- /raid_anime_adicionar ----
    @staticmethod
    def _validar_para_pool(a: dict) -> str | None:
        """Motivo de recusa de uma sugestão (texto para o usuário) ou None se pode entrar."""
        if a.get("isAdult"):
            return "Esse título não é permitido."
        if a.get("idMal") is None:
            return "Esse anime não tem página no MyAnimeList, então não dá para conferir a conclusão."
        if a.get("format") != RAID_FORMATO:
            return f"Só entram animes do formato **{RAID_FORMATO}** (esse é {a.get('format') or 'desconhecido'})."
        if a.get("status") != "FINISHED":
            return "Esse anime ainda não terminou de ser exibido."
        eps = a.get("episodes")
        if not eps or not a.get("duration"):
            return "O AniList não tem o número de episódios/duração desse anime."
        if not POOL_EP_MIN <= eps <= POOL_EP_MAX:
            return f"O anime precisa ter entre **{POOL_EP_MIN}** e **{POOL_EP_MAX}** episódios (esse tem {eps})."
        if not POOL_PERMITIR_SEQUENCIAS and AnimeUtils.prequel_pendente(a, set()):
            return "Esse anime é uma sequência. Sugira a primeira temporada/série principal."
        return None

    @app_commands.command(
        name="raid_anime_adicionar",
        description=f"Sugere um anime para a pool da raid do mês ({POOL_CUSTO_ADICIONAR} flingers)."
    )
    @app_commands.describe(anime="Digite o nome e escolha na lista")
    @app_commands.guild_only()
    async def raid_anime_adicionar(self, interaction: discord.Interaction, anime: str):
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        discord_id = interaction.user.id

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        if not anime.strip().isdigit():
            await responder("⚠️ Escolha um anime na lista que aparece enquanto você digita.")
            return
        mal_id = int(anime.strip())

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if await asyncio.to_thread(_pool_aberta, guild_id) is None:
            await responder("⌛ Não há votação aberta agora. A próxima pool abre na virada do ciclo.")
            return
        if mal_id in await asyncio.to_thread(_mal_ids_raids, guild_id):
            await responder("⚔️ Esse anime já foi raid neste servidor.")
            return

        try:
            dados = await self._anilist_anime(mal_id)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao consultar o AniList (raid_anime_adicionar): {e}")
            await responder("⚠️ Não consegui consultar o AniList agora. Tente de novo em instantes.")
            return
        if dados is None:
            await responder("❌ Não encontrei esse anime no AniList.")
            return
        erro = self._validar_para_pool(dados)
        if erro:
            await responder(f"❌ {erro}")
            return

        item = _item_de_anime(dados, "usuario", discord_id)
        resultado = await asyncio.to_thread(
            _adicionar_item_db, guild_id, discord_id, item, POOL_CUSTO_ADICIONAR
        )
        textos = {
            "sem_pool": "⌛ A votação acabou de encerrar. Nada foi cobrado.",
            "pool_cheia": f"📦 A pool já está cheia ({POOL_MAX_ITENS} animes). Nada foi cobrado.",
            "duplicado": "🔁 Esse anime já está na pool. Nada foi cobrado.",
            "limite_usuario": f"✋ Você já sugeriu {POOL_MAX_POR_USUARIO} anime(s) neste ciclo. Nada foi cobrado.",
            "sem_saldo": f"💸 Você precisa de **{_fmt_flingers(POOL_CUSTO_ADICIONAR)}** flingers para sugerir um anime.",
        }
        if resultado != "ok":
            await responder(textos[resultado])
            return
        await responder(
            f"✅ **{item['titulo']}** entrou na pool por **{_fmt_flingers(POOL_CUSTO_ADICIONAR)}** flingers. "
            "Ele já aparece na mensagem da votação."
        )
        await self._atualizar_msg_pool(guild_id)

    @raid_anime_adicionar.autocomplete("anime")
    async def _autocomplete_anime(self, interaction: discord.Interaction, atual: str):
        atual = (atual or "").strip()
        if len(atual) < 2:
            return []
        try:
            data = await self._anilist(
                QUERY_BUSCA, {"busca": atual, "formato": RAID_FORMATO}, tentativas=1, timeout=2.5
            )
        except Exception:
            return []   # o autocomplete precisa responder em 3s: sem resultado é melhor que erro
        escolhas = []
        for m in ((data or {}).get("Page") or {}).get("media") or []:
            eps = m.get("episodes")
            if m.get("idMal") is None or m.get("status") != "FINISHED" or not eps:
                continue
            if not POOL_EP_MIN <= eps <= POOL_EP_MAX:
                continue
            titulo = m["title"]["english"] or m["title"]["romaji"]
            ano = (m.get("startDate") or {}).get("year")
            nome = f"{titulo} ({eps} eps{f', {ano}' if ano else ''})"[:100]
            escolhas.append(app_commands.Choice(name=nome, value=str(m["idMal"])))
        return escolhas[:25]

    # ---- Inscrição na raid ----
    async def _clicou_raid(self, interaction: discord.Interaction):
        username = await asyncio.to_thread(_mal_do_discord, interaction.user.id, interaction.guild_id)
        if username:
            await self._participar_raid(interaction, interaction.message, username)
        else:
            await interaction.response.send_modal(RaidUsuarioMalModal(self, interaction.message))

    async def _participar_raid(self, interaction: discord.Interaction,
                               message: discord.Message, username: str):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        encerrada = (f"⌛ As inscrições dessa raid já encerraram "
                     f"(só valem por {RAID_DIAS_INSCRICAO} dias depois que ela sai).")

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if not await asyncio.to_thread(_mal_registrado_no_servidor, username, guild_id):
            await responder(f"❌ **{username}** não está registrado neste servidor. Use o `/mal_entrar`.")
            return

        mal_id = await asyncio.to_thread(_raid_aberta, message.id)
        if mal_id is None:
            await responder(encerrada)
            return

        ids, total_lista, _ = await asyncio.to_thread(_ids_vistos, username)
        if total_lista == 0:
            await responder(
                f"❌ Não encontrei a lista de **{username}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return
        if mal_id in ids:
            await responder(
                "📺 Esse anime já está na sua lista do MAL (fora do plan to watch), "
                "então não vale para a raid. Fica para a próxima!"
            )
            return

        resultado, info = await asyncio.to_thread(
            _participar_raid_db, message.id, discord_id, guild_id, username
        )
        if resultado == "indisponivel":
            await responder(encerrada)
        elif resultado == "repetida":
            await responder("⚔️ Você já está participando dessa raid.")
        else:
            await responder(
                f"⚔️ Você entrou na raid! **{info['titulo']}** vale **{info['recompensa']}** flingers. "
                f"Marque como Completed no MAL até {_fmt_data(info['expira'])}. "
                "Ela não ocupa vaga das suas quests."
            )

    # ---- /anime_raid_agora (admin) ----
    @app_commands.command(
        name="anime_raid_agora",
        description="[Admin] Encerra a votação atual agora e publica a raid com o anime mais votado."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_agora(self, interaction: discord.Interaction):
        canal_id = await asyncio.to_thread(_canal_mal, interaction.guild_id)
        if not canal_id:
            await interaction.response.send_message(
                "⚠️ Configure o canal do MAL Tracker com `/config_canal` primeiro.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        pool = await asyncio.to_thread(_forcar_fim_pool, interaction.guild_id)
        if pool is None:
            await interaction.followup.send("⚠️ Não há votação aberta neste servidor.", ephemeral=True)
            return
        try:
            status = await self._fechar_pool(pool, canal_id, manual=True)
        except Exception as e:
            print(f"[AnimeRaid] Erro ao encerrar a pool na mão: {e}")
            status = "falhou"
        if status == "ok":
            texto = (f"✅ Votação encerrada e raid publicada. Inscrições abertas por "
                     f"{RAID_DIAS_INSCRICAO} dias a partir de agora. A próxima pool abre na virada do ciclo.")
        elif status == "vazia":
            texto = "⚠️ A pool estava vazia, então não há raid para publicar. A votação foi encerrada."
        else:
            texto = ("⚠️ A votação foi encerrada, mas não consegui publicar a raid (AniList ou canal "
                     "inacessível). O loop tenta de novo sozinho em alguns minutos.")
        await interaction.followup.send(texto, ephemeral=True)

    # ---- /anime_raid_teste (admin): simula o sorteio do bot sem publicar nem salvar nada ----
    @app_commands.command(
        name="anime_raid_teste",
        description="[Admin] Simula o sorteio dos animes do bot na pool. Nada é publicado nem salvo."
    )
    @app_commands.describe(
        nota_min=f"Nota mínima do AniList, estritamente acima (padrão {RAID_NOTA_MIN})",
        popularidade_min=f"Popularidade mínima no AniList (padrão {RAID_POPULARIDADE_MIN})",
        popularidade_max="Popularidade máxima no AniList, corta os famosos demais (padrão: sem teto)",
        eps_min=f"Mínimo de episódios (padrão {RAID_EP_MIN})",
        eps_max=f"Máximo de episódios (padrão {RAID_EP_MAX})",
        ano_min="Ano de estreia mínimo, inclusive (padrão: sem limite)",
        ano_max="Ano de estreia máximo, inclusive (padrão: sem limite)",
        max_vistos_pct=f"Descarta se esse % ou mais do servidor já viu (padrão {int(RAID_MAX_FRACAO_VISTOS * 100)})",
        paginas=f"Páginas de 50 candidatos a baixar (padrão {RAID_MAX_PAGINAS})",
        permitir_sequencias="Aceitar animes com prequel/série principal (padrão: não)",
        incluir_repetidos="Ignorar o histórico e permitir animes que já foram raid (padrão: não)",
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_teste(
        self,
        interaction: discord.Interaction,
        nota_min: Optional[app_commands.Range[int, 0, 100]] = None,
        popularidade_min: Optional[app_commands.Range[int, 0, 10000000]] = None,
        popularidade_max: Optional[app_commands.Range[int, 1, 10000000]] = None,
        eps_min: Optional[app_commands.Range[int, 1, 2000]] = None,
        eps_max: Optional[app_commands.Range[int, 1, 2000]] = None,
        max_vistos_pct: Optional[app_commands.Range[int, 1, 100]] = None,
        ano_min: Optional[app_commands.Range[int, 1950, 2100]] = None,
        ano_max: Optional[app_commands.Range[int, 1950, 2100]] = None,
        paginas: Optional[app_commands.Range[int, 1, 10]] = None,
        permitir_sequencias: bool = False,
        incluir_repetidos: bool = False,
    ):
        await interaction.response.defer(ephemeral=True)
        try:
            r = await self._avaliar_raid(
                interaction.guild_id,
                nota_min=nota_min,
                pop_min=popularidade_min,
                pop_max=popularidade_max,
                ep_min=eps_min,
                ep_max=eps_max,
                max_vistos=(max_vistos_pct / 100) if max_vistos_pct is not None else None,
                ano_min=ano_min,
                ano_max=ano_max,
                paginas=paginas,
                ignorar_historico=incluir_repetidos,
                permitir_sequencias=permitir_sequencias,
            )
        except Exception as e:
            print(f"[AnimeRaid] Erro no teste: {e}")
            await interaction.followup.send(
                f"⚠️ Erro ao consultar o AniList: `{e}`", ephemeral=True
            )
            return

        p = r["params"]
        d = r["descartes"]
        validos = r["validos"]

        def nome(a: dict) -> str:
            return (a["title"]["english"] or a["title"]["romaji"])[:38]

        def pop(a: dict) -> str:
            return f"{a.get('popularity') or 0:,}".replace(",", ".")

        historico_txt = ("ignorado" if p["ignorar_historico"]
                         else str(r["historico"]) + " já usados")

        embed = discord.Embed(
            title="🧪 Teste do sorteio do bot",
            description=(f"Simulação dos {POOL_BOT_ITENS} animes que o bot põe em cada pool. "
                         "Nada foi publicado nem salvo."),
            color=COR_RAID,
        )
        embed.add_field(
            name="⚙️ Parâmetros usados",
            value=(
                f"Nota > **{p['nota_min']}** • Popularidade > **{p['pop_min']:,}**".replace(",", ".")
                + (f" e < **{p['pop_max']:,}**".replace(",", ".") if p["pop_max"] else " (sem teto)") + "\n"
                f"Episódios: **{p['ep_min']}–{p['ep_max']}** • Formato: **{RAID_FORMATO}** • "
                f"Estreia: **{_fmt_anos(p['ano_min'], p['ano_max'])}**\n"
                f"Descarta se ≥ **{p['max_vistos'] * 100:.0f}%** do servidor já viu "
                f"(só contam contas com **{RAID_MIN_ENTRIES}+** entries)\n"
                f"Páginas: **{p['paginas']}** • Sequências: **{'sim' if p['permitir_sequencias'] else 'não'}** "
                f"• Histórico: **{historico_txt}**"
            ),
            inline=False,
        )
        if p["pop_max"] is not None and p["pop_max"] <= p["pop_min"]:
            embed.add_field(
                name="⚠️ Faixa de popularidade vazia",
                value="O teto é menor ou igual ao piso, então o AniList não devolve nada.",
                inline=False,
            )
        if p["ano_min"] is not None and p["ano_max"] is not None and p["ano_min"] > p["ano_max"]:
            embed.add_field(
                name="⚠️ Faixa de anos vazia",
                value="O ano mínimo é maior que o ano máximo, então o AniList não devolve nada.",
                inline=False,
            )
        embed.add_field(
            name="🔎 Funil",
            value=(
                f"Candidatos do AniList (já com nota/popularidade/episódios/ano): **{r['candidatos']}**\n"
                f"Dados incompletos: **{d['dados_incompletos']}**\n"
                f"Prequel pendente: **{d['prequel_pendente']}**\n"
                f"Muito vistos no servidor: **{d['muito_visto']}**\n"
                f"✅ Válidos: **{len(validos)}**"
            ),
            inline=False,
        )
        if r["total_usuarios"] == 0:
            embed.add_field(
                name="⚠️ Servidor sem listas",
                value=f"Nenhum usuário com {RAID_MIN_ENTRIES}+ entries (ignorados por poucas entries: "
                      f"{r['ignorados']}): a regra de \"metade do servidor\" não filtrou nada.",
                inline=False,
            )
        else:
            embed.add_field(
                name="👥 Base do servidor",
                value=f"{r['total_usuarios']} usuário(s) contam como referência "
                      f"({RAID_MIN_ENTRIES}+ entries); {r['ignorados']} ignorado(s) por terem menos",
                inline=False,
            )

        if validos:
            linhas = [
                f"• **{nome(a)}** — nota {a['averageScore']}, {a['episodes']} eps, pop {pop(a)}"
                + (f", {nv:.0f}% não viram" if nv is not None else "")
                for a, nv in validos[:10]
            ]
            if len(validos) > 10:
                linhas.append(f"… e mais {len(validos) - 10}")
            embed.add_field(name="🎯 Válidos", value="\n".join(linhas)[:1024], inline=False)
        if r["quase"]:
            quase = sorted(r["quase"], key=lambda x: x[1])[:5]
            linhas = [f"• {nome(a)} — {pct:.0f}% já viram" for a, pct in quase]
            embed.add_field(name="🚫 Quase entraram (muito vistos)", value="\n".join(linhas)[:1024],
                            inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

        # Mensagem em Components V2 não aceita embed junto, então a prévia vai numa mensagem à parte.
        if validos:
            anime, nao_viu = random.choice(validos)
            minutos, recompensa, prazo, mult_nota = _calcular_oferta(anime, 0)
            recompensa = round(recompensa * RAID_MULT)
            dados, extras = await self._card_raid(
                anime, minutos, recompensa, prazo, mult_nota, _fim_inscricoes_iso(), nao_viu
            )
            view = _view_estatica(
                dados, banner=BANNER_RAID, cor=COR_RAID, extras=extras,
                rodape="Prévia de como ficaria a raid de um anime sorteado entre os válidos (sem botão).",
            )
            await interaction.followup.send(view=view, ephemeral=True, **_anexos(BANNER_RAID, dados))

    # ---- /anime_raid_limpar (admin, só para testes) ----
    @app_commands.command(
        name="anime_raid_limpar",
        description="[Admin/teste] Apaga a raid e a pool de anime deste ciclo (não estorna flingers)."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_raid_limpar(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        mes = _chave_ciclo()
        guild_id = interaction.guild_id
        apagadas = await asyncio.to_thread(_limpar_raids_do_mes, guild_id, mes)
        msgs_pool = await asyncio.to_thread(_limpar_pool_do_ciclo, guild_id, mes)
        for chave in (("criar", guild_id), ("fechar", guild_id), ("postar", guild_id)):
            self._raid_retry.pop(chave, None)
        for canal_id, msg_id, dados in apagadas:
            await self._marcar_raid_encerrada(canal_id, msg_id, dados)
        for canal_id, msg_id in msgs_pool:
            canal = await self.util.canal(canal_id)
            if canal is None:
                continue
            try:
                await canal.get_partial_message(msg_id).delete()
            except (discord.HTTPException, AttributeError):
                pass
        if not apagadas and not msgs_pool:
            await interaction.followup.send(
                f"Nada registrado em {mes} neste servidor (nem raid, nem pool com mensagem).",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"🧹 {len(apagadas)} raid(s) e a pool de {mes} apagadas. "
            "Uma pool nova abre sozinha em até 5 minutos, com novos sorteios do bot.",
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(RaidCog(bot))