"""
Pedido da guilda: a cada 4~6h o bot publica no canal do MAL Tracker um anime que QUALQUER
pessoa do servidor pode aceitar (primeiro a clicar leva). Aceitar cria uma quest com
origem 'guilda' em anime_quests; a conferência/pagamento dela é feita pelo anime_quest.py.

O card do pedido usa Discord Components V2 (discord.py 2.6+): banner no topo, informações
em texto com a capa à direita e os botões de aceitar / duo dentro do próprio card.

Duo: o botão 🤝 abre um modal para escolher outra pessoa; ela recebe um convite (Sim/Não) no
canal e, se aceitar, as duas ficam com o pedido (duas quests 'guilda'). A lógica compartilhada
fica em cogs/utils/duo_utils.py.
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
    BANNER_PEDIDO,
    CHAVE_CANAL_MAL,
    DB_PATH,
    DURACOES,
    MAX_QUESTS_ATIVAS,
    AnimeUtils,
    _agora,
    _anexos,
    _calcular_oferta,
    _canal_mal,
    _container_quest,
    _dados_card,
    _dados_card_lite,
    _fmt_data,
    _ids_vistos,
    _mal_do_discord,
    _mal_registrado_no_servidor,
    _max_quests,
    _usuario_registrado,
    _view_estatica,
)
from cogs.utils.duo_utils import (
    SeletorDuoModal,
    aceitar_duo_pedido,
    enviar_convite,
    validar_parceiro,
)
from cogs.utils.modificadores import obter_modificadores
from utils.banco import gravar_com_retentativa
from utils.erros import erros

# ----------------------------- CONFIGURAÇÃO -----------------------------
# A cada PEDIDO_MIN_HORAS~PEDIDO_MAX_HORAS (sorteado) o bot publica no canal do MAL Tracker
# um anime que QUALQUER pessoa do servidor pode aceitar (primeiro a clicar leva). Sem reroll.
# Só um pedido fica aberto por servidor: quando sai o próximo, o anterior expira.
# O pedido NÃO conta no cooldown de 12h e não mexe no contador de recusas.
# Os modificadores semanal/sazonal valem também aqui (sorteio ponderado).
COR_PEDIDO = 0xE67E22
COR_PEDIDO_ACEITO = 0x57F287
COR_PEDIDO_EXPIRADO = 0x95A5A6
PEDIDO_MIN_HORAS = 4
PEDIDO_MAX_HORAS = 6
PEDIDO_RETRY_MIN = 30          # se não achar anime/publicar, tenta de novo em tantos minutos
INTERVALO_PEDIDOS_MIN = 5      # de quanto em quanto tempo o loop vê se algum servidor está na hora
MULT_PEDIDO_GUILDA = 1.0       # multiplicador extra da recompensa (1.0 = igual às quests normais)

# custom_id dos botões (fixos, para a view persistente funcionar depois de reiniciar o bot)
CUSTOM_ID_ACEITAR = "anime_pedido:aceitar"
CUSTOM_ID_DUO = "anime_pedido:duo"

# Quantos pedidos recentes ficam com o card completo em memória (capa, nota, gêneros...) para
# reconstruir a mensagem quando alguém aceita/expira. Se o bot reiniciar, o card é refeito só
# com o que o banco guarda (ver _dados_card_lite), sem a capa.
CACHE_PEDIDOS_MAX = 50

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


def _pedido_lite(message_id: int) -> dict | None:
    """Dados reduzidos do pedido (qualquer status) para reconstruir o card após reiniciar o bot."""
    with sqlite3.connect(DB_PATH) as conn:
        row = conn.execute(
            "SELECT titulo, mal_id, formato, minutos, recompensa, prazo_dias "
            "FROM anime_pedidos_guilda WHERE message_id = ?",
            (message_id,),
        ).fetchone()
    conn.close()
    return _dados_card_lite(*row) if row else None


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
        return "ok", {
            "titulo": titulo, "recompensa": recompensa, "expira": expira,
            "mal_id": mal_id, "formato": formato, "minutos": minutos, "prazo": prazo,
        }
    finally:
        conn.close()


# -------------------------------- VIEWS --------------------------------
class PedidoGuildaView(discord.ui.LayoutView):
    """
    Card do pedido da guilda (Components V2) com os botões de aceitar e de duo. É PERSISTENTE
    (timeout=None + custom_id fixo), então continua funcionando depois que o bot reinicia:
      - sem `dados`: só os botões, usado como "molde" registrado em cog_load com bot.add_view
        (é ele que atende os cliques nas mensagens antigas após um reinício);
      - com `dados`: o card completo, enviado em cada pedido novo.
    O pedido é identificado pelo id da mensagem em que o botão foi clicado.
    Mensagens antigas, postadas só com o botão de aceitar, continuam funcionando.
    """

    def __init__(self, cog: "PedidoGuildaCog", dados: dict | None = None):
        super().__init__(timeout=None)
        self.cog = cog

        botao = discord.ui.Button(
            label="Aceitar pedido", style=discord.ButtonStyle.success,
            emoji="🏛️", custom_id=CUSTOM_ID_ACEITAR,
        )
        botao.callback = self._aceitar
        duo = discord.ui.Button(
            label="Duo", style=discord.ButtonStyle.primary,
            emoji="🤝", custom_id=CUSTOM_ID_DUO,
        )
        duo.callback = self._duo
        acoes = discord.ui.ActionRow(botao, duo)

        if dados is None:
            self.add_item(acoes)
        else:
            self.add_item(_container_quest(
                dados,
                banner=BANNER_PEDIDO,
                cor=COR_PEDIDO,
                rodape="Qualquer pessoa do servidor pode aceitar • vale até o próximo pedido",
                acoes=acoes,
            ))

    async def _aceitar(self, interaction: discord.Interaction):
        await self.cog._clicou_pedido(interaction)

    async def _duo(self, interaction: discord.Interaction):
        await self.cog._clicou_duo_pedido(interaction)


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
        # message_id -> dict do card completo, incluindo capa_png (ver CACHE_PEDIDOS_MAX)
        self._cache_pedidos: dict[int, dict] = {}
        # guild_id -> timestamp: segura o próximo pedido quando a agenda não pôde ser gravada
        self._segurar_ate: dict[int, float] = {}

    async def cog_load(self):
        await self.util.iniciar()
        # view persistente: os botões das mensagens antigas continuam valendo após reiniciar
        self.view_pedido = PedidoGuildaView(self)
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
            dados = _dados_card(anime, minutos, recompensa, prazo, mult_nota, 0, mods=mods)
            if MULT_PEDIDO_GUILDA != 1:
                dados["bonus"].append(f"Bônus da guilda: ×{MULT_PEDIDO_GUILDA:.2f}")
            # capa pronta para o Thumbnail (quadrado transparente com a capa na proporção original)
            dados["capa_png"] = await self.util.capa_quadrada(dados["capa"])

            try:
                msg = await canal.send(
                    view=PedidoGuildaView(self, dados), **_anexos(BANNER_PEDIDO, dados)
                )
            except discord.HTTPException as e:
                erros.registrar(e, f"Pedido da guilda: não consegui postar em {canal_id}")
                return False

            self._guardar_dados(msg.id, dados)
            try:
                anteriores = await asyncio.to_thread(
                    _registrar_pedido, guild_id, canal_id, msg.id, anime, minutos, recompensa, prazo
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
            print(f"[AnimeQuest] Pedido da guilda publicado (guild {guild_id}): "
                  f"{anime['idMal']} '{dados['titulo']}', próximo em ~{delay}")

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
            view = _view_estatica(
                dados,
                banner=BANNER_PEDIDO,
                cor=COR_PEDIDO_EXPIRADO,
                rodape="Pedido expirado (ninguém aceitou).",
            )
            await msg.edit(view=view, **_anexos(BANNER_PEDIDO, dados, edicao=True))
        except discord.HTTPException:
            pass  # mensagem apagada, sem permissão ou mensagem antiga (embed) que não aceita o formato novo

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
            dados = self._cache_pedidos.pop(message.id, None) or _dados_card_lite(
                info["titulo"], info["mal_id"], info["formato"], info["minutos"],
                info["recompensa"], info["prazo"],
            )
            view = _view_estatica(
                dados,
                banner=BANNER_PEDIDO,
                cor=COR_PEDIDO_ACEITO,
                rodape=f"Pedido aceito • prazo até {_fmt_data(info['expira'])}",
                extras=[f"**Aceito por:** {interaction.user.mention}"],
            )
            await message.edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_PEDIDO, dados, edicao=True),
            )
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, "ao atualizar a mensagem do pedido")

        await responder(
            f"✅ Pedido aceito! **{info['titulo']}** vale **{info['recompensa']}** flingers. "
            f"Marque como Completed no MAL até {_fmt_data(info['expira'])}."
        )

    # ---- Duo ----
    async def _clicou_duo_pedido(self, interaction: discord.Interaction):
        """
        Clique no botão Duo: confere quem clicou (registro, MAL vinculado, pedido aberto, anime
        ainda não visto) e abre o dialog para escolher o parceiro. A conta do MAL precisa estar
        vinculada (/mal_entrar), porque abrir um modal de usuário do MAL junto não cabe aqui.
        """
        guild_id = interaction.guild_id
        host = interaction.user
        message = interaction.message

        async def erro(texto: str):
            await interaction.response.send_message(texto, ephemeral=True)

        username = await asyncio.to_thread(_mal_do_discord, host.id, guild_id)
        if not username:
            await erro("⚠️ Para fazer duo você precisa ter a conta do MAL vinculada (`/mal_entrar`).")
            return
        if not await asyncio.to_thread(_usuario_registrado, host.id, guild_id):
            await erro("⚠️ Você precisa estar registrado neste servidor. Use `/registrar`.")
            return

        mal_id = await asyncio.to_thread(_pedido_aberto, message.id)
        if mal_id is None:
            await erro("⌛ Esse pedido já foi aceito por alguém ou expirou.")
            return

        ids, total_lista, _ = await asyncio.to_thread(_ids_vistos, username)
        if total_lista == 0:
            await erro(f"❌ Não encontrei a lista de **{username}** no banco.")
            return
        if mal_id in ids:
            await erro(
                "📺 Esse anime já está na sua lista do MAL (fora do plan to watch), "
                "então não vale como pedido."
            )
            return

        async def escolheu(inter: discord.Interaction, parceiro):
            await self._convidar_duo_pedido(inter, message, host, username, parceiro, mal_id)

        await interaction.response.send_modal(SeletorDuoModal(escolheu))

    async def _convidar_duo_pedido(self, interaction: discord.Interaction,
                                   message: discord.Message, host, host_user: str,
                                   parceiro, mal_id: int):
        """Valida o convidado e publica o convite; no "Sim", as duas quests nascem juntas."""
        guild_id = interaction.guild_id
        usuario, erro = await validar_parceiro(host, parceiro, guild_id, mal_id)
        if erro:
            await interaction.response.send_message(erro, ephemeral=True)
            return

        lite = await asyncio.to_thread(_pedido_lite, message.id)
        if lite is None or await asyncio.to_thread(_pedido_aberto, message.id) is None:
            await interaction.response.send_message(
                "⌛ Esse pedido já foi aceito por alguém ou expirou.", ephemeral=True
            )
            return

        async def ao_aceitar(_):
            info, erro = await asyncio.to_thread(
                aceitar_duo_pedido, message.id, guild_id, host.id, host_user,
                parceiro.id, usuario,
            )
            if erro:
                return erro
            await self._card_pedido_aceito_duo(message, info, host, parceiro)
            return None

        await enviar_convite(
            interaction, parceiro, lite["titulo"], lite["recompensa"], lite["prazo"], ao_aceitar
        )

    async def _card_pedido_aceito_duo(self, message: discord.Message, info: dict, host, parceiro):
        """Atualiza o card do pedido para o estado 'aceito' mostrando a dupla (sem botões)."""
        try:
            dados = self._cache_pedidos.pop(message.id, None) or _dados_card_lite(
                info["titulo"], info["mal_id"], info["formato"], info["minutos"],
                info["recompensa"], info["prazo"],
            )
            view = _view_estatica(
                dados,
                banner=BANNER_PEDIDO,
                cor=COR_PEDIDO_ACEITO,
                rodape=f"Pedido aceito em duo • prazo até {_fmt_data(info['expira'])}",
                extras=[f"**Aceito por:** {host.mention} e {parceiro.mention}"],
            )
            await message.edit(
                view=view,
                allowed_mentions=discord.AllowedMentions.none(),
                **_anexos(BANNER_PEDIDO, dados, edicao=True),
            )
        except discord.NotFound:
            pass  # mensagem já apagada
        except discord.HTTPException as e:
            erros.registrar(e, "ao atualizar a mensagem do pedido")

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