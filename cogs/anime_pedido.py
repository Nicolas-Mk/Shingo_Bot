"""
Pedido da guilda: a cada 4~6h o bot publica no canal do MAL Tracker um anime que QUALQUER
pessoa do servidor pode aceitar (primeiro a clicar leva). Aceitar cria uma quest com
origem 'guilda' em anime_quests; a conferência/pagamento dela é feita pelo anime_quest.py.
"""
import asyncio
import random
import sqlite3
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    CHAVE_CANAL_MAL,
    DB_PATH,
    DURACOES,
    MAX_QUESTS_ATIVAS,
    AnimeUtils,
    _agora,
    _calcular_oferta,
    _canal_mal,
    _embed_quest,
    _fmt_data,
    _ids_vistos,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _max_quests,
    _usuario_registrado,
)
from cogs.utils.modificadores import obter_modificadores

# ----------------------------- CONFIGURAÇÃO -----------------------------
# A cada PEDIDO_MIN_HORAS~PEDIDO_MAX_HORAS (sorteado) o bot publica no canal do MAL Tracker
# um anime que QUALQUER pessoa do servidor pode aceitar (primeiro a clicar leva). Sem reroll.
# Só um pedido fica aberto por servidor: quando sai o próximo, o anterior expira.
# O pedido NÃO conta no cooldown de 12h e não mexe no contador de recusas.
# Os modificadores semanal/sazonal valem também aqui (sorteio ponderado).
COR_PEDIDO = 0xE67E22
PEDIDO_MIN_HORAS = 4
PEDIDO_MAX_HORAS = 6
PEDIDO_RETRY_MIN = 30          # se não achar anime/publicar, tenta de novo em tantos minutos
INTERVALO_PEDIDOS_MIN = 5      # de quanto em quanto tempo o loop vê se algum servidor está na hora
MULT_PEDIDO_GUILDA = 1.0       # multiplicador extra da recompensa (1.0 = igual às quests normais)

# Chave de guild_config do módulo (o ConfigCog guarda "modulo_<nome>_ativo"; sem registro = ativo).
CHAVE_MODULO_PEDIDO = "modulo_pedido_guilda_ativo"

# Tipos sorteados para o pedido: (formato, duração, peso). duração = chave de DURACOES (só TV).
PEDIDO_SORTEIO = [
    ("TV",    "one_cour", 4),
    ("TV",    "two_cour", 3),
    ("TV",    "longo",    1),
    ("MOVIE", None,       3),
    ("OVA",   None,       1),
    ("ONA",   None,       1),
]


# ------------------------------- BANCO ---------------------------------
# anime_pedidos_guilda: aberto -> aceito | expirado. anime_pedido_agenda guarda quando sai
# o próximo pedido de cada servidor.

def _delay_normal() -> timedelta:
    """Intervalo sorteado até o próximo pedido (PEDIDO_MIN_HORAS a PEDIDO_MAX_HORAS)."""
    return timedelta(hours=random.uniform(PEDIDO_MIN_HORAS, PEDIDO_MAX_HORAS))


def _reagendar_pedido(guild_id: int, delay: timedelta):
    """Define quando sai o próximo pedido deste servidor."""
    proximo = (datetime.now(timezone.utc) + delay).isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO anime_pedido_agenda (guild_id, proximo_em) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET proximo_em = excluded.proximo_em",
            (guild_id, proximo),
        )
    conn.close()


