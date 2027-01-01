"""
Quest pessoal de mangá: /quest_manga, reroll, compra de cooldown, /manga_abandonar e a
verificação das quests aceitas (inclusive as de origem 'guilda', criadas pelo manga_pedido.py).
Tabelas próprias (manga_quests, manga_quest_recusas): limite de quests ativas e cooldown de 12h
são independentes dos de anime. A listagem (/quest_lista) e o mural (/quest_mural) ficam em
quest_geral.py, juntando anime e mangá.

A conta do MAL/AniList usada na quest vem do Discord vinculado no /mal_entrar (coluna
mal_usuarios.discord); o campo `usuario` do comando é opcional (ver _resolver_conta em anime_utils).

A oferta da quest usa Discord Components V2 (discord.py 2.6+), igual ao anime: banner no topo,
informações em texto com a capa à direita e os botões Aceitar / Recusar / Reroll dentro do
próprio card.

Quando uma quest é concluída, o fluxo é o mesmo do anime: o MAL Tracker chama `conferir_quests`
antes de montar os cards e junta a recompensa ao card de "Completou" do próprio mangá (com o
emoji da origem). Só o que não ganhar card de atualização é anunciado à parte por
`anunciar_pagas`, com o card de conclusão de cogs/utils/conclusao_utils.py (tipo "manga").
"""
import asyncio
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    COR_EMBED,
    DB_PATH,
    INTERVALO_FALLBACK_MIN,
    REGISTRO_COL_GUILD,
    REGISTRO_COL_USERNAME,
    REGISTRO_TABELA,
    TABLE,
    _agora,
    _anexos,
    _contas_do_discord,
    _fmt_data,
    _fmt_venc,
    _mal_registrado_no_servidor,
    _resolver_conta,
    _rodape_quest,
    _ids_dropados,
    _status_do_snapshot,
    _usuario_registrado,
)
from cogs.utils.conclusao_utils import CardsConclusao, texto_abandono
from cogs.utils.manga_utils import (
    BANNER_QUEST_MANGA,
    DURACOES_MANGA,
    MAX_QUESTS_ATIVAS_MANGA,
    ONE_SHOT,
    TIPO_MAL,
    MangaUtils,
    _calcular_oferta_manga,
    _container_quest_manga,
    _dados_card_manga,
    _embed_quest_manga,
    _ids_lidos,
    _max_quests_manga,
)
# GENEROS e DECADAS vivem em modificadores.py (compartilhados com o anime)
from cogs.utils.modificadores import DECADAS, GENEROS, obter_modificadores
from utils.banco import gravar_com_retentativa
from utils.erros import erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
COOLDOWN_HORAS = 12           # intervalo entre pedidos de quest (conta desde o pedido)
TEMPO_PARA_ACEITAR = 600      # segundos até a oferta expirar (renova a cada clique)

# Cores da barra lateral do card em cada estado da oferta
COR_ACEITA = 0x57F287
COR_RECUSADA = 0xED4245
COR_EXPIRADA = 0x95A5A6

CUSTO_FILTRO_GENERO = 100
CUSTO_FILTRO_DECADA = 100

# O n-ésimo reroll custa CUSTOS_REROLL[n-1]. Filtros pagos continuam valendo sem cobrar de novo.
CUSTOS_REROLL = (200, 300, 400)

CUSTO_COMPRAR_COOLDOWN = 500

# Os modificadores semanal (gênero) e sazonal (década) são aplicados no sorteio via
# `mods` (ver cogs/utils/modificadores.py); GENEROS e DECADAS também ficam lá.

# Emojis/subtítulos do card de conclusão: ver EMOJI_POR_ORIGEM e SUBTITULO_POR_ORIGEM em
# cogs/utils/conclusao_utils.py.


# ------------------------------- BANCO ---------------------------------
# manga_quests.origem: 'pessoal' (/quest_manga) ou 'guilda' (pedido da guilda).
# Só as 'pessoal' contam no cooldown. manga_quest_recusas: contador de recusas por servidor.
# O limite de quests ativas é MAX_QUESTS_ATIVAS_MANGA, +1 para quem comprou o
# "Slot extra de quest" na loja (ver _max_quests_manga em manga_utils).

def _recusas_seguidas(guild_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT recusas FROM manga_quest_recusas WHERE guild_id = ?", (guild_id,)
        ).fetchone()
    conn.close()
    return row[0] if row else 0


def _saldo(discord_id: int, guild_id: int) -> int:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    return int(row[0]) if row and row[0] else 0


def _buscar_usernames(prefixo: str, guild_id: int) -> list[str]:
    with sqlite3.connect(DB_PATH) as conn:
        if REGISTRO_TABELA:
            rows = conn.execute(
                f"SELECT DISTINCT {REGISTRO_COL_USERNAME} FROM {REGISTRO_TABELA} "
                f"WHERE {REGISTRO_COL_GUILD} = ? AND {REGISTRO_COL_USERNAME} LIKE ? LIMIT 25",
                (guild_id, f"{prefixo}%"),
            ).fetchall()
        else:
            rows = conn.execute(
                f"SELECT DISTINCT username FROM {TABLE} "
                "WHERE tipo = ? AND username LIKE ? LIMIT 25",
                (TIPO_MAL, f"{prefixo}%"),
            ).fetchall()
    conn.close()
    return [r[0] for r in rows]


def _quests_ativas(discord_id: int, guild_id: int) -> list[tuple]:
    """(id, titulo, mal_id, recompensa, expira_em, origem)"""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT id, titulo, mal_id, recompensa, expira_em, origem FROM manga_quests "
            "WHERE discord_id = ? AND guild_id = ? AND status = 'aceita' "
            "AND (expira_em IS NULL OR expira_em > ?) ORDER BY aceita_em",
            (discord_id, guild_id, _agora()),
        ).fetchall()
    conn.close()
    return rows


