import sqlite3
import time
from contextlib import closing

import discord
from discord import app_commands
from discord.ext import commands

from database.db_manager import UserManager
from cogs.config_cog import modulo_ativo
from utils.niveis import somar_xp
from utils.ui_v2 import criar_aviso, formatar_nome, separador
from utils.ranking_view import RankingView

DB_PATH = "usuarios.db"

# O Discord aceita no máximo 4000 caracteres somando todos os textos de uma mensagem V2.
DESCRICAO_MAX = 1000

XP_POR_MENSAGEM = 5
COOLDOWN_XP     = 300   # segundos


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

    def dar_xp(self, usuario_id, guild_id, nome, discriminator):
        """XP por mensagem, uma vez a cada COOLDOWN_XP. Retorna (subiu, nível atual)."""
        agora = time.time()
        with closing(sqlite3.connect(DB_PATH)) as conn, conn:
            row = conn.execute(
                "SELECT ultimo_xp, nivel FROM usuarios WHERE id = ? AND guild_id = ?",
                (usuario_id, guild_id),
            ).fetchone()
            if row and agora - row[0] < COOLDOWN_XP:
                return False, row[1]

            conn.execute("BEGIN IMMEDIATE")
            niveis = somar_xp(conn, usuario_id, guild_id, nome, discriminator, XP_POR_MENSAGEM)
            conn.execute(
                "UPDATE usuarios SET ultimo_xp = ? WHERE id = ? AND guild_id = ?",
                (agora, usuario_id, guild_id),
            )
        return bool(niveis), niveis[-1] if niveis else (row[1] if row else 1)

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

        # descrições salvas antes do limite existir podem ser longas demais para exibir
        if descricao and len(descricao) > DESCRICAO_MAX:
            descricao = descricao[:DESCRICAO_MAX - 1] + "…"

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
    @app_commands.describe(descricao=f"Sua nova descrição (até {DESCRICAO_MAX} caracteres)")
    async def editarperfil(
        self,
        interaction: discord.Interaction,
        descricao: app_commands.Range[str, 1, DESCRICAO_MAX],
    ):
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