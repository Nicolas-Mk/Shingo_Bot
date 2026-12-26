"""
Pedido da guilda (mangá): a cada 4~6h o bot publica no canal do MAL Tracker um mangá que
QUALQUER pessoa do servidor pode aceitar (primeiro a clicar leva). Aceitar cria uma quest com
origem 'guilda' em manga_quests; a conferência/pagamento dela é feita pelo manga_quest.py.

O card do pedido usa Discord Components V2 (discord.py 2.6+), igual ao anime: banner no topo,
informações em texto com a capa à direita e o botão de aceitar dentro do próprio card.
"""
import asyncio
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.utils.anime_utils import (
    CHAVE_CANAL_MAL,
    DB_PATH,
    _agora,
    _anexos,
    _canal_mal,
    _fmt_data,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _usuario_registrado,
)
from cogs.utils.manga_utils import (
    BANNER_PEDIDO_MANGA,
    DURACOES_MANGA,
    MAX_QUESTS_ATIVAS_MANGA,
    MangaUtils,
    _calcular_oferta_manga,
    _container_quest_manga,
    _dados_card_lite_manga,
    _dados_card_manga,
    _ids_lidos,
    _max_quests_manga,
    _view_estatica_manga,
)
from cogs.utils.modificadores import obter_modificadores
from utils.banco import gravar_com_retentativa
from utils.erros import erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
# Só um pedido fica aberto por servidor: quando sai o próximo, o anterior expira.
# O pedido NÃO conta no cooldown de 12h e não mexe no contador de recusas.
# Os modificadores semanal/sazonal valem também aqui (sorteio ponderado).
COR_PEDIDO = 0xE67E22
COR_PEDIDO_ACEITO = 0x57F287
COR_PEDIDO_EXPIRADO = 0x95A5A6
PEDIDO_MIN_HORAS = 4
PEDIDO_MAX_HORAS = 6
PEDIDO_RETRY_MIN = 30
INTERVALO_PEDIDOS_MIN = 5
MULT_PEDIDO_GUILDA = 1.0

# custom_id do botão (fixo, para a view persistente funcionar depois de reiniciar o bot)
CUSTOM_ID_ACEITAR = "manga_pedido:aceitar"

# Quantos pedidos recentes ficam com o card completo em memória (capa, nota, gêneros...) para
# reconstruir a mensagem quando alguém aceita/expira. Se o bot reiniciar, o card é refeito só
# com o que o banco guarda (ver _dados_card_lite_manga), sem a capa.
CACHE_PEDIDOS_MAX = 50

# Chave de guild_config do módulo (sem registro = ativo). Diferente da do anime.
CHAVE_MODULO_PEDIDO = "modulo_pedido_manga_ativo"

# Tipos sorteados: (formato, duração, peso). duração = chave de DURACOES_MANGA (só MANGA).
PEDIDO_SORTEIO = [
    ("MANGA",    "curto", 4),
    ("MANGA",    "medio", 4),
    ("MANGA",    "longo", 2),
    ("ONE_SHOT", None,    2),
]


# ------------------------------- BANCO ---------------------------------
# manga_pedidos_guilda: aberto -> aceito | expirado. manga_pedido_agenda: quando sai o próximo.

def _delay_normal() -> timedelta:
    return timedelta(hours=random.uniform(PEDIDO_MIN_HORAS, PEDIDO_MAX_HORAS))


def _reagendar_pedido(guild_id: int, delay: timedelta):
    proximo = (datetime.now(timezone.utc) + delay).isoformat(timespec="seconds")
    with sqlite3.connect(DB_PATH) as conn:
        conn.execute(
            "INSERT INTO manga_pedido_agenda (guild_id, proximo_em) VALUES (?, ?) "
            "ON CONFLICT(guild_id) DO UPDATE SET proximo_em = excluded.proximo_em",
            (guild_id, proximo),
        )
    conn.close()


