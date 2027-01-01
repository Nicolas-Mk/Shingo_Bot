import asyncio
import sqlite3
import time
from contextlib import closing

import discord
from discord import app_commands
from discord.ext import commands

from database.db_manager import UserManager
from cogs.config_cog import modulo_ativo
from cogs.utils.perfil_utils import montar_card, trocar_background
from utils.niveis import somar_xp
from utils.ui_v2 import criar_aviso, formatar_nome
from utils.ranking_view import RankingView

DB_PATH = "usuarios.db"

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
                ORDER BY nivel DESC, xp DESC, id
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

    @app_commands.command(name="perfil", description="Veja o seu perfil ou o de outra pessoa")
    @app_commands.describe(usuario="De quem é o perfil (vazio = o seu)")
    async def perfil(self, interaction: discord.Interaction, usuario: discord.Member | None = None):
        await interaction.response.defer()
        alvo = usuario or interaction.user
        card = await montar_card(alvo, interaction.guild_id)
        if card is None:
            texto = (f"{alvo.mention}, você ainda não está registrado.\nUse `/registrar` para se cadastrar."
                     if alvo.id == interaction.user.id else f"{alvo.mention} ainda não está registrado neste servidor.")
            view = criar_aviso(
                "Perfil não encontrado",
                texto,
                discord.Colour.orange(),
            )
            await interaction.followup.send(view=view, allowed_mentions=discord.AllowedMentions.none())
            return
        await interaction.followup.send(file=card)

    @app_commands.command(name="editarperfil", description="Edite a descrição e o background do seu perfil")
    @app_commands.describe(
        descricao=f"Sua nova descrição (até {DESCRICAO_MAX} caracteres)",
        background="Imagem de fundo (precisa do item Background de perfil, da loja)",
    )
    async def editarperfil(
        self,
        interaction: discord.Interaction,
        descricao: app_commands.Range[str, 1, DESCRICAO_MAX] | None = None,
        background: discord.Attachment | None = None,
    ):
        await interaction.response.defer(ephemeral=True)
        if descricao is None and background is None:
            await interaction.followup.send("⚠️ Informe a descrição, o background ou os dois.", ephemeral=True)
            return

        if descricao is not None:
            await asyncio.to_thread(self._salvar_descricao, interaction.user.id, interaction.guild_id, descricao)
        erro = None
        if background is not None:
            erro = await trocar_background(interaction.user.id, interaction.guild_id, background)

        card = await montar_card(interaction.user, interaction.guild_id)
        if card is None:
            view = criar_aviso(
                "Perfil não encontrado",
                "Você ainda não está registrado. Use `/registrar` para se cadastrar.",
                discord.Colour.orange(),
            )
            await interaction.followup.send(view=view, ephemeral=True)
        elif erro and descricao is None:
            await interaction.followup.send(erro, ephemeral=True)
        else:
            texto = f"✅ Descrição atualizada.\n{erro}" if erro else "✅ Perfil atualizado:"
            await interaction.followup.send(texto, file=card, ephemeral=True)

    @staticmethod
    def _salvar_descricao(user_id: int, guild_id: int, descricao: str):
        with closing(sqlite3.connect(DB_PATH)) as conn, conn:
            conn.execute("UPDATE usuarios SET descricao = ? WHERE id = ? AND guild_id = ?",
                         (descricao, user_id, guild_id))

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