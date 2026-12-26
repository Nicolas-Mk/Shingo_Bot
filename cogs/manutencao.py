"""
Manutenção diária do banco: cópia de segurança e limpeza de mensagens antigas.

O loop acorda de hora em hora e só trabalha se ainda não existe a cópia do dia. Assim o backup
sai mesmo que o bot tenha ficado desligado em algum horário, e uma falha é tentada de novo.
"""
import asyncio
import os
import sqlite3
import time
from contextlib import closing
from datetime import date
from pathlib import Path

from discord.ext import commands, tasks

from cogs.markov_cog import HISTORICO_LIMITE
from utils.erros import erros

PASTA_BACKUP     = Path.home() / "Documents" / "backup"
COPIAS_GUARDADAS = 7
PREFIXO          = "shingo_"          # só arquivos com este nome são apagados na rotação

# O Markov só lê as últimas HISTORICO_LIMITE mensagens de cada servidor; o resto não tem uso.
MENSAGENS_POR_SERVIDOR = HISTORICO_LIMITE
LOTE_LIMPEZA           = 5000         # apaga aos poucos, para não travar as gravações do bot
PAUSA_LIMPEZA          = 0.05


def copia_do_dia() -> Path:
    return PASTA_BACKUP / f"{PREFIXO}{date.today().isoformat()}.db"


def fazer_backup() -> Path:
    """
    Copia o banco inteiro (inclusive o que ainda está no -wal) com o bot funcionando.
    O arquivo só recebe o nome final depois de conferido.
    """
    destino = copia_do_dia()
    PASTA_BACKUP.mkdir(parents=True, exist_ok=True)
    parcial = destino.with_suffix(".parcial")
    parcial.unlink(missing_ok=True)

    with closing(sqlite3.connect("file:usuarios.db?mode=ro", uri=True)) as conn:
        conn.execute("VACUUM INTO ?", (str(parcial),))
    with closing(sqlite3.connect(parcial)) as conn:
        resultado = conn.execute("PRAGMA quick_check").fetchone()[0]
    if resultado != "ok":
        raise sqlite3.DatabaseError(f"Cópia de segurança com defeito: {resultado}")
    os.replace(parcial, destino)

    for antiga in sorted(PASTA_BACKUP.glob(f"{PREFIXO}????-??-??.db"))[:-COPIAS_GUARDADAS]:
        antiga.unlink()
    return destino


def limpar_mensagens() -> int:
    """Deixa só as MENSAGENS_POR_SERVIDOR mais recentes de cada servidor. Retorna quantas apagou."""
    apagadas = 0
    with closing(sqlite3.connect("usuarios.db")) as conn:
        servidores = [r[0] for r in conn.execute(
            "SELECT DISTINCT guild_id FROM mensagens WHERE guild_id IS NOT NULL"
        )]
        for guild_id in servidores:
            corte = conn.execute(
                "SELECT id FROM mensagens WHERE guild_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?",
                (guild_id, MENSAGENS_POR_SERVIDOR),
            ).fetchone()
            while corte:
                with conn:
                    n = conn.execute(
                        "DELETE FROM mensagens WHERE id IN "
                        "(SELECT id FROM mensagens WHERE guild_id = ? AND id <= ? LIMIT ?)",
                        (guild_id, corte[0], LOTE_LIMPEZA),
                    ).rowcount
                apagadas += n
                if n < LOTE_LIMPEZA:
                    break
                time.sleep(PAUSA_LIMPEZA)
    return apagadas


class ManutencaoCog(commands.Cog):

    def __init__(self, bot: commands.Bot):
        self.bot = bot
        self._limpeza_em: date | None = None

    async def cog_load(self):
        self.manutencao_loop.start()

    async def cog_unload(self):
        self.manutencao_loop.cancel()

    @tasks.loop(hours=1)
    @erros.loop_resistente
    async def manutencao_loop(self):
        if not copia_do_dia().exists():
            destino = await asyncio.to_thread(fazer_backup)
            print(f"[Manutenção] Backup salvo em {destino}")
        # Só chega aqui com a cópia do dia pronta: se o backup falhar, nada é apagado.
        if self._limpeza_em != date.today():
            apagadas = await asyncio.to_thread(limpar_mensagens)
            self._limpeza_em = date.today()
            print(f"[Manutenção] {apagadas} mensagens antigas apagadas.")

    @manutencao_loop.before_loop
    async def antes_do_loop(self):
        await self.bot.wait_until_ready()
