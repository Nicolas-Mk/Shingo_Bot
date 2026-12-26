import sqlite3
import discord
from discord.ui import View, Button
from discord import Interaction
from utils.erros import erros

ESCOLHAS = {
    "pedra":   "🪨",
    "papel":   "📄",
    "tesoura": "✂️",
}

TEMPO_DESAFIO = 60   # segundos para o desafiado aceitar/recusar
TEMPO_RODADA  = 180  # segundos de inatividade por rodada

# Nome da coluna do banco na tabela `usuarios` (ajuste se for diferente)
COLUNA_BANCO  = "banco"


# ──────────────────────────── Banco de dados ────────────────────────────

def obter_saldo(usuario_id: int, guild_id: int) -> int:
    """Flingers na mão."""
    return obter_saldos(usuario_id, guild_id)[0]


def obter_saldos(usuario_id: int, guild_id: int):
    """Retorna (flingers na mão, flingers no banco)."""
    with sqlite3.connect("usuarios.db") as conn:
        c = conn.cursor()
        c.execute(
            f"SELECT COALESCE(flingers, 0), COALESCE({COLUNA_BANCO}, 0) "
            "FROM usuarios WHERE id = ? AND guild_id = ?",
            (usuario_id, guild_id)
        )
        row = c.fetchone()
    return (row[0], row[1]) if row else (0, 0)


def reembolsar_dupla(desafiante_id: int, desafiado_id: int, guild_id: int, valor: int, do_banco: int):
    """Desfaz o debitar_dupla em uma transação só: ou os dois recebem de volta, ou nenhum."""
    conn = sqlite3.connect("usuarios.db")
    try:
        conn.execute(
            "UPDATE usuarios SET flingers = COALESCE(flingers, 0) + ? WHERE id = ? AND guild_id = ?",
            (valor, desafiante_id, guild_id)
        )
        conn.execute(
            "UPDATE usuarios SET flingers = COALESCE(flingers, 0) + ?, "
            f"{COLUNA_BANCO} = COALESCE({COLUNA_BANCO}, 0) + ? WHERE id = ? AND guild_id = ?",
            (valor - do_banco, do_banco, desafiado_id, guild_id)
        )
        conn.commit()
    finally:
        conn.close()


def debitar_dupla(desafiante_id: int, desafiado_id: int, guild_id: int, valor: int):
    """
    Debita a aposta dos dois jogadores na mesma transação (tudo ou nada).

    - Desafiante: paga SOMENTE com flingers na mão.
    - Desafiado: paga primeiro com a mão e o que faltar é tirado do banco.

    Retorna (erro_uid, do_banco):
      - erro_uid = None se deu certo, ou o id de quem não tem saldo
        (nesse caso nada é debitado de ninguém);
      - do_banco = quanto foi tirado do banco do desafiado.
    """
    conn = sqlite3.connect("usuarios.db")
    try:
        c = conn.cursor()

        # Desafiante: só mão
        c.execute(
            "UPDATE usuarios SET flingers = COALESCE(flingers, 0) - ? "
            "WHERE id = ? AND guild_id = ? AND COALESCE(flingers, 0) >= ?",
            (valor, desafiante_id, guild_id, valor)
        )
        if c.rowcount == 0:
            conn.rollback()
            return desafiante_id, 0

        # Desafiado: mão primeiro, depois banco
        c.execute(
            f"SELECT COALESCE(flingers, 0), COALESCE({COLUNA_BANCO}, 0) "
            "FROM usuarios WHERE id = ? AND guild_id = ?",
            (desafiado_id, guild_id)
        )
        row = c.fetchone()
        mao, banco = (row[0], row[1]) if row else (0, 0)

        if mao + banco < valor:
            conn.rollback()
            return desafiado_id, 0

        da_mao   = min(mao, valor)
        do_banco = valor - da_mao

        c.execute(
            f"UPDATE usuarios SET flingers = COALESCE(flingers, 0) - ?, "
            f"{COLUNA_BANCO} = COALESCE({COLUNA_BANCO}, 0) - ? "
            "WHERE id = ? AND guild_id = ? "
            f"AND COALESCE(flingers, 0) >= ? AND COALESCE({COLUNA_BANCO}, 0) >= ?",
            (da_mao, do_banco, desafiado_id, guild_id, da_mao, do_banco)
        )
        if c.rowcount == 0:
            conn.rollback()
            return desafiado_id, 0

        conn.commit()
        return None, do_banco
    finally:
        conn.close()


