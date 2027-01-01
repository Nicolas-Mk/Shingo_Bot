import asyncio
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass

import discord
from discord.ext import commands, tasks

from cogs.config_cog import get_config, modulo_ativo
from utils.erros import erros
from utils.niveis import somar_xp

# Chave de configuração usada com /config_canal para definir onde os avisos
# de level up (ganho por XP de call) são enviados. Se não configurado,
# cai no system_channel da guild (comportamento anterior).
CONFIG_CANAL_LEVELUP = "canal_levelup"

SEGUNDOS_POR_BLOCO = 15 * 60   # só conta tempo desmutado
XP_POR_BLOCO       = 3


@dataclass
class Sessao:
    """Tempo de call de uma pessoa. `desde` é None enquanto ela está mutada."""
    nome: str
    discriminator: str
    segundos: float
    desde: float | None

    def total(self, agora: float) -> float:
        return self.segundos + (max(0.0, agora - self.desde) if self.desde is not None else 0.0)

    def marcar(self, mutado: bool, agora: float):
        self.segundos = self.total(agora)
        self.desde = None if mutado else agora


# ── Banco (bloqueante: chamar com asyncio.to_thread) ──────────────

def ler_sessoes() -> dict[tuple[int, int], tuple[str, str, float]]:
    with closing(sqlite3.connect("usuarios.db")) as conn:
        return {(u, g): (nome, disc, seg) for u, g, nome, disc, seg in conn.execute(
            "SELECT usuario_id, guild_id, nome, discriminator, segundos FROM call_sessoes")}


def gravar_sessoes(linhas: list[tuple]):
    with closing(sqlite3.connect("usuarios.db")) as conn, conn:
        conn.executemany("INSERT OR REPLACE INTO call_sessoes VALUES (?, ?, ?, ?, ?)", linhas)


def creditar(key: tuple[int, int], nome: str, discriminator: str, segundos: float) -> list[int]:
    """Encerra a sessão e soma o XP na mesma transação. Retorna os níveis alcançados."""
    with closing(sqlite3.connect("usuarios.db")) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM call_sessoes WHERE usuario_id = ? AND guild_id = ?", key)
        ganho = int(segundos // SEGUNDOS_POR_BLOCO) * XP_POR_BLOCO
        return somar_xp(conn, *key, nome, discriminator, ganho) if ganho else []


def _mutado(voz: discord.VoiceState) -> bool:
    return bool(voz.self_mute or voz.mute)


class VoiceXPCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.sessoes: dict[tuple[int, int], Sessao] = {}
        # Um evento por vez, na ordem de chegada. Sem isso, a gravação periódica poderia
        # recriar uma sessão que acabou de ser paga.
        self._lock = asyncio.Lock()

    async def cog_load(self):
        self.salvar_loop.start()

    async def cog_unload(self):
        self.salvar_loop.cancel()

    def _canal_levelup(self, guild: discord.Guild) -> discord.TextChannel | None:
        """Resolve o canal de aviso de level up: configurado > system_channel > None."""
        canal_id = get_config(guild.id, CONFIG_CANAL_LEVELUP)
        if canal_id:
            canal = guild.get_channel(canal_id)
            if isinstance(canal, discord.TextChannel):
                return canal
            print(f"[VoiceXP] ⚠️  Canal {canal_id} configurado em '{CONFIG_CANAL_LEVELUP}' não encontrado na guild {guild.name}; usando system_channel.")
        return guild.system_channel

    async def _avisar_levelup(self, member: discord.Member, niveis: list[int]):
        try:
            if not modulo_ativo(member.guild.id, "levelup"):
                return
            canal = self._canal_levelup(member.guild)
            if canal is None:
                return
            ping_ativo = modulo_ativo(member.guild.id, "levelup_ping")
            referencia = member.mention if ping_ativo else f"**{member.display_name}**"
            for nivel in niveis:
                await canal.send(
                    f"🎉 Parabéns, {referencia}, você subiu para o nível {nivel} de fracasso! 💀"
                )
        except Exception as e:
            erros.registrar(e, "Erro ao avisar level up de call (o XP já foi salvo)",
                            guild=member.guild, usuario=member)

    # ── Sessões ───────────────────────────────

    async def _iniciar(self, member: discord.Member, mutado: bool, agora: float):
        """Começa a contar, retomando o tempo salvo se o bot reiniciou durante a call."""
        key = (member.id, member.guild.id)
        salva = (await asyncio.to_thread(ler_sessoes)).get(key)
        self.sessoes[key] = Sessao(member.name, member.discriminator,
                                   salva[2] if salva else 0.0, None if mutado else agora)

    @tasks.loop(minutes=1)
    @erros.loop_resistente
    async def salvar_loop(self):
        async with self._lock:
            agora = time.time()
            linhas = [(*key, s.nome, s.discriminator, s.total(agora)) for key, s in self.sessoes.items()]
            if linhas:
                await asyncio.to_thread(gravar_sessoes, linhas)

    @commands.Cog.listener()
    async def on_ready(self):
        """
        Ao ligar (ou reconectar), acerta as sessões com quem está em call agora: retoma quem
        continua lá e credita o tempo salvo de quem saiu enquanto o bot não via.
        """
        subiram = []
        async with self._lock:
            agora = time.time()
            presentes = {
                (m.id, guild.id): m
                for guild in self.bot.guilds
                for canal in (*guild.voice_channels, *guild.stage_channels)
                for m in canal.members if not m.bot and m.voice
            }
            for key in [k for k in self.sessoes if k not in presentes]:
                del self.sessoes[key]
            for key, member in presentes.items():
                if key in self.sessoes:
                    self.sessoes[key].marcar(_mutado(member.voice), agora)
                else:
                    await self._iniciar(member, _mutado(member.voice), agora)

            for key, (nome, disc, segundos) in (await asyncio.to_thread(ler_sessoes)).items():
                if key in presentes:
                    continue
                try:
                    niveis = await asyncio.to_thread(creditar, key, nome, disc, segundos)
                except sqlite3.Error as e:   # a linha continua salva para a próxima vez
                    erros.registrar(e, "Erro ao creditar o tempo de call salvo")
                    continue
                guild = self.bot.get_guild(key[1])
                member = guild and guild.get_member(key[0])
                if niveis and member:
                    subiram.append((member, niveis))

        for member, niveis in subiram:
            await self._avisar_levelup(member, niveis)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        if member.bot:
            return

        key   = (member.id, member.guild.id)
        agora = time.time()
        niveis: list[int] = []

        async with self._lock:
            sessao = self.sessoes.get(key)
            if after.channel is None:
                if sessao:
                    del self.sessoes[key]
                    niveis = await asyncio.to_thread(
                        creditar, key, sessao.nome, sessao.discriminator, sessao.total(agora))
            elif sessao:
                sessao.marcar(_mutado(after), agora)
            else:
                await self._iniciar(member, _mutado(after), agora)

        # Avisa só depois de gravar: canal sem permissão não pode custar o XP
        if niveis:
            await self._avisar_levelup(member, niveis)


async def setup(bot):
    await bot.add_cog(VoiceXPCog(bot))
