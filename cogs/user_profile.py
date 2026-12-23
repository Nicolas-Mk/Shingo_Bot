import math
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import commands

from database.db_manager import UserManager
from cogs.config_cog import modulo_ativo
from utils.ui_v2 import criar_aviso, formatar_nome, separador
from utils.ranking_view import RankingView

DB_PATH = "usuarios.db"


# ──────────────────────────────────────────────────────────────
# View paginada do /topnivel
# ──────────────────────────────────────────────────────────────


class TopNivelView(RankingView):
    TITULO = "Ranking de níveis"
    COR = discord.Colour.purple()

    def total_usuarios(self) -> int:
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                "SELECT COUNT(*) FROM usuarios WHERE guild_id = ?", (self.guild_id,)
            ).fetchone()[0]

    def buscar_pagina(self):
        with sqlite3.connect(DB_PATH) as conn:
            return conn.execute(
                """
                SELECT nome, discriminator, nivel, xp
                FROM usuarios
                WHERE guild_id = ?
                ORDER BY nivel DESC, xp DESC
                LIMIT ? OFFSET ?
                """,
                (self.guild_id, self.POR_PAGINA, self.pagina * self.POR_PAGINA),
            ).fetchall()

    def formatar_linha(self, posicao, row) -> str:
        nome, discriminator, nivel, xp = row
        return f"**{posicao}.** {formatar_nome(nome, discriminator)} · Nível {nivel} · {xp} XP"

# ──────────────────────────────────────────────────────────────
# Cog
# ──────────────────────────────────────────────────────────────

class UserProfileCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="registrar", description="Registrar-se no sistema do bot")
    async def registrar(self, interaction: discord.Interaction):
        user = interaction.user
        guild_id = interaction.guild_id
        registrado = UserManager.registrar_usuario(user.id, guild_id, user.name, user.discriminator)

        if registrado:
            view = criar_aviso(
                "Registro concluído",
                f"{user.mention}, você foi registrado com sucesso.",
                discord.Colour.green(),
            )
        else:
            view = criar_aviso(
                "Você já está registrado",
                f"{user.mention}, não é necessário se registrar novamente.",
                discord.Colour.orange(),
            )

        await interaction.response.send_message(
            view=view, allowed_mentions=discord.AllowedMentions.none()
        )

    def calcular_xp_necessario(self, nivel):
        base = 50
        xp_total = base
        for i in range(1, nivel):
            mult = 0.10 + ((i - 1) // 10) * 0.05
            xp_total += xp_total * mult
        return int(xp_total)

    def dar_xp(self, usuario_id, guild_id, nome, discriminator):
        with sqlite3.connect(DB_PATH) as conn:
            c = conn.cursor()
            c.execute(
                "SELECT xp, nivel, ultimo_xp FROM usuarios WHERE id = ? AND guild_id = ?",
                (usuario_id, guild_id),
            )
            row = c.fetchone()
            agora = time.time()

            if row:
                xp, nivel, ultimo_xp = row
                if agora - ultimo_xp >= 300:
                    xp += 5
                    xp_necessario = self.calcular_xp_necessario(nivel)
                    upou = False
                    while xp >= xp_necessario:
                        xp -= xp_necessario
                        nivel += 1
                        xp_necessario = self.calcular_xp_necessario(nivel)
                        upou = True

                    if upou:
                        c.execute(
                            "UPDATE usuarios SET flingers = flingers + 50 WHERE id = ? AND guild_id = ?",
                            (usuario_id, guild_id),
                        )

                    c.execute(
                        "UPDATE usuarios SET xp = ?, nivel = ?, ultimo_xp = ? WHERE id = ? AND guild_id = ?",
                        (xp, nivel, agora, usuario_id, guild_id),
                    )
                    conn.commit()
                    return upou, nivel
                else:
                    return False, nivel
            else:
                # Usuário ainda não registrado neste servidor — cria o registro automaticamente
                c.execute(
                    """
                    INSERT INTO usuarios (id, guild_id, nome, discriminator, data_registro, descricao, xp, nivel, ultimo_xp)
                    VALUES (?, ?, ?, ?, ?, '', 5, 1, ?)
                    """,
                    (
                        usuario_id,
                        guild_id,
                        nome,
                        discriminator,
                        discord.utils.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
                        agora,
                    ),
                )
                conn.commit()
                return False, 1

    @commands.Cog.listener()
    async def on_message(self, message):
        if message.author.bot or not message.guild:
            return

        upou, nivel = self.dar_xp(
            message.author.id,
            message.guild.id,
            message.author.name,
            message.author.discriminator,
        )

        if upou:
            ping_ativo = modulo_ativo(message.guild.id, "levelup_ping")
            referencia = message.author.mention if ping_ativo else f"**{message.author.display_name}**"

            await message.channel.send(
                f"🎉 Parabéns, {referencia}, você subiu para o nível {nivel} de fracasso! 💀"
            )

    @app_commands.command(name="perfil", description="Ver seu perfil de registro")
    async def perfil(self, interaction: discord.Interaction):
        user = interaction.user
        guild_id = interaction.guild_id

        with sqlite3.connect(DB_PATH) as conn:
            c = conn.cursor()
            c.execute(
                """
                SELECT nome, discriminator, data_registro, descricao, xp, nivel, flingers, banco
                FROM usuarios
                WHERE id = ? AND guild_id = ?
                """,
                (user.id, guild_id),
            )
            dados = c.fetchone()

        if not dados:
            view = criar_aviso(
                "Perfil não encontrado",
                f"{user.mention}, você ainda não está registrado.\nUse `/registrar` para se cadastrar.",
                discord.Colour.orange(),
            )
            await interaction.response.send_message(
                view=view, allowed_mentions=discord.AllowedMentions.none()
            )
            return

        nome, discriminator, data_registro, descricao, xp, nivel, flingers, banco = dados
        total = flingers + banco

        container = discord.ui.Container(accent_colour=discord.Colour.blue())

        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(f"## {formatar_nome(nome, discriminator)}"),
                discord.ui.TextDisplay(f"-# Registrado em {data_registro}"),
                accessory=discord.ui.Thumbnail(user.display_avatar.url),
            )
        )
        container.add_item(separador())

        container.add_item(
            discord.ui.TextDisplay(f"**Descrição**\n{descricao or 'Sem descrição definida.'}")
        )
        container.add_item(separador())

        container.add_item(discord.ui.TextDisplay(f"**Progresso**\nNível {nivel}\n-# {xp} XP"))
        container.add_item(separador(visivel=False))

        container.add_item(
            discord.ui.TextDisplay(
                f"**Economia**\n"
                f"Total: {total}\n"
                f"-# Carteira: {flingers}  ·  Banco: {banco}"
            )
        )

        view = discord.ui.LayoutView(timeout=None)
        view.add_item(container)
        await interaction.response.send_message(view=view)

    @app_commands.command(name="editarperfil", description="Edite a descrição do seu perfil")
    @app_commands.describe(descricao="Sua nova descrição")
    async def editarperfil(self, interaction: discord.Interaction, descricao: str):
        with sqlite3.connect(DB_PATH) as conn:
            c = conn.cursor()
            c.execute(
                "UPDATE usuarios SET descricao = ? WHERE id = ? AND guild_id = ?",
                (descricao, interaction.user.id, interaction.guild_id),
            )
            conn.commit()
            atualizado = c.rowcount > 0

        if atualizado:
            view = criar_aviso(
                "Descrição atualizada",
                f"Sua nova descrição:\n{descricao}",
                discord.Colour.green(),
            )
        else:
            view = criar_aviso(
                "Perfil não encontrado",
                "Você ainda não está registrado. Use `/registrar` para se cadastrar.",
                discord.Colour.orange(),
            )

        await interaction.response.send_message(view=view, ephemeral=True)

    @app_commands.command(name="topnivel", description="Veja os usuários com mais nível e XP")
    async def topnivel(self, interaction: discord.Interaction):
        view = TopNivelView(interaction.user.id, interaction.guild_id)

        if view.vazio():
            aviso = criar_aviso("Ranking vazio", "Ninguém possui nível ainda.", discord.Colour.orange())
            await interaction.response.send_message(view=aviso, ephemeral=True)
            return

        await interaction.response.send_message(view=view)
        view.message = await interaction.original_response()

async def setup(bot):
    await bot.add_cog(UserProfileCog(bot))