def _guildas_com_pedido_devido() -> list[tuple[int, int]]:
    """
    (guild_id, canal_id) dos servidores com canal_mal configurado, módulo ativo e pedido
    na hora. Servidores que ainda não têm agenda ganham uma (primeiro pedido daqui a
    4~6h, sem disparar de cara no deploy). Bloqueante: use asyncio.to_thread.
    """
    agora = _agora()
    devidos = []
    conn = sqlite3.connect(DB_PATH)
    try:
        canais = conn.execute(
            "SELECT guild_id, CAST(valor AS INTEGER) FROM guild_config WHERE chave = ?",
            (CHAVE_CANAL_MAL,),
        ).fetchall()
        for guild_id, canal_id in canais:
            if not canal_id:
                continue
            modulo = conn.execute(
                "SELECT valor FROM guild_config WHERE guild_id = ? AND chave = ?",
                (guild_id, CHAVE_MODULO_PEDIDO),
            ).fetchone()
            if modulo is not None and int(modulo[0]) == 0:
                continue  # módulo desativado neste servidor
            row = conn.execute(
                "SELECT proximo_em FROM anime_pedido_agenda WHERE guild_id = ?", (guild_id,)
            ).fetchone()
            if row is None:
                proximo = (datetime.now(timezone.utc) + _delay_normal()).isoformat(timespec="seconds")
                conn.execute(
                    "INSERT INTO anime_pedido_agenda (guild_id, proximo_em) VALUES (?, ?)",
                    (guild_id, proximo),
                )
                continue
            if row[0] <= agora:
                devidos.append((guild_id, canal_id))
        conn.commit()
    finally:
        conn.close()
    return devidos


def _mal_ids_pedidos(guild_id: int) -> list[int]:
    """mal_ids dos pedidos recentes do servidor (para não repetir anime)."""
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM anime_pedidos_guilda WHERE guild_id = ? "
            "ORDER BY id DESC LIMIT 200",
            (guild_id,),
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


def _registrar_pedido(guild_id: int, canal_id: int, message_id: int, anime: dict,
                      minutos: int, recompensa: int, prazo: int) -> list[tuple[int, int]]:
    """
    Registra o pedido novo como 'aberto' e expira os anteriores ainda abertos do servidor
    (só um fica aberto por vez). Retorna [(canal_id, message_id)] dos expirados, para o
    bot atualizar as mensagens antigas.
    """
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        anteriores = conn.execute(
            "SELECT canal_id, message_id FROM anime_pedidos_guilda "
            "WHERE guild_id = ? AND status = 'aberto'", (guild_id,)
        ).fetchall()
        conn.execute(
            "UPDATE anime_pedidos_guilda SET status = 'expirado' "
            "WHERE guild_id = ? AND status = 'aberto'", (guild_id,)
        )
        conn.execute(
            "INSERT INTO anime_pedidos_guilda "
            "(guild_id, canal_id, message_id, mal_id, titulo, formato, minutos, recompensa, "
            " prazo_dias, status, criado_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberto', ?)",
            (guild_id, canal_id, message_id, anime["idMal"], titulo, anime["format"],
             minutos, recompensa, prazo, _agora()),
        )
        conn.commit()
        return anteriores
    finally:
        conn.close()


def _pedido_aberto(message_id: int) -> int | None:
    """mal_id do pedido aberto ligado a esta mensagem (None se já foi aceito/expirou)."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id FROM anime_pedidos_guilda WHERE message_id = ? AND status = 'aberto'",
            (message_id,),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _aceitar_pedido_db(message_id: int, discord_id: int, guild_id: int,
                       mal_username: str) -> tuple[str, dict | None]:
    """
    Aceita o pedido: marca como 'aceito' e cria a quest do usuário (já 'aceita', origem
    'guilda') na mesma transação. Só um usuário consegue (BEGIN IMMEDIATE + status 'aberto').
    Retorna ("ok", info) ou (motivo, None) com motivo "indisponivel", "limite" ou "repetida".
    O limite é MAX_QUESTS_ATIVAS, +1 para quem comprou o "Slot extra de quest" na loja.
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
            return "indisponivel", None
        pid, mal_id, titulo, formato, minutos, recompensa, prazo = p

        ativas = conn.execute(
            "SELECT mal_id FROM anime_quests WHERE discord_id = ? AND guild_id = ? "
            "AND status = 'aceita' AND (expira_em IS NULL OR expira_em > ?)",
            (discord_id, guild_id, _agora()),
        ).fetchall()
        tem_slot = conn.execute(
            "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
        limite = MAX_QUESTS_ATIVAS + (1 if tem_slot else 0)
        if len(ativas) >= limite:
            return "limite", None
        if any(int(a[0]) == mal_id for a in ativas):
            return "repetida", None

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE anime_pedidos_guilda SET status = 'aceito', aceito_por = ?, aceito_em = ? "
            "WHERE id = ?",
            (discord_id, agora_iso, pid),
        )
        conn.execute(
            "INSERT INTO anime_quests "
            "(discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
            " recompensa, prazo_dias, status, criada_em, aceita_em, expira_em, origem) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'aceita', ?, ?, ?, 'guilda')",
            (discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos,
             recompensa, prazo, agora_iso, agora_iso, expira),
        )
        conn.commit()
        return "ok", {"titulo": titulo, "recompensa": recompensa, "expira": expira}
    finally:
        conn.close()


