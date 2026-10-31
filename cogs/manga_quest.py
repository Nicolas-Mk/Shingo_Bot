"""
Quest pessoal de mangá: /manga_aleatorio, reroll, compra de cooldown, /manga_quests,
/manga_abandonar, /manga_mural e a verificação das quests aceitas (inclusive as de origem
'guilda', criadas pelo manga_pedido.py). Tabelas próprias (manga_quests, manga_quest_recusas):
limite de quests ativas e cooldown de 12h são independentes dos de anime.

A oferta da quest usa Discord Components V2 (discord.py 2.6+), igual ao anime: banner no topo,
informações em texto com a capa à direita e os botões Aceitar / Recusar / Reroll dentro do
próprio card.
"""
import asyncio
import math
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
    _fmt_data,
    _fmt_dias_restantes,
    _fmt_venc,
    _mal_registrado_no_servidor,
    _rodape_quest,
    _status_do_snapshot,
    _usuario_registrado,
)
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
    _raids_ativas_manga,
)
# GENEROS e DECADAS vivem em modificadores.py (compartilhados com o anime)
from cogs.utils.modificadores import DECADAS, GENEROS, obter_modificadores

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


# ------------------------------- BANCO ---------------------------------
# manga_quests.origem: 'pessoal' (/manga_aleatorio) ou 'guilda' (pedido da guilda).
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


def _quests_do_servidor(guild_id: int) -> list[tuple]:
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT discord_id, titulo, mal_id, recompensa, expira_em FROM manga_quests "
            "WHERE guild_id = ? AND status = 'aceita' "
            "AND (expira_em IS NULL OR expira_em > ?) ORDER BY aceita_em",
            (guild_id, _agora()),
        ).fetchall()
    conn.close()
    return rows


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


def _aceitar_quest(quest_id: int) -> tuple[str | None, str | None]:
    """(data_limite_iso, None) se aceitou, ou (None, "indisponivel"|"limite")."""
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")  # serializa com o aceite de pedidos da guilda
        row = conn.execute(
            "SELECT discord_id, guild_id, prazo_dias FROM manga_quests "
            "WHERE id = ? AND status = 'oferecida'", (quest_id,)
        ).fetchone()
        if not row:
            return None, "indisponivel"
        discord_id, guild_id, prazo = row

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


def _verificar_quests() -> tuple[list[dict], list[dict]]:
    """
    Confere as quests de mangá aceitas (pessoais e da guilda):
      - 'completed' no snapshot (atualizado depois de aceitar e dentro do prazo): marca como
        completa e credita os flingers na mesma transação;
      - prazo estourado: marca como vencida.
    Retorna (pagas, vencidas). Bloqueante: use asyncio.to_thread.
    """
    pagas, vencidas = [], []
    conn = sqlite3.connect(DB_PATH, timeout=10)
    try:
        quests = conn.execute(
            "SELECT id, discord_id, guild_id, mal_username, mal_id, titulo, recompensa, "
            "aceita_em, expira_em, origem FROM manga_quests WHERE status = 'aceita'"
        ).fetchall()
        agora = _agora()

        for (qid, discord_id, guild_id, username, mal_id, titulo, recompensa,
             aceita_em, expira_em, origem) in quests:
            row = conn.execute(
                f"SELECT snapshot, updated_at FROM {TABLE} "
                "WHERE username = ? COLLATE NOCASE AND tipo = ? AND item_id = ?",
                (username, TIPO_MAL, int(mal_id)),
            ).fetchone()

            completo, atualizado = False, None
            if row:
                snapshot, atualizado = row
                completo = _status_do_snapshot(snapshot) == "completed"
                if completo and atualizado and aceita_em and atualizado < aceita_em:
                    completo = False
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
                              "titulo": titulo, "recompensa": recompensa, "origem": origem})

            elif expira_em and agora > expira_em:
                cur = conn.execute(
                    "UPDATE manga_quests SET status = 'vencida' WHERE id = ? AND status = 'aceita'",
                    (qid,),
                )
                conn.commit()
                if cur.rowcount == 1:
                    vencidas.append({"discord_id": discord_id, "titulo": titulo})
    finally:
        conn.close()
    return pagas, vencidas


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


