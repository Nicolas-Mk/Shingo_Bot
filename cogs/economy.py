import random
import asyncio
import discord
from discord.ext import commands, tasks
from discord import app_commands
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from utils.image_generator import criar_imagem_texto
from utils.ui_v2 import criar_aviso, formatar_nome, separador
from utils.ranking_view import RankingView
from database.db_manager import UserManager
from cogs.config_cog import get_config, modulo_ativo
from utils.erros import erros

DB_PATH = "usuarios.db"

# Caracteres usados nos níveis "normais" (fácil, médio, difícil)
GERADOR_CARACTERES_BASE = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
GERADOR_CARACTERES_ESPECIAIS = "!@#$%&*()"
GERADOR_ACENTOS = {
    "A": "ÁÃÂÀ",
    "E": "ÉÊÈ",
    "I": "ÍÎÌ",
    "O": "ÓÕÔÒ",
    "U": "ÚÛÙ",
}

GERADOR_CHANCE_ACENTO = 0.5
GERADOR_CHANCE_ESPECIAL = 0.2

# Níveis de dificuldade do desafio:
#   nivel       -> nome exibido no anúncio do desafio
#   chance      -> peso relativo de sorteio (não precisa somar 1.0)
#   tamanho     -> quantidade de caracteres do texto gerado
#   recompensa  -> flingers ganhos ao acertar
#   caracteres  -> "custom_acentuado" usa GERADOR_ACENTOS/ESPECIAIS, ou string com os caracteres permitidos
GERADOR_NIVEIS = [
    {"nivel": "fácil",      "chance": 0.50, "tamanho": 5,  "recompensa": 25,  "caracteres": GERADOR_CARACTERES_BASE},
    {"nivel": "médio",      "chance": 0.30, "tamanho": 12, "recompensa": 50,  "caracteres": GERADOR_CARACTERES_BASE},
    {"nivel": "difícil",    "chance": 0.15, "tamanho": 25, "recompensa": 75,  "caracteres": GERADOR_CARACTERES_BASE},
    {"nivel": "impossível", "chance": 0.05, "tamanho": 25, "recompensa": 150, "caracteres": "custom_acentuado"},
]

# Intervalo (em segundos) entre cada rodada do gerador: (mínimo, máximo)
GERADOR_INTERVALO_SEGUNDOS = (60 * 60, 90 * 60)

# Tempo (em segundos) que os jogadores têm para responder ao desafio
GERADOR_TEMPO_RESPOSTA_SEGUNDOS = 900

# Cooldown (em horas) aplicado quando um desafio expira sem resposta
GERADOR_COOLDOWN_EXPIRACAO_HORAS = 2

# ══════════════════════════════════════════════════════════════════
#  FIM DA CONFIGURAÇÃO DO GERADOR
# ══════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════
#  CONFIGURAÇÃO DO ROUBO
# ══════════════════════════════════════════════════════════════════
ROUBO_CHANCE_SUCESSO      = 79     # 1–79  -> sucesso
ROUBO_CHANCE_FALHA        = 20     # 80–99 -> falha  (o 1% restante é prisão)
ROUBO_VALOR_MINIMO        = 50     # mínimo roubado num sucesso
ROUBO_PERCENTUAL_MAXIMO   = 0.10   # máximo = 10% da carteira da vítima
ROUBO_PENALIDADE_FALHA    = 100    # flingers perdidos ao falhar (pode ficar negativo)
ROUBO_PERCENTUAL_PRISAO   = 0.10   # % de carteira + banco perdido ao ser preso
ROUBO_COOLDOWN_SEGUNDOS   = 3600   # cooldown entre tentativas do mesmo usuário

# Chance (0.0–1.0) da mensagem de /sacar aparecer para todo mundo no chat
SACAR_CHANCE_PUBLICO = 0.20

# ══════════════════════════════════════════════════════════════════
#  HELPERS
# ══════════════════════════════════════════════════════════════════

@contextmanager
def transacao():
    """
    Abre uma transação exclusiva no SQLite (BEGIN IMMEDIATE).
    Garante que leitura + escrita de saldos aconteçam de forma atômica,
    evitando que dois comandos simultâneos (ex.: dois roubos na mesma vítima)
    gastem o mesmo dinheiro. Faz COMMIT ao sair, ROLLBACK se der exceção.

    É BLOQUEANTE (pode esperar até 10s pelo lock do banco): em comandos que
    respondem ao Discord, rode via asyncio.to_thread e dê defer antes.
    """
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.isolation_level = None  # controle manual da transação
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    finally:
        conn.close()


