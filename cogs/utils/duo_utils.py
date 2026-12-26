"""
Duo: uma pessoa chama outra para assistir o mesmo anime. Funciona na oferta de quest
(anime_quest.py) e no pedido da guilda (anime_pedido.py).

Fluxo:
  1. Botão "Duo" -> abre um modal com um seletor de usuário (UserSelect, discord.py 2.6+).
  2. Quem foi escolhido recebe, no canal, uma mensagem de convite com botões Sim / Não.
  3. No "Sim", UMA transação no banco aceita a quest/pedido de quem chamou e cria a quest
     de quem foi chamado. Se qualquer checagem falhar, nada muda para nenhum dos dois.

Depois disso cada um tem a sua própria quest em anime_quests, então a conferência e o
pagamento (anime_quest.py::_verificar_quests) continuam iguais: cada um recebe a recompensa
quando completar o anime na própria lista.

A quest de quem é convidado nasce com origem 'guilda' de propósito: só as 'pessoal' contam no
cooldown de 12h, e aceitar um convite não deve iniciar a espera de ninguém.
"""
import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import discord

from cogs.utils.anime_utils import (
    DB_PATH,
    MAX_QUESTS_ATIVAS,
    _agora,
    _fmt_flingers,
    _ids_vistos,
    _mal_do_discord,
    _usuario_registrado,
)
from utils.erros import erros

CONVITE_TIMEOUT = 300  # segundos para o convidado responder


# ------------------------------- BANCO ---------------------------------
def _sem_vaga(conn: sqlite3.Connection, discord_id: int, guild_id: int,
              mal_id: int) -> str | None:
    """Mensagem de erro se a pessoa não puder receber a quest (duplicada ou no limite)."""
    repetida = conn.execute(
        "SELECT 1 FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
        "AND mal_id = ? AND status = 'aceita'",
        (discord_id, guild_id, mal_id),
    ).fetchone()
    if repetida:
        return f"<@{discord_id}> já tem uma quest ativa com esse anime."

    ativas = conn.execute(
        "SELECT COUNT(*) FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
        "AND status = 'aceita' AND origem != 'roleta' "
        "AND (expira_em IS NULL OR expira_em > ?)",
        (discord_id, guild_id, _agora()),
    ).fetchone()[0]
    tem_slot = conn.execute(
        "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
        (discord_id, guild_id),
    ).fetchone()
    limite = MAX_QUESTS_ATIVAS + (1 if tem_slot else 0)
    if ativas >= limite:
        return f"<@{discord_id}> já está com o limite de {limite} quests ativas."
    return None


def _inserir_quest(conn, discord_id, guild_id, username, mal_id, titulo, formato,
                   minutos, recompensa, prazo, agora_iso, expira, origem):
    conn.execute(
        "INSERT INTO anime_quests "
        "(discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
        " recompensa, prazo_dias, status, criada_em, aceita_em, expira_em, origem) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'aceita', ?, ?, ?, ?)",
        (discord_id, guild_id, username, mal_id, titulo, formato, minutos,
         recompensa, prazo, agora_iso, agora_iso, expira, origem),
    )