# ------------------------------ EMBEDS ---------------------------------
def _embed_pedido(anime: dict, minutos: int, recompensa: int, prazo: int,
                  mult_nota: float, mods=None) -> discord.Embed:
    """Embed do pedido da guilda (mesmo layout da quest, com título/rodapé próprios)."""
    titulo = anime["title"]["english"] or anime["title"]["romaji"]
    embed = _embed_quest(anime, minutos, recompensa, prazo, None, mult_nota, 0, mods=mods)
    embed.title = f"🏛️ Pedido da guilda: {titulo}"
    embed.color = COR_PEDIDO
    if MULT_PEDIDO_GUILDA != 1:
        embed.add_field(name="🏛️ Bônus da guilda", value=f"×{MULT_PEDIDO_GUILDA:.2f}", inline=True)
    embed.set_footer(
        text="Qualquer pessoa do servidor pode aceitar • vale até o próximo pedido"
    )
    return embed


# -------------------------------- VIEWS --------------------------------
class PedidoGuildaView(discord.ui.View):
    """
    Botão do pedido da guilda. É PERSISTENTE (timeout=None + custom_id fixo, registrado em
    cog_load com bot.add_view), então continua funcionando depois que o bot reinicia. O
    pedido é identificado pelo id da mensagem em que o botão foi clicado.
    """

    def __init__(self, cog: "PedidoGuildaCog"):
        super().__init__(timeout=None)
        self.cog = cog

    @discord.ui.button(label="Aceitar pedido", style=discord.ButtonStyle.success,
                       emoji="🏛️", custom_id="anime_pedido:aceitar")
    async def aceitar(self, interaction: discord.Interaction, button: discord.ui.Button):
        await self.cog._clicou_pedido(interaction)


class UsuarioMalModal(discord.ui.Modal, title="Aceitar pedido da guilda"):
    """Pergunta o usuário do MAL de quem está aceitando (quando o bot não sabe sozinho)."""

    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "PedidoGuildaCog", message: discord.Message):
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._aceitar_pedido(interaction, self.message, self.usuario.value.strip())