def _ativar_wal():
    """Liga o modo WAL no banco (persistente): leituras deixam de esperar escritas."""
    with sqlite3.connect(DB_PATH, timeout=10) as conn:
        conn.execute("PRAGMA journal_mode=WAL")


def _ler_quantidade(texto: str):
    """Aceita um número inteiro positivo ou 'tudo'. Retorna int, 'tudo' ou None."""
    texto = texto.strip().lower()
    if texto in ("tudo", "all", "t"):
        return "tudo"
    try:
        valor = int(texto)
    except ValueError:
        return None
    return valor if valor > 0 else None


def _erro(titulo: str, texto: str) -> discord.ui.LayoutView:
    return criar_aviso(titulo, texto, discord.Colour.red())


def _sem_permissao() -> discord.ui.LayoutView:
    return _erro("Sem permissão", "Este comando é exclusivo para administradores.")


def _executar_roubo(ladrao_id: int, vitima_id: int, vitima_mention: str,
                    guild_id: int) -> tuple[str | None, str | None, dict]:
    """
    Roda a transação do roubo (BLOQUEANTE: chame via asyncio.to_thread).
    Retorna (erro, resultado, detalhes):
      - erro: mensagem se a tentativa não aconteceu (nada foi alterado), senão None;
      - resultado: "sucesso" | "falha" | "preso";
      - detalhes: dados para montar a mensagem (valor, novo_saldo ou multa).
    """
    with transacao() as conn:
        l = conn.execute(
            "SELECT flingers, banco FROM usuarios WHERE id = ? AND guild_id = ?",
            (ladrao_id, guild_id)
        ).fetchone()
        v = conn.execute(
            "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?",
            (vitima_id, guild_id)
        ).fetchone()

        if not l:
            return "Você não está registrado neste servidor.", None, {}
        if not v:
            return f"{vitima_mention} não está registrado neste servidor.", None, {}
        if v[0] <= 0:
            return f"{vitima_mention} não tem nada na carteira para roubar.", None, {}

        carteira_ladrao, banco_ladrao = l
        carteira_vitima = v[0]

        sorteio = random.randint(1, 100)

        if sorteio <= ROUBO_CHANCE_SUCESSO:
            # Sucesso: entre 50 e 10% da carteira (mínimo de teto = 50).
            # Se a carteira tiver menos de 50, rouba tudo que tiver.
            limite = max(ROUBO_VALOR_MINIMO, int(carteira_vitima * ROUBO_PERCENTUAL_MAXIMO))
            valor  = min(carteira_vitima, random.randint(ROUBO_VALOR_MINIMO, limite))

            conn.execute(
                "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ?",
                (valor, vitima_id, guild_id)
            )
            conn.execute(
                "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                (valor, ladrao_id, guild_id)
            )
            return None, "sucesso", {"valor": valor}

        if sorteio <= ROUBO_CHANCE_SUCESSO + ROUBO_CHANCE_FALHA:
            # Falha: perde 100, pode ficar negativo (devendo)
            conn.execute(
                "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ?",
                (ROUBO_PENALIDADE_FALHA, ladrao_id, guild_id)
            )
            return None, "falha", {"novo_saldo": carteira_ladrao - ROUBO_PENALIDADE_FALHA}

        # Preso: perde 10% de tudo (carteira positiva + banco)
        multa_carteira = int(max(carteira_ladrao, 0) * ROUBO_PERCENTUAL_PRISAO)
        multa_banco    = int(banco_ladrao * ROUBO_PERCENTUAL_PRISAO)

        conn.execute(
            "UPDATE usuarios SET flingers = flingers - ?, banco = banco - ? "
            "WHERE id = ? AND guild_id = ?",
            (multa_carteira, multa_banco, ladrao_id, guild_id)
        )
        return None, "preso", {"multa": multa_carteira + multa_banco}


# Estado do gerador por guild — evita compartilhamento entre servidores
# (o liga/desliga em si é controlado pelo módulo "gerador" via /modulo)
def _estado_padrao() -> dict:
    return {
        "can_win":     False,
        "texto":       None,
        "reward":      0,
        "posted_at":   None,
        "cooldown_ate": None,
    }


