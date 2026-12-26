"""
Raid mensal por votação (pool): tudo que é igual em anime e mangá.

- `ConfigRaid`: valores e textos que mudam de um tipo para o outro (preenchido em anime_raid.py e
  manga_raid.py, onde ficam as configurações para editar).
- `RaidBanco`: acesso às tabelas {tipo}_raid_pool, _itens, _votos, {tipo}_raids e _participantes.
- `RaidBase`: o cog, com o loop, a votação, a apuração, a inscrição, o pagamento e os cards. Cada tipo
  herda dele, declara os comandos (nome e descrição mudam) e implementa os poucos métodos do fim.

COMO FUNCIONA: durante o ciclo os usuários sugerem títulos (custa `custo_adicionar`) e o bot põe
`bot_itens` sorteados. Todo dia às `hora_msg` a pool é postada no canal do MAL Tracker com um menu
para votar. O 1º voto de cada um no ciclo é grátis; os seguintes custam cada vez mais (ver
`custo_voto`) e podem ir todos no mesmo título.

CICLO: começa no dia `dia_inicio` às `hora_inicio` (fuso RAID_TZ) e termina no mesmo momento do mês
seguinte. No fim, o mais votado (empate = sorteio) vira a raid do mês, com inscrições por
`dias_inscricao` dias e prazo individual para concluir, e uma nova pool abre.

A raid não ocupa vaga de quest nem mexe no cooldown. Conclusão: o MAL Tracker chama `conferir_raids`
antes de montar os cards e junta a recompensa ao card de "Completou"; só o que ficar sem card é
anunciado à parte por `anunciar_pagas`.
"""
import asyncio
import random
import sqlite3
import time
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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
    TABLE,
    _agora,
    _anexos,
    _banner_existe,
    _canal_mal,
    _fmt_data,
    _fmt_flingers,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _status_do_snapshot,
    _usuario_registrado,
)
from cogs.utils.conclusao_utils import CardsConclusao, texto_abandono
from utils.erros import ErroServicoExterno, erros

RAID_TZ = "America/Sao_Paulo"
INTERVALO_RAID_MIN = 5          # de quanto em quanto tempo o loop confere pool/raid
COR_RAID = 0xE74C3C
COR_RAID_ENCERRADA = 0x95A5A6
BANNER_RAID = "raid_guilda.png"  # fica em assets/ (ver ASSETS_DIR em anime_utils)


@dataclass
class ConfigRaid:
    # ---- Identidade do tipo ----
    tipo: str                       # "anime" | "manga": coluna `tipo` e prefixo das tabelas
    nome: str                       # "anime" | "mangá" (nos textos)
    utils: type                     # AnimeUtils | MangaUtils
    status_plan: set[str]           # status que não contam como visto/lido
    col_tamanho: str                # coluna da pool: "episodios" | "volumes"
    col_medida: str                 # coluna da raid: "minutos" | "volumes"
    campo_tamanho: str              # campo do AniList: "episodes" | "volumes"
    chave_modulo: str               # liga/desliga por servidor (guild_config)

    # ---- Funções do tipo (anime_utils / manga_utils) ----
    ids_consumidos: Callable        # lista do usuário fora do plan
    calcular_oferta: Callable       # (título, recusas) -> medida, recompensa, prazo, mult_nota
    dados_card: Callable
    dados_card_lite: Callable
    container: Callable
    view_estatica: Callable

    # ---- AniList ----
    query_por_mal: str
    query_busca: str
    formato: str

    # ---- Sorteio do bot ----
    nota_min: int                   # nota do AniList ESTRITAMENTE acima disso
    pop_min: int                    # nº de usuários com o título na lista do AniList
    pop_max: int | None             # teto de popularidade (None = sem teto)
    tam_min: int                    # episódios ou volumes, inclusive
    tam_max: int
    ano_min: int | None             # ano de estreia, inclusive (None = sem limite)
    ano_max: int | None
    min_entries: int                # só quem tem pelo menos isso na lista (fora do plan) conta como
                                    # referência em "o servidor já viu/leu"

    # ---- Textos ----
    log: str                        # "AnimeRaid" | "MangaRaid"
    do_tipo: str                    # "" | " de mangá": "raid{do_tipo} do mês"
    unidade: str                    # "eps" | "vols"
    unidade_longa: str              # "episódios" | "volumes"
    viram: str                      # "viram" | "leram"
    viu: str                        # "viu" | "leu"
    vistos: str                     # "vistos" | "lidos"
    concluiu: str                   # DM de conclusão: "completou" | "leu"
    ja_na_lista: str                # recusa de quem já tem o título na lista
    lista_de: str                   # "lista" | "lista de mangás"
    funil: str                      # o que o AniList já filtrou (comando de teste)

    max_paginas: int = 6            # páginas de 50 candidatos baixadas do AniList
    max_fracao_vistos: float = 0.5  # só entra se menos disso do servidor já viu/leu
    mult: float = 1.5               # multiplicador da recompensa (1.0 = igual às quests)

    # ---- Ciclo ----
    dia_inicio: int = 1             # dia do mês em que o ciclo vira (use de 1 a 28)
    hora_inicio: int = 12           # hora (0-23) em que o ciclo vira nesse dia
    dias_inscricao: int = 2         # inscrições abertas por esses dias a partir da virada
    inscricao_min_horas: int = 24   # se o bot atrasar, duram pelo menos isso a partir de agora
    retry_min: int = 30             # se algo falhar (AniList, canal...), tenta de novo em tantos minutos

    # ---- Pool / votação ----
    custo_adicionar: int = 3000     # flingers para sugerir um título
    bot_itens: int = 2              # quantos o bot sorteia para cada pool
    max_itens: int = 25             # máximo na pool (limite do menu do Discord)
    max_por_usuario: int | None = None   # sugestões por usuário no ciclo (None = sem limite)
    hora_msg: int = 12              # hora (0-23) da mensagem diária com a pool
    permitir_sequencias: bool = False    # False = sugestão com prequel/série principal é recusada
    voto_custo_2: int = 1000        # custo do 2º voto do usuário no ciclo (o 1º é grátis)
    voto_custo_3: int = 5000        # custo do 3º voto
    voto_mult: int = 5              # do 4º em diante: custo anterior x isto

    # Não mudar: mensagens já publicadas usam estes ids para achar o botão e o menu.
    @property
    def id_participar(self) -> str:
        return f"{self.tipo}_raid:participar"

    @property
    def id_votar(self) -> str:
        return f"{self.tipo}_raid_pool:votar"

    @property
    def id_meus_votos(self) -> str:
        return f"{self.tipo}_raid_pool:meus_votos"

    @property
    def cmd_adicionar(self) -> str:
        return f"raid_{self.tipo}_adicionar"

    # ---- Ciclo ----
    def chave_ciclo(self, agora: datetime | None = None) -> str:
        """
        Chave 'AAAA-MM' do ciclo em andamento. O ciclo do mês M vai de dia_inicio/M às hora_inicio
        até o mesmo momento de M+1; antes disso ainda vale o ciclo anterior.
        """
        agora = agora or datetime.now(ZoneInfo(RAID_TZ))
        ref = agora - timedelta(days=self.dia_inicio - 1, hours=self.hora_inicio)
        return ref.strftime("%Y-%m")

    def limites_ciclo(self, chave: str) -> tuple[datetime, datetime]:
        """(início, fim) do ciclo 'AAAA-MM', no fuso da raid."""
        tz = ZoneInfo(RAID_TZ)
        ano, mes = (int(x) for x in chave.split("-"))
        prox_ano, prox_mes = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
        return (datetime(ano, mes, self.dia_inicio, self.hora_inicio, tzinfo=tz),
                datetime(prox_ano, prox_mes, self.dia_inicio, self.hora_inicio, tzinfo=tz))

    def fim_ciclo_iso(self, chave: str) -> str:
        return _iso_utc(self.limites_ciclo(chave)[1])

    def fim_inscricoes_iso(self) -> str:
        """Fim das inscrições da raid publicada na virada do ciclo (nunca menos de inscricao_min_horas)."""
        inicio, _ = self.limites_ciclo(self.chave_ciclo())
        agora = datetime.now(ZoneInfo(RAID_TZ))
        return _iso_utc(max(inicio + timedelta(days=self.dias_inscricao),
                            agora + timedelta(hours=self.inscricao_min_horas)))

    def fim_inscricoes_manual_iso(self) -> str:
        """Raid publicada na mão (comando admin): janela contada a partir de agora."""
        return _iso_utc(datetime.now(timezone.utc) + timedelta(days=self.dias_inscricao))

    # ---- Custos ----
    def custo_voto(self, n: int) -> int:
        """Custo do n-ésimo voto do usuário no ciclo (n começa em 1): 0, 1.000, 5.000, 25.000, 125.000..."""
        if n <= 1:
            return 0
        if n == 2:
            return self.voto_custo_2
        return self.voto_custo_3 * self.voto_mult ** (n - 3)

    def txt_precos(self) -> str:
        return (f"1º voto grátis • 2º: {_fmt_flingers(self.voto_custo_2)} • "
                f"3º: {_fmt_flingers(self.voto_custo_3)} • "
                f"depois ×{self.voto_mult} a cada voto • sugerir {self.nome}: /{self.cmd_adicionar} "
                f"({_fmt_flingers(self.custo_adicionar)} flingers)")


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _titulo(midia: dict) -> str:
    return midia["title"]["english"] or midia["title"]["romaji"]


