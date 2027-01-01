"""
Utilitários compartilhados pelos três módulos de anime:
  - anime_quest.py   (quest pessoal: /anime_aleatorio)
  - anime_pedido.py  (pedido da guilda, a cada 4~6h)
  - anime_raid.py    (raid mensal)

Aqui ficam: constantes comuns, funções de banco usadas por mais de um módulo, formatação,
o embed base da quest, o card em Components V2 (quest e pedido da guilda) e a classe
AnimeUtils (sessão HTTP, AniList, sorteio, avisos no Discord).

Modificadores de sorteio (gênero da semana / década sazonal): ver cogs/utils/modificadores.py.
Aqui eles entram só como o parâmetro opcional `mods` (qualquer objeto com .peso(midia) e
.avisos(midia)), que multiplica o peso do título no sorteio ponderado.

Card em Components V2 (requer discord.py 2.6+): as funções `_dados_card`, `_container_quest`,
`_view_estatica` e `_anexos` montam o visual novo. A capa do anime fica à direita do texto
(Section + Thumbnail); como o Thumbnail sempre é quadrado, a capa é reduzida com o Pillow e
centralizada num quadrado transparente (ver `_capa_quadrada` e `AnimeUtils.capa_quadrada`).
O `_embed_quest` continua aqui, sem mudanças, porque a raid (e o mangá) ainda o reaproveitam.
"""
import asyncio
import json
import random
import re
import sqlite3
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import aiohttp
import discord
from discord.ext import commands
from PIL import Image
from utils.erros import ErroServicoExterno, erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
DB_PATH = "usuarios.db"       # mesmo banco do resto do bot
TABLE = "mal_snapshots"       # tabela dos snapshots do MAL
ANILIST_URL = "https://graphql.anilist.co"
COR_EMBED = 0x2E51A2

# Banners do topo dos cards (Components V2). A pasta é relativa ao diretório de execução do
# bot, igual ao DB_PATH. Se o arquivo não existir, o card sai sem banner (e avisa no log).
ASSETS_DIR = Path("assets")
BANNER_QUEST = "quest_guilda.png"
BANNER_PEDIDO = "pedido_guilda.png"

# Capa do anime no card: vai como anexo (ARQ_CAPA) e aparece à direita do texto. CAPA_LADO é o
# lado do quadrado transparente em px; a capa fica dentro dele, na proporção original
# (ex.: 300 -> capa de ~210x300). Só controla a nitidez: o tamanho na tela é o Discord que define.
ARQ_CAPA = "capa.png"
CAPA_LADO = 300

FLINGERS_POR_MINUTO = 6       # recompensa = minutos totais do anime * isso

# Rede de segurança da verificação de quests/raids. O normal é conferir logo depois de cada
# ciclo do MAL Tracker (evento "mal_ciclo_concluido"), assim a recompensa chega junto com o
# aviso de atualização no chat. Este intervalo só vale se o tracker estiver descarregado ou
# travado; com o tracker funcionando, essa conferência não acha nada novo.
INTERVALO_FALLBACK_MIN = 180

# Quantas quests aceitas (em andamento) cada usuário pode ter ao mesmo tempo por servidor.
# Vale para quests pessoais e pedidos da guilda juntos. A raid mensal NÃO conta aqui.
# Quem compra o item "Slot extra de quest" na loja ganha +1 (ver _max_quests / _max_quests_manga).
MAX_QUESTS_ATIVAS = 3

# Bônus "cata-lixo": abaixo da nota de corte, +0.05x por ponto (0.1 na escala de 10).
# Ex.: nota 55 -> 1 + (65 - 55) * 0.05 = 1.5x
NOTA_CORTE = 65
BONUS_POR_PONTO = 0.05

# Cada quest recusada aumenta a recompensa da próxima oferta do servidor (composto)
# até alguém aceitar uma quest; aí o contador zera (tabela anime_quest_recusas).
# (Pedidos da guilda não mexem nesse contador e não usam esse multiplicador.)
AUMENTO_POR_RECUSA = 1.02

# Bônus "mar de lama": título com mais de PALAVRAS_TITULO_LONGO palavras E gênero Fantasy
# E tag Isekai = multiplicador fixo. Não é afetado por recusas; multiplica com o cata-lixo.
# Vale para anime e mangá (anime_utils e manga_utils usam a mesma função).
MULT_MAR_DE_LAMA = 1.5
PALAVRAS_TITULO_LONGO = 10          # "mais de 10" -> 11+ palavras
GENEROS_MAR_DE_LAMA = {"Fantasy"}   # o anime precisa ter TODOS estes gêneros...
TAGS_MAR_DE_LAMA = {"Isekai"}       # ...e TODAS estas tags (Isekai é tag no AniList, não gênero)
TAG_RANK_MIN = 50                   # relevância mínima da tag no AniList (0-100)

# Peso no sorteio por "plan to watch": cada pessoa (em mal_snapshots, de qualquer servidor)
# com o anime em plan_to_watch aumenta o peso dele em +4% (peso = 1 + 0.04 * contagem).
# O peso só age DENTRO da página de 50 candidatos que foi sorteada.
# Coloque 0 para desligar (volta ao sorteio uniforme).
PESO_POR_PLAN = 0.1

# Canal onde o aviso de quest concluída, os pedidos da guilda e a raid são postados
# (mesmo do /config_canal "MAL Tracker").
CHAVE_CANAL_MAL = "canal_mal"

# Prazo da quest: 2 dias por episódio, com mínimo de 15 dias
# (coloque PRAZO_MINIMO_DIAS = 0 para remover o mínimo).
PRAZO_MINIMO_DIAS = 15
DIAS_POR_EPISODIO = 2

# Piso de popularidade (nº de usuários com o anime na lista do AniList).
# Se não houver resultado com o piso, o código tenta de novo sem ele.
POPULARIDADE_MIN = {"TV": 5000, "MOVIE": 3000, "OVA": 1500, "ONA": 1500, "SPECIAL": 1500}

# duração -> (mínimo, máximo) de episódios, ambos inclusivos
DURACOES = {
    "one_cour":    (1, 15),
    "two_cour":    (16, 30),
    "longo":       (31, 50),
    "muito_longo": (51, 100000),
}