# ──────────────────────────── Estado da partida ────────────────────────────

class PartidaJankenpon:
    """Guarda o estado de uma partida em andamento (não é uma View, pois a
    jogada é feita por slash commands e não por botões)."""

    def __init__(self, desafiante: discord.abc.User, desafiado: discord.abc.User,
                 valor: int, guild_id: int):
        self.jogadores    = (desafiante, desafiado)
        self.valor        = valor
        self.guild_id     = guild_id
        self.escolhas     = {desafiante.id: None, desafiado.id: None}
        self.rodada       = 1
        self.empates      = []      # lista de (escolha_a, escolha_b)
        self.message      = None    # mensagem pública com o status
        self.finalizada   = False
        self.timeout_task = None
        self.do_banco     = 0       # quanto do desafiado saiu do banco

    @property
    def premio(self) -> int:
        return self.valor * 2


# ──────────────────────────── Embeds ────────────────────────────

def embed_desafio(desafiante, desafiado, valor: int) -> discord.Embed:
    embed = discord.Embed(
        title="✊ Desafio: Pedra, Papel e Tesoura",
        description=(
            f"{desafiante.mention} desafiou {desafiado.mention}!\n\n"
            f"💰 Aposta: **{valor} flingers** cada\n"
            f"🏆 Prêmio: **{valor * 2} flingers** para o vencedor\n\n"
            f"💵 {desafiante.display_name} paga com flingers na mão.\n"
            f"🏦 {desafiado.display_name} paga com a mão e, se faltar, o restante sai do banco."
        ),
        color=discord.Color.orange()
    )
    embed.set_footer(text=f"⏳ {desafiado.display_name} tem {TEMPO_DESAFIO}s para responder.")
    return embed


def embed_desafio_encerrado(texto: str, cor=discord.Color.red()) -> discord.Embed:
    return discord.Embed(title="✊ Pedra, Papel e Tesoura", description=texto, color=cor)


def _linha_empates(partida: PartidaJankenpon) -> str:
    return "\n".join(
        f"Rodada {i}: {ESCOLHAS[a]} × {ESCOLHAS[b]}"
        for i, (a, b) in enumerate(partida.empates, start=1)
    )


def embed_partida(partida: PartidaJankenpon, aviso: str = None) -> discord.Embed:
    a, b = partida.jogadores

    def status(j):
        return "✅ Já escolheu!" if partida.escolhas[j.id] else "⏳ Pensando..."

    embed = discord.Embed(
        title="✊ Pedra, Papel e Tesoura",
        description=(
            f"💰 Prêmio: **{partida.premio} flingers** "
            f"(aposta de {partida.valor} cada)"
        ),
        color=discord.Color.blurple()
    )
    embed.add_field(name=a.display_name, value=status(a), inline=True)
    embed.add_field(name="⚔️", value=f"**Rodada {partida.rodada}**", inline=True)
    embed.add_field(name=b.display_name, value=status(b), inline=True)

    if partida.empates:
        embed.add_field(name="🤝 Empates anteriores", value=_linha_empates(partida), inline=False)

    if aviso:
        embed.add_field(name="Aviso", value=aviso, inline=False)

    embed.set_footer(
        text="Use /pedra, /papel ou /tesoura • "
             f"{TEMPO_RODADA // 60} min de inatividade cancela a partida"
    )
    return embed


def embed_final(partida: PartidaJankenpon, vencedor, perdedor, escolha_v: str, escolha_p: str) -> discord.Embed:
    embed = discord.Embed(
        title="✊ Pedra, Papel e Tesoura — Finalizado",
        description=f"🏆 {vencedor.mention} venceu e levou **{partida.premio} flingers**!",
        color=discord.Color.green()
    )
    embed.add_field(
        name=vencedor.display_name,
        value=f"{ESCOLHAS[escolha_v]} {escolha_v.capitalize()}",
        inline=True
    )
    embed.add_field(name="×", value="​", inline=True)
    embed.add_field(
        name=perdedor.display_name,
        value=f"{ESCOLHAS[escolha_p]} {escolha_p.capitalize()}",
        inline=True
    )
    if partida.empates:
        embed.add_field(name="🤝 Empates anteriores", value=_linha_empates(partida), inline=False)
    embed.set_footer(text=f"{perdedor.display_name} perdeu {partida.valor} flingers.")
    return embed


