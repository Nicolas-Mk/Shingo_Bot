"""
Mural de quests: /mural mostra as quests ativas (aceitas e dentro do prazo) de todos os
membros do servidor, de anime e de mangá, no visual clássico (embeds simples, sem emotes).
Um menu alterna entre anime e mangá e os botões trocam de página.

/minhas_quests mostra só as suas quests ativas, anime e mangá juntos.
"""
import asyncio
import math
import sqlite3

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.anime_utils import COR_EMBED, DB_PATH, _agora, _fmt_dias_restantes

TEMPO_VIEW = 120
POR_PAGINA = 8

# tipo -> (nome de exibição, tabela, caminho na URL do MyAnimeList)
TIPOS = {
    "anime": ("Anime", "anime_quests", "anime"),
    "manga": ("Mangá", "manga_quests", "manga"),
}

PREFIXOS_ORIGEM = {
    "guilda": "Pedido da guilda • ",
    "roleta": "Roleta • ",
}


# ------------------------------- BANCO ---------------------------------
def _quests_do_servidor(guild_id: int, tipo: str) -> list[tuple]:
    """Quests 'aceita' no prazo: (discord_id, titulo, mal_id, recompensa, expira_em, origem, mal_username)."""
    tabela = TIPOS[tipo][1]
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            f"SELECT discord_id, titulo, mal_id, recompensa, expira_em, origem, mal_username FROM {tabela} "
            "WHERE guild_id = ? AND status = 'aceita' "
            "AND (expira_em IS NULL OR expira_em > ?) "
            "ORDER BY expira_em",
            (guild_id, _agora()),
        ).fetchall()
    finally:
        conn.close()


def _quests_da_pessoa(guild_id: int, discord_id: int, tipo: str) -> list[tuple]:
    """Mesmo formato de _quests_do_servidor, só das quests de uma pessoa."""
    tabela = TIPOS[tipo][1]
    conn = sqlite3.connect(DB_PATH)
    try:
        return conn.execute(
            f"SELECT discord_id, titulo, mal_id, recompensa, expira_em, origem, mal_username FROM {tabela} "
            "WHERE guild_id = ? AND discord_id = ? AND status = 'aceita' "
            "AND (expira_em IS NULL OR expira_em > ?) "
            "ORDER BY expira_em",
            (guild_id, discord_id, _agora()),
        ).fetchall()
    finally:
        conn.close()


def _carregar(guild_id: int) -> dict[str, list[tuple]]:
    """Busca anime e mangá de uma vez."""
    return {tipo: _quests_do_servidor(guild_id, tipo) for tipo in TIPOS}


def _carregar_minhas(guild_id: int, discord_id: int) -> dict[str, list[tuple]]:
    return {tipo: _quests_da_pessoa(guild_id, discord_id, tipo) for tipo in TIPOS}


# ------------------------------ FORMATAÇÃO -----------------------------
def _bloco(tipo: str, quest: tuple, com_dono: bool = True) -> str:
    """Um bloco no layout antigo: dono - [título](link) / valor flingers · prazo."""
    discord_id, titulo, mal_id, recompensa, expira_em, origem, conta = quest
    titulo = titulo.replace("[", "(").replace("]", ")")
    if len(titulo) > 70:
        titulo = titulo[:67] + "..."
    valor = f"{recompensa:,}".replace(",", ".")
    prefixo = PREFIXOS_ORIGEM.get(origem, "")
    prazo = _fmt_dias_restantes(expira_em) if expira_em else "sem prazo"
    link = f"[{titulo}](https://myanimelist.net/{TIPOS[tipo][2]}/{mal_id})"
    primeira = f"<@{discord_id}> (`{conta}`) - {link}" if com_dono else link
    return f"{primeira}\n{prefixo}{valor} flingers · {prazo}"


def _paginas_mural(tipo: str, rows: list[tuple]) -> list[discord.Embed]:
    """Uma embed por página, em layout limpo, sem emotes."""
    nome = TIPOS[tipo][0]
    titulo_embed = f"Mural de quests de {nome.lower()}"
    if not rows:
        return [discord.Embed(
            title=titulo_embed,
            description=f"Nenhuma quest de {nome.lower()} ativa neste servidor.",
            color=COR_EMBED,
        )]

    total_paginas = math.ceil(len(rows) / POR_PAGINA)
    paginas = []
    for i in range(total_paginas):
        blocos = [_bloco(tipo, q) for q in rows[i * POR_PAGINA:(i + 1) * POR_PAGINA]]
        embed = discord.Embed(
            title=titulo_embed, description="\n\n".join(blocos), color=COR_EMBED
        )
        embed.set_footer(text=f"Página {i + 1}/{total_paginas} · {len(rows)} quest(s) ativa(s)")
        paginas.append(embed)
    return paginas