POR_PAGINA = 50               # candidatos por requisição ao AniList (máx. do AniList)
PAGINA_MAXIMA = 100           # o AniList não entrega além de ~5000 resultados (100 x 50)
MAX_CONSULTAS = 8             # nº máx. de requisições ao AniList por faixa de popularidade

# Relações que exigem que o anime relacionado já tenha sido visto.
RELACOES_EXIGIDAS = {"PREQUEL", "PARENT"}

# Formatos em que o sorteio dá prioridade a títulos "únicos" (sem ligação com outros animes).
# OVAs costumam ser side story/extra de série de TV; esses só saem se não houver nenhum único.
# Para estender a SPECIAL, basta incluir "SPECIAL" aqui.
FORMATOS_PRIORIDADE_UNICOS = {"OVA"}

# Relações com outros ANIMES toleradas num título "único" (versão alternativa e "outros").
RELACOES_TOLERADAS_UNICO = {"ALTERNATIVE", "OTHER"}

# plan_to_watch fora da equação: pode ser recomendado
STATUS_IGNORADOS = {"plan_to_watch"}

# Tabela onde o /mal_entrar guarda quem está registrado em cada servidor.
# Preencha com o nome da tabela e das colunas para que o autocomplete (e a
# validação) mostrem só usuários do servidor atual. Com REGISTRO_TABELA = None
# valem todos os usuários do MAL que estão em mal_snapshots (sem filtro de servidor).
REGISTRO_TABELA = "mal_usuarios"
REGISTRO_COL_USERNAME = "username"
REGISTRO_COL_GUILD = "guild_id"
# Coluna da REGISTRO_TABELA com o id do Discord dono da conta do MAL (preenchida pelo
# /mal_entrar). Com ela, as quests pessoais, os pedidos da guilda e a raid descobrem a conta
# sozinhos, sem pedir o usuário do MAL. Com None, o bot volta a pedir o usuário.
REGISTRO_COL_DISCORD = "discord"

# `pageInfo.total` e `lastPage` do AniList NÃO são precisos (ver docs.anilist.co, seção
# "PageInfo Degradation"), então a query só pede `hasNextPage`.
# $genre, $startMin, $startMax e $minScore só são enviados quando usados
# (variável não enviada = filtro ignorado pelo AniList).
# startDate { year } serve para o modificador sazonal (década) no sorteio ponderado.
# coverImage { extraLarge } alimenta a capa do card (o Pillow reduz a imagem).
QUERY = """
query ($ids: [Int], $format: MediaFormat, $minEp: Int, $maxEp: Int, $minPop: Int, $maxPop: Int, $minScore: Int, $genre: String, $startMin: FuzzyDateInt, $startMax: FuzzyDateInt, $page: Int, $perPage: Int) {
  Page(page: $page, perPage: $perPage) {
    pageInfo { hasNextPage }
    media(
      type: ANIME
      format: $format
      episodes_greater: $minEp
      episodes_lesser: $maxEp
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
      episodes
      duration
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


# ------------------------------- BANCO ---------------------------------
# As tabelas/colunas são criadas pelas migrations:
#   - anime_quests (V00X), coluna cooldown_pago (V00Z) e coluna origem (V010)
#   - anime_quest_recusas (V00Y)
#   - anime_pedidos_guilda e anime_pedido_agenda (V010)
#   - anime_raids e anime_raid_participantes (V011)
#   - modificadores_sazonais (V014)
#   - mal_usuarios.discord (V011 da série do MAL Tracker)
#
# status da quest: oferecida -> aceita -> completa | vencida | abandonada
#                            -> recusada | expirada (oferta sem resposta)
#
# Aqui ficam só as funções usadas por mais de um módulo. As exclusivas de cada módulo
# estão no próprio arquivo (anime_quest.py, anime_pedido.py, anime_raid.py).

def _agora() -> str:
    """Timestamp UTC no mesmo formato do banco (2026-04-06T14:36:04+00:00)."""
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _prazo_dias(episodios: int) -> int:
    return max(PRAZO_MINIMO_DIAS, episodios * DIAS_POR_EPISODIO)


def _mult_nota(nota: int | None) -> float:
    """Multiplicador cata-lixo: nota 55 -> 1.5x, nota >= 65 (ou sem nota) -> 1.0x."""
    if not nota or nota >= NOTA_CORTE:
        return 1.0
    return 1 + (NOTA_CORTE - nota) * BONUS_POR_PONTO


def _mult_mar_de_lama(midia: dict) -> float:
    """
    1.5x se o título tem mais de 10 palavras E tem o gênero Fantasy E a tag Isekai
    (com rank >= TAG_RANK_MIN); senão 1.0x. Serve para anime e mangá (usa só title,
    genres e tags). Conta as palavras do título em inglês e do romaji e usa o maior.
    """
    titulos = (midia.get("title") or {}).values()
    palavras = max((len(t.split()) for t in titulos if t), default=0)
    if palavras <= PALAVRAS_TITULO_LONGO:
        return 1.0

    generos = set(midia.get("genres") or [])
    if not GENEROS_MAR_DE_LAMA <= generos:
        return 1.0

    tags_fortes = {
        t.get("name") for t in (midia.get("tags") or [])
        if (t.get("rank") or 0) >= TAG_RANK_MIN
    }
    if not TAGS_MAR_DE_LAMA <= tags_fortes:
        return 1.0

    return MULT_MAR_DE_LAMA


def _calcular_oferta(anime: dict, recusas: int) -> tuple[int, int, int, float]:
    """(minutos, recompensa, prazo_dias, mult_nota) de um anime sorteado."""
    minutos = anime["episodes"] * anime["duration"]
    mult_nota = _mult_nota(anime["averageScore"])
    recompensa = round(
        minutos * FLINGERS_POR_MINUTO * mult_nota * _mult_mar_de_lama(anime)
        * (AUMENTO_POR_RECUSA ** recusas)
    )
    return minutos, recompensa, _prazo_dias(anime["episodes"]), mult_nota


def _canal_mal(guild_id: int) -> int | None:
    """ID do canal configurado para o MAL Tracker neste servidor (guild_config)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT valor FROM guild_config WHERE guild_id = ? AND chave = ?",
            (guild_id, CHAVE_CANAL_MAL),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _status_do_snapshot(raw) -> str | None:
    """Extrai o status do JSON do snapshot, tolerando estruturas diferentes."""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if "status" in data:
        return data["status"]
    for chave in ("list_status", "my_list_status"):
        if isinstance(data.get(chave), dict):
            return data[chave].get("status")
    return None