def embed_vitoria(partida: PartidaJankenpon, vencedor, perdedor) -> discord.Embed:
    """Mensagem de destaque anunciando o ganhador, com avatar e prêmio."""
    embed = discord.Embed(
        title="🏆 Temos um vencedor!",
        description=(
            f"# {vencedor.mention}\n"
            f"💰 Ganhou **{partida.premio} flingers**!\n"
            f"📈 Lucro de **{partida.valor} flingers** sobre {perdedor.mention}"
        ),
        color=discord.Color.gold()
    )
    embed.set_thumbnail(url=vencedor.display_avatar.url)
    embed.set_footer(text=f"Jankenpon • {vencedor.display_name} venceu em {partida.rodada} rodada(s)")
    return embed


def embed_cancelada(partida: PartidaJankenpon) -> discord.Embed:
    return discord.Embed(
        title="✊ Pedra, Papel e Tesoura — Cancelado",
        description=(
            "⏰ A partida foi cancelada por inatividade.\n"
            f"Os dois jogadores receberam de volta **{partida.valor} flingers**."
        ),
        color=discord.Color.greyple()
    )


# ──────────────────────────── View do desafio ────────────────────────────

class DesafioView(View):
    """Botões Aceitar / Recusar mostrados ao jogador desafiado."""

    def __init__(self, cog, desafiante, desafiado, valor: int, guild_id: int):
        super().__init__(timeout=TEMPO_DESAFIO)
        self.cog        = cog
        self.desafiante = desafiante
        self.desafiado  = desafiado
        self.valor      = valor
        self.guild_id   = guild_id
        self.message    = None
        self.resolvido  = False
        self.do_banco   = 0

    async def on_timeout(self):
        if self.resolvido:
            return
        self.resolvido = True
        self.cog.liberar(self.guild_id, self.desafiante.id, self.desafiado.id)

        try:
            await self.message.edit(
                content=None,
                embed=embed_desafio_encerrado(
                    f"⏰ {self.desafiado.mention} não respondeu a tempo. Desafio expirado."
                ),
                view=None
            )
        except Exception as e:
            erros.registrar(e, "Erro ao expirar desafio")

    @discord.ui.button(label="Aceitar", style=discord.ButtonStyle.success, emoji="✅")
    async def aceitar(self, interaction: Interaction, button: Button):
        if interaction.user.id != self.desafiado.id:
            await interaction.response.send_message(
                "❌ Esse desafio não é para você!", ephemeral=True
            )
            return

        if self.resolvido:
            return
        self.resolvido = True
        self.stop()

        # Debita os dois ao mesmo tempo (tudo ou nada)
        try:
            sem_saldo, self.do_banco = debitar_dupla(
                self.desafiante.id, self.desafiado.id, self.guild_id, self.valor
            )
        except Exception:
            # nada foi debitado: solta os dois para poderem jogar de novo
            self.cog.liberar(self.guild_id, self.desafiante.id, self.desafiado.id)
            raise

        if sem_saldo is not None:
            self.cog.liberar(self.guild_id, self.desafiante.id, self.desafiado.id)
            if sem_saldo == self.desafiante.id:
                motivo = f"{self.desafiante.mention} não tem mais flingers suficientes na mão."
            else:
                motivo = f"{self.desafiado.mention} não tem mais flingers suficientes (mão + banco)."
            await interaction.response.edit_message(
                content=None,
                embed=embed_desafio_encerrado(f"❌ Desafio cancelado: {motivo}"),
                view=None
            )
            return

        await self.cog.iniciar_partida(interaction, self)

    @discord.ui.button(label="Recusar", style=discord.ButtonStyle.danger, emoji="✖️")
    async def recusar(self, interaction: Interaction, button: Button):
        if interaction.user.id != self.desafiado.id:
            await interaction.response.send_message(
                "❌ Esse desafio não é para você!", ephemeral=True
            )
            return

        if self.resolvido:
            return
        self.resolvido = True
        self.stop()

        self.cog.liberar(self.guild_id, self.desafiante.id, self.desafiado.id)

        await interaction.response.edit_message(
            content=None,
            embed=embed_desafio_encerrado(
                f"🚫 {self.desafiado.mention} recusou o desafio de {self.desafiante.mention}."
            ),
            view=None
        )