def _guildas_com_pedido_devido() -> list[tuple[int, int]]:
    """
    (guild_id, canal_id) dos servidores com canal_mal, módulo ativo e pedido na hora.
    Servidores sem agenda ganham uma (primeiro pedido daqui a 4~6h). Bloqueante.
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
                continue
            row = conn.execute(
                "SELECT proximo_em FROM manga_pedido_agenda WHERE guild_id = ?", (guild_id,)
            ).fetchone()
            if row is None:
                proximo = (datetime.now(timezone.utc) + _delay_normal()).isoformat(timespec="seconds")
                conn.execute(
                    "INSERT INTO manga_pedido_agenda (guild_id, proximo_em) VALUES (?, ?)",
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
    with sqlite3.connect(DB_PATH) as conn:
        rows = conn.execute(
            "SELECT mal_id FROM manga_pedidos_guilda WHERE guild_id = ? "
            "ORDER BY id DESC LIMIT 200",
            (guild_id,),
        ).fetchall()
    conn.close()
    return [int(r[0]) for r in rows]


def _registrar_pedido(guild_id: int, canal_id: int, message_id: int, manga: dict,
                      volumes: int, recompensa: int, prazo: int) -> list[tuple[int, int]]:
    """Registra o pedido novo como 'aberto' e expira os anteriores. Retorna [(canal_id, message_id)]."""
    titulo = manga["title"]["english"] or manga["title"]["romaji"]
    conn = sqlite3.connect(DB_PATH)
    try:
        anteriores = conn.execute(
            "SELECT canal_id, message_id FROM manga_pedidos_guilda "
            "WHERE guild_id = ? AND status = 'aberto'", (guild_id,)
        ).fetchall()
        conn.execute(
            "UPDATE manga_pedidos_guilda SET status = 'expirado' "
            "WHERE guild_id = ? AND status = 'aberto'", (guild_id,)
        )
        conn.execute(
            "INSERT INTO manga_pedidos_guilda "
            "(guild_id, canal_id, message_id, mal_id, titulo, formato, volumes, recompensa, "
            " prazo_dias, status, criado_em) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'aberto', ?)",
            (guild_id, canal_id, message_id, manga["idMal"], titulo, manga["format"],
             volumes, recompensa, prazo, _agora()),
        )
        conn.commit()
        return anteriores
    finally:
        conn.close()


def _pedido_aberto(message_id: int) -> int | None:
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT mal_id FROM manga_pedidos_guilda WHERE message_id = ? AND status = 'aberto'",
            (message_id,),
        ).fetchone()
    conn.close()
    return int(row[0]) if row else None


def _pedido_lite(message_id: int) -> dict | None:
    """Dados reduzidos do pedido (qualquer status) para reconstruir o card após reiniciar o bot."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT titulo, mal_id, formato, volumes, recompensa, prazo_dias "
            "FROM manga_pedidos_guilda WHERE message_id = ?",
            (message_id,),
        ).fetchone()
    conn.close()
    return _dados_card_lite_manga(*row) if row else None


def _aceitar_pedido_db(message_id: int, discord_id: int, guild_id: int,
                       mal_username: str) -> tuple[str, dict | None]:
    """
    Marca o pedido como 'aceito' e cria a quest do usuário (já 'aceita', origem 'guilda') na
    mesma transação. Só um usuário consegue (BEGIN IMMEDIATE + status 'aberto').
    Retorna ("ok", info) ou (motivo, None): "indisponivel", "limite" ou "repetida".
    O limite é MAX_QUESTS_ATIVAS_MANGA, +1 para quem comprou o "Slot extra de quest" na loja.
    """
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("BEGIN IMMEDIATE")
        p = conn.execute(
            "SELECT id, mal_id, titulo, formato, volumes, recompensa, prazo_dias "
            "FROM manga_pedidos_guilda "
            "WHERE message_id = ? AND guild_id = ? AND status = 'aberto'",
            (message_id, guild_id),
        ).fetchone()
        if not p:
            return "indisponivel", None
        pid, mal_id, titulo, formato, volumes, recompensa, prazo = p

        ativas = conn.execute(
            "SELECT mal_id FROM manga_quests WHERE discord_id = ? AND guild_id = ? "
            "AND status = 'aceita' AND (expira_em IS NULL OR expira_em > ?)",
            (discord_id, guild_id, _agora()),
        ).fetchall()
        tem_slot = conn.execute(
            "SELECT 1 FROM quest_slots_extras WHERE discord_id = ? AND guild_id = ?",
            (discord_id, guild_id),
        ).fetchone()
        limite = MAX_QUESTS_ATIVAS_MANGA + (1 if tem_slot else 0)
        if len(ativas) >= limite:
            return "limite", None
        if any(int(a[0]) == mal_id for a in ativas):
            return "repetida", None

        agora = datetime.now(timezone.utc)
        agora_iso = agora.isoformat(timespec="seconds")
        expira = (agora + timedelta(days=prazo)).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE manga_pedidos_guilda SET status = 'aceito', aceito_por = ?, aceito_em = ? "
            "WHERE id = ?",
            (discord_id, agora_iso, pid),
        )
        conn.execute(
            "INSERT INTO manga_quests "
            "(discord_id, guild_id, mal_username, mal_id, titulo, formato, volumes, "
            " recompensa, prazo_dias, status, criada_em, aceita_em, expira_em, origem) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'aceita', ?, ?, ?, 'guilda')",
            (discord_id, guild_id, mal_username, mal_id, titulo, formato, volumes,
             recompensa, prazo, agora_iso, agora_iso, expira),
        )
        conn.commit()
        return "ok", {
            "titulo": titulo, "recompensa": recompensa, "expira": expira,
            "mal_id": mal_id, "formato": formato, "volumes": volumes, "prazo": prazo,
        }
    finally:
        conn.close()