def _mal_ids_ativos(discord_id: int, guild_id: int) -> list[int]:
    """
    mal_ids das quests de mangá aceitas do usuário (qualquer origem). Usado para não sortear
    de novo um mangá que já está em andamento.
    """
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM manga_quests "
            "WHERE discord_id = ? AND guild_id = ? AND status = 'aceita'",
            (discord_id, guild_id),
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows if r[0] is not None]


def _segundos_restantes(criada_em: str) -> int:
    criada = datetime.fromisoformat(criada_em)
    restante = COOLDOWN_HORAS * 3600 - (datetime.now(timezone.utc) - criada).total_seconds()
    return max(0, int(restante))


def _segundos_ate_liberar(discord_id: int, guild_id: int) -> int:
    """Segundos até poder pedir outra quest de mangá (0 = já pode). Só as 'pessoal' contam."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT criada_em, cooldown_pago FROM manga_quests "
            "WHERE discord_id = ? AND guild_id = ? AND origem = 'pessoal' "
            "ORDER BY criada_em DESC, id DESC LIMIT 1",
            (discord_id, guild_id),
        ).fetchone()
    conn.close()
    if not row or not row[0] or row[1]:
        return 0
    return _segundos_restantes(row[0])


def _comprar_cooldown(discord_id: int, guild_id: int) -> str:
    """Retorna "ok", "sem_cooldown" ou "sem_saldo". Débito e marcação na mesma transação."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")  # dois cliques juntos não podem cobrar duas vezes
        row = conn.execute(
            "SELECT id, criada_em, cooldown_pago FROM manga_quests "
            "WHERE discord_id = ? AND guild_id = ? AND origem = 'pessoal' "
            "ORDER BY criada_em DESC, id DESC LIMIT 1",
            (discord_id, guild_id),
        ).fetchone()
        if not row:
            return "sem_cooldown"
        quest_id, criada_em, pago = row
        if pago or not criada_em or _segundos_restantes(criada_em) <= 0:
            return "sem_cooldown"

        cur = conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? "
            "WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (CUSTO_COMPRAR_COOLDOWN, discord_id, guild_id, CUSTO_COMPRAR_COOLDOWN),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return "sem_saldo"
        conn.execute("UPDATE manga_quests SET cooldown_pago = 1 WHERE id = ?", (quest_id,))
        conn.commit()
        return "ok"
    finally:
        conn.close()


def _criar_quest(discord_id, guild_id, mal_username, manga, volumes, recompensa, prazo,
                 custo: int = 0) -> int | None:
    """Cria a oferta; se houver custo (filtros pagos) debita na MESMA transação. None = sem saldo."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    quest_id = None
    with sqlite3.connect(DB_PATH) as conn:
        pago = True
        if custo:
            cur = conn.execute(
                "UPDATE usuarios SET flingers = flingers - ? "
                "WHERE id = ? AND guild_id = ? AND flingers >= ?",
                (custo, discord_id, guild_id, custo),
            )
            pago = cur.rowcount == 1
        if pago:
            cur = conn.execute(
                "INSERT INTO manga_quests "
                "(discord_id, guild_id, mal_username, mal_id, titulo, formato, volumes, "
                " recompensa, prazo_dias, criada_em) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (discord_id, guild_id, mal_username, manga["idMal"], titulo, manga["format"],
                 volumes, recompensa, prazo, _agora()),
            )
            quest_id = cur.lastrowid
    conn.close()
    return quest_id


def _trocar_quest(quest_id: int, discord_id: int, guild_id: int, manga: dict,
                  volumes: int, recompensa: int, prazo: int, custo: int) -> bool:
    """Reroll: troca o mangá de uma oferta 'oferecida' e debita o custo, na mesma transação."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            "UPDATE manga_quests SET mal_id = ?, titulo = ?, formato = ?, volumes = ?, "
            "recompensa = ?, prazo_dias = ? WHERE id = ? AND status = 'oferecida'",
            (manga["idMal"], titulo, manga["format"], volumes, recompensa, prazo, quest_id),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        cur = conn.execute(
            "UPDATE usuarios SET flingers = flingers - ? "
            "WHERE id = ? AND guild_id = ? AND flingers >= ?",
            (custo, discord_id, guild_id, custo),
        )
        if cur.rowcount != 1:
            conn.rollback()
            return False
        conn.commit()
        return True
    finally:
        conn.close()


def _desfazer_quest(quest_id: int, discord_id: int, guild_id: int, custo: int):
    """A oferta não chegou ao usuário: apaga (libera o cooldown) e devolve os filtros pagos."""
    conn = sqlite3.connect(DB_PATH)
    try:
        cur = conn.execute(
            "DELETE FROM manga_quests WHERE id = ? AND status = 'oferecida'", (quest_id,)
        )
        if cur.rowcount == 1 and custo:
            conn.execute(
                "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                (custo, discord_id, guild_id),
            )
        conn.commit()
    finally:
        conn.close()


def _dados_oferta(quest_id: int) -> tuple | None:
    """Colunas que o reroll troca, para poder voltar atrás."""
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            "SELECT mal_id, titulo, formato, volumes, recompensa, prazo_dias "
            "FROM manga_quests WHERE id = ?", (quest_id,)
        ).fetchone()
    finally:
        conn.close()