# ------------------------------- BANCO ---------------------------------
class RaidBanco:
    """
    Tabelas da raid de um tipo. Tudo aqui é bloqueante: chamar com asyncio.to_thread.

    {tipo}_raid_pool: aberta -> encerrada (fim_em = fim da votação). UNIQUE (guild_id, mes).
    {tipo}_raid_pool_itens: origem 'usuario' | 'bot'. {tipo}_raid_pool_votos: 1 linha por voto.
    {tipo}_raids: aberta -> encerrada. expira_em = fim das INSCRIÇÕES.
    {tipo}_raid_participantes: aceita -> completa | vencida | abandonada (prazo individual).
    """

    def __init__(self, cfg: ConfigRaid):
        self.cfg = cfg
        self.pool, self.itens = f"{cfg.tipo}_raid_pool", f"{cfg.tipo}_raid_pool_itens"
        self.votos = f"{cfg.tipo}_raid_pool_votos"
        self.raids, self.participantes = f"{cfg.tipo}_raids", f"{cfg.tipo}_raid_participantes"

    @staticmethod
    def _db() -> sqlite3.Connection:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    # ---- Referência do servidor (sorteio do bot) ----
    def contagem_vistos(self, guild_id: int) -> tuple[Counter, int, int]:
        """
        (quantos usuários do servidor já viram/leram cada mal_id, total que conta, ignorados).
        Tudo menos o plan conta. Só entram na conta os usuários com pelo menos `min_entries` assim:
        quem tem pouca coisa na lista não é referência, porque a maioria dos títulos ele não vai ter
        visto de qualquer jeito. Quem ficou abaixo do mínimo vai para o 3º valor (ignorados); quem
        nunca sincronizou a lista não entra em nenhum dos dois.
        """
        contagem: Counter = Counter()
        total = ignorados = 0
        with closing(self._db()) as conn:
            if REGISTRO_TABELA:
                usernames = conn.execute(
                    f"SELECT DISTINCT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
                    f"WHERE {REGISTRO_COL_GUILD} = ?", (guild_id,)
                ).fetchall()
            else:
                usernames = conn.execute(
                    f"SELECT DISTINCT username FROM {TABLE} WHERE tipo = ?", (self.cfg.tipo,)
                ).fetchall()

            for (username,) in usernames:
                rows = conn.execute(
                    # sem COLLATE NOCASE: ele anula o índice (username, tipo) e lê a tabela toda por usuário
                    f"SELECT item_id, snapshot FROM {TABLE} "
                    "WHERE username = ? AND tipo = ?", (username, self.cfg.tipo)
                ).fetchall()
                if not rows:
                    continue  # lista nunca sincronizada: não entra na conta
                consumidos = []
                for item_id, snapshot in rows:
                    if _status_do_snapshot(snapshot) in self.cfg.status_plan:
                        continue
                    try:
                        consumidos.append(int(item_id))
                    except (TypeError, ValueError):
                        continue
                if len(consumidos) < self.cfg.min_entries:
                    ignorados += 1
                    continue
                total += 1
                contagem.update(consumidos)
        return contagem, total, ignorados

    def mal_ids_raids(self, guild_id: int) -> list[int]:
        """mal_ids de raids anteriores do servidor (não repetir)."""
        with closing(self._db()) as conn:
            return [int(r[0]) for r in conn.execute(
                f"SELECT mal_id FROM {self.raids} WHERE guild_id = ?", (guild_id,))]

    # ---- Pool ----
    def guildas_ativas(self) -> list[tuple[int, int]]:
        """(guild_id, canal_id) com canal_mal configurado e módulo da raid ativo."""
        ativas = []
        with closing(self._db()) as conn:
            canais = conn.execute(
                "SELECT guild_id, CAST(valor AS INTEGER) FROM guild_config WHERE chave = ?",
                (CHAVE_CANAL_MAL,),
            ).fetchall()
            for guild_id, canal_id in canais:
                if not canal_id:
                    continue
                modulo = conn.execute(
                    "SELECT valor FROM guild_config WHERE guild_id = ? AND chave = ?",
                    (guild_id, self.cfg.chave_modulo),
                ).fetchone()
                if modulo is not None and int(modulo[0]) == 0:
                    continue
                ativas.append((guild_id, canal_id))
        return ativas

    def guildas_com_pool(self, mes: str) -> set[int]:
        """Servidores que já têm pool (de qualquer status) neste ciclo."""
        with closing(self._db()) as conn:
            return {r[0] for r in conn.execute(f"SELECT guild_id FROM {self.pool} WHERE mes = ?", (mes,))}

    def _inserir_item(self, conn: sqlite3.Connection, pool_id: int, item: dict, *, ignorar: bool = False):
        conn.execute(
            f"INSERT {'OR IGNORE ' if ignorar else ''}INTO {self.itens} "
            f"(pool_id, mal_id, titulo, formato, {self.cfg.col_tamanho}, nota, popularidade, origem, "
            " adicionado_por, adicionado_em) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (pool_id, item["mal_id"], item["titulo"], item["formato"], item["tamanho"], item["nota"],
             item["popularidade"], item["origem"], item["adicionado_por"], _agora()),
        )

    def criar_pool(self, guild_id: int, canal_id: int, mes: str, fim_em: str,
                   itens: list[dict]) -> int | None:
        """Cria a pool do ciclo com os itens do bot. None se o servidor já tinha pool neste ciclo."""
        with closing(self._db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute(f"SELECT 1 FROM {self.pool} WHERE guild_id = ? AND mes = ?",
                            (guild_id, mes)).fetchone():
                return None
            pool_id = conn.execute(
                f"INSERT INTO {self.pool} (guild_id, canal_id, mes, status, criada_em, fim_em) "
                "VALUES (?, ?, ?, 'aberta', ?, ?)", (guild_id, canal_id, mes, _agora(), fim_em),
            ).lastrowid
            for item in itens:
                self._inserir_item(conn, pool_id, item, ignorar=True)
            conn.commit()
            return pool_id

    def _aberta(self, conn: sqlite3.Connection, guild_id: int) -> sqlite3.Row | None:
        return conn.execute(
            f"SELECT * FROM {self.pool} WHERE guild_id = ? AND status = 'aberta' AND fim_em > ? "
            "ORDER BY id DESC LIMIT 1", (guild_id, _agora()),
        ).fetchone()

    def pool_aberta(self, guild_id: int) -> dict | None:
        """
        Pool com votação em andamento (status aberta e dentro do prazo) do SERVIDOR, ou None.
        Não confundir com `pool_por_apurar`, que recebe o id da pool.
        """
        with closing(self._db()) as conn:
            row = self._aberta(conn, guild_id)
        return dict(row) if row else None

    def pools_vencidas(self) -> list[dict]:
        """Pools ainda 'aberta' cujo ciclo acabou: precisam ser apuradas."""
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {self.pool} WHERE status = 'aberta' AND fim_em <= ?", (_agora(),))]

    def pools_para_postar(self, hoje: str) -> list[dict]:
        """Pools abertas que ainda não tiveram a mensagem de `hoje` (AAAA-MM-DD, fuso da raid)."""
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT * FROM {self.pool} WHERE status = 'aberta' AND fim_em > ? "
                "AND (ultima_msg_dia IS NULL OR ultima_msg_dia != ?)", (_agora(), hoje))]

    def itens_pool(self, pool_id: int) -> list[dict]:
        """Itens da pool com a contagem de votos de cada um. `tamanho` = episódios ou volumes."""
        with closing(self._db()) as conn:
            return [dict(r) for r in conn.execute(
                f"SELECT i.id, i.mal_id, i.titulo, i.formato, i.{self.cfg.col_tamanho} AS tamanho, "
                "i.nota, i.popularidade, i.origem, i.adicionado_por, COUNT(v.id) AS votos "
                f"FROM {self.itens} i LEFT JOIN {self.votos} v ON v.item_id = i.id "
                "WHERE i.pool_id = ? GROUP BY i.id ORDER BY i.id", (pool_id,))]

    def registrar_msg_pool(self, pool_id: int, msg_id: int, dia: str) -> int | None:
        """Guarda a mensagem do dia e devolve o id da anterior (para apagar), se houver."""
        with closing(self._db()) as conn:
            row = conn.execute(f"SELECT ultima_msg_id FROM {self.pool} WHERE id = ?", (pool_id,)).fetchone()
            conn.execute(f"UPDATE {self.pool} SET ultima_msg_id = ?, ultima_msg_dia = ? WHERE id = ?",
                         (msg_id, dia, pool_id))
            conn.commit()
            return row["ultima_msg_id"] if row else None

    def pool_por_apurar(self, pool_id: int) -> bool:
        with closing(self._db()) as conn:
            return conn.execute(
                f"SELECT 1 FROM {self.pool} WHERE id = ? AND status = 'aberta'", (pool_id,)
            ).fetchone() is not None

    def marcar_pool_encerrada(self, pool_id: int):
        with closing(self._db()) as conn:
            conn.execute(f"UPDATE {self.pool} SET status = 'encerrada' WHERE id = ?", (pool_id,))
            conn.commit()

    def forcar_fim_pool(self, guild_id: int) -> dict | None:
        """Admin: encerra a votação da pool aberta agora (fim_em = agora). Devolve a pool ou None."""
        with closing(self._db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                f"SELECT * FROM {self.pool} WHERE guild_id = ? AND status = 'aberta' "
                "ORDER BY id DESC LIMIT 1", (guild_id,),
            ).fetchone()
            if not row:
                return None
            agora = _agora()
            conn.execute(f"UPDATE {self.pool} SET fim_em = ? WHERE id = ?", (agora, row["id"]))
            conn.commit()
            return {**dict(row), "fim_em": agora}

    def adicionar_item(self, guild_id: int, discord_id: int, item: dict, custo: int) -> str:
        """
        Cobra `custo` flingers e põe o título na pool aberta. Tudo numa transação: se algo falhar,
        nada é cobrado. Retorna "ok", "sem_pool", "pool_cheia", "duplicado", "limite_usuario" ou "sem_saldo".
        """
        with closing(self._db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            pool = self._aberta(conn, guild_id)
            if not pool:
                return "sem_pool"
            pid = pool["id"]
            if conn.execute(f"SELECT COUNT(*) FROM {self.itens} WHERE pool_id = ?",
                            (pid,)).fetchone()[0] >= self.cfg.max_itens:
                return "pool_cheia"
            if conn.execute(f"SELECT 1 FROM {self.itens} WHERE pool_id = ? AND mal_id = ?",
                            (pid, item["mal_id"])).fetchone():
                return "duplicado"
            if self.cfg.max_por_usuario is not None and conn.execute(
                f"SELECT COUNT(*) FROM {self.itens} WHERE pool_id = ? AND adicionado_por = ?",
                (pid, discord_id),
            ).fetchone()[0] >= self.cfg.max_por_usuario:
                return "limite_usuario"
            if not self._cobrar(conn, guild_id, discord_id, custo):
                return "sem_saldo"
            self._inserir_item(conn, pid, item)
            conn.commit()
            return "ok"

    @staticmethod
    def _cobrar(conn: sqlite3.Connection, guild_id: int, discord_id: int, custo: int) -> bool:
        return conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (custo, discord_id, guild_id, custo),
        ).rowcount == 1

    def _situacao_voto(self, conn: sqlite3.Connection, guild_id: int, discord_id: int,
                       item_id: int) -> dict | None:
        pool = self._aberta(conn, guild_id)
        if not pool:
            return None
        item = conn.execute(
            f"SELECT titulo FROM {self.itens} WHERE id = ? AND pool_id = ?", (item_id, pool["id"])
        ).fetchone()
        n = conn.execute(
            f"SELECT COUNT(*) FROM {self.votos} WHERE pool_id = ? AND discord_id = ?",
            (pool["id"], discord_id),
        ).fetchone()[0]
        return {"pool_id": pool["id"], "titulo": item["titulo"] if item else None,
                "n": n, "custo": self.cfg.custo_voto(n + 1)}

    def info_voto(self, guild_id: int, discord_id: int, item_id: int) -> dict | None:
        """
        Situação do próximo voto do usuário: {pool_id, titulo (None se o item não está na pool),
        n (votos já dados), custo (do próximo)}. None se não há votação aberta.
        """
        with closing(self._db()) as conn:
            return self._situacao_voto(conn, guild_id, discord_id, item_id)

    def votar(self, guild_id: int, discord_id: int, item_id: int,
              custo_esperado: int | None) -> tuple[str, dict | None]:
        """
        Registra um voto e cobra o custo, numa transação. `custo_esperado` é o que o usuário viu na
        confirmação: se o custo real mudou (voto dado em outro lugar), nada é cobrado.
        Retorna ("ok", {titulo, n, custo, proximo}) ou (motivo, info): "sem_pool", "item_invalido",
        "custo_mudou" (info={"custo"}), "sem_saldo" (info={"custo"}).
        """
        with closing(self._db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            info = self._situacao_voto(conn, guild_id, discord_id, item_id)
            if info is None:
                return "sem_pool", None
            if info["titulo"] is None:
                return "item_invalido", None
            custo, n = info["custo"], info["n"]
            if custo_esperado is not None and custo != custo_esperado:
                return "custo_mudou", {"custo": custo}
            if custo and not self._cobrar(conn, guild_id, discord_id, custo):
                return "sem_saldo", {"custo": custo}
            conn.execute(
                f"INSERT INTO {self.votos} (pool_id, item_id, discord_id, custo, votado_em) "
                "VALUES (?, ?, ?, ?, ?)", (info["pool_id"], item_id, discord_id, custo, _agora()),
            )
            conn.commit()
            return "ok", {"titulo": info["titulo"], "n": n + 1, "custo": custo,
                          "proximo": self.cfg.custo_voto(n + 2)}

    def resumo_votos(self, pool_id: int, discord_id: int) -> tuple[int, list[tuple[str, int]]]:
        """(votos dados pelo usuário no ciclo, [(titulo, votos neste titulo)])."""
        with closing(self._db()) as conn:
            detalhe = [tuple(r) for r in conn.execute(
                f"SELECT i.titulo, COUNT(*) FROM {self.votos} v "
                f"JOIN {self.itens} i ON i.id = v.item_id "
                "WHERE v.pool_id = ? AND v.discord_id = ? GROUP BY i.id ORDER BY COUNT(*) DESC",
                (pool_id, discord_id))]
        return sum(q for _, q in detalhe), detalhe

    def limpar_pool_do_ciclo(self, guild_id: int, mes: str) -> list[tuple[int, int]]:
        """SÓ PARA TESTES: apaga a pool do ciclo (itens e votos). Retorna [(canal_id, message_id)]."""
        with closing(self._db()) as conn:
            rows = conn.execute(
                f"SELECT id, canal_id, ultima_msg_id FROM {self.pool} WHERE guild_id = ? AND mes = ?",
                (guild_id, mes),
            ).fetchall()
            for r in rows:
                conn.execute(f"DELETE FROM {self.votos} WHERE pool_id = ?", (r["id"],))
                conn.execute(f"DELETE FROM {self.itens} WHERE pool_id = ?", (r["id"],))
                conn.execute(f"DELETE FROM {self.pool} WHERE id = ?", (r["id"],))
            conn.commit()
            return [(r["canal_id"], r["ultima_msg_id"]) for r in rows if r["ultima_msg_id"]]

    # ---- Raids ----
    def registrar_raid(self, guild_id: int, canal_id: int, message_id: int, mes: str, midia: dict,
                       medida: int, recompensa: int, prazo: int, expira_em: str) -> list[tuple[int, int]]:
        """Registra a raid e encerra as anteriores ainda abertas. Retorna [(canal_id, message_id)]."""
        with closing(self._db()) as conn:
            anteriores = conn.execute(
                f"SELECT canal_id, message_id FROM {self.raids} WHERE guild_id = ? AND status = 'aberta'",
                (guild_id,),
            ).fetchall()
            conn.execute(
                f"UPDATE {self.raids} SET status = 'encerrada' WHERE guild_id = ? AND status = 'aberta'",
                (guild_id,),
            )
            conn.execute(
                f"INSERT INTO {self.raids} "
                f"(guild_id, canal_id, message_id, mes, mal_id, titulo, formato, {self.cfg.col_medida}, "
                " recompensa, prazo_dias, status, criada_em, expira_em) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberta', ?, ?)",
                (guild_id, canal_id, message_id, mes, midia["idMal"], _titulo(midia), midia["format"],
                 medida, recompensa, prazo, _agora(), expira_em),
            )
            conn.commit()
            return [tuple(r) for r in anteriores]

    def raids_para_encerrar(self) -> list[tuple[int, int]]:
        """Raids abertas cujas inscrições acabaram: marca como encerradas e devolve [(canal_id, message_id)]."""
        with closing(self._db()) as conn:
            rows = conn.execute(
                f"SELECT id, canal_id, message_id FROM {self.raids} "
                "WHERE status = 'aberta' AND expira_em <= ?", (_agora(),)
            ).fetchall()
            for r in rows:
                conn.execute(f"UPDATE {self.raids} SET status = 'encerrada' WHERE id = ?", (r["id"],))
            conn.commit()
            return [(r["canal_id"], r["message_id"]) for r in rows]

    def dados_raid(self, message_id: int) -> tuple | None:
        """(titulo, mal_id, formato, medida, recompensa, prazo_dias) da raid desta mensagem, ou None.
        Serve para reconstruir o card quando a raid é encerrada."""
        with closing(self._db()) as conn:
            row = conn.execute(
                f"SELECT titulo, mal_id, formato, {self.cfg.col_medida}, recompensa, prazo_dias "
                f"FROM {self.raids} WHERE message_id = ?", (message_id,)
            ).fetchone()
        return tuple(row) if row else None

    def limpar_raids_do_mes(self, guild_id: int, mes: str) -> list[tuple[int, int, tuple]]:
        """
        SÓ PARA TESTES: apaga as raids do mês (e os participantes), para poder publicar de novo e
        para o título voltar ao sorteio. Não estorna flingers já pagos. Retorna
        [(canal_id, message_id, dados)] das mensagens para o bot encerrar (`dados` = o mesmo de
        `dados_raid`, lido antes de apagar).
        """
        with closing(self._db()) as conn:
            rows = conn.execute(
                f"SELECT id, canal_id, message_id, titulo, mal_id, formato, {self.cfg.col_medida}, "
                f"recompensa, prazo_dias FROM {self.raids} WHERE guild_id = ? AND mes = ?",
                (guild_id, mes),
            ).fetchall()
            for r in rows:
                conn.execute(f"DELETE FROM {self.participantes} WHERE raid_id = ?", (r[0],))
                conn.execute(f"DELETE FROM {self.raids} WHERE id = ?", (r[0],))
            conn.commit()
            return [(r[1], r[2], tuple(r)[3:]) for r in rows]

    def raid_aberta(self, message_id: int) -> int | None:
        """mal_id da raid com inscrições abertas ligada a esta mensagem (None se encerrada)."""
        with closing(self._db()) as conn:
            row = conn.execute(
                f"SELECT mal_id FROM {self.raids} "
                "WHERE message_id = ? AND status = 'aberta' AND expira_em > ?",
                (message_id, _agora()),
            ).fetchone()
        return int(row[0]) if row else None

    def participar(self, message_id: int, discord_id: int, guild_id: int,
                   mal_username: str) -> tuple[str, dict | None]:
        """
        Inscreve o usuário na raid (só enquanto as inscrições estiverem abertas).
        Não olha limite de quests nem cooldown (tabela própria).
        Retorna ("ok", info) ou (motivo, None): "indisponivel" ou "repetida".
        """
        with closing(self._db()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            raid = conn.execute(
                f"SELECT id, titulo, recompensa, prazo_dias FROM {self.raids} "
                "WHERE message_id = ? AND guild_id = ? AND status = 'aberta' AND expira_em > ?",
                (message_id, guild_id, _agora()),
            ).fetchone()
            if not raid:
                return "indisponivel", None
            if conn.execute(
                f"SELECT 1 FROM {self.participantes} WHERE raid_id = ? AND discord_id = ?",
                (raid["id"], discord_id),
            ).fetchone():
                return "repetida", None

            agora = datetime.now(timezone.utc)
            expira = _iso_utc(agora + timedelta(days=raid["prazo_dias"]))
            conn.execute(
                f"INSERT INTO {self.participantes} "
                "(raid_id, discord_id, guild_id, mal_username, status, entrou_em, expira_em) "
                "VALUES (?, ?, ?, ?, 'aceita', ?, ?)",
                (raid["id"], discord_id, guild_id, mal_username, _iso_utc(agora), expira),
            )
            conn.commit()
            return "ok", {"titulo": raid["titulo"], "recompensa": raid["recompensa"], "expira": expira}

    def verificar_raids(self) -> tuple[list[dict], list[dict], list[dict]]:
        """
        Confere os participantes: completou dentro do prazo individual -> credita os flingers; prazo
        estourado -> vencida. As pagas trazem mal_username, mal_id, origem='raid' e tipo (usados pelo
        MAL Tracker para juntar a recompensa ao card de "Completou" e pelo card de conclusão).
        Dropado depois de entrar (e dentro do prazo): a participação vira 'abandonada' sozinha e
        sai em `abandonadas` (dicts com evento="abandonada").
        """
        pagas, vencidas, abandonadas = [], [], []
        with closing(self._db()) as conn:
            parts = conn.execute(
                "SELECT p.id, p.discord_id, p.guild_id, p.mal_username, r.mal_id, r.titulo, "
                "r.recompensa, p.entrou_em, p.expira_em "
                f"FROM {self.participantes} p JOIN {self.raids} r ON r.id = p.raid_id "
                "WHERE p.status = 'aceita'"
            ).fetchall()
            agora = _agora()

            for (pid, discord_id, guild_id, username, mal_id, titulo, recompensa,
                 entrou_em, expira_em) in parts:
                comum = {"discord_id": discord_id, "guild_id": guild_id, "titulo": titulo,
                         "mal_username": username, "mal_id": mal_id, "origem": "raid",
                         "tipo": self.cfg.tipo}
                # try por item: as já pagas têm commit próprio e precisam chegar ao aviso (DM e card)
                try:
                    row = conn.execute(
                        f"SELECT snapshot, updated_at FROM {TABLE} "
                        "WHERE username = ? COLLATE NOCASE AND tipo = ? AND item_id = ?",
                        (username, self.cfg.tipo, int(mal_id)),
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
                            f"UPDATE {self.participantes} SET status = 'completa', concluida_em = ? "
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
                            print(f"[{self.cfg.log}] Participação {pid}: usuário {discord_id} não encontrado "
                                  f"na guild {guild_id}, flingers não creditados")
                            continue
                        conn.commit()
                        pagas.append({**comum, "recompensa": recompensa})

                    elif dropado and no_prazo:
                        # o item foi dropado depois de entrar na raid: abandona sozinho
                        if self._mudar_participacao(conn, pid, "abandonada"):
                            abandonadas.append({**comum, "evento": "abandonada"})

                    elif expira_em and agora > expira_em:
                        if self._mudar_participacao(conn, pid, "vencida"):
                            vencidas.append({"discord_id": discord_id, "titulo": titulo})
                except sqlite3.Error as e:
                    # banco com problema: para aqui e deixa o resto para a próxima rodada
                    conn.rollback()
                    erros.registrar(e, f"Erro ao conferir participação de raid {pid}; o resto fica para a próxima")
                    break
                except Exception as e:
                    conn.rollback()
                    erros.registrar(e, f"Erro ao conferir participação de raid {pid} (pulada nesta rodada)")
        return pagas, vencidas, abandonadas

    def _mudar_participacao(self, conn: sqlite3.Connection, pid: int, status: str) -> bool:
        cur = conn.execute(
            f"UPDATE {self.participantes} SET status = ? WHERE id = ? AND status = 'aceita'", (status, pid))
        conn.commit()
        return cur.rowcount == 1


# ------------------------------- TEXTOS --------------------------------
def escolher_vencedor(pool_id: int, itens: list[dict]) -> dict:
    """Item mais votado. Empate (inclusive 0 voto para todos): sorteio, estável para a mesma pool."""
    topo = max(i["votos"] for i in itens)
    return random.Random(pool_id).choice([i for i in itens if i["votos"] == topo])


def _fmt_anos(ano_min: int | None, ano_max: int | None) -> str:
    """Texto da faixa de estreia: 'qualquer ano', 'até 2000', 'a partir de 1990' ou '1990–2000'."""
    if ano_min is not None and ano_max is not None:
        return f"{ano_min}–{ano_max}" if ano_min != ano_max else str(ano_min)
    if ano_max is not None:
        return f"até {ano_max}"
    if ano_min is not None:
        return f"a partir de {ano_min}"
    return "qualquer ano"


def _por_votos(itens: list[dict]) -> list[dict]:
    """Mais votados primeiro (empate: ordem de entrada)."""
    return sorted(itens, key=lambda x: (-x["votos"], x["id"]))


# --------------------------- MODAL / CONFIRMAÇÃO ---------------------------
class RaidUsuarioMalModal(discord.ui.Modal):
    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "RaidBase", message: discord.Message):
        super().__init__(title=f"Participar da raid{cog.cfg.do_tipo}")
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._participar_raid(interaction, self.message, self.usuario.value.strip())


class ConfirmarVotoView(discord.ui.View):
    """Confirmação (mensagem só da pessoa) para votos que custam flingers."""

    def __init__(self, cog: "RaidBase", user_id: int, item_id: int, custo: int):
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
class RaidBase(commands.Cog):
    """
    Raid mensal de um tipo. As classes filhas definem `cfg` e `banco`, declaram os comandos e
    implementam os métodos da seção "O que muda em cada tipo".
    """

    cfg: ConfigRaid
    banco: RaidBanco

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = self.cfg.utils(bot)
        self.cards = CardsConclusao(bot)          # card de conclusão (cogs/utils/conclusao_utils.py)
        self.view_raid: discord.ui.LayoutView | None = None
        self.view_pool: discord.ui.LayoutView | None = None
        self._raid_retry: dict[object, float] = {}   # chave -> timestamp da próxima tentativa
        self._lock_verificacao = asyncio.Lock()   # uma conferência de raids por vez
        self._lock_apuracao = asyncio.Lock()      # uma apuração de pool por vez (loop x comando)
        self._pools_publicadas: set[int] = set()  # raid já publicada, falta só fechar a pool no banco
        self._lock_msg_pool = asyncio.Lock()      # uma edição da mensagem da pool por vez

    async def cog_load(self):
        await self.util.iniciar()
        # views persistentes: só precisam conter os componentes com os mesmos custom_id; os das
        # mensagens antigas continuam valendo após reiniciar (a mensagem real vem em interaction.message)
        self.view_raid = self._view_raid({"titulo": "Raid"}, [], "", banner=None)
        self.bot.add_view(self.view_raid)
        molde = [{"id": 0, "titulo": "Pool", "votos": 0, "tamanho": 0, "nota": None,
                  "adicionado_por": None}]
        self.view_pool = self._view_pool({"fim_em": _agora()}, molde, banner=None)
        self.bot.add_view(self.view_pool)
        self.raids_mensais.start()
        self.verificar_raids_fallback.start()

    async def cog_unload(self):
        self.raids_mensais.cancel()
        self.verificar_raids_fallback.cancel()
        await self.util.fechar()

    # ---- O que muda em cada tipo ----
    serie_principal = "série principal"   # o que sugerir no lugar de uma sequência

    def _incompleto(self, midia: dict) -> bool:
        """True se faltam no AniList os dados para calcular a recompensa."""
        raise NotImplementedError

    def _completar_dados(self, midia: dict, vencedor: dict):
        """Preenche na mídia vencedora o que o AniList apagou depois que ela entrou na pool."""
        raise NotImplementedError

    def _variaveis_sorteio(self, params: dict) -> dict:
        """Filtros do sorteio que só existem na query deste tipo."""
        raise NotImplementedError

    def _variaveis_busca(self) -> dict:
        """Filtros a mais do autocomplete."""
        return {}

    def _recusa(self, midia: dict) -> str | None:
        """Motivo de recusa por formato, origem, status ou falta de dados (texto para o usuário)."""
        raise NotImplementedError

    def _sortear(self, validos: list[tuple], quantos: int) -> list[tuple]:
        """`quantos` pares (mídia, % que não viu) sem repetir."""
        return random.sample(validos, min(quantos, len(validos)))

    def _detalhe_valido(self, midia: dict) -> str:
        """Complemento de cada linha de "Válidos" no comando de teste."""
        return ""

    # ---- Cards (Components V2) ----
    def _titulo_card(self, titulo: str) -> str:
        return f"RAID{self.cfg.do_tipo} do mês: {titulo}"

    def _view_raid(self, d: dict, extras: list[str], rodape: str,
                   banner: str | None = BANNER_RAID) -> discord.ui.LayoutView:
        """
        View da raid com inscrições abertas: card + botão "Participar". O botão tem custom_id fixo
        e é tratado por `_clicou_raid`, então continua valendo após reiniciar o bot (ver cog_load).
        """
        botao = discord.ui.Button(
            label="Participar da raid", style=discord.ButtonStyle.danger,
            emoji="⚔️", custom_id=self.cfg.id_participar,
        )
        botao.callback = self._clicou_raid
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(self.cfg.container(
            d, banner=banner, cor=COR_RAID, rodape=rodape,
            acoes=discord.ui.ActionRow(botao), extras=extras,
        ))
        return view

    def _linhas_pool(self, itens: list[dict], destaque: int | None = None, compacto: bool = False) -> str:
        """Lista da pool ordenada por votos."""
        linhas = []
        for pos, it in enumerate(_por_votos(itens), 1):
            titulo = discord.utils.escape_markdown(it["titulo"][:45])
            rot = "voto" if it["votos"] == 1 else "votos"
            linha = f"**{pos}.** {titulo} — **{it['votos']}** {rot}"
            if destaque == it["id"]:
                linha = "🏆 " + linha
            if not compacto:
                autor = f"<@{it['adicionado_por']}>" if it.get("adicionado_por") else "o bot"
                nota = f"nota {it['nota']}" if it.get("nota") else "sem nota"
                linha += f"\n-# {it.get('tamanho') or '?'} {self.cfg.unidade} • {nota} • sugerido por {autor}"
            linhas.append(linha)
        return "\n".join(linhas)

    def _view_pool(self, pool: dict, itens: list[dict], *, banner: str | None = BANNER_RAID,
                   aberta: bool = True, destaque: int | None = None) -> discord.ui.LayoutView:
        """
        Card da pool. Aberta: lista + menu de votação + botão "Meus votos". Encerrada (aberta=False):
        só o resultado final, sem componentes. Menu e botão têm custom_id fixo e são tratados por
        `_selecionou_pool` / `_meus_votos`, então valem após reiniciar o bot (ver cog_load).
        """
        cfg = self.cfg
        card = discord.ui.Container(
            accent_colour=discord.Colour(COR_RAID if aberta else COR_RAID_ENCERRADA)
        )
        if banner and _banner_existe(banner):
            card.add_item(discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{banner}")))

        if aberta:
            fim_ts = int(datetime.fromisoformat(pool["fim_em"]).timestamp())
            cabecalho = (
                f"### Votação da raid{cfg.do_tipo} do mês\n"
                f"Escolha o {cfg.nome} da próxima raid. Quando a votação fechar, o mais votado vira a raid.\n"
                f"**Votação encerra:** <t:{fim_ts}:f> (<t:{fim_ts}:R>)"
            )
        else:
            cabecalho = f"### Votação da raid{cfg.do_tipo} encerrada\nResultado final:"
        card.add_item(discord.ui.TextDisplay(cabecalho))

        lista = self._linhas_pool(itens, destaque) if itens else ""
        if len(lista) > 3300:   # limite de texto da mensagem em Components V2
            lista = self._linhas_pool(itens, destaque, compacto=True)
        card.add_item(discord.ui.TextDisplay(
            lista or f"*A pool está vazia. Use `/{cfg.cmd_adicionar}` para sugerir um {cfg.nome}.*"
        ))

        card.add_item(discord.ui.Separator())
        if aberta:
            if itens:
                opcoes = [
                    discord.SelectOption(
                        label=it["titulo"][:100],
                        value=str(it["id"]),
                        description=f"{it['votos']} voto(s) • {it.get('tamanho') or '?'} {cfg.unidade}"[:100],
                    )
                    for it in _por_votos(itens)[:cfg.max_itens]
                ]
                menu = discord.ui.Select(
                    custom_id=cfg.id_votar, placeholder=f"Escolha um {cfg.nome} para votar",
                    min_values=1, max_values=1, options=opcoes,
                )
                menu.callback = self._selecionou_pool
                card.add_item(discord.ui.ActionRow(menu))
            botao = discord.ui.Button(
                label="Meus votos", style=discord.ButtonStyle.secondary,
                emoji="🗳️", custom_id=cfg.id_meus_votos,
            )
            botao.callback = self._meus_votos
            card.add_item(discord.ui.ActionRow(botao))
            card.add_item(discord.ui.TextDisplay(f"-# {cfg.txt_precos()}"))
        else:
            card.add_item(discord.ui.TextDisplay(f"-# O {cfg.nome} vencedor virou a raid do mês."))

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(card)
        return view

    async def _card_raid(self, midia: dict, medida: int, recompensa: int, prazo: int,
                         mult_nota: float, fim_iso: str, nao_viu: float | None,
                         votacao: str | None = None) -> tuple[dict, list[str]]:
        """Dados do card (mesmo formato das quests, já com a capa baixada e reduzida) + linhas extras."""
        d = self.cfg.dados_card(midia, medida, recompensa, prazo, mult_nota)
        d["titulo"] = self._titulo_card(d["titulo"])
        if self.cfg.mult != 1:
            d["bonus"].append(f"Raid do mês: ×{self.cfg.mult:.2f}")
        d["capa_png"] = await self.util.capa_quadrada(d.get("capa"))

        linhas = [votacao] if votacao else []
        if midia.get("popularity"):
            linhas.append(f"**Popularidade:** {midia['popularity']:,}".replace(",", ".") + " usuários")
        if nao_viu is not None:
            linhas.append(f"**Ainda não {self.cfg.viram}:** {nao_viu:.0f}% do servidor")
        fim_ts = int(datetime.fromisoformat(fim_iso).timestamp())
        linhas.append(f"**Inscrições:** até <t:{fim_ts}:f> (<t:{fim_ts}:R>)")
        return d, ["\n".join(linhas)]

    # ---- Verificação das raids ----
    # Igual às quests: roda logo depois de cada ciclo do MAL Tracker, com a rede de segurança
    # (INTERVALO_FALLBACK_MIN) para o caso do tracker estar descarregado ou travado.
    # O MAL Tracker também chama `conferir_raids` ANTES de montar os cards, para juntar a
    # recompensa ao card de "Completou"; o que sobrar sem card passa por `anunciar_pagas`.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    @erros.loop_resistente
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
            pagas, vencidas, abandonadas = await asyncio.to_thread(self.banco.verificar_raids)
        except Exception as e:
            erros.registrar(e, "Erro na verificação")
            return []
        for q in pagas:
            print(f"[{self.cfg.log}] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"⚔️ **Raid concluída!** Você {self.cfg.concluiu} **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
        for q in vencidas:
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da raid{self.cfg.do_tipo} **{q['titulo']}** acabou. Fica para a próxima!"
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
    async def _tentar(self, etapa: str, guild_id: int, agora_ts: float, coro_func, acao: str):
        """Roda uma etapa do loop; se falhar, espera retry_min antes de tentar de novo neste servidor."""
        chave = (etapa, guild_id)
        if self._raid_retry.get(chave, 0) > agora_ts:
            return
        try:
            ok = await coro_func()
        except Exception as e:
            erros.registrar(e, f"{acao} (guild {guild_id})")
            ok = False
        if not ok:
            self._raid_retry[chave] = agora_ts + self.cfg.retry_min * 60

    @tasks.loop(minutes=INTERVALO_RAID_MIN)
    @erros.loop_resistente
    async def raids_mensais(self):
        agora_ts = time.time()

        # 1) fecha as raids cujas inscrições acabaram (tira o botão da mensagem)
        try:
            for canal_id, msg_id in await asyncio.to_thread(self.banco.raids_para_encerrar):
                await self._marcar_raid_encerrada(canal_id, msg_id)
        except Exception as e:
            erros.registrar(e, "Erro ao encerrar raids")

        # 2) apura as pools cujo ciclo acabou: o mais votado vira a raid
        try:
            vencidas = await asyncio.to_thread(self.banco.pools_vencidas)
        except Exception as e:
            erros.registrar(e, "Erro ao ver pools vencidas")
            vencidas = []
        for pool in vencidas:
            async def apurar(pool=pool):
                canal_id = await asyncio.to_thread(_canal_mal, pool["guild_id"]) or pool["canal_id"]
                return await self._fechar_pool(pool, canal_id) != "falhou"
            await self._tentar("fechar", pool["guild_id"], agora_ts, apurar, "Erro ao apurar pool")

        # 3) abre a pool do ciclo atual nos servidores que ainda não têm
        try:
            ativas = await asyncio.to_thread(self.banco.guildas_ativas)
            ciclo = self.cfg.chave_ciclo()
            com_pool = await asyncio.to_thread(self.banco.guildas_com_pool, ciclo)
        except Exception as e:
            erros.registrar(e, "Erro ao ver pools do ciclo")
            return
        fim_iso = self.cfg.fim_ciclo_iso(ciclo)
        for guild_id, canal_id in ativas:
            if guild_id in com_pool:
                continue
            await self._tentar("criar", guild_id, agora_ts,
                               lambda g=guild_id, c=canal_id: self._criar_pool(g, c, ciclo, fim_iso),
                               "Erro ao criar pool")

        # 4) mensagem diária da pool (a partir das hora_msg, uma por dia)
        local = datetime.now(ZoneInfo(RAID_TZ))
        if local.hour < self.cfg.hora_msg:
            return
        hoje = local.strftime("%Y-%m-%d")
        ids_ativos = {g for g, _ in ativas}
        try:
            pools = await asyncio.to_thread(self.banco.pools_para_postar, hoje)
        except Exception as e:
            erros.registrar(e, "Erro ao ver pools para postar")
            return
        for pool in pools:
            if pool["guild_id"] in ids_ativos:
                await self._tentar("postar", pool["guild_id"], agora_ts,
                                   lambda p=pool: self._postar_pool(p, hoje), "Erro ao postar pool")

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
                        raise ErroServicoExterno(f"AniList HTTP {resp.status}")
                    body = await resp.json()
                    if body.get("errors"):
                        raise ErroServicoExterno(body["errors"])
                    return body["data"]
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                ultimo = e
                await asyncio.sleep(1.5 * t)
        raise ErroServicoExterno(f"AniList indisponível: {ultimo!r}")

    async def _buscar_midia(self, mal_id: int) -> dict | None:
        """Título completo (campos do card) pelo id do MAL, ou None se não existir."""
        data = await self._anilist(self.cfg.query_por_mal, {"idMal": mal_id})
        return (data or {}).get("Media")

    # ---- Sorteio do bot ----
    async def _avaliar_raid(self, guild_id: int, *, ignorar_historico: bool = False,
                            permitir_sequencias: bool = False, **ajustes) -> dict:
        """
        Aplica os critérios da raid e devolve o resultado completo (usado pelo sorteio dos itens do
        bot e pelo comando de teste). `ajustes` troca valores da configuração (nota_min, pop_min,
        pop_max, tam_min, tam_max, max_vistos, ano_min, ano_max, paginas); None = o padrão.

        Nota, popularidade, tamanho, ano de estreia e "já foi raid" são filtrados pelo próprio
        AniList. Aqui ficam as regras que dependem do servidor: prequel pendente e fração do
        servidor que já viu/leu.
        """
        cfg = self.cfg
        p = {
            "nota_min": cfg.nota_min, "pop_min": cfg.pop_min, "pop_max": cfg.pop_max,
            "tam_min": cfg.tam_min, "tam_max": cfg.tam_max, "max_vistos": cfg.max_fracao_vistos,
            "ano_min": cfg.ano_min, "ano_max": cfg.ano_max, "paginas": cfg.max_paginas,
            **{k: v for k, v in ajustes.items() if v is not None},
            "ignorar_historico": ignorar_historico, "permitir_sequencias": permitir_sequencias,
        }

        contagem, total, ignorados = await asyncio.to_thread(self.banco.contagem_vistos, guild_id)
        excluir = [] if ignorar_historico else await asyncio.to_thread(self.banco.mal_ids_raids, guild_id)
        base = {"ids": excluir, "format": cfg.formato, "minPop": p["pop_min"], "minScore": p["nota_min"],
                "perPage": POR_PAGINA, **self._variaveis_sorteio(p)}
        if p["pop_max"] is not None:
            base["maxPop"] = p["pop_max"]   # popularity_lesser = "menor que"
        if p["ano_min"] is not None:
            # startDate_greater é exclusivo e FuzzyDateInt é YYYYMMDD: > ano*10000 - 1 = a partir de 01/01
            # do ano (e ainda pega datas só com o ano, que viram YYYY0000)
            base["startMin"] = p["ano_min"] * 10000 - 1
        if p["ano_max"] is not None:
            # startDate_lesser é exclusivo: < (ano+1)0000 = até 31/12 do ano
            base["startMax"] = (p["ano_max"] + 1) * 10000
        candidatos: list[dict] = []
        for pagina in range(1, p["paginas"] + 1):
            resp = await self.util.consulta({**base, "page": pagina})
            candidatos.extend(resp["media"])
            if not resp["pageInfo"]["hasNextPage"]:
                break

        validos: list[tuple[dict, float | None]] = []
        quase: list[tuple[dict, float]] = []   # descartados só por serem muito vistos
        descartes = {"dados_incompletos": 0, "prequel_pendente": 0, "muito_visto": 0}
        for a in candidatos:
            if a.get("idMal") is None or self._incompleto(a):
                descartes["dados_incompletos"] += 1
                continue
            # sequência: nem todos conseguem começar sem o prequel
            if not permitir_sequencias and self.util.prequel_pendente(a, set()):
                descartes["prequel_pendente"] += 1
                continue
            fracao_vista = (contagem[a["idMal"]] / total) if total else None
            if fracao_vista is not None and fracao_vista >= p["max_vistos"]:
                descartes["muito_visto"] += 1
                quase.append((a, fracao_vista * 100))
                continue
            validos.append((a, (1 - fracao_vista) * 100 if fracao_vista is not None else None))

        return {
            "params": p,
            "candidatos": len(candidatos),
            "total_usuarios": total,
            "ignorados": ignorados,
            "historico": len(excluir),
            "descartes": descartes,
            "validos": validos,
            "quase": quase,
        }

    # ---- Pool: criação, mensagem diária, apuração ----
    def _item(self, midia: dict, origem: str, por: int | None) -> dict:
        """Linha da pool a partir da mídia do AniList."""
        return {
            "mal_id": int(midia["idMal"]),
            "titulo": _titulo(midia),
            "formato": midia.get("format"),
            "tamanho": midia.get(self.cfg.campo_tamanho),
            "nota": midia.get("averageScore"),
            "popularidade": midia.get("popularity"),
            "origem": origem,
            "adicionado_por": por,
        }

    async def _criar_pool(self, guild_id: int, canal_id: int, mes: str, fim_iso: str) -> bool:
        """Abre a pool do ciclo com os títulos sorteados pelo bot. Lança exceção se o AniList falhar."""
        cfg = self.cfg
        r = await self._avaliar_raid(guild_id)
        print(f"[{cfg.log}] guild {guild_id}: {r['candidatos']} candidatos, "
              f"{len(r['validos'])} válidos, {r['total_usuarios']} usuários na conta "
              f"({r['ignorados']} ignorados por poucas entries), descartes: {r['descartes']}")
        itens = [self._item(a, "bot", None) for a, _ in self._sortear(r["validos"], cfg.bot_itens)]
        pool_id = await asyncio.to_thread(self.banco.criar_pool, guild_id, canal_id, mes, fim_iso, itens)
        if pool_id is None:
            return True   # outra execução já criou
        if len(itens) < cfg.bot_itens:
            print(f"[{cfg.log}] só {len(itens)} {cfg.nome}(s) do bot couberam nos critérios (guild {guild_id})")
        print(f"[{cfg.log}] pool {mes} aberta (guild {guild_id}) com {len(itens)} item(ns) do bot")
        return True

    async def _postar_pool(self, pool: dict, hoje: str) -> bool:
        """Posta a mensagem do dia com a pool atual e apaga a do dia anterior."""
        canal = await self.util.canal(pool["canal_id"])
        if canal is None:
            print(f"[{self.cfg.log}] canal {pool['canal_id']} inacessível (guild {pool['guild_id']})")
            return False
        itens = await asyncio.to_thread(self.banco.itens_pool, pool["id"])
        view = self._view_pool(pool, itens)
        try:
            msg = await canal.send(
                view=view, allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_RAID, {}),
            )
        except discord.HTTPException as e:
            erros.registrar(e, f"não consegui postar a pool em {pool['canal_id']}")
            return False
        antiga = await asyncio.to_thread(self.banco.registrar_msg_pool, pool["id"], msg.id, hoje)
        if antiga:
            try:
                await canal.get_partial_message(antiga).delete()
            except (discord.HTTPException, AttributeError):
                pass
        return True

    async def _editar_msg_pool(self, pool: dict, itens: list[dict], acao: str, **opcoes):
        """Refaz o card da última mensagem da pool. `opcoes` vai para `_view_pool`."""
        canal = await self.util.canal(pool["canal_id"])
        if canal is None:
            return
        try:
            msg = await canal.fetch_message(pool["ultima_msg_id"])
            nomes = {a.filename for a in msg.attachments}
            view = self._view_pool(pool, itens, banner=BANNER_RAID if BANNER_RAID in nomes else None, **opcoes)
            await msg.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, acao)

    async def _atualizar_msg_pool(self, guild_id: int):
        """Reedita a última mensagem da pool com os votos/itens atuais."""
        async with self._lock_msg_pool:
            pool = await asyncio.to_thread(self.banco.pool_aberta, guild_id)
            if not pool or not pool.get("ultima_msg_id"):
                return
            itens = await asyncio.to_thread(self.banco.itens_pool, pool["id"])
            await self._editar_msg_pool(pool, itens, "ao atualizar a mensagem da pool")

    async def _encerrar_msg_pool(self, pool: dict, itens: list[dict], destaque: int):
        """Troca a última mensagem da pool pelo resultado final (cinza, sem componentes)."""
        if pool.get("ultima_msg_id"):
            await self._editar_msg_pool(pool, itens, "ao encerrar a mensagem da pool",
                                        aberta=False, destaque=destaque)

    async def _fechar_pool(self, pool: dict, canal_id: int, *, manual: bool = False) -> str:
        """
        Apura a pool e publica a raid com o vencedor. Retorna "ok", "vazia" (sem itens: nada a
        publicar, a pool é encerrada), "ja_apurada" (o loop ou o comando chegou antes) ou "falhou"
        (tenta de novo no próximo ciclo do loop).
        """
        async with self._lock_apuracao:
            # confere de novo dentro do lock: a pool recebida pode ter sido apurada na espera
            if not await asyncio.to_thread(self.banco.pool_por_apurar, pool["id"]):
                return "ja_apurada"
            if pool["id"] in self._pools_publicadas:
                await asyncio.to_thread(self.banco.marcar_pool_encerrada, pool["id"])
                return "ja_apurada"
            return await self._apurar_pool(pool, canal_id, manual=manual)

    async def _apurar_pool(self, pool: dict, canal_id: int, *, manual: bool) -> str:
        """Corpo do _fechar_pool (chamar só por ele, que segura o lock)."""
        cfg = self.cfg
        itens = await asyncio.to_thread(self.banco.itens_pool, pool["id"])
        if not itens:
            print(f"[{cfg.log}] pool {pool['mes']} sem itens (guild {pool['guild_id']}): sem raid")
            await asyncio.to_thread(self.banco.marcar_pool_encerrada, pool["id"])
            return "vazia"

        vencedor = escolher_vencedor(pool["id"], itens)
        midia = await self._buscar_midia(vencedor["mal_id"])
        if midia is None:
            print(f"[{cfg.log}] AniList não achou o mal_id {vencedor['mal_id']} (guild {pool['guild_id']})")
            return "falhou"
        self._completar_dados(midia, vencedor)

        contagem, total, _ = await asyncio.to_thread(self.banco.contagem_vistos, pool["guild_id"])
        nao_viu = (1 - contagem[midia["idMal"]] / total) * 100 if total else None
        autor = (f" (sugerido por <@{vencedor['adicionado_por']}>)" if vencedor.get("adicionado_por")
                 else " (sugerido pelo bot)")
        votacao = f"**Escolhido pela votação:** {vencedor['votos']} voto(s){autor}"
        fim = cfg.fim_inscricoes_manual_iso() if manual else cfg.fim_inscricoes_iso()

        ok = await self._publicar_raid(
            pool["guild_id"], canal_id, cfg.chave_ciclo(), midia, nao_viu, fim, votacao
        )
        if not ok:
            return "falhou"
        # se marcar no banco falhar, a próxima tentativa só fecha a pool, sem publicar outra raid
        self._pools_publicadas.add(pool["id"])
        await asyncio.to_thread(self.banco.marcar_pool_encerrada, pool["id"])
        await self._encerrar_msg_pool(pool, itens, vencedor["id"])
        return "ok"

    # ---- Raid ----
    def _oferta(self, midia: dict) -> tuple[int, int, int, float]:
        """(medida, recompensa já com o bônus da raid, prazo em dias, multiplicador da nota)."""
        medida, recompensa, prazo, mult_nota = self.cfg.calcular_oferta(midia, 0)
        return medida, round(recompensa * self.cfg.mult), prazo, mult_nota

    async def _publicar_raid(self, guild_id: int, canal_id: int, mes: str, midia: dict,
                             nao_viu: float | None, fim_iso: str, votacao: str | None) -> bool:
        """Publica a raid do título vencedor. `fim_iso` = fim das inscrições."""
        cfg = self.cfg
        canal = await self.util.canal(canal_id)
        if canal is None:
            print(f"[{cfg.log}] canal {canal_id} inacessível (guild {guild_id})")
            return False

        medida, recompensa, prazo, mult_nota = self._oferta(midia)
        d, extras = await self._card_raid(midia, medida, recompensa, prazo, mult_nota, fim_iso, nao_viu, votacao)
        rodape = (f"{cfg.nome.capitalize()} escolhido por votação • inscrições por {cfg.dias_inscricao} dias • "
                  "não ocupa vaga de quest • sem limite de participantes")
        view = self._view_raid(d, extras, rodape)

        try:
            msg = await canal.send(
                view=view, allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_RAID, d),
            )
        except discord.HTTPException as e:
            erros.registrar(e, f"não consegui postar em {canal_id}")
            return False
        try:
            anteriores = await asyncio.to_thread(
                self.banco.registrar_raid, guild_id, canal_id, msg.id, mes, midia,
                medida, recompensa, prazo, fim_iso
            )
        except Exception as e:
            # sem registro no banco o botão não funciona e a nova tentativa postaria outra raid
            erros.registrar(e, "Erro ao registrar a raid, apagando a mensagem")
            try:
                await msg.delete()
            except discord.HTTPException as e2:
                erros.registrar(e2, f"Erro ao apagar a raid não registrada ({msg.id})")
            return False
        print(f"[{cfg.log}] publicada (guild {guild_id}): {midia['idMal']} '{d['titulo']}'")
        for canal_ant, msg_ant in anteriores:
            await self._marcar_raid_encerrada(canal_ant, msg_ant)
        return True

    async def _marcar_raid_encerrada(self, canal_id: int, message_id: int, dados: tuple | None = None):
        """
        Troca o card por uma versão cinza, sem botão. Reconstruído a partir do banco (`dados` = o
        mesmo de RaidBanco.dados_raid); os anexos da mensagem (banner e capa) são mantidos pelo
        Discord, então a edição não reenvia arquivos.
        """
        canal = await self.util.canal(canal_id)
        if canal is None:
            return
        if dados is None:
            dados = await asyncio.to_thread(self.banco.dados_raid, message_id)
        if dados is None:
            return  # sem como reconstruir o card; deixa a mensagem como está
        try:
            msg = await canal.fetch_message(message_id)
            d = self.cfg.dados_card_lite(*dados)
            d["titulo"] = self._titulo_card(dados[0])
            nomes = {a.filename for a in msg.attachments}
            if ARQ_CAPA in nomes:
                d["capa_png"] = b"1"   # só sinaliza que a capa já está anexada na mensagem
            view = self.cfg.view_estatica(
                d,
                banner=BANNER_RAID if BANNER_RAID in nomes else None,
                cor=COR_RAID_ENCERRADA,
                rodape="Inscrições encerradas. Quem entrou ainda pode concluir dentro do prazo.",
            )
            await msg.edit(view=view)
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, "ao encerrar a mensagem da raid")

    # ---- Votação ----
    async def _executar_voto(self, guild_id: int, discord_id: int, item_id: int,
                             custo_esperado: int | None) -> str:
        """Registra o voto (cobrando se for o caso) e devolve o texto da resposta."""
        resultado, info = await asyncio.to_thread(
            self.banco.votar, guild_id, discord_id, item_id, custo_esperado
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
            return f"⚠️ Esse {self.cfg.nome} não está mais na pool. Use a mensagem mais recente."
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
        info = await asyncio.to_thread(self.banco.info_voto, guild_id, discord_id, item_id)
        if info is None:
            await responder("⌛ A votação já encerrou.")
            return
        if info["titulo"] is None:
            await responder(f"⚠️ Esse {self.cfg.nome} não está mais na pool. Use a mensagem mais recente.")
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
        pool = await asyncio.to_thread(self.banco.pool_aberta, interaction.guild_id)
        if pool is None:
            await interaction.followup.send("⌛ A votação já encerrou.", ephemeral=True)
            return
        n, detalhe = await asyncio.to_thread(self.banco.resumo_votos, pool["id"], interaction.user.id)
        linhas = [f"🗳️ Você deu **{n}** voto(s) neste ciclo."]
        linhas += [f"• {discord.utils.escape_markdown(t)}: **{q}**" for t, q in detalhe]
        linhas.append(f"Seu próximo voto custa **{_fmt_flingers(self.cfg.custo_voto(n + 1))}** flingers.")
        await interaction.followup.send("\n".join(linhas), ephemeral=True)

    # ---- Sugestão (/raid_{tipo}_adicionar) ----
    def _validar_para_pool(self, midia: dict) -> str | None:
        """Motivo de recusa de uma sugestão (texto para o usuário) ou None se pode entrar."""
        cfg = self.cfg
        if midia.get("isAdult"):
            return "Esse título não é permitido."
        if midia.get("idMal") is None:
            return f"Esse {cfg.nome} não tem página no MyAnimeList, então não dá para conferir a conclusão."
        motivo = self._recusa(midia)
        if motivo:
            return motivo
        tamanho = midia[cfg.campo_tamanho]
        if not cfg.tam_min <= tamanho <= cfg.tam_max:
            return (f"O {cfg.nome} precisa ter entre **{cfg.tam_min}** e **{cfg.tam_max}** "
                    f"{cfg.unidade_longa} (esse tem {tamanho}).")
        if not cfg.permitir_sequencias and self.util.prequel_pendente(midia, set()):
            return f"Esse {cfg.nome} é uma sequência. Sugira a {self.serie_principal}."
        return None

    async def _adicionar(self, interaction: discord.Interaction, escolha: str):
        cfg = self.cfg
        await interaction.response.defer(ephemeral=True)
        guild_id = interaction.guild_id
        discord_id = interaction.user.id

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        if not escolha.strip().isdecimal():
            await responder(f"⚠️ Escolha um {cfg.nome} na lista que aparece enquanto você digita.")
            return
        mal_id = int(escolha.strip())

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if await asyncio.to_thread(self.banco.pool_aberta, guild_id) is None:
            await responder("⌛ Não há votação aberta agora. A próxima pool abre na virada do ciclo.")
            return
        if mal_id in await asyncio.to_thread(self.banco.mal_ids_raids, guild_id):
            await responder(f"⚔️ Esse {cfg.nome} já foi raid neste servidor.")
            return

        try:
            midia = await self._buscar_midia(mal_id)
        except Exception as e:
            erros.registrar(e, f"Erro ao consultar o AniList ({cfg.cmd_adicionar})")
            await responder("⚠️ Não consegui consultar o AniList agora. Tente de novo em instantes.")
            return
        if midia is None:
            await responder(f"❌ Não encontrei esse {cfg.nome} no AniList.")
            return
        erro = self._validar_para_pool(midia)
        if erro:
            await responder(f"❌ {erro}")
            return

        item = self._item(midia, "usuario", discord_id)
        resultado = await asyncio.to_thread(
            self.banco.adicionar_item, guild_id, discord_id, item, cfg.custo_adicionar
        )
        textos = {
            "sem_pool": "⌛ A votação acabou de encerrar. Nada foi cobrado.",
            "pool_cheia": f"📦 A pool já está cheia ({cfg.max_itens} {cfg.nome}s). Nada foi cobrado.",
            "duplicado": f"🔁 Esse {cfg.nome} já está na pool. Nada foi cobrado.",
            "limite_usuario": f"✋ Você já sugeriu {cfg.max_por_usuario} {cfg.nome}(s) neste ciclo. "
                              "Nada foi cobrado.",
            "sem_saldo": f"💸 Você precisa de **{_fmt_flingers(cfg.custo_adicionar)}** flingers para "
                         f"sugerir um {cfg.nome}.",
        }
        if resultado != "ok":
            await responder(textos[resultado])
            return
        await responder(
            f"✅ **{item['titulo']}** entrou na pool por **{_fmt_flingers(cfg.custo_adicionar)}** flingers. "
            "Ele já aparece na mensagem da votação."
        )
        await self._atualizar_msg_pool(guild_id)

    async def _autocompletar(self, atual: str) -> list[app_commands.Choice[str]]:
        cfg = self.cfg
        atual = (atual or "").strip()
        if len(atual) < 2:
            return []
        try:
            data = await self._anilist(
                cfg.query_busca, {"busca": atual, "formato": cfg.formato, **self._variaveis_busca()},
                tentativas=1, timeout=2.5,
            )
        except Exception as e:
            erros.registrar(e, f"autocomplete da raid de {cfg.nome}")
            return []   # o autocomplete precisa responder em 3s: sem resultado é melhor que erro
        escolhas = []
        for m in ((data or {}).get("Page") or {}).get("media") or []:
            tamanho = m.get(cfg.campo_tamanho)
            if m.get("idMal") is None or m.get("status") != "FINISHED" or not tamanho:
                continue
            if not cfg.tam_min <= tamanho <= cfg.tam_max:
                continue
            ano = (m.get("startDate") or {}).get("year")
            nome = f"{_titulo(m)} ({tamanho} {cfg.unidade}{f', {ano}' if ano else ''})"[:100]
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
        cfg = self.cfg
        discord_id = interaction.user.id
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        encerrada = (f"⌛ As inscrições dessa raid já encerraram "
                     f"(só valem por {cfg.dias_inscricao} dias depois que ela sai).")

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if not await asyncio.to_thread(_mal_registrado_no_servidor, username, guild_id):
            await responder(f"❌ **{username}** não está registrado neste servidor. Use o `/mal_entrar`.")
            return

        mal_id = await asyncio.to_thread(self.banco.raid_aberta, message.id)
        if mal_id is None:
            await responder(encerrada)
            return

        ids, total_lista, _ = await asyncio.to_thread(cfg.ids_consumidos, username)
        if total_lista == 0:
            await responder(
                f"❌ Não encontrei a {cfg.lista_de} de **{username}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return
        if mal_id in ids:
            await responder(cfg.ja_na_lista)
            return

        resultado, info = await asyncio.to_thread(
            self.banco.participar, message.id, discord_id, guild_id, username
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

    # ---- Comandos de admin (corpo) ----
    async def _encerrar_agora(self, interaction: discord.Interaction):
        """/{tipo}_raid_agora: encerra a votação e publica a raid."""
        canal_id = await asyncio.to_thread(_canal_mal, interaction.guild_id)
        if not canal_id:
            await interaction.response.send_message(
                "⚠️ Configure o canal do MAL Tracker com `/config_canal` primeiro.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        pool = await asyncio.to_thread(self.banco.forcar_fim_pool, interaction.guild_id)
        if pool is None:
            await interaction.followup.send("⚠️ Não há votação aberta neste servidor.", ephemeral=True)
            return
        try:
            status = await self._fechar_pool(pool, canal_id, manual=True)
        except Exception as e:
            erros.registrar(e, "Erro ao encerrar a pool na mão")
            status = "falhou"
        if status == "ok":
            texto = (f"✅ Votação encerrada e raid publicada. Inscrições abertas por "
                     f"{self.cfg.dias_inscricao} dias a partir de agora. A próxima pool abre na virada do ciclo.")
        elif status == "ja_apurada":
            texto = "✅ Esta votação já foi apurada."
        elif status == "vazia":
            texto = "⚠️ A pool estava vazia, então não há raid para publicar. A votação foi encerrada."
        else:
            texto = ("⚠️ A votação foi encerrada, mas não consegui publicar a raid (AniList ou canal "
                     "inacessível). O loop tenta de novo sozinho em alguns minutos.")
        await interaction.followup.send(texto, ephemeral=True)

    async def _testar(self, interaction: discord.Interaction, *, max_vistos_pct: int | None, **ajustes):
        """/{tipo}_raid_teste: simula o sorteio do bot sem publicar nem salvar nada."""
        cfg = self.cfg
        await interaction.response.defer(ephemeral=True)
        try:
            r = await self._avaliar_raid(
                interaction.guild_id,
                max_vistos=(max_vistos_pct / 100) if max_vistos_pct is not None else None,
                **ajustes,
            )
        except Exception as e:
            erros.registrar(e, "Erro no teste")
            await interaction.followup.send(erros.mensagem_usuario(e), ephemeral=True)
            return

        p = r["params"]
        d = r["descartes"]
        validos = r["validos"]

        def nome(a: dict) -> str:
            return _titulo(a)[:38]

        def pop(a: dict) -> str:
            return f"{a.get('popularity') or 0:,}".replace(",", ".")

        historico_txt = ("ignorado" if p["ignorar_historico"]
                         else str(r["historico"]) + " já usados")

        embed = discord.Embed(
            title="🧪 Teste do sorteio do bot" + (f" ({cfg.nome})" if cfg.do_tipo else ""),
            description=(f"Simulação dos {cfg.bot_itens} {cfg.nome}s que o bot põe em cada pool. "
                         "Nada foi publicado nem salvo."),
            color=COR_RAID,
        )
        origem = f" • Origem: **{p['pais'] or 'qualquer'}**" if "pais" in p else ""
        embed.add_field(
            name="⚙️ Parâmetros usados",
            value=(
                f"Nota > **{p['nota_min']}** • Popularidade > **{p['pop_min']:,}**".replace(",", ".")
                + (f" e < **{p['pop_max']:,}**".replace(",", ".") if p["pop_max"] else " (sem teto)") + "\n"
                f"{cfg.unidade_longa.capitalize()}: **{p['tam_min']}–{p['tam_max']}** • "
                f"Formato: **{cfg.formato}** • Estreia: **{_fmt_anos(p['ano_min'], p['ano_max'])}**{origem}\n"
                f"Descarta se ≥ **{p['max_vistos'] * 100:.0f}%** do servidor já {cfg.viu} "
                f"(só contam contas com **{cfg.min_entries}+** entries)\n"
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
                f"Candidatos do AniList (já com {cfg.funil}): **{r['candidatos']}**\n"
                f"Dados incompletos: **{d['dados_incompletos']}**\n"
                f"Prequel pendente: **{d['prequel_pendente']}**\n"
                f"Muito {cfg.vistos} no servidor: **{d['muito_visto']}**\n"
                f"✅ Válidos: **{len(validos)}**"
            ),
            inline=False,
        )
        if r["total_usuarios"] == 0:
            embed.add_field(
                name=f"⚠️ Servidor sem listas{cfg.do_tipo}",
                value=f"Nenhum usuário com {cfg.min_entries}+ entries{cfg.do_tipo} (ignorados por poucas "
                      f"entries: {r['ignorados']}): a regra de \"metade do servidor\" não filtrou nada.",
                inline=False,
            )
        else:
            embed.add_field(
                name="👥 Base do servidor",
                value=f"{r['total_usuarios']} usuário(s) contam como referência "
                      f"({cfg.min_entries}+ entries); {r['ignorados']} ignorado(s) por terem menos",
                inline=False,
            )

        if validos:
            linhas = [
                f"• **{nome(a)}** — nota {a['averageScore']}, {a[cfg.campo_tamanho]} {cfg.unidade}, pop {pop(a)}"
                + (f", {nv:.0f}% não {cfg.viram}" if nv is not None else "") + self._detalhe_valido(a)
                for a, nv in validos[:10]
            ]
            if len(validos) > 10:
                linhas.append(f"… e mais {len(validos) - 10}")
            embed.add_field(name="🎯 Válidos", value="\n".join(linhas)[:1024], inline=False)
        if r["quase"]:
            quase = sorted(r["quase"], key=lambda x: x[1])[:5]
            linhas = [f"• {nome(a)} — {pct:.0f}% já {cfg.viram}" for a, pct in quase]
            embed.add_field(name=f"🚫 Quase entraram (muito {cfg.vistos})", value="\n".join(linhas)[:1024],
                            inline=False)

        await interaction.followup.send(embed=embed, ephemeral=True)

        # Mensagem em Components V2 não aceita embed junto, então a prévia vai numa mensagem à parte.
        if validos:
            midia, nao_viu = self._sortear(validos, 1)[0]
            dados, extras = await self._card_raid(midia, *self._oferta(midia), cfg.fim_inscricoes_iso(), nao_viu)
            view = cfg.view_estatica(
                dados, banner=BANNER_RAID, cor=COR_RAID, extras=extras,
                rodape=f"Prévia de como ficaria a raid de um {cfg.nome} sorteado entre os válidos (sem botão).",
            )
            await interaction.followup.send(view=view, ephemeral=True, **_anexos(BANNER_RAID, dados))

    async def _limpar(self, interaction: discord.Interaction):
        """/{tipo}_raid_limpar: apaga a raid e a pool do ciclo (só para testes)."""
        await interaction.response.defer(ephemeral=True)
        mes = self.cfg.chave_ciclo()
        guild_id = interaction.guild_id
        apagadas = await asyncio.to_thread(self.banco.limpar_raids_do_mes, guild_id, mes)
        msgs_pool = await asyncio.to_thread(self.banco.limpar_pool_do_ciclo, guild_id, mes)
        for etapa in ("criar", "fechar", "postar"):
            self._raid_retry.pop((etapa, guild_id), None)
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
            f"🧹 {len(apagadas)} raid(s) e a pool{self.cfg.do_tipo} de {mes} apagadas. "
            "Uma pool nova abre sozinha em até 5 minutos, com novos sorteios do bot.",
            ephemeral=True,
        )