# -------------------------------- VIEWS --------------------------------
class MangaPedidoView(discord.ui.LayoutView):
    """
    Card do pedido da guilda de mangá (Components V2) com o botão de aceitar. É PERSISTENTE
    (timeout=None + custom_id fixo), então continua funcionando depois que o bot reinicia:
      - sem `dados`: só o botão, usado como "molde" registrado em cog_load com bot.add_view
        (é ele que atende os cliques nas mensagens antigas após um reinício);
      - com `dados`: o card completo, enviado em cada pedido novo.
    O pedido é identificado pelo id da mensagem em que o botão foi clicado.
    """

    def __init__(self, cog: "MangaPedidoCog", dados: dict | None = None):
        super().__init__(timeout=None)
        self.cog = cog

        botao = discord.ui.Button(
            label="Aceitar pedido", style=discord.ButtonStyle.success,
            emoji="🏛️", custom_id=CUSTOM_ID_ACEITAR,
        )
        botao.callback = self._aceitar
        acoes = discord.ui.ActionRow(botao)

        if dados is None:
            self.add_item(acoes)
        else:
            self.add_item(_container_quest_manga(
                dados,
                banner=BANNER_PEDIDO_MANGA,
                cor=COR_PEDIDO,
                rodape="Qualquer pessoa do servidor pode aceitar • vale até o próximo pedido",
                acoes=acoes,
            ))

    async def _aceitar(self, interaction: discord.Interaction):
        await self.cog._clicou_pedido(interaction)


class MangaUsuarioMalModal(discord.ui.Modal, title="Aceitar pedido da guilda (mangá)"):
    usuario = discord.ui.TextInput(
        label="Seu usuário do MAL",
        placeholder="O mesmo do /mal_entrar",
        max_length=64,
    )

    def __init__(self, cog: "MangaPedidoCog", message: discord.Message):
        super().__init__()
        self.cog = cog
        self.message = message

    async def on_submit(self, interaction: discord.Interaction):
        await self.cog._aceitar_pedido(interaction, self.message, self.usuario.value.strip())