def _mal_registrado_no_servidor(username: str, guild_id: int) -> bool:
    """O username do MAL está registrado neste servidor? (sempre True sem REGISTRO_TABELA)"""
    if not REGISTRO_TABELA:
        return True
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT 1 FROM {REGISTRO_TABELA} "
            f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_USERNAME} = ? COLLATE NOCASE",
            (guild_id, username),
        ).fetchone()
    conn.close()
    return row is not None


def _mal_do_discord(discord_id: int, guild_id: int) -> str | None:
    """Usuário do MAL registrado por este usuário do Discord (None se não der para descobrir)."""
    if not (REGISTRO_TABELA and REGISTRO_COL_DISCORD):
        return None
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
            f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_DISCORD} = ? LIMIT 1",
            (guild_id, discord_id),
        ).fetchone()
    conn.close()
    return row[0] if row else None


def _contas_do_discord(discord_id: int, guild_id: int) -> list[str]:
    """Todas as contas do MAL/AniList vinculadas a este Discord no servidor."""
    if not (REGISTRO_TABELA and REGISTRO_COL_DISCORD):
        return []
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"SELECT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
            f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_DISCORD} = ? ORDER BY rowid",
            (guild_id, discord_id),
        ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def _dono_da_conta(username: str, guild_id: int) -> tuple[str, int | None] | None:
    """(username como está no banco, discord_id ou None) ou None se não estiver cadastrada."""
    if not (REGISTRO_TABELA and REGISTRO_COL_DISCORD):
        return None
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            f"SELECT {REGISTRO_COL_USERNAME}, {REGISTRO_COL_DISCORD} FROM {REGISTRO_TABELA} "
            f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_USERNAME} = ? COLLATE NOCASE",
            (guild_id, username),
        ).fetchone()
    conn.close()
    return (row[0], row[1]) if row else None


def _resolver_conta(discord_id: int, guild_id: int,
                    informado: str | None) -> tuple[str | None, str | None]:
    """
    Decide qual conta do MAL/AniList usar numa quest. Retorna (username, None) ou
    (None, mensagem_de_erro). Bloqueante: use asyncio.to_thread.
      - sem `informado`: usa a conta vinculada ao Discord (com mais de uma, pede para escolher);
      - com `informado`: só aceita conta sem dono ou que seja da própria pessoa.
    """
    if informado:
        informado = informado.strip()
        achada = _dono_da_conta(informado, guild_id)
        if achada is None:
            return informado, None   # a checagem de registro do comando responde
        username, dono = achada
        if dono is not None and dono != discord_id:
            return None, f"❌ A conta **{username}** está vinculada a outra pessoa."
        return username, None

    contas = _contas_do_discord(discord_id, guild_id)
    if not contas:
        return None, ("⚠️ Você não tem conta do MAL/AniList vinculada. "
                      "Use o `/mal_entrar` (ou peça a um admin para vincular a sua).")
    if len(contas) > 1:
        lista = ", ".join(f"**{c}**" for c in contas)
        return None, f"Você tem mais de uma conta vinculada ({lista}). Escolha uma no campo `usuario`."
    return contas[0], None


# Contas com a grafia cadastrada, para um nome digitado de qualquer jeito (o próprio nome entra
# também). Use em "username IN (...)", passando o nome 2x: um COLLATE NOCASE direto em
# mal_snapshots anula o índice (username, tipo) e lê a tabela toda.
SQL_GRAFIAS_DA_CONTA = "SELECT username FROM mal_usuarios WHERE username = ? COLLATE NOCASE UNION SELECT ?"


def _ids_vistos(username: str) -> tuple[list[int], int, str | None]:
    """
    Retorna (ids_excluidos, total_na_lista, ultima_atualizacao).
    Função bloqueante: chame via asyncio.to_thread.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"SELECT item_id, snapshot, updated_at FROM {TABLE} "
            f"WHERE username IN ({SQL_GRAFIAS_DA_CONTA}) AND tipo = 'anime'",
            (username, username),
        ).fetchall()
    conn.close()

    ids = []
    ultima = None
    for item_id, snapshot, updated_at in rows:
        if updated_at and (ultima is None or updated_at > ultima):
            ultima = updated_at
        if _status_do_snapshot(snapshot) in STATUS_IGNORADOS:
            continue
        try:
            ids.append(int(item_id))
        except (TypeError, ValueError):
            continue
    return ids, len(rows), ultima


def _ids_dropados(username: str, tipo: str) -> set[int]:
    """Ids do MAL que o usuário dropou; tipo = 'anime' ou 'manga'. Bloqueante."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            f"SELECT item_id, snapshot FROM {TABLE} "
            f"WHERE username IN ({SQL_GRAFIAS_DA_CONTA}) AND tipo = ?",
            (username, username, tipo),
        ).fetchall()
    conn.close()
    return {int(i) for i, snapshot in rows if str(i).isdecimal() and _status_do_snapshot(snapshot) == "dropped"}


def _usuario_registrado(discord_id: int, guild_id: int) -> bool:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM usuarios WHERE id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    return row is not None