def oferta_aberta(quest_id: int) -> dict | None:
    """Dados da oferta de quest ainda 'oferecida' (None se já foi aceita/recusada/expirou)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id, titulo, recompensa, prazo_dias FROM anime_quests "
            "WHERE id = ? AND status = 'oferecida'",
            (quest_id,),
        ).fetchone()
    conn.close()
    if not row:
        return None
    return {"mal_id": int(row[0]), "titulo": row[1], "recompensa": row[2], "prazo": row[3]}


def aceitar_duo_quest(quest_id: int, mal_id: int, parceiro_id: int,
                      parceiro_user: str) -> tuple[dict | None, str | None]:
    """
    Aceita a oferta de quest de quem chamou e cria a quest do convidado, na mesma transação.
    `mal_id` é o anime que estava na oferta quando o convite foi enviado: se um reroll trocou
    o anime nesse meio tempo, o convite deixa de valer.
    Retorna ({titulo, recompensa, expira}, None) ou (None, mensagem_de_erro).
    Bloqueante: use asyncio.to_thread.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT discord_id, guild_id, mal_id, titulo, formato, minutos, recompensa, "
            "prazo_dias FROM anime_quests WHERE id = ? AND status = 'oferecida'",
            (quest_id,),
        ).fetchone()
        if not row or int(row[2]) != int(mal_id):
            return None, "A oferta mudou ou não está mais disponível."
        host_id, guild_id, _, titulo, formato, minutos, recompensa, prazo = row

        for uid in (host_id, parceiro_id):
            erro = _sem_vaga(conn, uid, guild_id, mal_id)
            if erro:
                return None, erro

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")

        conn.execute(
            "UPDATE anime_quests SET status = 'aceita', aceita_em = ?, expira_em = ? "
            "WHERE id = ?",
            (agora_iso, expira, quest_id),
        )
        # alguém aceitou: o preço volta ao normal (igual ao aceite normal)
        conn.execute(
            "UPDATE anime_quest_recusas SET recusas = 0, atualizado_em = ? WHERE guild_id = ?",
            (_agora(), guild_id),
        )
        _inserir_quest(conn, parceiro_id, guild_id, parceiro_user, mal_id, titulo, formato,
                       minutos, recompensa, prazo, agora_iso, expira, "guilda")
        conn.commit()
        return {"titulo": titulo, "recompensa": recompensa, "expira": expira}, None
    finally:
        conn.close()