# -------------------------------- COG ----------------------------------
class MangaPedidoCog(commands.Cog):
    """Pedido da guilda de mangá: mangá sorteado de tempos em tempos que qualquer um pode aceitar."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self.util = MangaUtils(bot)
        self.view_pedido: MangaPedidoView | None = None
        # message_id -> dict do card completo, incluindo capa_png (ver CACHE_PEDIDOS_MAX)
        self._cache_pedidos: dict[int, dict] = {}
        # guild_id -> timestamp: segura o próximo pedido quando a agenda não pôde ser gravada
        self._segurar_ate: dict[int, float] = {}

    async def cog_load(self):
        await self.util.iniciar()
        # view persistente: os botões das mensagens antigas continuam valendo após reiniciar
        self.view_pedido = MangaPedidoView(self)
        self.bot.add_view(self.view_pedido)
        self.pedidos_guilda.start()

    async def cog_unload(self):
        self.pedidos_guilda.cancel()
        await self.util.fechar()

    def _guardar_dados(self, message_id: int, dados: dict):
        self._cache_pedidos[message_id] = dados
        while len(self._cache_pedidos) > CACHE_PEDIDOS_MAX:
            self._cache_pedidos.pop(next(iter(self._cache_pedidos)))

    # ---- Loop de publicação ----
    @tasks.loop(minutes=INTERVALO_PEDIDOS_MIN)
    async def pedidos_guilda(self):
        try:
            devidos = await asyncio.to_thread(_guildas_com_pedido_devido)
        except Exception as e:
            erros.registrar(e, "Erro ao ver pedidos da guilda")
            return
        for guild_id, canal_id in devidos:
            if self._segurar_ate.get(guild_id, 0) > time.time():
                continue
            try:
                await self._publicar_pedido(guild_id, canal_id)
            except Exception as e:
                erros.registrar(e, f"Erro ao publicar pedido (guild {guild_id})")

    @pedidos_guilda.before_loop
    async def _antes_dos_pedidos(self):
        await self.bot.wait_until_ready()

    @staticmethod
    def _sortear_tipo_pedido() -> tuple[str, int, int]:
        """(formato, min_vols, max_vols) do próximo pedido, pelos pesos de PEDIDO_SORTEIO."""
        formato, duracao, _ = random.choices(
            PEDIDO_SORTEIO, weights=[p for _, _, p in PEDIDO_SORTEIO]
        )[0]
        if duracao:
            min_vols, max_vols = DURACOES_MANGA[duracao]
        else:
            min_vols, max_vols = 0, 100000
        return formato, min_vols, max_vols

    async def _publicar_pedido(self, guild_id: int, canal_id: int) -> bool:
        """Sorteia um mangá e publica o pedido. Sucesso: próximo em 4~6h. Falha: retry em PEDIDO_RETRY_MIN."""
        delay = timedelta(minutes=PEDIDO_RETRY_MIN)
        try:
            canal = await self.util.canal(canal_id)
            if canal is None:
                print(f"[MangaQuest] Pedido da guilda: canal {canal_id} inacessível (guild {guild_id})")
                return False

            # Sem lista de "lidos": com vistos vazio o filtro de prequel descarta sequências,
            # então só saem mangás que dá pra começar do zero. Quem aceita é validado depois
            # contra a própria lista do MAL.
            excluir = await asyncio.to_thread(_mal_ids_pedidos, guild_id)
            mods = await asyncio.to_thread(obter_modificadores, guild_id)
            manga = None
            for _ in range(3):
                formato, min_vols, max_vols = self._sortear_tipo_pedido()
                manga = await self.util.sortear(
                    [], formato, min_vols, max_vols, excluir=excluir, mods=mods
                )
                if manga:
                    break
            if manga is None:
                print(f"[MangaQuest] Pedido da guilda: nenhum mangá encontrado (guild {guild_id})")
                return False

            volumes, recompensa, prazo, mult_nota = _calcular_oferta_manga(manga, 0)
            recompensa = round(recompensa * MULT_PEDIDO_GUILDA)
            dados = _dados_card_manga(manga, volumes, recompensa, prazo, mult_nota, 0, mods=mods)
            if MULT_PEDIDO_GUILDA != 1:
                dados["bonus"].append(f"Bônus da guilda: ×{MULT_PEDIDO_GUILDA:.2f}")
            # capa pronta para o Thumbnail (quadrado transparente com a capa na proporção original)
            dados["capa_png"] = await self.util.capa_quadrada(dados["capa"])

            try:
                msg = await canal.send(
                    view=MangaPedidoView(self, dados), **_anexos(BANNER_PEDIDO_MANGA, dados)
                )
            except discord.HTTPException as e:
                erros.registrar(e, f"Pedido da guilda: não consegui postar em {canal_id}")
                return False

            self._guardar_dados(msg.id, dados)
            try:
                anteriores = await asyncio.to_thread(
                    _registrar_pedido, guild_id, canal_id, msg.id, manga, volumes, recompensa, prazo
                )
            except Exception as e:
                # sem registro o botão não funciona, e a nova tentativa publicaria outro pedido
                erros.registrar(e, "Erro ao registrar o pedido da guilda, apagando a mensagem")
                self._cache_pedidos.pop(msg.id, None)
                try:
                    await msg.delete()
                except discord.HTTPException as e2:
                    erros.registrar(e2, f"Erro ao apagar o pedido não registrado ({msg.id})")
                return False
            delay = _delay_normal()
            print(f"[MangaQuest] Pedido da guilda publicado (guild {guild_id}): "
                  f"{manga['idMal']} '{dados['titulo']}', próximo em ~{delay}")

            for canal_ant, msg_ant in anteriores:
                await self._marcar_pedido_expirado(canal_ant, msg_ant)
            return True
        finally:
            # sem a agenda gravada o pedido continuaria "devido" e sairia outro no próximo ciclo
            if await gravar_com_retentativa("Agenda do pedido da guilda",
                                            _reagendar_pedido, guild_id, delay):
                self._segurar_ate.pop(guild_id, None)
            else:
                self._segurar_ate[guild_id] = time.time() + delay.total_seconds()

    async def _marcar_pedido_expirado(self, canal_id: int, message_id: int):
        """Atualiza a mensagem de um pedido que ninguém aceitou (tira o botão)."""
        canal = await self.util.canal(canal_id)
        if canal is None:
            return
        dados = self._cache_pedidos.pop(message_id, None)
        if dados is None:
            dados = await asyncio.to_thread(_pedido_lite, message_id)
        if dados is None:
            return
        try:
            msg = await canal.fetch_message(message_id)
            view = _view_estatica_manga(
                dados,
                banner=BANNER_PEDIDO_MANGA,
                cor=COR_PEDIDO_EXPIRADO,
                rodape="Pedido expirado (ninguém aceitou).",
            )
            await msg.edit(view=view, **_anexos(BANNER_PEDIDO_MANGA, dados, edicao=True))
        except discord.HTTPException:
            pass  # mensagem apagada, sem permissão ou mensagem antiga (embed) que não aceita o formato novo

    # ---- Aceite ----
    async def _clicou_pedido(self, interaction: discord.Interaction):
        username = await asyncio.to_thread(_mal_do_discord, interaction.user.id, interaction.guild_id)
        if username:
            await self._aceitar_pedido(interaction, interaction.message, username)
        else:
            await interaction.response.send_modal(MangaUsuarioMalModal(self, interaction.message))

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

        ids, total_lista, _ = await asyncio.to_thread(_ids_lidos, username)
        if total_lista == 0:
            await responder(
                f"❌ Não encontrei a lista de mangás de **{username}** no banco. "
                "Ele está registrado no `/mal_entrar`?"
            )
            return
        if mal_id in ids:
            await responder(
                "📖 Esse mangá já está na sua lista do MAL (fora do plan to read), "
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
            limite = await asyncio.to_thread(_max_quests_manga, discord_id, guild_id)
            await responder(
                f"📖 Você já tem {limite} quests de mangá ativas. "
                "Termine ou abandone uma (`/manga_abandonar`) para aceitar este pedido."
            )
            return
        if resultado == "repetida":
            await responder("📖 Você já tem uma quest ativa com esse mesmo mangá.")
            return

        # aceitou: mostra no canal quem pegou e tira o botão
        try:
            dados = self._cache_pedidos.pop(message.id, None) or _dados_card_lite_manga(
                info["titulo"], info["mal_id"], info["formato"], info["volumes"],
                info["recompensa"], info["prazo"],
            )
            view = _view_estatica_manga(
                dados,
                banner=BANNER_PEDIDO_MANGA,
                cor=COR_PEDIDO_ACEITO,
                rodape=f"Pedido aceito • prazo até {_fmt_data(info['expira'])}",
                extras=[f"**Aceito por:** {interaction.user.mention}"],
            )
            await message.edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_PEDIDO_MANGA, dados, edicao=True),
            )
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, "ao atualizar a mensagem do pedido")

        await responder(
            f"✅ Pedido aceito! **{info['titulo']}** vale **{info['recompensa']}** flingers. "
            f"Marque como Completed no MAL até {_fmt_data(info['expira'])}."
        )

    # ---- /manga_pedido_agora (admin, útil para testar) ----
    @app_commands.command(
        name="manga_pedido_agora",
        description="[Admin] Publica um pedido da guilda de mangá agora no canal do MAL Tracker."
    )
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def manga_pedido_agora(self, interaction: discord.Interaction):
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
            "⚠️ Não consegui publicar o pedido (sem mangá, canal inacessível ou sem permissão). "
            "Veja o log do bot.",
            ephemeral=True
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(MangaPedidoCog(bot))