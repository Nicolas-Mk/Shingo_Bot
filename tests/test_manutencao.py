"""Backup diário e limpeza das mensagens antigas."""
import sqlite3
from contextlib import closing
from pathlib import Path

from tests.base import GUILD, TesteBot, novo_cog, sql

import cogs.manutencao as man
from cogs.manutencao import ManutencaoCog


class TestManutencao(TesteBot):
    def setUp(self):
        super().setUp()
        self.pasta = Path("backup").absolute()
        self.trocar(man, "PASTA_BACKUP", self.pasta)
        self.trocar(man, "MENSAGENS_POR_SERVIDOR", 3)
        self.trocar(man, "LOTE_LIMPEZA", 2)
        self.trocar(man, "PAUSA_LIMPEZA", 0)
        self.cog = novo_cog(ManutencaoCog, _limpeza_em=None)

    def mensagens(self, guild, n):
        for i in range(n):
            sql("INSERT INTO mensagens (usuario_id, mensagem, guild_id) VALUES (1, ?, ?)", f"m{i}", guild)

    def restam(self, guild):
        return [r[0] for r in sql("SELECT mensagem FROM mensagens WHERE guild_id = ? ORDER BY id", guild)]

    async def ciclo(self):
        await ManutencaoCog.manutencao_loop.coro(self.cog)

    async def test_copia_tudo_antes_de_apagar_as_antigas_de_cada_servidor(self):
        for guild, n in ((GUILD, 10), (888, 4), (999, 2)):
            self.mensagens(guild, n)
        await self.ciclo()
        self.assertEqual((self.restam(GUILD), self.restam(888), self.restam(999)),
                         (["m7", "m8", "m9"], ["m1", "m2", "m3"], ["m0", "m1"]))
        with closing(sqlite3.connect(man.copia_do_dia())) as copia:
            self.assertEqual(copia.execute("SELECT COUNT(*) FROM mensagens").fetchone()[0], 16)

    async def test_uma_vez_por_dia(self):
        await self.ciclo(); antes = man.copia_do_dia().stat().st_mtime_ns
        self.mensagens(GUILD, 5); await self.ciclo()
        self.assertEqual((man.copia_do_dia().stat().st_mtime_ns, len(self.restam(GUILD))), (antes, 5))

    async def test_backup_com_erro_nao_apaga_nada_e_tenta_de_novo(self):
        self.mensagens(GUILD, 5)
        self.pasta.write_text("um arquivo no lugar da pasta")
        await self.ciclo(); self.assertEqual(len(self.restam(GUILD)), 5)
        self.pasta.unlink()
        await self.ciclo(); self.assertEqual(len(self.restam(GUILD)), 3)

    def test_guarda_as_ultimas_copias_e_nao_mexe_em_outros_arquivos(self):
        self.pasta.mkdir()
        for nome in [f"shingo_2020-01-0{d}.db" for d in range(1, 10)] + ["foto.png", "shingo_antigo.db"]:
            (self.pasta / nome).touch()
        man.fazer_backup()
        nomes = {p.name for p in self.pasta.iterdir()}
        self.assertEqual(nomes, {f"shingo_2020-01-0{d}.db" for d in range(4, 10)}
                         | {man.copia_do_dia().name, "foto.png", "shingo_antigo.db"})