# -------------------------------- COG ----------------------------------
class PedidoGuildaCog(commands.Cog):
    """Pedido da guilda: anime sorteado de tempos em tempos que qualquer um pode aceitar."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = AnimeUtils(bot)
        self.view_pedido: PedidoGuildaView | None = None

    async def cog_load(self):
        await self.util.iniciar()
        # view persistente: os botões das mensagens antigas continuam valendo após reiniciar
        self.view_pedido = PedidoGuildaView(self)
        self.bot.add_view(self.view_pedido)
        self.pedidos_guilda.start()

    async def cog_unload(self):
        self.pedidos_guilda.cancel()
        await self.util.fechar()

    # ---- Loop de publicação ----
    @tasks.loop(minutes=INTERVALO_PEDIDOS_MIN)
    async def pedidos_guilda(self):
        try:
            devidos = await asyncio.to_thread(_guildas_com_pedido_devido)
        except Exception as e:
            print(f"[AnimeQuest] Erro ao ver pedidos da guilda: {e}")
            return
        for guild_id, canal_id in devidos:
            try:
                await self._publicar_pedido(guild_id, canal_id)
            except Exception as e:
                print(f"[AnimeQuest] Erro ao publicar pedido (guild {guild_id}): {e}")

    @pedidos_guilda.before_loop
    async def _antes_dos_pedidos(self):
        await self.bot.wait_until_ready()

    @staticmethod
    def _sortear_tipo_pedido() -> tuple[str, int, int]:
        """(formato, min_eps, max_eps) do próximo pedido, pelos pesos de PEDIDO_SORTEIO."""
        formato, duracao, _ = random.choices(
            PEDIDO_SORTEIO, weights=[p for _, _, p in PEDIDO_SORTEIO]
        )[0]
        if duracao:
            min_eps, max_eps = DURACOES[duracao]
        else:
            min_eps, max_eps = 0, 100000  # sem filtro de episódios
        return formato, min_eps, max_eps

    async def _publicar_pedido(self, guild_id: int, canal_id: int) -> bool:
        """
        Sorteia um anime e publica o pedido no canal. Retorna True se publicou.
        Sucesso: o próximo sai em 4~6h. Falha (sem anime, canal inacessível): tenta de novo
        em PEDIDO_RETRY_MIN minutos.
        """
        delay = timedelta(minutes=PEDIDO_RETRY_MIN)
        try:
            canal = await self.util.canal(canal_id)
            if canal is None:
                print(f"[AnimeQuest] Pedido da guilda: canal {canal_id} inacessível (guild {guild_id})")
                return False

            # Sem lista de "vistos": o pedido é pra qualquer um. Com vistos vazio, o filtro de
            # prequel descarta sequências, então só saem animes que dá pra começar do zero.
            # Quem aceita é validado depois contra a própria lista do MAL.
            excluir = await asyncio.to_thread(_mal_ids_pedidos, guild_id)
            mods = await asyncio.to_thread(obter_modificadores, guild_id)
            anime = None
            for _ in range(3):
                formato, min_eps, max_eps = self._sortear_tipo_pedido()
                anime = await self.util.sortear(
                    [], formato, min_eps, max_eps, excluir=excluir, mods=mods
                )
                if anime:
                    break
            if anime is None:
                print(f"[AnimeQuest] Pedido da guilda: nenhum anime encontrado (guild {guild_id})")
                return False

            minutos, recompensa, prazo, mult_nota = _calcular_oferta(anime, 0)
            recompensa = round(recompensa * MULT_PEDIDO_GUILDA)
            embed = _embed_pedido(anime, minutos, recompensa, prazo, mult_nota, mods)

            try:
                msg = await canal.send(embed=embed, view=self.view_pedido)
            except discord.HTTPException as e:
                print(f"[AnimeQuest] Pedido da guilda: não consegui postar em {canal_id}: {e}")
                return False

            anteriores = await asyncio.to_thread(
                _registrar_pedido, guild_id, canal_id, msg.id, anime, minutos, recompensa, prazo
            )
            delay = _delay_normal()
            print(f"[AnimeQuest] Pedido da guilda publicado (guild {guild_id}): "
                  f"{anime['idMal']} '{embed.title}', próximo em ~{delay}")

            for canal_ant, msg_ant in anteriores:
                await self._marcar_pedido_expirado(canal_ant, msg_ant)
            return True
        finally:
            await asyncio.to_thread(_reagendar_pedido, guild_id, delay)

    async def _marcar_pedido_expirado(self, canal_id: int, message_id: int):
        """Atualiza a mensagem de um pedido que ninguém aceitou (tira o botão)."""
        canal = await self.util.canal(canal_id)
        if canal is None:
            return
        try:
            msg = await canal.fetch_message(message_id)
            kwargs = {"view": None}
            if msg.embeds:
                embed = msg.embeds[0].copy()
                embed.color = 0x95A5A6
                embed.set_footer(text="⌛ Pedido expirado (ninguém aceitou).")
                kwargs["embed"] = embed
            await msg.edit(**kwargs)
        except discord.HTTPException:
            pass  # mensagem apagada ou sem permissão

    # ---- Aceite ----
    async def _clicou_pedido(self, interaction: discord.Interaction):
        """Clique no botão do pedido: usa o MAL registrado ou pergunta por um formulário."""
        username = await asyncio.to_thread(_mal_do_discord, interaction.user.id, interaction.guild_id)
        if username:
            await self._aceitar_pedido(interaction, interaction.message, username)
        else:
            await interaction.response.send_modal(UsuarioMalModal(self, interaction.message))

    async def _aceitar_pedido(self, interaction: discord.Interaction,
                              message: discord.Message, username: str):
        discord_id = interaction.user.id
        guild_id = interaction.guild_id
        await interaction.response.defer(ephemeral=True)

        async def responder(texto: str):
            await interaction.followup.send(texto, ephemeral=True)

        if not await asyncio.to_thread(_usuario_registrado, discord_id, guild_id):
            await responder("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return
        if not await asyncio.to_thread(_mal_registrado_no_servidor, username, guild_id):
            await responder(f"❌ **{username}** não está registrado neste servidor. Use o `/mal_entrar`.")
            return

        mal_id = await asyncio.to_thread(_pedido_aberto, message.id)
        if mal_id is None:
            await responder("⌛ Esse pedido já foi aceito por alguém ou expirou.")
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
                "então não vale como pedido. Deixe pra outra pessoa!"
            )
            return

        resultado, info = await asyncio.to_thread(
            _aceitar_pedido_db, message.id, discord_id, guild_id, username
        )
        if resultado == "indisponivel":
            await responder("⌛ Alguém foi mais rápido: esse pedido já foi aceito ou expirou.")
            return
        if resultado == "limite":
            limite = await asyncio.to_thread(_max_quests, discord_id, guild_id)
            await responder(
                f"📜 Você já tem {limite} quests ativas. "
                "Termine ou abandone uma (`/anime_abandonar`) para aceitar este pedido."
            )
            return
        if resultado == "repetida":
            await responder("📜 Você já tem uma quest ativa com esse mesmo anime.")
            return

        # aceitou: mostra no canal quem pegou e tira o botão
        try:
            embed = message.embeds[0].copy() if message.embeds else discord.Embed()
            embed.color = 0x57F287
            embed.add_field(name="✅ Aceito por", value=interaction.user.mention, inline=False)
            embed.set_footer(text=f"Pedido aceito • prazo até {_fmt_data(info['expira'])}")
            await message.edit(embed=embed, view=None)
        except discord.HTTPException:
            pass

        await responder(
            f"✅ Pedido aceito! **{info['titulo']}** vale **{info['recompensa']}** flingers. "
            f"Marque como Completed no MAL até {_fmt_data(info['expira'])}."
        )

    # ---- /anime_pedido_agora (admin, útil para testar) ----
    @app_commands.command(
        name="anime_pedido_agora",
        description="[Admin] Publica um pedido da guilda agora no canal do MAL Tracker."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def anime_pedido_agora(self, interaction: discord.Interaction):
        canal_id = await asyncio.to_thread(_canal_mal, interaction.guild_id)
        if not canal_id:
            await interaction.response.send_message(
                "⚠️ Configure o canal do MAL Tracker com `/config_canal` primeiro.", ephemeral=True
            )
            return
        await interaction.response.defer(ephemeral=True)
        ok = await self._publicar_pedido(interaction.guild_id, canal_id)
        await interaction.followup.send(
            "✅ Pedido publicado no canal do MAL Tracker. O próximo sai em 4~6h."
            if ok else
            "⚠️ Não consegui publicar o pedido (sem anime, canal inacessível ou sem permissão). "
            "Veja o log do bot.",
            ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(PedidoGuildaCog(bot))