def _paginas_mural(rows: list[tuple], por_pagina: int = 8) -> list[discord.Embed]:
    """Monta as páginas do mural (uma embed por página), em layout limpo, sem emotes."""
    if not rows:
        return [discord.Embed(
            title="Mural de quests de mangá",
            description="Nenhuma quest de mangá ativa neste servidor.",
            color=COR_EMBED
        )]

    paginas = []
    total_paginas = math.ceil(len(rows) / por_pagina)
    for i in range(total_paginas):
        blocos = []
        for n, (discord_id, titulo, mal_id, recompensa, expira_em) in enumerate(
            rows[i * por_pagina:(i + 1) * por_pagina], start=i * por_pagina + 1
        ):
            titulo = titulo.replace("[", "(").replace("]", ")")
            valor = f"{recompensa:,}".replace(",", ".")
            blocos.append(
                f"<@{discord_id}> - [{titulo}](https://myanimelist.net/manga/{mal_id})\n"
                f"{valor} flingers · {_fmt_dias_restantes(expira_em)}"
            )
        embed = discord.Embed(
            title="Mural de quests de mangá", description="\n\n".join(blocos), color=COR_EMBED
        )
        embed.set_footer(text=f"Página {i + 1}/{total_paginas} · {len(rows)} quest(s) ativa(s)")
        paginas.append(embed)
    return paginas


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
    oferecidos (mal_ids já mostrados nesta oferta, para não repetir).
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
                )
            except Exception as e:
                print(f"[MangaQuest] Erro AniList (reroll): {e}")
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

            self.rerolls += 1
            self.ctx["oferecidos"].append(manga["idMal"])
            self.dados = _dados_card_manga(
                manga, volumes, recompensa, prazo, mult_nota, recusas,
                self.ctx["filtros"], self.ctx["custo_filtros"], mods=self.ctx.get("mods")
            )
            # capa nova: baixa e prepara o quadrado transparente do novo mangá
            self.dados["capa_png"] = await self.cog.util.capa_quadrada(self.dados["capa"])
            self._montar()
            await interaction.edit_original_response(
                view=self, **_anexos(BANNER_QUEST_MANGA, self.dados, edicao=True)
            )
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
            except discord.HTTPException:
                pass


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
        resultado = await asyncio.to_thread(_comprar_cooldown, self.discord_id, self.guild_id)
        if resultado == "sem_saldo":
            saldo = await asyncio.to_thread(_saldo, self.discord_id, self.guild_id)
            await interaction.response.send_message(
                f"💸 Pular a espera custa **{CUSTO_COMPRAR_COOLDOWN}** flingers e você tem **{saldo}**.",
                ephemeral=True
            )
            return

        self.stop()
        if resultado == "ok":
            texto = (f"✅ Espera paga (−{CUSTO_COMPRAR_COOLDOWN} flingers)! "
                     "Já pode usar `/manga_aleatorio` de novo.")
        else:
            texto = "Você já pode pedir uma nova quest com `/manga_aleatorio`. Nada foi cobrado."
        await interaction.response.edit_message(content=texto, view=None)

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(view=None)
            except discord.HTTPException:
                pass