def _raids_ativas(discord_id: int, guild_id: int) -> list[tuple]:
    """
    Raids em andamento do usuário: (titulo, mal_id, recompensa, expira_em).
    Fica aqui (e não em anime_raid.py) porque o /anime_quests, do módulo de quests, também lista as raids.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT r.titulo, r.mal_id, r.recompensa, p.expira_em "
            "FROM anime_raid_participantes p JOIN anime_raids r ON r.id = p.raid_id "
            "WHERE p.discord_id = ? AND p.guild_id = ? AND p.status = 'aceita' "
            "AND p.expira_em > ? ORDER BY p.entrou_em",
            (discord_id, guild_id, _agora()),
        ).fetchall()
    conn.close()
    return rows


def _contar_plan(mal_ids: list[int], tipo: str, status_plan: str) -> dict[int, int]:
    """
    {mal_id: quantas pessoas têm o item em plan_to_watch/plan_to_read} (todos os usuários
    de mal_snapshots). Itens sem ninguém em plan não aparecem no dict (= contagem 0).
    Função bloqueante: chame via asyncio.to_thread.
    """
    if not mal_ids:
        return {}
    marks = ",".join("?" * len(mal_ids))
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            # item_id é TEXT: comparar como texto usa o índice (tipo, item_id); um CAST o anularia
            f"SELECT item_id, COUNT(*) FROM {TABLE} "
            f"WHERE tipo = ? AND item_id IN ({marks}) "
            "AND COALESCE(json_extract(snapshot, '$.status'), "
            "             json_extract(snapshot, '$.list_status.status'), "
            "             json_extract(snapshot, '$.my_list_status.status')) = ? "
            "GROUP BY 1",
            (tipo, *map(str, mal_ids), status_plan),
        ).fetchall()
    conn.close()
    return {int(item_id): n for item_id, n in rows}


def _ordem_ponderada(media: list[dict], contagem: dict[int, int], mods=None) -> list[dict]:
    """
    Embaralha a lista com pesos (Efraimidis-Spirakis): cada item recebe a chave
    random() ** (1 / peso) e a lista é ordenada de forma decrescente. Peso maior = mais
    chance de vir primeiro. Peso = (1 + PESO_POR_PLAN * nº de pessoas em plan_to_watch)
    multiplicado pelo modificador semanal/sazonal do título (`mods.peso(midia)`, se houver).
    Com PESO_POR_PLAN = 0, contagem vazia e sem mods, equivale a um embaralhamento uniforme.
    """
    def chave(m):
        peso = 1 + PESO_POR_PLAN * contagem.get(m.get("idMal"), 0)
        if mods:
            peso *= mods.peso(m)
        return random.random() ** (1 / peso)
    return sorted(media, key=chave, reverse=True)


def _slot_extra(discord_id: int, guild_id: int) -> int:
    """
    1 se o usuário comprou o item "Slot extra de quest" na loja deste servidor, senão 0.
    O item é de compra única e vale para anime E mangá (tabela quest_slots_extras, V013).
    Função bloqueante: chame via asyncio.to_thread.
    """
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    return 1 if row else 0


def _max_quests(discord_id: int, guild_id: int) -> int:
    """Limite de quests de ANIME ativas deste usuário (base + slot extra da loja). Bloqueante."""
    return MAX_QUESTS_ATIVAS + _slot_extra(discord_id, guild_id)


def _max_quests_conn(conn: sqlite3.Connection, discord_id: int, guild_id: int,
                     base: int = MAX_QUESTS_ATIVAS) -> int:
    """
    Igual a _max_quests, mas usando uma conexão já aberta. Use dentro de transações
    (ex.: BEGIN IMMEDIATE ao aceitar quest/pedido). Para mangá, passe base=MAX_QUESTS_ATIVAS_MANGA.
    """
    row = conn.execute(
        "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
        (discord_id, guild_id),
    ).fetchone()
    return base + (1 if row else 0)


# ------------------------------ FORMATAÇÃO ------------------------------
def _fmt_minutos(m: int) -> str:
    h, mi = divmod(m, 60)
    if h and mi:
        return f"{h}h {mi}min"
    return f"{h}h" if h else f"{mi}min"


def _fmt_data(iso: str) -> str:
    return datetime.fromisoformat(iso).strftime("%d/%m/%Y")


def _fmt_venc(expira_em: str | None) -> str:
    """' (vence <t:...:R>)' para mensagens, ou '' se não houver prazo."""
    if not expira_em:
        return ""
    return f" (vence <t:{int(datetime.fromisoformat(expira_em).timestamp())}:R>)"


def _fmt_dias_restantes(expira_em: str | None) -> str:
    """'12 dias restantes', '1 dia restante' ou 'menos de 1 dia' (arredonda para cima)."""
    if not expira_em:
        return "sem prazo"
    seg = (datetime.fromisoformat(expira_em) - datetime.now(timezone.utc)).total_seconds()
    if seg < 86400:
        return "menos de 1 dia"
    dias = int(-(-seg // 86400))
    return f"{dias} dia restante" if dias == 1 else f"{dias} dias restantes"


def _embed_quest(anime: dict, minutos: int, recompensa: int, prazo: int,
                 ultima: str | None, mult_nota: float = 1.0, recusas: int = 0,
                 filtros: list[str] | None = None, custo: int = 0,
                 rerolls: int = 0, total_rerolls: int = 0, mods=None) -> discord.Embed:
    """Embed base da quest (formato antigo). A raid ainda reaproveita e troca título/cor/rodapé.
    A quest pessoal e o pedido da guilda agora usam `_container_quest` (Components V2).
    `mods` (opcional): modificadores do sorteio; mostra os que este anime cumpre."""
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    romaji = anime["title"]["romaji"]
    nota = anime["averageScore"]
    link_mal = f"https://myanimelist.net/anime/{anime['idMal']}"

    embed = discord.Embed(title=f"📜 Quest: {titulo}", url=link_mal, color=COR_EMBED)
    if romaji and romaji != titulo:
        embed.description = f"*{romaji}*"
    embed.add_field(name="Formato", value=anime["format"], inline=True)
    embed.add_field(name="Episódios", value=f"{anime['episodes']} × {anime['duration']}min", inline=True)
    embed.add_field(name="Tempo total", value=_fmt_minutos(minutos), inline=True)
    embed.add_field(name="Nota (AniList)", value=f"{nota}/100" if nota else "Sem nota", inline=True)
    embed.add_field(name="🏆 Recompensa", value=f"**{recompensa:,}** flingers".replace(",", "."), inline=True)
    embed.add_field(name="⏳ Prazo", value=f"{prazo} dias", inline=True)

    bonus = []
    if mult_nota > 1:
        bonus.append(f"⭐ Cata-lixo (nota {nota}): ×{mult_nota:.2f}")
    if _mult_mar_de_lama(anime) > 1:
        bonus.append(f"🌊 Mar de lama (título longo + isekai + fantasia): ×{MULT_MAR_DE_LAMA:.2f}")
    if recusas:
        bonus.append(f"📈 {recusas} recusa(s) seguida(s): ×{AUMENTO_POR_RECUSA ** recusas:.2f}")
    if bonus:
        embed.add_field(name="Bônus", value="\n".join(bonus), inline=False)

    if mods:
        avisos = mods.avisos(anime)
        if avisos:
            embed.add_field(name="🎲 Modificadores do sorteio", value="\n".join(avisos), inline=False)

    if filtros:
        embed.add_field(
            name="💸 Filtros pagos",
            value="\n".join(filtros) + f"\nCusto: **{custo}** flingers",
            inline=False,
        )

    if anime.get("genres"):
        embed.add_field(name="Gêneros", value=", ".join(anime["genres"][:5]), inline=False)
    embed.add_field(
        name="Links",
        value=f"[MyAnimeList]({link_mal}) • [AniList]({anime['siteUrl']})",
        inline=False
    )
    if anime["coverImage"]["large"]:
        embed.set_thumbnail(url=anime["coverImage"]["large"])

    rodape = "Aceite e marque como Completed no MAL para receber."
    if ultima:
        rodape += f" • lista sincronizada em {ultima[:10]}"
    if rerolls:
        rodape += f" • rerolls: {rerolls}/{total_rerolls}"
    embed.set_footer(text=rodape)
    return embed


# ------------------- CARD EM COMPONENTS V2 (quest e pedido) -------------------
# O card é um Container com, de cima para baixo: banner do bot (galeria de mídia), título e
# informações em texto com a capa à direita (Section + Thumbnail), linha, botões (opcional)
# e rodapé. Para poder reconstruir o card em qualquer estado
# (oferecida, aceita, recusada, expirada) sem depender de embed, o conteúdo fica num dict
# "dados" (ver _dados_card). A mensagem em V2 não aceita `content`/`embed`: tudo vai na view.
# O dict pode ganhar "capa_png" (bytes do PNG pronto, ver AnimeUtils.capa_quadrada): é ele que
# faz a capa aparecer, e precisa ser reenviado como anexo em toda edição (ver _anexos).

_RE_EMOJI = re.compile(
    "[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+"
)


def _sem_emoji(texto: str) -> str:
    """Tira emojis do texto (os avisos de modificadores, por exemplo, vêm com emoji)."""
    return _RE_EMOJI.sub("", texto).strip()


def _fmt_flingers(valor: int) -> str:
    return f"{valor:,}".replace(",", ".")


def _dados_card(anime: dict, minutos: int, recompensa: int, prazo: int,
                mult_nota: float = 1.0, recusas: int = 0,
                filtros: list[str] | None = None, custo: int = 0, mods=None) -> dict:
    """Converte o anime do AniList + oferta calculada no dict que alimenta o card.
    A capa pronta para o Thumbnail ("capa_png") é preenchida pelo chamador, com
    `await util.capa_quadrada(dados["capa"])`, porque envolve baixar a imagem."""
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    romaji = anime["title"]["romaji"]
    nota = anime["averageScore"]

    bonus = []
    if mult_nota > 1:
        bonus.append(f"Cata-lixo (nota {nota}): ×{mult_nota:.2f}")
    if _mult_mar_de_lama(anime) > 1:
        bonus.append(f"Mar de lama (título longo + isekai + fantasia): ×{MULT_MAR_DE_LAMA:.2f}")
    if recusas:
        bonus.append(f"{recusas} recusa(s) seguida(s): ×{AUMENTO_POR_RECUSA ** recusas:.2f}")

    modificadores = []
    if mods:
        modificadores = [_sem_emoji(a) for a in (mods.avisos(anime) or [])]

    capa = anime.get("coverImage") or {}
    return {
        "titulo": titulo,
        "romaji": romaji if romaji and romaji != titulo else None,
        "link_mal": f"https://myanimelist.net/anime/{anime['idMal']}",
        "link_anilist": anime.get("siteUrl"),
        # URL da capa (extraLarge quando houver; o Pillow reduz)
        "capa": capa.get("extraLarge") or capa.get("large"),
        "formato": anime["format"],
        "episodios": f"{anime['episodes']} × {anime['duration']}min",
        "tempo": _fmt_minutos(minutos),
        "nota": f"{nota}/100" if nota else "Sem nota",
        "recompensa": recompensa,
        "prazo": prazo,
        "bonus": bonus,
        "modificadores": modificadores,
        "filtros": [_sem_emoji(f) for f in (filtros or [])],
        "custo": custo,
        "generos": ", ".join((anime.get("genres") or [])[:5]),
    }


def _dados_card_lite(titulo: str, mal_id: int, formato: str, minutos: int,
                     recompensa: int, prazo: int) -> dict:
    """
    Versão reduzida do dict do card, montada só com o que o banco guarda (usada para
    reconstruir um pedido da guilda depois de reiniciar o bot: sem capa, nota, gêneros etc.).
    """
    return {
        "titulo": titulo,
        "link_mal": f"https://myanimelist.net/anime/{mal_id}",
        "formato": formato,
        "tempo": _fmt_minutos(minutos),
        "recompensa": recompensa,
        "prazo": prazo,
    }


def _capa_quadrada(raw: bytes, lado: int = CAPA_LADO) -> bytes:
    """
    Reduz a capa mantendo a proporção e centraliza num quadrado transparente de `lado` px.
    O Thumbnail do Discord sempre mostra a imagem quadrada; assim a parte visível da capa
    fica na proporção original. Função bloqueante: chame via asyncio.to_thread.
    Para encostar a capa na borda direita, use (lado - img.width, ...) no paste.
    """
    img = Image.open(BytesIO(raw)).convert("RGBA")
    img.thumbnail((lado, lado), Image.LANCZOS)
    tela = Image.new("RGBA", (lado, lado), (0, 0, 0, 0))
    tela.paste(img, ((lado - img.width) // 2, (lado - img.height) // 2))
    saida = BytesIO()
    tela.save(saida, "PNG", optimize=True)
    return saida.getvalue()


def _banner_existe(nome: str) -> bool:
    return (ASSETS_DIR / nome).is_file()


def _anexo_banner(nome: str, edicao: bool = False) -> dict:
    """
    (Mantido para quem ainda usa só o banner, como a raid.) kwargs com o arquivo do banner
    para `send`/`followup.send` (file=...) ou, com edicao=True, para `edit`/`edit_message`/
    `edit_original_response` (attachments=[...]). Vazio se o arquivo não existir.
    Os cards com capa usam `_anexos`.
    """
    if not _banner_existe(nome):
        print(f"[AnimeQuest] Banner não encontrado: {ASSETS_DIR / nome}")
        return {}
    arquivo = discord.File(ASSETS_DIR / nome, filename=nome)
    return {"attachments": [arquivo]} if edicao else {"file": arquivo}


def _anexos(banner: str | None, d: dict, edicao: bool = False) -> dict:
    """
    kwargs com os arquivos do card (banner + capa) para `send`/`followup.send` (files=[...])
    ou, com edicao=True, para `edit`/`edit_message`/`edit_original_response` (attachments=[...]).
    Em edições os arquivos são reenviados para os `attachment://` do card continuarem valendo.
    Os BytesIO são criados a cada chamada, porque o discord.File consome o buffer ao enviar.
    Vazio se não houver nenhum arquivo (o card então sai sem banner e sem capa).
    """
    arquivos = []
    if banner:
        if _banner_existe(banner):
            arquivos.append(discord.File(ASSETS_DIR / banner, filename=banner))
        else:
            print(f"[AnimeQuest] Banner não encontrado: {ASSETS_DIR / banner}")
    if d.get("capa_png"):
        arquivos.append(discord.File(BytesIO(d["capa_png"]), filename=ARQ_CAPA))
    if not arquivos:
        return {}
    return {"attachments": arquivos} if edicao else {"files": arquivos}


def _container_quest(d: dict, *, banner: str | None = None, cor: int = COR_EMBED,
                     rodape: str | None = None, acoes: discord.ui.ActionRow | None = None,
                     extras: list[str] | None = None) -> discord.ui.Container:
    """
    Monta o card (Container) a partir do dict `d` (ver _dados_card / _dados_card_lite), de
    cima para baixo: banner do bot > [título + informações | capa à direita] > linha >
    botões > rodapé.
    A capa vai como Thumbnail de uma Section (lado direito do texto). Como o Thumbnail sempre
    aparece quadrado, `d["capa_png"]` traz a capa já reduzida e centralizada num quadrado
    transparente (ver _capa_quadrada), o que mantém a proporção original. Sem `capa_png`
    (ex.: pedido reconstruído após reiniciar o bot), o texto sai sem imagem.
    Campos ausentes no dict são simplesmente omitidos (capa e banner_anilist, por exemplo).
    O dict pode trazer "rotulo_episodios" e "rotulo_tempo" para trocar os rótulos (o mangá usa
    "Volumes" / "Leitura estimada"); sem eles valem "Episódios" / "Tempo total".
      banner: nome do arquivo em ASSETS_DIR (precisa ser enviado junto: ver _anexos)
      cor:    cor da barra lateral do card
      rodape: texto pequeno no fim do card
      acoes:  ActionRow com os botões (None = card sem botões)
      extras: linhas de texto extras no fim das informações (ex.: "Aceito por")
    """
    card = discord.ui.Container(accent_colour=discord.Colour(cor))

    if banner and _banner_existe(banner):
        card.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{banner}")))

    # título: "###" é um nível abaixo do "##" anterior (mais um nível seria **negrito** comum)
    titulo = d["titulo"].replace("[", "(").replace("]", ")")
    cabecalho = f"### [{titulo}]({d['link_mal']})" if d.get("link_mal") else f"### {titulo}"
    if d.get("romaji"):
        cabecalho += f"\n-# {d['romaji']}"

    # informações principais (formato/episódios/tempo, nota/recompensa/prazo)
    linha1 = [f"**Formato:** {d['formato']}"] if d.get("formato") else []
    if d.get("episodios"):
        linha1.append(f"**{d.get('rotulo_episodios', 'Episódios')}:** {d['episodios']}")
    if d.get("tempo"):
        linha1.append(f"**{d.get('rotulo_tempo', 'Tempo total')}:** {d['tempo']}")
    linha2 = []
    if d.get("nota"):
        linha2.append(f"**Nota (AniList):** {d['nota']}")
    if d.get("recompensa") is not None:
        linha2.append(f"**Recompensa:** {_fmt_flingers(d['recompensa'])} flingers")
    if d.get("prazo"):
        linha2.append(f"**Prazo:** {d['prazo']} dias")
    blocos = [l for l in ("  •  ".join(linha1), "  •  ".join(linha2)) if l]
    info = ["\n".join(blocos)] if blocos else []

    if d.get("bonus"):
        info.append("**Bônus**\n" + "\n".join(d["bonus"]))
    if d.get("modificadores"):
        info.append("**Modificadores do sorteio**\n" + "\n".join(d["modificadores"]))
    if d.get("filtros"):
        info.append("**Filtros pagos**\n" + "\n".join(d["filtros"])
                    + f"\nCusto: **{d.get('custo', 0)}** flingers")
    if d.get("generos"):
        info.append(f"**Gêneros:** {d['generos']}")
    if d.get("link_mal"):
        links = f"[MyAnimeList]({d['link_mal']})"
        if d.get("link_anilist"):
            links += f" • [AniList]({d['link_anilist']})"
        info.append(f"**Links:** {links}")
    if extras:
        info.extend(extras)

    # título + informações à esquerda, capa à direita
    textos = [discord.ui.TextDisplay(cabecalho)]
    if info:
        textos.append(discord.ui.TextDisplay("\n\n".join(info)))
    if d.get("capa_png"):
        card.add_item(discord.ui.Section(
            *textos, accessory=discord.ui.Thumbnail(f"attachment://{ARQ_CAPA}")
        ))
    else:
        for t in textos:
            card.add_item(t)

    # fim do card: linha, botões e rodapé
    card.add_item(discord.ui.Separator())
    if acoes is not None:
        card.add_item(acoes)
    if rodape:
        card.add_item(discord.ui.TextDisplay(f"-# {rodape}"))
    return card


def _view_estatica(d: dict, **kwargs) -> discord.ui.LayoutView:
    """View só de exibição (sem botões) com o card: usada nos estados finais da mensagem."""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(_container_quest(d, **kwargs))
    return view


def _rodape_quest(ultima: str | None, rerolls: int = 0, total_rerolls: int = 0) -> str:
    """Rodapé da oferta de quest (o mesmo texto do embed antigo, sem emoji)."""
    rodape = "Aceite e marque como Completed no MAL para receber."
    if ultima:
        rodape += f" • lista sincronizada em {ultima[:10]}"
    if rerolls:
        rodape += f" • rerolls: {rerolls}/{total_rerolls}"
    return rodape


# ------------------------------ CLASSE -------------------------------
class AnimeUtils:
    """
    Parte "com estado" dos utilitários: sessão HTTP, consultas/sorteio no AniList e envio de
    mensagens no Discord. Cada cog cria a sua instância (self.util = AnimeUtils(bot)), chama
    `await self.util.iniciar()` no cog_load e `await self.util.fechar()` no cog_unload.
    """

    # Usados na contagem de "plan to watch" (MangaUtils sobrescreve os dois).
    TIPO_PLAN = "anime"
    STATUS_PLAN = "plan_to_watch"

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.session: aiohttp.ClientSession | None = None

    async def iniciar(self):
        self.session = aiohttp.ClientSession()

    async def fechar(self):
        if self.session:
            await self.session.close()
            self.session = None

    # ---- Discord ----
    async def dm(self, discord_id: int, texto: str):
        try:
            user = self.bot.get_user(discord_id) or await self.bot.fetch_user(discord_id)
            await user.send(texto)
        except discord.Forbidden:
            pass  # DM fechada
        except (discord.HTTPException, aiohttp.ClientError, OSError) as e:
            # não propaga: quem chama ainda tem outras DMs e anúncios já pagos para enviar
            erros.registrar(e, "ao enviar uma DM", usuario=discord_id)

    async def canal(self, canal_id: int):
        """Canal pelo id (cache ou API); None se não existir/sem acesso."""
        canal = self.bot.get_channel(canal_id)
        if canal is None:
            try:
                canal = await self.bot.fetch_channel(canal_id)
            except discord.HTTPException as e:
                erros.registrar(e, "ao buscar um canal", canal=canal_id)
                return None
        return canal

    async def avisar_canal(self, guild_id: int, texto: str):
        """Posta no canal configurado como canal_mal (se houver)."""
        canal_id = await asyncio.to_thread(_canal_mal, guild_id)
        if not canal_id:
            return  # canal_mal não configurado
        canal = await self.canal(canal_id)
        if canal is None:
            return
        try:
            await canal.send(texto)
        except discord.HTTPException as e:
            erros.registrar(e, "ao avisar no canal do MAL", guild=guild_id, canal=canal_id)

    async def capa_quadrada(self, url: str | None) -> bytes | None:
        """Baixa a capa e devolve o PNG pronto para o Thumbnail (None se falhar)."""
        if not url:
            return None
        try:
            async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                raw = await resp.read()
            return await asyncio.to_thread(_capa_quadrada, raw)
        except Exception as e:
            erros.registrar(e, "Falha ao preparar a capa")
            return None

    # ---- AniList ----
    async def consulta(self, variables: dict) -> dict:
        """
        Uma página da busca. Tenta até 3 vezes em: 429 (respeita Retry-After),
        5xx, timeout e erro de conexão. Erros 4xx e erros de GraphQL (query
        inválida) falham na hora — repetir não adianta.
        """
        ultimo_erro: Exception | None = None
        for tentativa in range(1, 4):
            try:
                async with self.session.post(
                    ANILIST_URL,
                    json={"query": QUERY, "variables": variables},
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
                        raise ErroServicoExterno(f"AniList HTTP {resp.status}")  # não repete
                    body = await resp.json()
                    if "errors" in body:
                        raise ErroServicoExterno(body["errors"])                 # não repete
                    return body["data"]["Page"]
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo_erro = e
                await asyncio.sleep(1.5 * tentativa)
        raise ErroServicoExterno(f"AniList indisponível: {ultimo_erro!r}")

    @staticmethod
    def prequel_pendente(anime: dict, vistos: set[int]) -> bool:
        """True se o anime tem prequel/série principal que o usuário não viu."""
        edges = (anime.get("relations") or {}).get("edges") or []
        for edge in edges:
            if edge["relationType"] not in RELACOES_EXIGIDAS:
                continue
            node = edge["node"]
            if node.get("type") != "ANIME":
                continue
            id_mal = node.get("idMal")
            if id_mal is None:
                continue  # não dá pra verificar, deixa passar
            if id_mal not in vistos:
                return True
        return False

    @staticmethod
    def eh_unico(anime: dict) -> bool:
        """
        True se o anime não tem relação com nenhum outro ANIME, exceto as de
        RELACOES_TOLERADAS_UNICO (versão alternativa, "outros"). Relações com mangá/novel
        (adaptação/fonte) não contam, pois só nós do tipo ANIME são avaliados.
        """
        edges = (anime.get("relations") or {}).get("edges") or []
        for edge in edges:
            node = edge.get("node") or {}
            if node.get("type") != "ANIME":
                continue
            if edge.get("relationType") not in RELACOES_TOLERADAS_UNICO:
                return False
        return True

    async def sortear(self, ids: list[int], formato: str, min_eps: int, max_eps: int,
                      genero: str | None = None, inicio_data: int | None = None,
                      fim_data: int | None = None, excluir: list[int] | None = None,
                      mods=None, dropados: set[int] = frozenset()):
        """
        Retorna o anime sorteado ou None. `genero` é o valor do AniList (ex. "Action");
        `inicio_data`/`fim_data` são datas FuzzyDateInt (YYYYMMDD, exclusivas) já resolvidas
        pelo chamador a partir da década. Quando None, o filtro não é aplicado.
        `excluir` são mal_ids já oferecidos (reroll/pedidos): saem da busca, mas NÃO contam
        como "vistos" na checagem de prequel (rejeitar um anime não é ter assistido).
        `dropados` são os que o usuário largou: continuam fora da busca (estão em `ids`), mas
        também não contam como vistos, para não sair a sequência de algo que ele dropou.
        `mods` são os modificadores semanal/sazonal (cogs/utils/modificadores.py): aumentam o
        peso dos títulos que cumprem o gênero da semana / a década sazonal. None = sem eles.
        Nos formatos de FORMATOS_PRIORIDADE_UNICOS (OVA), a 1ª passada só aceita títulos
        únicos; se não houver nenhum, a 2ª passada aceita qualquer um.
        """
        vistos = set(ids) - dropados
        base = {
            "ids": ids + (excluir or []),
            "format": formato,
            "minEp": min_eps - 1,  # episodes_greater = "maior que"
            "maxEp": max_eps + 1,  # episodes_lesser  = "menor que"
            "perPage": POR_PAGINA,
        }
        # Só envia as variáveis dos filtros pagos quando usados (ausente = sem filtro).
        if genero:
            base["genre"] = genero
        if inicio_data is not None:
            base["startMin"] = inicio_data
        if fim_data is not None:
            base["startMax"] = fim_data

        # Em OVA: 1º só títulos únicos (com piso e depois sem piso); se não achar nenhum,
        # repete tudo aceitando qualquer um.
        passadas = (True, False) if formato in FORMATOS_PRIORIDADE_UNICOS else (False,)
        for somente_unicos in passadas:
            # 1º com o piso de popularidade; se não render nenhum anime VÁLIDO, sem o piso.
            # dict.fromkeys tira o duplicado quando o piso do formato já é 0.
            for piso in dict.fromkeys((POPULARIDADE_MIN.get(formato, 0), 0)):
                anime = await self._sortear_com_piso(
                    base, piso, vistos, formato, min_eps, max_eps, mods, somente_unicos
                )
                if anime:
                    return anime
        return None

    async def _contagem_plan(self, media: list[dict]) -> dict[int, int]:
        """{mal_id: nº de pessoas em plan_to_watch} para os candidatos da página."""
        if not PESO_POR_PLAN:
            return {}
        ids = [m["idMal"] for m in media if m.get("idMal") is not None]
        return await asyncio.to_thread(_contar_plan, ids, self.TIPO_PLAN, self.STATUS_PLAN)

    def _escolher(self, media: list[dict], vistos: set[int], descartes: dict,
                  contagem: dict[int, int] | None = None, mods=None,
                  somente_unicos: bool = False):
        """
        Primeiro anime válido da lista ou None. A ordem é aleatória PONDERADA: quanto mais
        gente com o anime em plan_to_watch (`contagem`) e quanto mais modificadores ele
        cumprir (`mods`), maior a chance de ele vir primeiro.
        Com `somente_unicos`, descarta animes ligados a outros animes (ver eh_unico).
        """
        for anime in _ordem_ponderada(media, contagem or {}, mods):
            # sem idMal não dá pra checar se já viu
            if anime.get("idMal") is None:
                descartes["sem_idMal"] += 1
                continue
            # sem duração/episódios não dá pra calcular a recompensa
            if not anime.get("duration") or not anime.get("episodes"):
                descartes["sem_duracao"] += 1
                continue
            if somente_unicos and not self.eh_unico(anime):
                descartes["nao_unico"] += 1
                continue
            if self.prequel_pendente(anime, vistos):
                descartes["prequel_nao_visto"] += 1
                continue
            return anime
        return None

    async def _sortear_com_piso(self, base: dict, piso: int, vistos: set[int],
                                formato: str, min_eps: int, max_eps: int, mods=None,
                                somente_unicos: bool = False):
        """
        Sorteia um anime válido numa faixa de popularidade SEM confiar no total do AniList
        (que não é preciso): descobre o fim real das páginas pelas próprias respostas.
        """
        vars_ = {**base, "minPop": piso}
        descartes = {"sem_idMal": 0, "sem_duracao": 0, "prequel_nao_visto": 0, "nao_unico": 0}
        cache: dict[int, list[dict]] = {}   # página -> candidatos já baixados
        anime_escolhido = None
        consultas = 0
        limite = PAGINA_MAXIMA     # palpite do fim; o AniList não informa o total real
        filtros_log = "".join(f", {k}={base[k]}" for k in ("genre", "startMin", "startMax") if k in base)

        def log(resultado: str):
            print(f"[AnimeQuest] {formato} {min_eps}-{max_eps} eps, popularidade>{piso}{filtros_log}, "
                  f"únicos={somente_unicos}, {len(vistos)} excluídos -> {consultas} consulta(s), "
                  f"fim real <= página {limite}, {resultado}, descartes: {descartes}")

        # 1ª consulta: página 1. Vazia = nenhum candidato nesta faixa; sem próxima = página única.
        resp = await self.consulta({**vars_, "page": 1})
        consultas += 1
        if not resp["media"]:
            limite = 0
            log("faixa vazia")
            return None
        cache[1] = resp["media"]
        if not resp["pageInfo"]["hasNextPage"]:
            limite = 1

        tentadas: set[int] = set()
        while True:
            disponiveis = [p for p in range(1, limite + 1) if p not in tentadas]
            if not disponiveis:
                break
            pagina = random.choice(disponiveis)
            tentadas.add(pagina)

            if pagina in cache:                       # página 1 já foi baixada
                media = cache[pagina]
            else:
                if consultas >= MAX_CONSULTAS:
                    break
                vars_["page"] = pagina
                resp = await self.consulta(vars_)
                consultas += 1
                media = resp["media"]
                if not media:
                    limite = min(limite, pagina - 1)  # passou do fim: a última página real é anterior
                    continue
                if not resp["pageInfo"]["hasNextPage"]:
                    limite = min(limite, pagina)      # esta é a última página real

            contagem = await self._contagem_plan(media)
            anime_escolhido = self._escolher(media, vistos, descartes, contagem, mods, somente_unicos)
            if anime_escolhido:
                break

        # Orçamento de consultas esgotado sem achar nada: a página 1 já está em mãos,
        # então usa ela como último recurso em vez de falhar com candidatos disponíveis.
        if not anime_escolhido and 1 not in tentadas:
            contagem = await self._contagem_plan(cache[1])
            anime_escolhido = self._escolher(cache[1], vistos, descartes, contagem, mods, somente_unicos)

        log("OK" if anime_escolhido else "sem candidato válido")
        return anime_escolhido


async def setup(bot: commands.Bot):
    """Este arquivo não tem cog. O setup vazio só evita erro se o seu loader carregar todo arquivo da pasta."""
    pass