def _desfazer_troca(quest_id: int, discord_id: int, guild_id: int, antes: tuple, custo: int):
    """O reroll não apareceu para o usuário: volta a oferta anterior e devolve o custo."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute(
            "UPDATE manga_quests SET mal_id = ?, titulo = ?, formato = ?, volumes = ?, "
            "recompensa = ?, prazo_dias = ? WHERE id = ? AND status = 'oferecida'",
            (*antes, quest_id),
        )
        conn.execute(
            "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
            (custo, discord_id, guild_id),
        )
        conn.commit()
    finally:
        conn.close()


def _aceitar_quest(quest_id: int) -> tuple[str | None, str | None]:
    """(data_limite_iso, None) se aceitou, ou (None, "indisponivel"|"duplicada"|"limite").
    "duplicada" = o usuário já tem uma quest aceita com o mesmo mangá (qualquer origem)."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")  # serializa com o aceite de pedidos da guilda
        row = conn.execute(
            "SELECT discord_id, guild_id, prazo_dias, mal_id FROM manga_quests "
            "WHERE id = ? AND status = 'oferecida'", (quest_id,)
        ).fetchone()
        if not row:
            return None, "indisponivel"
        discord_id, guild_id, prazo, mal_id = row

        # mesmo mangá já aceito (outra oferta aberta, pedido da guilda...)
        duplicada = conn.execute(
            "SELECT 1 FROM manga_quests WHERE discord_id = ? AND guild_id = ? "
            "AND mal_id = ? AND status = 'aceita' AND id != ?",
            (discord_id, guild_id, mal_id, quest_id),
        ).fetchone()
        if duplicada:
            return None, "duplicada"

        # limite de quests ativas (base + slot extra, lido na mesma transação)
        ativas = conn.execute(
            "SELECT COUNT(*) FROM manga_quests WHERE discord_id = ? AND guild_id = ? "
            "AND status = 'aceita' AND (expira_em IS NULL OR expira_em > ?)",
            (discord_id, guild_id, _agora())
        ).fetchone()[0]
        tem_slot = conn.execute(
            "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
        limite = MAX_QUESTS_ATIVAS_MANGA + (1 if tem_slot else 0)
        if ativas >= limite:
            return None, "limite"

        agora = datetime.now(timezone.utc)
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE manga_quests SET status = 'aceita', aceita_em = ?, expira_em = ? WHERE id = ?",
            (agora.isoformat(timespec="seconds"), expira, quest_id),
        )
        conn.execute(
            "UPDATE manga_quest_recusas SET recusas = 0, atualizado_em = ? WHERE guild_id = ?",
            (_agora(), guild_id),
        )
        conn.commit()
        return expira, None
    finally:
        conn.close()


def _fechar_quest(quest_id: int, novo_status: str) -> bool:
    """Marca uma oferta 'oferecida' como recusada/expirada. Recusa soma 1 ao contador do servidor."""
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT guild_id FROM manga_quests WHERE id = ? AND status = 'oferecida'",
            (quest_id,),
        ).fetchone()
        if not row:
            return False
        cur = conn.execute(
            "UPDATE manga_quests SET status = ? WHERE id = ? AND status = 'oferecida'",
            (novo_status, quest_id),
        )
        if cur.rowcount != 1:
            return False
        if novo_status == "recusada":
            conn.execute(
                "INSERT INTO manga_quest_recusas (guild_id, recusas, atualizado_em) "
                "VALUES (?, 1, ?) "
                "ON CONFLICT(guild_id) DO UPDATE SET "
                "recusas = recusas + 1, atualizado_em = excluded.atualizado_em",
                (row[0], _agora()),
            )
        conn.commit()
        return True
    finally:
        conn.close()


def _abandonar_quest(discord_id: int, guild_id: int, quest_id: int) -> str | None:
    conn = sqlite3.connect(DB_PATH)
    try:
        row = conn.execute(
            "SELECT titulo FROM manga_quests WHERE id = ? AND discord_id = ? AND guild_id = ? "
            "AND status = 'aceita'", (quest_id, discord_id, guild_id)
        ).fetchone()
        if not row:
            return None
        conn.execute(
            "UPDATE manga_quests SET status = 'abandonada' WHERE id = ? AND status = 'aceita'",
            (quest_id,),
        )
        conn.commit()
        return row[0]
    finally:
        conn.close()