class MangaMuralView(discord.ui.View):
    def __init__(self, paginas: list[discord.Embed]):
        super().__init__(timeout=120)
        self.paginas = paginas
        self.indice = 0
        self.message: discord.Message | None = None

    async def _ir_para(self, interaction: discord.Interaction, novo: int):
        self.indice = novo % len(self.paginas)
        await interaction.response.edit_message(embed=self.paginas[self.indice], view=self)

    @discord.ui.button(label="Anterior", style=discord.ButtonStyle.secondary, emoji="◀️")
    async def anterior(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._ir_para(interaction, self.indice - 1)

    @discord.ui.button(label="Próxima", style=discord.ButtonStyle.secondary, emoji="▶️")
    async def proxima(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self._ir_para(interaction, self.indice + 1)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


# -------------------------------- COG ----------------------------------
class MangaQuestCog(commands.Cog):
    """Quests de mangá: recomendação aleatória pedida pelo usuário que rende flingers."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = MangaUtils(bot)
        self._lock_verificacao = asyncio.Lock()

    async def cog_load(self):
        await self.util.iniciar()
        self.verificar_quests.start()

    async def cog_unload(self):
        self.verificar_quests.cancel()
        await self.util.fechar()

    # ---- Verificação das quests ----
    # Roda logo depois de cada ciclo do MAL Tracker (evento "mal_ciclo_concluido"), com
    # rede de segurança a cada INTERVALO_FALLBACK_MIN.
    @commands.Cog.listener("on_mal_ciclo_concluido")
    async def _apos_ciclo_mal(self):
        await self._rodar_verificacao()

    @tasks.loop(minutes=INTERVALO_FALLBACK_MIN)
    async def verificar_quests(self):
        await self._rodar_verificacao()

    @verificar_quests.before_loop
    async def _antes_da_verificacao(self):
        await self.bot.wait_until_ready()

    async def _rodar_verificacao(self):
        async with self._lock_verificacao:
            await self._verificar_e_avisar()

    async def _verificar_e_avisar(self):
        try:
            pagas, vencidas = await asyncio.to_thread(_verificar_quests)
        except Exception as e:
            print(f"[MangaQuest] Erro na verificação: {e}")
            return
        for q in pagas:
            print(f"[MangaQuest] {q['discord_id']} completou '{q['titulo']}' (+{q['recompensa']})")
            await self.util.dm(
                q["discord_id"],
                f"🎉 **Quest concluída!** Você leu **{q['titulo']}** "
                f"e ganhou **{q['recompensa']}** flingers."
            )
            if q["origem"] == "guilda":
                aviso = (f"🏛️ <@{q['discord_id']}> concluiu o pedido da guilda de mangá "
                         f"**{q['titulo']}** e ganhou **{q['recompensa']}** flingers!")
            else:
                aviso = (f"🎉 <@{q['discord_id']}> concluiu a quest de mangá **{q['titulo']}** "
                         f"e ganhou **{q['recompensa']}** flingers!")
            await self.util.avisar_canal(q["guild_id"], aviso)
        for q in vencidas:
            print(f"[MangaQuest] {q['discord_id']} perdeu o prazo de '{q['titulo']}'")
            await self.util.dm(
                q["discord_id"],
                f"⌛ O prazo da quest de mangá **{q['titulo']}** acabou. Você já pode aceitar "
                f"outra quando o limite de 12h entre pedidos permitir."
            )

    # ---- Sorteio com década ----
    async def _sortear(self, ids: list[int], formato: str, min_vols: int, max_vols: int,
                       genero: str | None = None, decada: str | None = None,
                       excluir: list[int] | None = None, mods=None):
        inicio = fim = None
        if decada:
            _, inicio, fim = DECADAS[decada]
        return await self.util.sortear(
            ids, formato, min_vols, max_vols, genero, inicio, fim, excluir=excluir, mods=mods
        )

    # ---- Autocomplete ----
    async def _autocomplete_usuario(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        nomes = await asyncio.to_thread(_buscar_usernames, current, interaction.guild_id)
        return [app_commands.Choice(name=n, value=n) for n in nomes]

    async def _autocomplete_quest(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        ativas = await asyncio.to_thread(_quests_ativas, interaction.user.id, interaction.guild_id)
        return [
            app_commands.Choice(name=titulo[:100], value=str(qid))
            for qid, titulo, *_ in ativas
            if current.lower() in titulo.lower()
        ][:25]

    # ---- /manga_aleatorio ----
    @app_commands.command(
        name="manga_aleatorio",
        description="Receba uma quest de mangá e ganhe flingers ao completá-lo (1 pedido a cada 12h)."
    )
    @app_commands.describe(
        usuario="Seu usuário do MAL (o mesmo do /mal_entrar)",
        formato="Formato do mangá",
        duracao="Quantidade de volumes (só para mangá, não para one-shot)",
        genero=f"Filtrar por gênero (+{CUSTO_FILTRO_GENERO} flingers)",
        decada=f"Filtrar pela década de estreia (+{CUSTO_FILTRO_DECADA} flingers)",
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
    async def manga_aleatorio(
        self,
        interaction: discord.Interaction,
        usuario: str,
        formato: app_commands.Choice[str],
        duracao: app_commands.Choice[str] | None = None,
        genero: app_commands.Choice[str] | None = None,
        decada: app_commands.Choice[str] | None = None,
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
        if total_lista == 0:
            await interaction.followup.send(
                f"❌ Não encontrei a lista de mangás de **{usuario}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return

        # modificadores vigentes (gênero da semana + década sazonal do servidor)
        mods = await asyncio.to_thread(obter_modificadores, guild_id)

        try:
            if formato.value == "MANGA":
                min_vols, max_vols = DURACOES_MANGA[duracao.value]
            else:
                min_vols, max_vols = 0, 100000  # one-shot: sem filtro de volumes
            manga = await self._sortear(
                ids, formato.value, min_vols, max_vols,
                genero.value if genero else None,
                decada.value if decada else None,
                mods=mods,
            )
        except Exception as e:
            print(f"[MangaQuest] Erro AniList: {e}")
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
            "ultima": ultima,
            "filtros": filtros,
            "custo_filtros": custo,
            "mods": mods,
            "oferecidos": [manga["idMal"]],
        }
        view = MangaQuestView(self, quest_id, discord_id, guild_id, dados, ctx)
        view.message = await interaction.followup.send(
            view=view, wait=True, **_anexos(BANNER_QUEST_MANGA, dados)
        )

    @manga_aleatorio.error
    async def manga_aleatorio_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.CommandOnCooldown):
            await interaction.response.send_message(
                f"⏳ Aguarde {error.retry_after:.0f}s para usar de novo.",
                ephemeral=True
            )
        else:
            raise error

    # ---- /manga_quests ----
    @app_commands.command(
        name="manga_quests",
        description="Mostra suas quests de mangá ativas e quando poderá pedir outra."
    )
    @app_commands.guild_only()
    async def manga_quests(self, interaction: discord.Interaction):
        ativas = await asyncio.to_thread(_quests_ativas, interaction.user.id, interaction.guild_id)
        restante = await asyncio.to_thread(_segundos_ate_liberar, interaction.user.id, interaction.guild_id)
        limite = await asyncio.to_thread(_max_quests_manga, interaction.user.id, interaction.guild_id)

        embed = discord.Embed(title="📖 Suas quests de mangá", color=COR_EMBED)
        if ativas:
            for _, titulo, mal_id, recompensa, expira_em, origem in ativas:
                venc = ""
                if expira_em:
                    venc = f"\n⏳ Vence <t:{int(datetime.fromisoformat(expira_em).timestamp())}:R>"
                tag = "🏛️ Pedido da guilda • " if origem == "guilda" else ""
                embed.add_field(
                    name=titulo,
                    value=f"{tag}🏆 {recompensa} flingers • "
                          f"[MAL](https://myanimelist.net/manga/{mal_id}){venc}",
                    inline=False
                )
            embed.description = f"{len(ativas)}/{limite} quests ativas."
        else:
            embed.description = "Nenhuma quest de mangá ativa."

        raids = await asyncio.to_thread(_raids_ativas_manga, interaction.user.id, interaction.guild_id)
        for titulo, mal_id, recompensa, expira_em in raids:
            embed.add_field(
                name=titulo,
                value=f"⚔️ Raid • 🏆 {recompensa} flingers • "
                      f"[MAL](https://myanimelist.net/manga/{mal_id}){_fmt_venc(expira_em)}",
                inline=False
            )

        if restante > 0:
            embed.add_field(
                name="Próximo pedido",
                value=f"<t:{int(time.time()) + restante}:R>",
                inline=False
            )
        else:
            embed.set_footer(text="Você já pode pedir uma nova quest com /manga_aleatorio.")
        await interaction.response.send_message(embed=embed, ephemeral=True)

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
            extra = "Você já pode pedir outra com `/manga_aleatorio`."
        await interaction.response.send_message(
            f"🏳️ Quest **{titulo}** abandonada. {extra}", ephemeral=True
        )

    # ---- /manga_mural ----
    @app_commands.command(
        name="manga_mural",
        description="Mostra as quests de mangá ativas de todos neste servidor."
    )
    @app_commands.guild_only()
    async def manga_mural(self, interaction: discord.Interaction):
        rows = await asyncio.to_thread(_quests_do_servidor, interaction.guild_id)
        paginas = _paginas_mural(rows)

        if len(paginas) == 1:
            await interaction.response.send_message(embed=paginas[0])
            return

        view = MangaMuralView(paginas)
        await interaction.response.send_message(embed=paginas[0], view=view)
        view.message = await interaction.original_response()


async def setup(bot: commands.Bot):
    await bot.add_cog(MangaQuestCog(bot))