# -------------------------------- VIEW ---------------------------------
class MuralView(discord.ui.View):
    """Menu Anime/Mangá + botões de página, sobre as embeds do mural."""

    def __init__(self, autor_id: int, dados: dict[str, list[tuple]], tipo: str):
        super().__init__(timeout=TEMPO_VIEW)
        self.autor_id = autor_id
        self.paginas = {t: _paginas_mural(t, rows) for t, rows in dados.items()}
        self.tipo = tipo
        self.indice = 0
        self.message: discord.Message | None = None
        self._atualizar_controles()

    def embed_atual(self) -> discord.Embed:
        return self.paginas[self.tipo][self.indice]

    def _atualizar_controles(self):
        self.seletor.options = [
            discord.SelectOption(
                label=f"Quests de {nome}", value=chave, default=chave == self.tipo
            )
            for chave, (nome, _, _) in TIPOS.items()
        ]
        total = len(self.paginas[self.tipo])
        self.anterior.disabled = self.indice == 0
        self.proxima.disabled = self.indice >= total - 1

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.autor_id:
            await interaction.response.send_message(
                "Só quem abriu o mural pode mexer nele. Use `/mural` para ver o seu.",
                ephemeral=True,
            )
            return False
        return True

    async def _redesenhar(self, interaction: discord.Interaction):
        self._atualizar_controles()
        await interaction.response.edit_message(embed=self.embed_atual(), view=self)

    @discord.ui.select(placeholder="Escolha o que ver...", options=[
        discord.SelectOption(label="Quests de Anime", value="anime"),
    ])
    async def seletor(self, interaction: discord.Interaction, select: discord.ui.Select):
        self.tipo = select.values[0]
        self.indice = 0
        await self._redesenhar(interaction)

    @discord.ui.button(label="Anterior", style=discord.ButtonStyle.secondary, emoji="◀️")
    async def anterior(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.indice = max(0, self.indice - 1)
        await self._redesenhar(interaction)

    @discord.ui.button(label="Próxima", style=discord.ButtonStyle.secondary, emoji="▶️")
    async def proxima(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.indice = min(len(self.paginas[self.tipo]) - 1, self.indice + 1)
        await self._redesenhar(interaction)

    async def on_timeout(self):
        if self.message:
            try:
                await self.message.edit(view=None)
            except discord.HTTPException:
                pass


# -------------------------------- COG ----------------------------------
class MuralCog(commands.Cog):
    """Mural com as quests ativas do servidor e comando com as quests pessoais."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    # ---- /mural ----
    @app_commands.command(
        name="mural",
        description="Mostra as quests ativas de todos os membros do servidor (anime ou mangá)."
    )
    @app_commands.describe(tipo="Qual mural abrir primeiro (dá para trocar no menu)")
    @app_commands.choices(tipo=[
        app_commands.Choice(name="Anime", value="anime"),
        app_commands.Choice(name="Mangá", value="manga"),
    ])
    @app_commands.guild_only()
    @app_commands.checks.cooldown(1, 10.0, key=lambda i: i.user.id)
    async def mural(
        self, interaction: discord.Interaction,
        tipo: app_commands.Choice[str] | None = None,
    ):
        await interaction.response.defer()
        dados = await asyncio.to_thread(_carregar, interaction.guild_id)
        view = MuralView(interaction.user.id, dados, tipo.value if tipo else "anime")
        view.message = await interaction.followup.send(
            embed=view.embed_atual(), view=view, wait=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @mural.error
    async def mural_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.CommandOnCooldown):
            await interaction.response.send_message(
                f"⏳ Aguarde {error.retry_after:.0f}s para usar de novo.", ephemeral=True
            )
        else:
            raise error

    # ---- /minhas_quests ----
    @app_commands.command(
        name="minhas_quests",
        description="Mostra as suas quests ativas de anime e mangá."
    )
    @app_commands.guild_only()
    async def minhas_quests(self, interaction: discord.Interaction):
        dados = await asyncio.to_thread(
            _carregar_minhas, interaction.guild_id, interaction.user.id
        )
        total = sum(len(v) for v in dados.values())

        embed = discord.Embed(title="Suas quests ativas", color=COR_EMBED)
        if total == 0:
            embed.description = (
                "Você não tem nenhuma quest ativa no momento.\n"
                "Use `/anime_aleatorio` ou `/quest_manga` para pedir uma."
            )
        else:
            for tipo, (nome, _, _) in TIPOS.items():
                quests = dados[tipo]
                if quests:
                    valor = "\n\n".join(_bloco(tipo, q, com_dono=False) for q in quests)
                else:
                    valor = "Nenhuma quest ativa."
                embed.add_field(name=f"{nome} ({len(quests)})", value=valor[:1024], inline=False)
            em_jogo = sum(q[3] for v in dados.values() for q in v)
            valor_total = f"{em_jogo:,}".replace(",", ".")
            embed.set_footer(text=f"{valor_total} flingers em jogo")

        await interaction.response.send_message(embed=embed, ephemeral=True)


async def setup(bot: commands.Bot):
    await bot.add_cog(MuralCog(bot))