# ══════════════════════════════════════════════════════════════════
#  VIEW PAGINADA DO /topflingers
# ══════════════════════════════════════════════════════════════════

class TopFlingersView(RankingView):
    TITULO = "Ranking de flingers"
    COR = discord.Colour.gold()

    def total_usuarios(self) -> int:
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM usuarios WHERE guild_id = ?", (self.guild_id,)
            ).fetchone()[0]

    def vazio(self) -> bool:
        with sqlite3.connect(DB_PATH) as conn:
            maior = conn.execute(
                "SELECT MAX(flingers + banco) FROM usuarios WHERE guild_id = ?", (self.guild_id,)
            ).fetchone()[0]
        return maior is None or maior <= 0

    def buscar_pagina(self):
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                """
                SELECT nome, discriminator, flingers, banco, (flingers + banco) AS total
                FROM usuarios
                WHERE guild_id = ?
                ORDER BY total DESC
                LIMIT ? OFFSET ?
                """,
                (self.guild_id, self.POR_PAGINA, self.pagina * self.POR_PAGINA),
            ).fetchall()

    def formatar_linha(self, posicao, row) -> str:
        nome, discriminator, carteira, banco, total = row
        return (
            f"**{posicao}.** {formatar_nome(nome, discriminator)} · **{total}** flingers "
            f"· Carteira {carteira} · Banco {banco}"
        )