def _verificar_quests() -> tuple[list[dict], list[dict], list[dict]]:
    """
    Confere as quests de mangá aceitas (pessoais e da guilda):
      - 'completed' no snapshot (atualizado depois de aceitar e dentro do prazo): marca como
        completa e credita os flingers na mesma transação;
      - prazo estourado: marca como vencida.
    As pagas trazem mal_username, mal_id e tipo='manga' (usados pelo MAL Tracker para juntar a
    recompensa ao card de "Completou" e pelo card de conclusão).
    Retorna (pagas, vencidas, abandonadas). Bloqueante: use asyncio.to_thread.
    Dropado depois de aceitar (e dentro do prazo): vira 'abandonada' sozinha (vale para
    pessoal e guilda).
    """
    pagas, vencidas, abandonadas = [], [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        quests = conn.execute(
            "SELECT id, discord_id, guild_id, mal_username, mal_id, titulo, recompensa, "
            "aceita_em, expira_em, origem FROM manga_quests WHERE status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (qid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             aceita_em, expira_em, origem) in quests:
            # try por item: as já pagas têm commit próprio e precisam chegar ao aviso (DM e card)
            try:
                row = conn.execute(
                    f"SELECT snapshot, updated_at FROM {TABLE} "
                    "WHERE username = ? COLLATE NOCASE AND tipo = ? AND item_id = ?",
                    (username, TIPO_MAL, int(mal_id)),
                ).fetchone()

                completo, dropado, atualizado = False, False, None
                if row:
                    snapshot, atualizado = row
                    status_lista = _status_do_snapshot(snapshot)
                    completo = status_lista == "completed"
                    dropado = status_lista == "dropped"
                    # ignora "completed"/"dropped" anteriores à entrada (aceite) do usuário
                    if atualizado and aceita_em and atualizado < aceita_em:
                        completo = dropado = False
                no_prazo = not (expira_em and atualizado and atualizado > expira_em)

                if completo and no_prazo:
                    cur = conn.execute(
                        "UPDATE manga_quests SET status = 'completa', concluida_em = ? "
                        "WHERE id = ? AND status = 'aceita'", (agora, qid)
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
                        print(f"[MangaQuest] Quest {qid}: usuário {discord_id} não encontrado "
                              f"na guild {guild_id}, flingers não creditados")
                        continue
                    conn.commit()
                    pagas.append({"discord_id": discord_id, "guild_id": guild_id,
                                  "titulo": titulo, "recompensa": recompensa, "origem": origem,
                                  "mal_username": username, "mal_id": mal_id, "tipo": "manga"})

                elif dropado and no_prazo:
                    # o item foi dropado depois de entrar: abandona sozinho, sem o usuário pedir
                    cur = conn.execute(
                        "UPDATE manga_quests SET status = 'abandonada' "
                        "WHERE id = ? AND status = 'aceita'",
                        (qid,),
                    )
                    conn.commit()
                    if cur.rowcount == 1:
                        abandonadas.append({"discord_id": discord_id, "guild_id": guild_id,
                                            "titulo": titulo, "origem": origem,
                                            "mal_username": username, "mal_id": mal_id,
                                            "tipo": "manga", "evento": "abandonada"})

                elif expira_em and agora > expira_em:
                    cur = conn.execute(
                        "UPDATE manga_quests SET status = 'vencida' WHERE id = ? AND status = 'aceita'",
                        (qid,),
                    )
                    conn.commit()
                    if cur.rowcount == 1:
                        vencidas.append({"discord_id": discord_id, "titulo": titulo})
            except sqlite3.Error as e:
                # banco com problema: para aqui e deixa o resto para a próxima rodada
                conn.rollback()
                erros.registrar(e, f"Erro ao conferir quest {qid}; o resto fica para a próxima")
                break
            except Exception as e:
                conn.rollback()
                erros.registrar(e, f"Erro ao conferir quest {qid} (pulada nesta rodada)")
    finally:
        conn.close()
    return pagas, vencidas, abandonadas


# ------------------------------ EMBEDS ---------------------------------
def _embed_oferta(manga: dict, volumes: int, recompensa: int, prazo: int,
                  ultima: str | None, mult_nota: float = 1.0, recusas: int = 0,
                  filtros: list[str] | None = None, custo: int = 0,
                  rerolls: int = 0, mods=None) -> discord.Embed:
    """Embed da oferta no formato antigo. Não é mais usado pela oferta (que agora é um card
    Components V2, ver MangaQuestView); fica aqui só por compatibilidade com quem importar."""
    return _embed_quest_manga(manga, volumes, recompensa, prazo, ultima, mult_nota, recusas,
                              filtros, custo, rerolls, total_rerolls=len(CUSTOS_REROLL),
                              mods=mods)


# -------------------------------- VIEWS --------------------------------
class MangaQuestView(discord.ui.LayoutView):
    """
    Oferta de quest de mangá em Components V2: card com banner + Aceitar / Recusar / Reroll.

    `dados` é o dict do card (ver _dados_card_manga em manga_utils, mais `capa_png` com a capa
    já pronta para o Thumbnail); o reroll troca ele e o card é remontado por `_montar`. A cada
    mudança de estado (oferecida, aceita, recusada, expirada) o card inteiro é refeito, já que
    a mensagem em V2 não usa embed.

    `ctx`: usuario, formato, min_vols, max_vols, genero, decada, ids, ultima, filtros,
    custo_filtros, mods (modificadores vigentes quando a oferta foi criada) e
    oferecidos (mal_ids a não repetir: os já mostrados nesta oferta e os mangás que o
    usuário já tem em quests ativas).
    """

    def __init__(self, cog: "MangaQuestCog", quest_id: int, discord_id: int,
                 guild_id: int, dados: dict, ctx: dict):
        super().__init__(timeout=TEMPO_PARA_ACEITAR)
        self.cog = cog
        self.quest_id = quest_id
        self.discord_id = discord_id
        self.guild_id = guild_id
        self.dados = dados
        self.ctx = ctx
        self.rerolls = 0
        self.ocupado = False      # True enquanto um reroll busca outro mangá
        self.message: discord.Message | None = None
        self._montar()

    # ---- Montagem do card ----
    def _montar(self, cor: int = COR_EMBED, rodape: str | None = None, botoes: bool = True):
        """(Re)monta o card. Com botoes=False sai sem os botões (estados finais)."""
        self.clear_items()

        acoes = None
        if botoes:
            aceitar = discord.ui.Button(
                label="Aceitar", style=discord.ButtonStyle.success, emoji="✅")
            aceitar.callback = self._cb_aceitar
            recusar = discord.ui.Button(
                label="Recusar", style=discord.ButtonStyle.danger, emoji="✖️")
            recusar.callback = self._cb_recusar
            botoes_lista = [aceitar, recusar]
            if self.rerolls < len(CUSTOS_REROLL):
                reroll = discord.ui.Button(
                    label=f"Reroll ({CUSTOS_REROLL[self.rerolls]})",
                    style=discord.ButtonStyle.secondary, emoji="🎲")
                reroll.callback = self._cb_reroll
                botoes_lista.append(reroll)
            acoes = discord.ui.ActionRow(*botoes_lista)

        if rodape is None:
            rodape = _rodape_quest(self.ctx["ultima"], self.rerolls, len(CUSTOS_REROLL))

        self.add_item(_container_quest_manga(
            self.dados, banner=BANNER_QUEST_MANGA, cor=cor, rodape=rodape, acoes=acoes
        ))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.discord_id:
            await interaction.response.send_message("Essa quest não é sua.", ephemeral=True)
            return False
        return True

    async def _bloqueado(self, interaction: discord.Interaction) -> bool:
        """Durante um reroll os outros botões esperam (evita aceitar no meio da troca)."""
        if self.ocupado:
            await interaction.response.send_message(
                "🎲 Estou procurando outro mangá, aguarde um instante.", ephemeral=True
            )
            return True
        return False

    async def _encerrar(self, interaction: discord.Interaction, ok: bool,
                        cor: int, rodape: str):
        if not ok:
            await interaction.response.send_message(
                "Essa quest não está mais disponível.", ephemeral=True
            )
            return
        self._montar(cor=cor, rodape=rodape, botoes=False)
        self.stop()
        await interaction.response.edit_message(
            view=self, **_anexos(BANNER_QUEST_MANGA, self.dados, edicao=True)
        )

    # ---- Botões ----
    async def _cb_aceitar(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        expira, motivo = await asyncio.to_thread(_aceitar_quest, self.quest_id)
        if expira is None and motivo == "duplicada":
            await interaction.response.send_message(
                "📖 Você já tem uma quest ativa com esse mangá. "
                "Recuse esta oferta ou use o reroll para trocar.",
                ephemeral=True
            )
            return
        if expira is None and motivo == "limite":
            limite = await asyncio.to_thread(_max_quests_manga, self.discord_id, self.guild_id)
            await interaction.response.send_message(
                f"📖 Você já tem {limite} quests de mangá ativas. "
                "Termine ou abandone uma (`/manga_abandonar`) antes de aceitar esta.",
                ephemeral=True
            )
            return
        await self._encerrar(
            interaction, expira is not None, COR_ACEITA,
            f"Quest aceita! Marque como Completed no MAL até {_fmt_data(expira)}."
            if expira else ""
        )

    async def _cb_recusar(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        ok = await asyncio.to_thread(_fechar_quest, self.quest_id, "recusada")
        await self._encerrar(interaction, ok, COR_RECUSADA, "Quest recusada.")

    async def _reroll_desfeito(self, interaction: discord.Interaction, antes: tuple, custo: int):
        """Volta a oferta anterior no banco e na mensagem e avisa o usuário."""
        voltou = await gravar_com_retentativa(
            f"Devolução do reroll ({custo} flingers para {self.discord_id})",
            _desfazer_troca, self.quest_id, self.discord_id, self.guild_id, antes, custo
        )
        try:
            if self.message:
                await self.message.edit(
                    view=self, **_anexos(BANNER_QUEST_MANGA, self.dados, edicao=True)
                )
            await interaction.followup.send(
                "⚠️ Não consegui mostrar o novo manga, então a oferta anterior continua valendo. "
                + ("Nada foi cobrado." if voltou
                   else f"Também não consegui devolver os **{custo}** flingers. Avise um admin."),
                ephemeral=True
            )
        except discord.HTTPException as e:
            erros.registrar(e, "Erro ao avisar do reroll desfeito")

    async def _cb_reroll(self, interaction: discord.Interaction):
        if await self._bloqueado(interaction):
            return
        if self.rerolls >= len(CUSTOS_REROLL):
            await interaction.response.send_message(
                "Você já usou todos os rerolls desta oferta.", ephemeral=True
            )
            return

        custo = CUSTOS_REROLL[self.rerolls]
        saldo = await asyncio.to_thread(_saldo, self.discord_id, self.guild_id)
        if saldo < custo:
            await interaction.response.send_message(
                f"💸 O reroll custa **{custo}** flingers e você tem **{saldo}**.", ephemeral=True
            )
            return

        self.ocupado = True
        try:
            await interaction.response.defer()  # a busca no AniList pode passar de 3s
            try:
                manga = await self.cog._sortear(
                    self.ctx["ids"], self.ctx["formato"],
                    self.ctx["min_vols"], self.ctx["max_vols"],
                    self.ctx["genero"], self.ctx["decada"],
                    excluir=self.ctx["oferecidos"],
                    mods=self.ctx.get("mods"),
                    dropados=self.ctx["dropados"],
                )
            except Exception as e:
                erros.registrar(e, "Erro AniList (reroll)")
                await interaction.followup.send(
                    "⚠️ Não consegui falar com o AniList agora. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            if manga is None:
                await interaction.followup.send(
                    "😕 Não achei outro mangá com esses critérios. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            recusas = await asyncio.to_thread(_recusas_seguidas, self.guild_id)
            volumes, recompensa, prazo, mult_nota = _calcular_oferta_manga(manga, recusas)

            # card novo pronto ANTES de cobrar: depois da cobrança só falta editar a mensagem
            dados_novos = _dados_card_manga(
                manga, volumes, recompensa, prazo, mult_nota, recusas,
                self.ctx["filtros"], self.ctx["custo_filtros"], mods=self.ctx.get("mods")
            )
            dados_novos["capa_png"] = await self.cog.util.capa_quadrada(dados_novos["capa"])
            antes = await asyncio.to_thread(_dados_oferta, self.quest_id)

            ok = await asyncio.to_thread(
                _trocar_quest, self.quest_id, self.discord_id, self.guild_id,
                manga, volumes, recompensa, prazo, custo
            )
            if not ok:
                await interaction.followup.send(
                    "⚠️ Não deu para trocar: a oferta não está mais disponível ou o saldo "
                    "não cobre o reroll. Nada foi cobrado.",
                    ephemeral=True
                )
                return

            dados_antigos = self.dados
            self.rerolls += 1
            self.ctx["oferecidos"].append(manga["idMal"])
            self.dados = dados_novos
            try:
                self._montar()
                await interaction.edit_original_response(
                    view=self, **_anexos(BANNER_QUEST_MANGA, self.dados, edicao=True)
                )
            except Exception as e:
                erros.registrar(e, "Erro ao mostrar o reroll, desfazendo a cobrança")
                self.rerolls -= 1
                self.dados = dados_antigos
                self._montar()
                await self._reroll_desfeito(interaction, antes, custo)
        finally:
            self.ocupado = False

    async def on_timeout(self):
        fechou = await asyncio.to_thread(_fechar_quest, self.quest_id, "expirada")
        if fechou and self.message:
            self._montar(cor=COR_EXPIRADA, rodape="Quest expirada (sem resposta).", botoes=False)
            try:
                await self.message.edit(
                    view=self, **_anexos(BANNER_QUEST_MANGA, self.dados, edicao=True)
                )
            except discord.NotFound:
                pass  # mensagem já apagada
            except discord.HTTPException as e:
                erros.registrar(e, "ao expirar o card da quest")


class MangaComprarCooldownView(discord.ui.View):
    """Botão da mensagem de cooldown: paga CUSTO_COMPRAR_COOLDOWN para pedir já."""

    def __init__(self, discord_id: int, guild_id: int):
        super().__init__(timeout=60)
        self.discord_id = discord_id
        self.guild_id = guild_id
        self.interaction: discord.Interaction | None = None
        self.comprar.label = f"Pular espera ({CUSTO_COMPRAR_COOLDOWN})"

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.discord_id:
            await interaction.response.send_message("Esse botão não é seu.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Pular espera", style=discord.ButtonStyle.primary, emoji="⏩")
    async def comprar(self, interaction: discord.Interaction, button: discord.ui.Button):
        # confirma antes de cobrar: se a interação expirou, nada é debitado
        await interaction.response.defer()
        resultado = await asyncio.to_thread(_comprar_cooldown, self.discord_id, self.guild_id)
        if resultado == "sem_saldo":
            saldo = await asyncio.to_thread(_saldo, self.discord_id, self.guild_id)
            await interaction.followup.send(
                f"💸 Pular a espera custa **{CUSTO_COMPRAR_COOLDOWN}** flingers e você tem **{saldo}**.",
                ephemeral=True
            )
            return

        self.stop()
        if resultado == "ok":
            texto = (f"✅ Espera paga (−{CUSTO_COMPRAR_COOLDOWN} flingers)! "
                     "Já pode usar `/quest_manga` de novo.")
        else:
            texto = "Você já pode pedir uma nova quest com `/quest_manga`. Nada foi cobrado."
        await interaction.edit_original_response(content=texto, view=None)

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(view=None)
            except discord.HTTPException:
                pass


# -------------------------------- COG ----------------------------------
class MangaQuestCog(commands.Cog):
    """Quests de mangá: recomendação aleatória pedida pelo usuário que rende flingers."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = MangaUtils(bot)
        self.cards = CardsConclusao(bot)         # card de conclusão (cogs/utils/conclusao_utils.py)
        self._lock_verificacao = asyncio.Lock()

    async def cog_load(self):
        await self.util.iniciar()
        self.verificar_quests.start()

    async def cog_unload(self):
        self.verificar_quests.cancel()
        await self.util.fechar()

    # ---- Verificação das quests ----
    # Roda logo depois de cada ciclo do MAL Tracker (evento "mal_ciclo_concluido"), com
    # rede de segurança a cada INTERVALO_FALLBACK_MIN. O MAL Tracker também chama
    # `conferir_quests` ANTES de montar os cards, para juntar a recompensa ao card de
    # "Completou"; o que sobrar sem card passa por `anunciar_pagas`.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    @erros.loop_resistente
    async def verificar_quests(self):
        await self._rodar_verificacao()

    @verificar_quests.before_loop
    async def _antes_da_verificacao(self):
        await self.bot.wait_until_ready()

    async def _rodar_verificacao(self):
        pagas = await self.conferir_quests()
        await self.anunciar_pagas(pagas)

    async def conferir_quests(self) -> list[dict]:
        """
        Confere e paga as quests de mangá concluídas (com DM), mas NÃO anuncia no canal: devolve
        as pagas para quem chamou decidir onde mostrar (o MAL Tracker junta ao card de
        "Completou"; o que não for exibido lá vai para `anunciar_pagas`).
        """
        # lock: evita duas conferências ao mesmo tempo (tracker + evento + rede de segurança)
        async with self._lock_verificacao:
            return await self._conferir()

    async def _conferir(self) -> list[dict]:
        """Paga as quests concluídas, avisa por DM e devolve as pagas (sem anunciar no canal)."""
        try:
            pagas, vencidas, abandonadas = await asyncio.to_thread(_verificar_quests)
        except Exception as e:
            erros.registrar(e, "Erro na verificação")
            return []
        for q in pagas:
            print(f"[MangaQuest] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"🎉 **Quest concluída!** Você leu **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
        for q in vencidas:
            print(f"[MangaQuest] {q['discord_id']} perdeu o prazo de '{q['titulo']}'")
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da quest de mangá **{q['titulo']}** acabou. Você já pode aceitar "
                f"outra quando o limite de 12h entre pedidos permitir."
            )
        for q in abandonadas:
            print(f"[Abandono] {q['discord_id']} dropou '{q['titulo']}' ({q['origem']}): abandonada automaticamente")
            await self.util.dm(q["discord_id"], texto_abandono(q))
        # a lista traz também os eventos "abandonada" (campo `evento`): o MAL Tracker usa
        # para mostrar o emoji da origem no card de "Dropou"; anunciar_pagas ignora eles
        return pagas + abandonadas

    async def anunciar_pagas(self, pagas: list[dict]):
        """Anuncia no canal (card próprio) as quests pagas que não foram juntadas a outro card."""
        for q in pagas:
            if q.get("evento", "paga") != "paga":
                continue  # abandono não tem card de conclusão
            await self.cards.anunciar(q, self.util.avisar_canal)

    # ---- Sorteio com década ----
    async def _sortear(self, ids: list[int], formato: str, min_vols: int, max_vols: int,
                       genero: str | None = None, decada: str | None = None,
                       excluir: list[int] | None = None, mods=None, dropados: set[int] = frozenset()):
        inicio = fim = None
        if decada:
            _, inicio, fim = DECADAS[decada]
        return await self.util.sortear(
            ids, formato, min_vols, max_vols, genero, inicio, fim, excluir=excluir, mods=mods,
            dropados=dropados,
        )

    # ---- Autocomplete ----
    async def _autocomplete_usuario(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Sugere primeiro as contas vinculadas ao próprio Discord; sem vínculo, as do servidor."""
        nomes = await asyncio.to_thread(_contas_do_discord, interaction.user.id, interaction.guild_id)
        if not nomes:
            nomes = await asyncio.to_thread(_buscar_usernames, current, interaction.guild_id)
        return [
            app_commands.Choice(name=n[:100], value=n)
            for n in nomes if current.lower() in n.lower()
        ][:25]

    async def _autocomplete_quest(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        ativas = await asyncio.to_thread(_quests_ativas, interaction.user.id, interaction.guild_id)
        return [
            app_commands.Choice(name=titulo[:100], value=str(qid))
            for qid, titulo, *_ in ativas
            if current.lower() in titulo.lower()
        ][:25]

    # ---- /quest_manga ----
    @app_commands.command(
        name="quest_manga",
        description="Receba uma quest de mangá e ganhe flingers ao completá-lo (1 pedido a cada 12h)."
    )
    @app_commands.describe(
        formato="Formato do mangá",
        duracao="Quantidade de volumes (só para mangá, não para one-shot)",
        genero=f"Filtrar por gênero (+{CUSTO_FILTRO_GENERO} flingers)",
        decada=f"Filtrar pela década de estreia (+{CUSTO_FILTRO_DECADA} flingers)",
        usuario="Conta do MAL/AniList (opcional: usa a que você vinculou no /mal_entrar)",
    )
    @app_commands.choices(
        formato=[
            app_commands.Choice(name="Mangá",    value="MANGA"),
            app_commands.Choice(name="One-shot", value=ONE_SHOT),
        ],
        duracao=[
            app_commands.Choice(name="Curto (1–5 volumes)",         value="curto"),
            app_commands.Choice(name="Médio (6–15 volumes)",       value="medio"),
            app_commands.Choice(name="Longo (16–30 volumes)",      value="longo"),
            app_commands.Choice(name="Muito longo (31+ volumes)",  value="muito_longo"),
        ],
        genero=[app_commands.Choice(name=rotulo, value=valor) for rotulo, valor in GENEROS.items()],
        decada=[app_commands.Choice(name=rotulo, value=chave) for chave, (rotulo, _, _) in DECADAS.items()],
    )
    @app_commands.autocomplete(usuario=_autocomplete_usuario)
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    async def quest_manga(
        self,
        interaction: discord.Interaction,
        formato: app_commands.Choice[str],
        duracao: app_commands.Choice[str] | None = None,
        genero: app_commands.Choice[str] | None = None,
        decada: app_commands.Choice[str] | None = None,
        usuario: str | None = None,
    ):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id

        if formato.value == "MANGA" and duracao is None:
            await interaction.response.send_message(
                "📖 Para mangás, escolha também a **duração** (nº de volumes).", ephemeral=True
            )
            return

        ativas = await asyncio.to_thread(_quests_ativas, discord_id, guild_id)
        limite = await asyncio.to_thread(_max_quests_manga, discord_id, guild_id)
        if len(ativas) >= limite:
            lista = "\n".join(f"• **{a[1]}**{_fmt_venc(a[4])}" for a in ativas)
            await interaction.response.send_message(
                f"📖 Você já tem {len(ativas)} quests de mangá ativas "
                f"(o limite é {limite}):\n{lista}\n"
                "Termine uma ou use `/manga_abandonar` para liberar uma vaga "
                "(o limite de 12h entre pedidos continua valendo).",
                ephemeral=True
            )
            return

        restante = await asyncio.to_thread(_segundos_ate_liberar, discord_id, guild_id)
        if restante > 0:
            liberar = int(time.time()) + restante
            view_cd = MangaComprarCooldownView(discord_id, guild_id)
            await interaction.response.send_message(
                f"⏳ Você já pediu uma quest de mangá recentemente. Próxima disponível <t:{liberar}:R>.\n"
                f"Quer pedir agora? Pular a espera custa **{CUSTO_COMPRAR_COOLDOWN}** flingers.",
                ephemeral=True,
                view=view_cd,
            )
            view_cd.interaction = interaction
            return

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await interaction.response.send_message(
                "⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.",
                ephemeral=True
            )
            return

        # conta do MAL/AniList: a vinculada ao Discord, ou a informada (se for sua ou sem dono)
        usuario, erro = await asyncio.to_thread(_resolver_conta, discord_id, guild_id, usuario)
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        if not await asyncio.to_thread(_mal_registrado_no_servidor, usuario, guild_id):
            await interaction.response.send_message(
                f"❌ **{usuario}** não está registrado neste servidor. Use o `/mal_entrar`.",
                ephemeral=True
            )
            return

        custo = (CUSTO_FILTRO_GENERO if genero else 0) + (CUSTO_FILTRO_DECADA if decada else 0)
        if custo:
            saldo = await asyncio.to_thread(_saldo, discord_id, guild_id)
            if saldo < custo:
                await interaction.response.send_message(
                    f"💸 Os filtros escolhidos custam **{custo}** flingers e você tem **{saldo}**.",
                    ephemeral=True
                )
                return

        await interaction.response.defer()

        ids, total_lista, ultima = await asyncio.to_thread(_ids_lidos, usuario)
        dropados = await asyncio.to_thread(_ids_dropados, usuario, "manga")
        if total_lista == 0:
            await interaction.followup.send(
                f"❌ Não encontrei a lista de mangás de **{usuario}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return

        # modificadores vigentes (gênero da semana + década sazonal do servidor)
        mods = await asyncio.to_thread(obter_modificadores, guild_id)

        # mangás que o usuário já tem em quest aceita (qualquer origem): não podem ser sorteados
        ativos = await asyncio.to_thread(_mal_ids_ativos, discord_id, guild_id)

        try:
            if formato.value == "MANGA":
                min_vols, max_vols = DURACOES_MANGA[duracao.value]
            else:
                min_vols, max_vols = 0, 100000  # one-shot: sem filtro de volumes
            manga = await self._sortear(
                ids, formato.value, min_vols, max_vols,
                genero.value if genero else None,
                decada.value if decada else None,
                excluir=ativos,
                mods=mods,
                dropados=dropados,
            )
        except Exception as e:
            erros.registrar(e, "Erro AniList")
            await interaction.followup.send(
                "⚠️ Não consegui falar com o AniList agora. Tente de novo em instantes."
            )
            return

        # texto dos filtros pagos (sem emote; vai para o card e para o reroll)
        filtros = []
        if genero:
            filtros.append(f"Gênero: {genero.name}")
        if decada:
            filtros.append(f"Década: {decada.name}")

        if manga is None:
            nomes = [n for n in (genero and genero.name, decada and decada.name) if n]
            com_filtros = f" com {' e '.join(nomes)}" if nomes else ""
            cobranca = " Seus flingers não foram cobrados." if custo else ""
            await interaction.followup.send(
                f"😕 Não achei nenhum **{formato.name}**"
                f"{f' ({duracao.name})' if formato.value == 'MANGA' else ''}{com_filtros} "
                f"que **{usuario}** ainda não tenha lido. Seu limite diário não foi gasto.{cobranca}"
            )
            return

        recusas = await asyncio.to_thread(_recusas_seguidas, guild_id)
        volumes, recompensa, prazo, mult_nota = _calcular_oferta_manga(manga, recusas)

        quest_id = await asyncio.to_thread(
            _criar_quest, discord_id, guild_id, usuario, manga, volumes, recompensa, prazo, custo
        )
        if quest_id is None:
            await interaction.followup.send(
                f"💸 Seu saldo não cobre mais os filtros (**{custo}** flingers). Nada foi cobrado."
            )
            return

        try:
            dados = _dados_card_manga(manga, volumes, recompensa, prazo, mult_nota, recusas,
                                      filtros, custo, mods=mods)
            # capa pronta para o Thumbnail (quadrado transparente com a capa na proporção original)
            dados["capa_png"] = await self.util.capa_quadrada(dados["capa"])
            ctx = {
                "usuario": usuario,
                "formato": formato.value,
                "min_vols": min_vols,
                "max_vols": max_vols,
                "genero": genero.value if genero else None,
                "decada": decada.value if decada else None,
                "ids": ids,
                "dropados": dropados,
                "ultima": ultima,
                "filtros": filtros,
                "custo_filtros": custo,
                "mods": mods,
                # já em quest ativa + o mangá desta oferta: o reroll não repete nenhum deles
                "oferecidos": ativos + [manga["idMal"]],
            }
            view = MangaQuestView(self, quest_id, discord_id, guild_id, dados, ctx)
            view.message = await interaction.followup.send(
                view=view, wait=True, **_anexos(BANNER_QUEST_MANGA, dados)
            )
        except Exception as e:
            # o card não chegou: apaga a oferta para não gastar os filtros nem as 12h à toa
            erros.registrar(e, "Erro ao mostrar a quest, desfazendo a oferta")
            desfez = await gravar_com_retentativa(
                f"Devolução dos filtros da quest ({custo} flingers para {discord_id})",
                _desfazer_quest, quest_id, discord_id, guild_id, custo
            )
            await interaction.followup.send(
                "⚠️ Não consegui mostrar a quest. "
                + ("Nada foi cobrado e você já pode pedir de novo." if desfez
                   else "Também não consegui desfazer o pedido. Avise um admin.")
            )

    # ---- /manga_abandonar ----
    @app_commands.command(
        name="manga_abandonar",
        description="Abandona uma das suas quests de mangá ativas (o limite de 12h entre pedidos continua)."
    )
    @app_commands.describe(quest="Qual quest abandonar (obrigatório se você tiver mais de uma)")
    @app_commands.autocomplete(quest=_autocomplete_quest)
    @app_commands.guild_only()
    async def manga_abandonar(self, interaction: discord.Interaction, quest: str | None = None):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id

        ativas = await asyncio.to_thread(_quests_ativas, discord_id, guild_id)
        if not ativas:
            await interaction.response.send_message(
                "Você não tem nenhuma quest de mangá ativa.", ephemeral=True
            )
            return

        if quest is None:
            if len(ativas) > 1:
                lista = "\n".join(f"• **{a[1]}**" for a in ativas)
                await interaction.response.send_message(
                    f"Você tem {len(ativas)} quests de mangá ativas:\n{lista}\n"
                    "Escolha qual abandonar no campo `quest` do comando.",
                    ephemeral=True
                )
                return
            quest_id = ativas[0][0]
        else:
            try:
                quest_id = int(quest)
            except ValueError:
                await interaction.response.send_message(
                    "Escolha uma das suas quests na lista do campo `quest`.", ephemeral=True
                )
                return

        titulo = await asyncio.to_thread(_abandonar_quest, discord_id, guild_id, quest_id)
        if not titulo:
            await interaction.response.send_message(
                "Não encontrei essa quest entre as suas ativas.", ephemeral=True
            )
            return

        restante = await asyncio.to_thread(_segundos_ate_liberar, discord_id, guild_id)
        if restante > 0:
            extra = f"Você poderá pedir outra <t:{int(time.time()) + restante}:R>."
        else:
            extra = "Você já pode pedir outra com `/quest_manga`."
        await interaction.response.send_message(
            f"🏳️ Quest **{titulo}** abandonada. {extra}", ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(MangaQuestCog(bot))