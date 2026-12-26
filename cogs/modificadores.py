"""
Comandos dos modificadores de sorteio:
  - /modificadores            : mostra o gênero e os temas da semana e a década sazonal do servidor
  - /config_decada_sazonal    : [Admin/staff] define ou remove a década sazonal
A lógica fica em cogs/utils/modificadores.py.
"""
import asyncio

import discord
from discord import app_commands
from discord.ext import commands

from cogs.utils.anime_utils import COR_EMBED
from cogs.utils.modificadores import (
    DECADAS,
    MULT_DECADA_SAZONAL,
    MULT_GENERO_SEMANA,
    MULT_TEMA_SEMANA,
    ROTULO_GENERO,
    TEMAS_GERAIS,
    definir_decada_sazonal,
    inicio_proxima_semana,
    obter_modificadores,
    rotulo_tema,
)

OPCOES_DECADA = [
    app_commands.Choice(name=rotulo, value=chave) for chave, (rotulo, _, _) in DECADAS.items()
] + [app_commands.Choice(name="Nenhuma (desativar)", value="nenhuma")]


class ModificadoresCog(commands.Cog):
    """Modificadores semanais (gênero e temas aleatórios) e sazonais (década da staff)."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="modificadores",
        description="Mostra o gênero, os temas e a década sazonal que têm mais chance nos sorteios."
    )
    @app_commands.guild_only()
    async def modificadores(self, interaction: discord.Interaction):
        mods = await asyncio.to_thread(obter_modificadores, interaction.guild_id)
        troca = int(inicio_proxima_semana().timestamp())

        embed = discord.Embed(title="🎲 Modificadores de sorteio", color=COR_EMBED)
        embed.add_field(
            name="🎯 Gênero da semana",
            value=f"**{ROTULO_GENERO.get(mods.genero, mods.genero)}** · "
                  f"×{MULT_GENERO_SEMANA:g} de chance\nTroca <t:{troca}:R>",
            inline=False,
        )
        # mods.temas fica vazio se a lista de tags do AniList não pôde ser carregada
        if mods.temas:
            gerais = [rotulo_tema(t) for t in mods.temas if t in TEMAS_GERAIS]
            especificos = [rotulo_tema(t) for t in mods.temas if t not in TEMAS_GERAIS]
            linhas = [f"{nome}: **{'** · **'.join(grupo)}**"
                      for nome, grupo in (("Gerais", gerais), ("Específicos", especificos)) if grupo]
            embed.add_field(
                name="🧩 Temas da semana",
                value="\n".join(linhas)
                      + f"\n×{MULT_TEMA_SEMANA:g} de chance para títulos com pelo menos um deles\nTroca <t:{troca}:R>",
                inline=False,
            )
        if mods.decada:
            sazonal = f"**{DECADAS[mods.decada][0]}** · ×{MULT_DECADA_SAZONAL:g} de chance"
        else:
            sazonal = "Nenhuma definida pela staff no momento."
        embed.add_field(name="🍂 Década sazonal", value=sazonal, inline=False)
        embed.set_footer(
            text="Vale para quests de anime/mangá e pedidos da guilda. "
                 "Se um título cumprir mais de um, os bônus se multiplicam."
        )
        await interaction.response.send_message(embed=embed)

    @app_commands.command(
        name="config_decada_sazonal",
        description="[Admin] Define a década sazonal (mais chance nos sorteios de anime e mangá)."
    )
    @app_commands.describe(decada="Década em destaque, ou 'Nenhuma' para desativar")
    @app_commands.choices(decada=OPCOES_DECADA)
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.guild_only()
    async def config_decada_sazonal(self, interaction: discord.Interaction,
                                    decada: app_commands.Choice[str]):
        chave = None if decada.value == "nenhuma" else decada.value
        await asyncio.to_thread(definir_decada_sazonal, interaction.guild_id, chave)
        if chave:
            await interaction.response.send_message(
                f"🍂 Década sazonal definida: **{DECADAS[chave][0]}** "
                f"(×{MULT_DECADA_SAZONAL:g} de chance nos sorteios)."
            )
        else:
            await interaction.response.send_message("🍂 Década sazonal desativada.")


async def setup(bot: commands.Bot):
    await bot.add_cog(ModificadoresCog(bot))