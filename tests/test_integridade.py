"""O projeto carrega inteiro? Pega erros que só apareceriam ao ligar o bot ou usar um comando."""
import ast
import builtins
import collections
import glob
import os
import re
import sqlite3
import subprocess
import symtable
import sys
import unittest

from tests.base import RAIZ, TesteBot, sql

PASTAS = ("cogs", "database", "migrations", "utils", "views")


def arquivos():
    yield os.path.join(RAIZ, "main.py")
    for pasta in PASTAS:
        yield from glob.glob(os.path.join(RAIZ, pasta, "**", "*.py"), recursive=True)


class TestCodigo(unittest.TestCase):
    def test_nenhuma_funcao_definida_duas_vezes(self):
        """Duas funções com o mesmo nome: a segunda substitui a primeira sem nenhum aviso."""
        repetidas = []
        for arq in arquivos():
            for no in ast.walk(ast.parse(open(arq, encoding="utf-8-sig").read())):
                if isinstance(no, (ast.Module, ast.ClassDef)):
                    nomes = collections.Counter(
                        n.name for n in no.body
                        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)))
                    repetidas += [f"{os.path.relpath(arq, RAIZ)}: {n}" for n, q in nomes.items() if q > 1]
        self.assertEqual(repetidas, [])

    def test_nenhum_nome_indefinido(self):
        """Nome usado sem import nem definição (NameError na hora de usar o comando)."""
        faltando = []
        embutidos = set(dir(builtins)) | {"__file__", "__name__", "__doc__"}
        for arq in arquivos():
            tabela = symtable.symtable(open(arq, encoding="utf-8-sig").read(), arq, "exec")
            globais = embutidos | {s.get_name() for s in tabela.get_symbols()
                                   if s.is_assigned() or s.is_imported() or s.is_namespace()}

            def visitar(t):
                for s in t.get_symbols():
                    if s.is_global() and s.is_referenced() and s.get_name() not in globais:
                        faltando.append(f"{os.path.relpath(arq, RAIZ)}: {s.get_name()} em {t.get_name()}")
                for filho in t.get_children():
                    visitar(filho)
            visitar(tabela)
        self.assertEqual(faltando, [])


CARREGAR = r'''
import asyncio, os, runpy, sys
sys.path.insert(0, sys.argv[1])
os.environ["DISCORD_TOKEN"] = "teste"
from discord import app_commands
from discord.ext import commands, tasks
tasks.Loop.start = lambda self, *a, **k: asyncio.create_task(asyncio.sleep(0))
async def sync(self, **k): return self.get_commands()
app_commands.CommandTree.sync = sync
def run(self, token, **k):
    async def ligar():
        await self.setup_hook()
        nomes = [c.qualified_name for c in self.tree.walk_commands()]
        [c.to_dict(self.tree) for c in self.tree.get_commands()]
        from cogs import help_cog
        na_ajuda = {c for d in help_cog.HELP_CATEGORIAS.values() for c in d["comandos"]}
        print("AJUDA", sorted((set(nomes) - {"ajuda"}) ^ na_ajuda),
              max(len(help_cog._texto_categoria(self, k)) for k in ("geral", *help_cog.HELP_CATEGORIAS)))
        print("COGS", len(self.cogs), "COMANDOS", len(nomes))
        for nome in list(self.cogs):
            await self.remove_cog(nome)
    asyncio.run(ligar())
commands.Bot.run = run
runpy.run_path(os.path.join(sys.argv[1], "main.py"), run_name="__main__")
'''


class TestLigarBot(TesteBot):
    def test_main_carrega_todos_os_cogs(self):
        """Roda o main.py de verdade (sem conectar) em outro processo, com o banco do teste."""
        r = subprocess.run([sys.executable, "-c", CARREGAR, RAIZ], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=90,
                           env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"})
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        achado = re.search(r"COGS (\d+) COMANDOS (\d+)", r.stdout)
        self.assertIsNotNone(achado, r.stdout[-2000:])
        cadastrados = len(re.findall(r"^\s+await self\.add_cog\(",
                                     open(os.path.join(RAIZ, "main.py"), encoding="utf-8").read(), re.M))
        self.assertEqual(int(achado[1]), cadastrados)
        self.assertLessEqual(int(achado[2]), 100, "o Discord aceita no máximo 100 comandos globais")
        ajuda = re.search(r"AJUDA (\[.*\]) (\d+)", r.stdout)
        self.assertEqual(ajuda[1], "[]", "comandos fora do /ajuda, ou no /ajuda sem existir")
        self.assertLessEqual(int(ajuda[2]), 4000, "categoria do /ajuda passou do limite de texto do Discord")


class TestMigrations(TesteBot):
    def test_versoes_unicas_e_em_sequencia(self):
        from migrations.runner import _carregar_migrations
        versoes = [int(v) for v, _, _ in _carregar_migrations()]
        self.assertEqual(versoes, list(range(1, len(versoes) + 1)))

    def test_rodar_de_novo_nao_muda_nada(self):
        from migrations.runner import rodar_migrations
        self.jogador(flingers=50)
        antes = sql("SELECT * FROM schema_migrations")
        rodar_migrations()
        self.assertEqual(sql("SELECT * FROM schema_migrations"), antes)
        self.assertEqual(self.carteira(), 50)

    def test_migration_com_erro_nao_e_marcada_como_aplicada(self):
        import migrations.runner as runner
        with open("V999__quebra.py", "w", encoding="utf-8") as f:
            f.write("def upgrade(conn):\n    raise ValueError('quebrou')\n")
        self.trocar(runner, "_carregar_migrations", lambda: [("999", "quebra", "V999__quebra.py")])
        with self.assertRaises(RuntimeError):
            runner.rodar_migrations()
        self.assertEqual(sql("SELECT 1 FROM schema_migrations WHERE version = '999'"), [])

    def test_mesmo_usuario_pode_estar_em_dois_servidores(self):
        self.jogador()
        sql("INSERT INTO usuarios (id, guild_id, nome, discriminator, data_registro) VALUES (1, 5, 'a', '0', 'd')")
        with self.assertRaises(sqlite3.IntegrityError):
            self.jogador()