def aceitar_duo_pedido(message_id: int, guild_id: int, host_id: int, host_user: str,
                       parceiro_id: int, parceiro_user: str) -> tuple[dict | None, str | None]:
    """
    Aceita o pedido da guilda para a dupla: marca como 'aceito' (aceito_por = quem chamou) e
    cria as duas quests (origem 'guilda'), tudo na mesma transação.
    Retorna (info, None) ou (None, mensagem_de_erro). Bloqueante.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        p = conn.execute(
            "SELECT id, mal_id, titulo, formato, minutos, recompensa, prazo_dias "
            "FROM anime_pedidos_guilda "
            "WHERE message_id = ? AND guild_id = ? AND status = 'aberto'",
            (message_id, guild_id),
        ).fetchone()
        if not p:
            return None, "Alguém foi mais rápido: esse pedido já foi aceito ou expirou."
        pid, mal_id, titulo, formato, minutos, recompensa, prazo = p

        for uid in (host_id, parceiro_id):
            erro = _sem_vaga(conn, uid, guild_id, mal_id)
            if erro:
                return None, erro

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")

        conn.execute(
            "UPDATE anime_pedidos_guilda SET status = 'aceito', aceito_por = ?, aceito_em = ? "
            "WHERE id = ?",
            (host_id, agora_iso, pid),
        )
        for uid, user in ((host_id, host_user), (parceiro_id, parceiro_user)):
            _inserir_quest(conn, uid, guild_id, user, mal_id, titulo, formato, minutos,
                           recompensa, prazo, agora_iso, expira, "guilda")
        conn.commit()
        return {
            "titulo": titulo, "recompensa": recompensa, "expira": expira,
            "mal_id": mal_id, "formato": formato, "minutos": minutos, "prazo": prazo,
        }, None
    finally:
        conn.close()


# ----------------------------- VALIDAÇÃO -------------------------------
async def validar_parceiro(host: discord.abc.User, parceiro: discord.abc.User,
                           guild_id: int, mal_id: int) -> tuple[str | None, str | None]:
    """
    Confere se `parceiro` pode fazer duo nesse anime. Retorna (usuario_mal, None) ou
    (None, mensagem_de_erro). O limite de quests e a duplicidade são conferidos de novo
    dentro da transação, na hora em que o convite é aceito.
    """
    if parceiro.bot:
        return None, "🤖 Bots não assistem anime (ainda). Escolha uma pessoa."
    if parceiro.id == host.id:
        return None, "Você não pode fazer duo consigo mesmo."
    if not await asyncio.to_thread(_usuario_registrado, parceiro.id, guild_id):
        return None, f"⚠️ {parceiro.mention} não está registrado neste servidor (`/registrar`)."

    username = await asyncio.to_thread(_mal_do_discord, parceiro.id, guild_id)
    if not username:
        return None, (f"⚠️ {parceiro.mention} não tem conta do MAL/AniList vinculada. "
                      "Ela precisa usar o `/mal_entrar` antes.")

    ids, total_lista, _ = await asyncio.to_thread(_ids_vistos, username)
    if total_lista == 0:
        return None, f"❌ Não encontrei a lista de **{username}** no banco."
    if mal_id in ids:
        return None, (f"📺 {parceiro.mention} já tem esse anime na lista do MAL "
                      "(fora do plan to watch), então não dá para fazer duo nele.")
    return username, None


# -------------------------------- UI -----------------------------------
class SeletorDuoModal(discord.ui.Modal, title="Chamar alguém para o duo"):
    """Dialog com um seletor de usuário. `ao_escolher(interaction, membro)` recebe a escolha."""

    def __init__(self, ao_escolher):
        super().__init__()
        self.ao_escolher = ao_escolher
        self.seletor = discord.ui.Label(
            text="Quem vai assistir com você?",
            description="Escolha a pessoa que vai receber o convite.",
            component=discord.ui.UserSelect(
                placeholder="Selecione um membro", min_values=1, max_values=1
            ),
        )
        self.add_item(self.seletor)

    async def on_submit(self, interaction: discord.Interaction):
        parceiro = self.seletor.component.values[0]
        await self.ao_escolher(interaction, parceiro)


class ConviteDuoView(discord.ui.View):
    """
    Convite com Sim / Não, só o convidado responde. `ao_aceitar(interaction)` roda no "Sim" e
    devolve None se deu certo ou a mensagem de erro (o convite então é cancelado).
    """

    def __init__(self, convidante: discord.abc.User, convidado: discord.abc.User,
                 titulo: str, ao_aceitar):
        super().__init__(timeout=CONVITE_TIMEOUT)
        self.convidante = convidante
        self.convidado = convidado
        self.titulo = titulo
        self.ao_aceitar = ao_aceitar
        self.processando = False
        self.message: discord.Message | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.convidado.id:
            await interaction.response.send_message(
                "Esse convite não é para você.", ephemeral=True
            )
            return False
        return True

    @discord.ui.button(label="Sim", style=discord.ButtonStyle.success, emoji="✅")
    async def sim(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer()
        if self.processando:
            return
        self.processando = True
        try:
            erro = await self.ao_aceitar(interaction)
        except Exception as e:
            erros.registrar(e, "Erro ao aceitar convite")
            erro = "Algo deu errado ao formar o duo."
        self.stop()
        if erro:
            texto = f"❌ Duo cancelado: {erro}"
        else:
            texto = (f"🤝 **Duo formado!** {self.convidante.mention} e {self.convidado.mention} "
                     f"aceitaram **{self.titulo}**. Cada um recebe a recompensa ao marcar "
                     "como Completed no MAL.")
        await interaction.edit_original_response(
            content=texto, view=None, allowed_mentions=discord.AllowedMentions.none()
        )

    @discord.ui.button(label="Não", style=discord.ButtonStyle.danger, emoji="✖️")
    async def nao(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(
            content=f"✖️ {self.convidado.mention} recusou o duo de **{self.titulo}**.",
            view=None, allowed_mentions=discord.AllowedMentions.none(),
        )

    async def on_timeout(self):
        if self.message and not self.processando:
            try:
                await self.message.edit(
                    content=f"⌛ O convite de duo para **{self.titulo}** expirou.",
                    view=None, allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass


async def enviar_convite(interaction: discord.Interaction, parceiro: discord.abc.User,
                         titulo: str, recompensa: int, prazo: int, ao_aceitar):
    """Responde ao envio do modal publicando o convite (com menção) no canal."""
    host = interaction.user
    view = ConviteDuoView(host, parceiro, titulo, ao_aceitar)
    texto = (f"🤝 {parceiro.mention}, {host.mention} chamou você para assistir "
             f"**{titulo}** em duo!\n"
             f"Se aceitar, vocês dois recebem a quest e cada um ganha "
             f"**{_fmt_flingers(recompensa)}** flingers ao completar (prazo: {prazo} dias).")
    await interaction.response.send_message(
        texto, view=view, allowed_mentions=discord.AllowedMentions(users=[parceiro])
    )
    view.message = await interaction.original_response()


async def setup(bot):
    """Sem cog: o setup vazio só evita erro se o loader carregar todo arquivo da pasta."""
    pass