class EconomyCog(commands.Cog):
    def __init__(self, bot):
        self.bot            = bot
        self.guilds_estado: dict[int, dict] = {}  # guild_id -> estado
        self.ultimo_trabalho = {}
        self.ultimo_roubo = {}  # (user_id, guild_id) -> datetime
        self._loop_task: asyncio.Task | None = None
        self.verificar_expiracao_loop.start()

    async def cog_load(self):
        # WAL: reduz a disputa de lock entre este cog e o MAL Tracker no mesmo banco
        try:
            await asyncio.to_thread(_ativar_wal)
        except sqlite3.Error as e:
            erros.registrar(e, "Não consegui ativar o modo WAL")

    def cog_unload(self):
        if self._loop_task and not self._loop_task.done():
            self._loop_task.cancel()
        self.verificar_expiracao_loop.cancel()

    def _estado(self, guild_id: int) -> dict:
        """Retorna o estado do gerador para a guild, criando se não existir."""
        if guild_id not in self.guilds_estado:
            self.guilds_estado[guild_id] = _estado_padrao()
        return self.guilds_estado[guild_id]

    def gerar_texto_aleatorio(self):
        def gerar_com_acentos(tamanho):
            texto = ""
            for _ in range(tamanho):
                letra = random.choice(GERADOR_CARACTERES_BASE)
                if letra in GERADOR_ACENTOS and random.random() < GERADOR_CHANCE_ACENTO:
                    letra = random.choice(GERADOR_ACENTOS[letra])
                elif random.random() < GERADOR_CHANCE_ESPECIAL:
                    letra = random.choice(GERADOR_CARACTERES_ESPECIAIS)
                texto += letra
            return texto

        escolha = random.choices(GERADOR_NIVEIS, weights=[t["chance"] for t in GERADOR_NIVEIS])[0]
        texto   = (
            gerar_com_acentos(escolha["tamanho"])
            if escolha["caracteres"] == "custom_acentuado"
            else "".join(random.choice(escolha["caracteres"]) for _ in range(escolha["tamanho"]))
        )
        return texto, escolha["recompensa"], escolha["nivel"]

    # ──────────────────────────────────────────
    #  Loops
    # ──────────────────────────────────────────

    async def contador_economia_loop(self):
        """Loop principal do gerador — intervalo aleatório entre cada rodada."""
        await self.bot.wait_until_ready()
        while True:
            await asyncio.sleep(random.randint(*GERADOR_INTERVALO_SEGUNDOS))

            # try por servidor: um canal sem permissão ou o banco travado não derruba o
            # gerador nem impede os outros servidores de receberem o desafio
            for guild in list(self.bot.guilds):
                try:
                    await self._postar_desafio(guild)
                except Exception as e:
                    erros.registrar(e, "Erro ao postar desafio de digitação", guild=guild)

    async def _postar_desafio(self, guild: discord.Guild):
        """Posta um desafio de digitação no servidor, se for a hora."""
        estado   = self._estado(guild.id)
        canal_id = get_config(guild.id, "canal_economia")

        if not canal_id or not modulo_ativo(guild.id, "gerador"):
            return

        agora = datetime.now(timezone.utc)

        # Respeita cooldown se o último desafio expirou sem resposta
        if estado["cooldown_ate"] and agora < estado["cooldown_ate"]:
            return

        # Não posta se já há desafio ativo nesta guild
        if estado["can_win"]:
            return

        channel = self.bot.get_channel(canal_id)
        if not channel:
            return

        texto, recompensa, nivel = self.gerar_texto_aleatorio()
        estado["texto"]       = texto
        estado["reward"]      = recompensa
        estado["can_win"]     = True
        estado["posted_at"]   = agora
        estado["cooldown_ate"] = None

        minutos_resposta = GERADOR_TEMPO_RESPOSTA_SEGUNDOS // 60

        try:
            file_image = criar_imagem_texto(texto)
            await channel.send(
                f"**Desafio de digitação!** (Nível: {nivel})\n"
                f"Digite exatamente o texto para ganhar {recompensa} flingers! Você tem **{minutos_resposta} minutos**.\n",
                file=file_image
            )
        except Exception:
            # ninguém viu o desafio: desfaz, senão ele "expira" e bloqueia os próximos
            estado["texto"]     = None
            estado["reward"]    = 0
            estado["can_win"]   = False
            estado["posted_at"] = None
            raise

    @commands.Cog.listener()
    async def on_ready(self):
        """Inicia o loop do gerador após o bot estar pronto."""
        if self._loop_task is None or self._loop_task.done():
            self._loop_task = erros.vigiar(
                asyncio.ensure_future(self.contador_economia_loop()),
                "LOOP PAROU: contador_economia_loop (desafios de digitação)",
            )

    @tasks.loop(seconds=30)
    @erros.loop_resistente
    async def verificar_expiracao_loop(self):
        """Verifica se algum desafio ativo expirou sem resposta."""
        await self.bot.wait_until_ready()
        agora = datetime.now(timezone.utc)

        for guild_id, estado in list(self.guilds_estado.items()):
            if not estado["can_win"] or estado["posted_at"] is None:
                continue

            decorrido = (agora - estado["posted_at"]).total_seconds()
            if decorrido < GERADOR_TEMPO_RESPOSTA_SEGUNDOS:
                continue

            # Expirou
            estado["can_win"]      = False
            estado["texto"]        = None
            estado["reward"]       = 0
            estado["posted_at"]    = None
            estado["cooldown_ate"] = agora + timedelta(hours=GERADOR_COOLDOWN_EXPIRACAO_HORAS)

            try:
                canal_id = get_config(guild_id, "canal_economia")
                channel  = self.bot.get_channel(canal_id) if canal_id else None
                if channel:
                    await channel.send(
                        f"⏰ Tempo esgotado! Ninguém digitou o texto. O próximo desafio será em **{GERADOR_COOLDOWN_EXPIRACAO_HORAS} hora(s)**."
                    )
            except Exception as e:
                erros.registrar(e, "Erro ao avisar que o desafio expirou", guild=guild_id)
            print(f"[Economy] Desafio expirado na guild {guild_id}. Próximo em {GERADOR_COOLDOWN_EXPIRACAO_HORAS} hora(s).")

    # ──────────────────────────────────────────
    #  Listener
    # ──────────────────────────────────────────

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild:
            return

        canal_id = get_config(message.guild.id, "canal_economia")
        if not canal_id or message.channel.id != canal_id:
            return

        estado = self._estado(message.guild.id)

        if estado["can_win"] and estado["texto"] is not None:
            if message.content.strip().lower() == estado["texto"].lower():
                reward = estado["reward"]
                # Paga antes de encerrar: se o banco falhar, o desafio continua valendo
                UserManager.adicionar_flingers(message.author.id, message.guild.id, reward)
                estado["can_win"]    = False
                estado["texto"]      = None
                estado["reward"]     = 0
                estado["posted_at"]  = None
                estado["cooldown_ate"] = None

                await message.channel.send(
                    f"🎉 {message.author.mention} digitou primeiro o texto correto e ganhou {reward} flingers!"
                )

    # ──────────────────────────────────────────
    #  Slash commands
    # ──────────────────────────────────────────

    @app_commands.command(name="topflingers", description="Veja os usuários com mais flingers (carteira + banco)")
    async def top_flingers(self, interaction: discord.Interaction):
        view = TopFlingersView(interaction.user.id, interaction.guild_id)

        if view.vazio():
            await interaction.response.send_message(
                view=criar_aviso("Ranking vazio", "Ninguém possui flingers ainda.", discord.Colour.orange()),
                ephemeral=True,
            )
            return

        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()

    @app_commands.command(name="saldo", description="Veja o que você tem na carteira e no banco")
    async def saldo(self, interaction: discord.Interaction):
        with sqlite3.connect(DB_PATH) as conn:
            row = conn.execute(
                "SELECT flingers, banco FROM usuarios WHERE id = ? AND guild_id = ?",
                (interaction.user.id, interaction.guild_id)
            ).fetchone()

        if not row:
            await interaction.response.send_message(
                view=_erro("Não registrado", "Você não está registrado neste servidor."),
                ephemeral=True,
            )
            return

        carteira, banco = row

        container = discord.ui.Container(accent_colour=discord.Colour.blurple())
        container.add_item(discord.ui.TextDisplay("## Seu saldo"))
        container.add_item(separador())
        container.add_item(discord.ui.TextDisplay(f"**Carteira**\n{carteira} flingers\n-# Pode ser roubada"))
        container.add_item(separador(visivel=False))
        container.add_item(discord.ui.TextDisplay(f"**Banco**\n{banco} flingers\n-# Protegido contra roubos"))
        container.add_item(separador())
        container.add_item(discord.ui.TextDisplay(f"**Total**\n{carteira + banco} flingers"))

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(name="depositar", description="Guarde flingers da carteira no banco (o banco não pode ser roubado)")
    @app_commands.describe(quantidade="Quantidade a depositar, ou 'tudo'")
    async def depositar(self, interaction: discord.Interaction, quantidade: str):
        pedido = _ler_quantidade(quantidade)
        if pedido is None:
            await interaction.response.send_message(
                view=_erro("Quantidade inválida", "Informe um número maior que zero ou `tudo`."),
                ephemeral=True,
            )
            return

        erro = None
        with transacao() as conn:
            row = conn.execute(
                "SELECT flingers, banco FROM usuarios WHERE id = ? AND guild_id = ?",
                (interaction.user.id, interaction.guild_id)
            ).fetchone()

            if not row:
                erro = "Você não está registrado neste servidor."
            else:
                carteira, banco = row
                valor = carteira if pedido == "tudo" else pedido

                if carteira <= 0:
                    erro = "Você não tem flingers na carteira para depositar."
                elif valor > carteira:
                    erro = f"Você só tem **{carteira}** flingers na carteira."
                else:
                    conn.execute(
                        "UPDATE usuarios SET flingers = flingers - ?, banco = banco + ? "
                        "WHERE id = ? AND guild_id = ?",
                        (valor, valor, interaction.user.id, interaction.guild_id)
                    )
                    carteira -= valor
                    banco += valor

        if erro:
            await interaction.response.send_message(view=_erro("Depósito não realizado", erro), ephemeral=True)
            return

        await interaction.response.send_message(
            view=criar_aviso(
                "Depósito realizado",
                f"Você depositou **{valor}** flingers.\n-# Carteira: {carteira}  ·  Banco: {banco}",
                discord.Colour.green(),
            ),
            ephemeral=True,
        )

    @app_commands.command(name="sacar", description="Retire flingers do banco para a carteira")
    @app_commands.describe(quantidade="Quantidade a sacar, ou 'tudo'")
    async def sacar(self, interaction: discord.Interaction, quantidade: str):
        pedido = _ler_quantidade(quantidade)
        if pedido is None:
            await interaction.response.send_message(
                view=_erro("Quantidade inválida", "Informe um número maior que zero ou `tudo`."),
                ephemeral=True,
            )
            return

        erro = None
        with transacao() as conn:
            row = conn.execute(
                "SELECT flingers, banco FROM usuarios WHERE id = ? AND guild_id = ?",
                (interaction.user.id, interaction.guild_id)
            ).fetchone()

            if not row:
                erro = "Você não está registrado neste servidor."
            else:
                carteira, banco = row
                valor = banco if pedido == "tudo" else pedido

                if banco <= 0:
                    erro = "Você não tem flingers no banco para sacar."
                elif valor > banco:
                    erro = f"Você só tem **{banco}** flingers no banco."
                else:
                    conn.execute(
                        "UPDATE usuarios SET banco = banco - ?, flingers = flingers + ? "
                        "WHERE id = ? AND guild_id = ?",
                        (valor, valor, interaction.user.id, interaction.guild_id)
                    )
                    carteira += valor
                    banco -= valor

        if erro:
            await interaction.response.send_message(view=_erro("Saque não realizado", erro), ephemeral=True)
            return

        # Por padrão só quem sacou vê. Com SACAR_CHANCE_PUBLICO de chance, todo mundo vê
        # (sem revelar o saldo do banco, só o que foi sacado e o que ficou solto na carteira).
        if random.random() < SACAR_CHANCE_PUBLICO:
            await interaction.response.send_message(
                view=criar_aviso(
                    "Saque no banco",
                    f"{interaction.user.mention} sacou **{valor}** flingers.\n"
                    f"Agora está com **{carteira}** flingers soltos na carteira.",
                    discord.Colour.gold(),
                ),
                allowed_mentions=discord.AllowedMentions.none(),
            )
        else:
            await interaction.response.send_message(
                view=criar_aviso(
                    "Saque realizado",
                    f"Você sacou **{valor}** flingers.\n"
                    f"-# Carteira: {carteira}  ·  Banco: {banco}\n"
                    f"-# Dinheiro na carteira pode ser roubado.",
                    discord.Colour.green(),
                ),
                ephemeral=True,
            )

    @app_commands.command(name="roubar", description="Tente roubar flingers da carteira de outro usuário")
    @app_commands.describe(vitima="Quem você quer roubar")
    async def roubar(self, interaction: discord.Interaction, vitima: discord.Member):
        ladrao   = interaction.user
        guild_id = interaction.guild_id
        agora    = datetime.now(timezone.utc)

        if vitima.bot:
            await interaction.response.send_message(
                view=_erro("Alvo inválido", "Você não pode roubar um bot."), ephemeral=True
            )
            return
        if vitima.id == ladrao.id:
            await interaction.response.send_message(
                view=_erro("Alvo inválido", "Você não pode roubar a si mesmo."), ephemeral=True
            )
            return

        # Cooldown entre tentativas
        anterior = self.ultimo_roubo.get((ladrao.id, guild_id))
        if anterior:
            decorrido = (agora - anterior).total_seconds()
            if decorrido < ROUBO_COOLDOWN_SEGUNDOS:
                restante = int(ROUBO_COOLDOWN_SEGUNDOS - decorrido)
                await interaction.response.send_message(
                    view=criar_aviso(
                        "A polícia está de olho",
                        f"Tente novamente em {restante // 60}m{restante % 60}s.",
                        discord.Colour.orange(),
                    ),
                    ephemeral=True,
                )
                return

        # Reserva o cooldown já: evita dois /roubar simultâneos do mesmo usuário
        # enquanto a transação roda. É devolvido se a tentativa não acontecer.
        self.ultimo_roubo[(ladrao.id, guild_id)] = agora

        # Responde ao Discord ANTES de mexer no banco (o lock do SQLite pode demorar)
        await interaction.response.defer()

        try:
            erro, resultado, detalhes = await asyncio.to_thread(
                _executar_roubo, ladrao.id, vitima.id, vitima.mention, guild_id
            )
        except Exception as e:
            self.ultimo_roubo.pop((ladrao.id, guild_id), None)
            erros.registrar(e, "Erro no /roubar")
            await interaction.followup.send(
                view=_erro("Roubo não realizado", "Algo deu errado ao processar o roubo. Tente de novo.")
            )
            return

        if erro:
            # a tentativa não aconteceu: devolve o cooldown
            self.ultimo_roubo.pop((ladrao.id, guild_id), None)
            await interaction.followup.send(view=_erro("Roubo não realizado", erro))
            return

        if resultado == "sucesso":
            view = criar_aviso(
                "Roubo bem-sucedido",
                f"{ladrao.mention} roubou **{detalhes['valor']} flingers** de {vitima.mention}.\n"
                f"-# Guarde seu dinheiro no banco com /depositar.",
                discord.Colour.green(),
            )
        elif resultado == "falha":
            saldo = detalhes["novo_saldo"]
            extra = f"\nAgora você está devendo **{abs(saldo)}** flingers." if saldo < 0 else ""
            view = criar_aviso(
                "Roubo fracassado",
                f"{ladrao.mention} tentou roubar {vitima.mention}, mas deu tudo errado e perdeu "
                f"**{ROUBO_PENALIDADE_FALHA} flingers**.{extra}",
                discord.Colour.orange(),
            )
        else:
            view = criar_aviso(
                "Preso em flagrante",
                f"{ladrao.mention} foi preso tentando roubar {vitima.mention}.\n"
                f"Pagou **{detalhes['multa']} flingers** em multa e fiança.",
                discord.Colour.red(),
            )

        await interaction.followup.send(view=view)

    @app_commands.command(name="trabalhar", description="Trabalhe e ganhe flingers (10min de cooldown)")
    async def trabalhar(self, interaction: discord.Interaction):
        user_id  = interaction.user.id
        guild_id = interaction.guild_id
        agora    = datetime.now(timezone.utc)
        anterior = self.ultimo_trabalho.get((user_id, guild_id))

        cooldown_aplicado = self.ultimo_trabalho.get((user_id, guild_id, "cooldown"), 600)
        if anterior and (agora - anterior).total_seconds() < cooldown_aplicado:
            restante = cooldown_aplicado - int((agora - anterior).total_seconds())
            minutos  = restante // 60
            segundos = restante % 60
            return await interaction.response.send_message(
                view=criar_aviso(
                    "Você está cansado",
                    f"Tente novamente em {minutos}m{segundos}s.",
                    discord.Colour.orange(),
                ),
                ephemeral=True,
            )

        with sqlite3.connect(DB_PATH) as conn:
            c = conn.cursor()
            c.execute("SELECT nivel FROM usuarios WHERE id = ? AND guild_id = ?", (user_id, guild_id))
            row = c.fetchone()
        nivel = row[0] if row else 1

        faixa  = (nivel - 1) // 5
        minimo = 1 + faixa * 3
        maximo = 5 + faixa * 3

        ganho = random.randint(minimo, maximo)

        hora_extra = random.random() < 0.10
        if hora_extra:
            ganho *= 5

        UserManager.adicionar_flingers(user_id, guild_id, ganho)
        self.ultimo_trabalho[(user_id, guild_id)] = agora
        cooldown = 1200 if hora_extra else 600
        self.ultimo_trabalho[(user_id, guild_id, "cooldown")] = cooldown

        if hora_extra:
            view = criar_aviso(
                "Hora extra",
                f"{interaction.user.mention} fez hora extra e ganhou **{ganho} flingers** (bônus de 5x).\n"
                f"-# Exausto: descanse por 20 minutos.",
                discord.Colour.gold(),
            )
        else:
            view = criar_aviso(
                "Trabalho concluído",
                f"{interaction.user.mention} trabalhou duro e ganhou **{ganho} flingers**.",
                discord.Colour.green(),
            )

        await interaction.response.send_message(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    @app_commands.command(name="status_gerador", description="Mostra o status atual do gerador de texto")
    async def status_gerador(self, interaction: discord.Interaction):
        agora  = datetime.now(timezone.utc)
        estado = self._estado(interaction.guild_id)
        ativo  = modulo_ativo(interaction.guild_id, "gerador")

        minutos_min = GERADOR_INTERVALO_SEGUNDOS[0] // 60
        minutos_max = GERADOR_INTERVALO_SEGUNDOS[1] // 60

        container = discord.ui.Container(
            accent_colour=discord.Colour.green() if ativo else discord.Colour.red()
        )
        container.add_item(discord.ui.TextDisplay("## Gerador de texto"))
        container.add_item(separador())
        container.add_item(discord.ui.TextDisplay(f"**Status**\n{'Ativo' if ativo else 'Desabilitado'}"))
        container.add_item(separador(visivel=False))
        container.add_item(discord.ui.TextDisplay(f"**Intervalo**\nA cada {minutos_min} a {minutos_max} minutos"))

        if estado["can_win"] and estado["posted_at"]:
            restante = GERADOR_TEMPO_RESPOSTA_SEGUNDOS - int((agora - estado["posted_at"]).total_seconds())
            container.add_item(separador(visivel=False))
            container.add_item(discord.ui.TextDisplay(f"**Desafio ativo**\nExpira em {max(restante, 0)}s"))
        elif estado["cooldown_ate"] and agora < estado["cooldown_ate"]:
            restante = int((estado["cooldown_ate"] - agora).total_seconds())
            minutos  = restante // 60
            segundos = restante % 60
            container.add_item(separador(visivel=False))
            container.add_item(discord.ui.TextDisplay(f"**Cooldown ativo**\nPróximo desafio em {minutos}m{segundos}s"))

        container.add_item(separador())
        container.add_item(discord.ui.TextDisplay("-# Use /modulo para ativar ou desativar."))

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        await interaction.response.send_message(view=view, ephemeral=True)

    # ──────────────────────────────────────────
    #  Comandos de administração
    # ──────────────────────────────────────────

    @app_commands.command(name="admin_add_flingers", description="[Admin] Adiciona flingers a um usuário.")
    @app_commands.describe(usuario="Usuário que receberá os flingers", quantidade="Quantidade a adicionar")
    @app_commands.default_permissions(administrator=True)
    async def admin_add_flingers(self, interaction: discord.Interaction, usuario: discord.Member, quantidade: int):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(view=_sem_permissao(), ephemeral=True)
            return

        if quantidade <= 0:
            await interaction.response.send_message(
                view=_erro("Quantidade inválida", "A quantidade deve ser maior que zero."), ephemeral=True
            )
            return

        novo_saldo = None
        with transacao() as conn:
            row = conn.execute(
                "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?",
                (usuario.id, interaction.guild_id)
            ).fetchone()
            if row:
                conn.execute(
                    "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                    (quantidade, usuario.id, interaction.guild_id)
                )
                novo_saldo = row[0] + quantidade

        if novo_saldo is None:
            await interaction.response.send_message(
                view=_erro("Não registrado", f"{usuario.mention} não está registrado neste servidor."),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        await interaction.response.send_message(
            view=criar_aviso(
                "Flingers adicionados",
                f"**Usuário**\n{usuario.mention}\n\n"
                f"**Adicionado**\n+{quantidade} flingers\n\n"
                f"**Novo saldo da carteira**\n{novo_saldo} flingers",
                discord.Colour.green(),
            ),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        print(f"[Economy] Admin {interaction.user} adicionou {quantidade} flingers para {usuario} na guild {interaction.guild_id}.")

    @app_commands.command(name="admin_remove_flingers", description="[Admin] Remove flingers de um usuário (o saldo pode ficar negativo).")
    @app_commands.describe(usuario="Usuário que perderá os flingers", quantidade="Quantidade a remover")
    @app_commands.default_permissions(administrator=True)
    async def admin_remove_flingers(self, interaction: discord.Interaction, usuario: discord.Member, quantidade: int):
        if not interaction.user.guild_permissions.administrator:
            await interaction.response.send_message(view=_sem_permissao(), ephemeral=True)
            return

        if quantidade <= 0:
            await interaction.response.send_message(
                view=_erro("Quantidade inválida", "A quantidade deve ser maior que zero."), ephemeral=True
            )
            return

        novo_saldo = None
        with transacao() as conn:
            row = conn.execute(
                "SELECT flingers FROM usuarios WHERE id = ? AND guild_id = ?",
                (usuario.id, interaction.guild_id)
            ).fetchone()
            if row:
                # Sem piso em zero: se o usuário não tiver o suficiente, fica devendo.
                conn.execute(
                    "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ?",
                    (quantidade, usuario.id, interaction.guild_id)
                )
                novo_saldo = row[0] - quantidade

        if novo_saldo is None:
            await interaction.response.send_message(
                view=_erro("Não registrado", f"{usuario.mention} não está registrado neste servidor."),
                ephemeral=True,
                allowed_mentions=discord.AllowedMentions.none(),
            )
            return

        texto = (
            f"**Usuário**\n{usuario.mention}\n\n"
            f"**Removido**\n-{quantidade} flingers\n\n"
            f"**Novo saldo da carteira**\n{novo_saldo} flingers"
        )
        if novo_saldo < 0:
            texto += f"\n-# O usuário ficou devendo {abs(novo_saldo)} flingers."

        await interaction.response.send_message(
            view=criar_aviso("Flingers removidos", texto, discord.Colour.red()),
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        print(f"[Economy] Admin {interaction.user} removeu {quantidade} flingers de {usuario} na guild {interaction.guild_id}.")


async def setup(bot):
    await bot.add_cog(EconomyCog(bot))