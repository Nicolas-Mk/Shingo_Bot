"""O tratador de erros: classifica, mostra onde foi, esconde segredos e não deixa loop morrer."""
import asyncio
import contextlib
import io
import sqlite3

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

from tests.base import TesteBot, banco_travado, erro_http

import utils.erros as E


class TestErros(TesteBot):
    def setUp(self):
        super().setUp(); self.t = E.TratadorErros()

    def registrar(self, func, acao="ação", **contexto):
        saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            try:
                func()
            except Exception as e:
                self.t.registrar(e, acao, **contexto)
        return saida.getvalue()

    def test_categorias(self):
        K = E.Categoria
        for erro, categoria in ((sqlite3.OperationalError(), K.BANCO), (erro_http(10062, 404), K.INTERACAO),
                                (erro_http(0, 403), K.PERMISSAO), (erro_http(0, 400), K.DISCORD),
                                (aiohttp.ClientError(), K.REDE), (asyncio.TimeoutError(), K.REDE),
                                (E.ErroServicoExterno("x"), K.REDE), (FileNotFoundError(), K.ARQUIVO),
                                (KeyError(), K.CODIGO), (app_commands.MissingPermissions(["a"]), K.USO)):
            with self.subTest(repr(erro)):
                self.assertIs(E.classificar(erro), categoria)
                self.assertTrue(E.TratadorErros.mensagem_usuario(erro))

    def test_mostra_onde_e_como(self):
        saida = self.registrar(banco_travado, "comprando", guild="Servidor")
        for trecho in ("[BANCO]", "database is locked", "base.py", "banco_travado()", "comprando", "guild=Servidor"):
            self.assertIn(trecho, saida)

    def test_repetido_sai_em_uma_linha(self):
        for n in range(3):
            saida = self.registrar(banco_travado, guild=n)
        self.assertEqual(len(saida.strip().splitlines()), 1); self.assertIn("guild=2", saida)

    def test_mesmo_erro_nao_e_registrado_duas_vezes(self):
        erro = ValueError("x"); saida = io.StringIO()
        with contextlib.redirect_stdout(saida):
            self.t.registrar(erro, "a"); self.t.registrar(erro, "b")
        self.assertEqual(saida.getvalue().count("ValueError"), 1)

    def test_segredos_nao_aparecem(self):
        texto = E.ocultar_segredos("GET https://a.b/w?q=x&appid=abc123 https://discord.com/api/webhooks/1/tokensecreto")
        self.assertNotIn("abc123", texto); self.assertNotIn("tokensecreto", texto); self.assertIn("q=x", texto)

    async def test_loop_resistente_continua(self):
        vezes = []

        @tasks.loop(seconds=0.01)
        @self.t.loop_resistente
        async def ciclo():
            vezes.append(1); banco_travado()
        ciclo.start(); await asyncio.sleep(0.1); vivo = ciclo.is_running(); ciclo.cancel()
        self.assertTrue(vivo); self.assertGreater(len(vezes), 2)

    async def test_task_vigiada_registra_o_erro(self):
        saida = io.StringIO()

        async def quebra():
            raise TypeError("solta")
        with contextlib.redirect_stdout(saida):
            self.t.vigiar(asyncio.create_task(quebra()), "tarefa x"); await asyncio.sleep(0.01)
        self.assertIn("tarefa x", saida.getvalue())


class TestLoopsProtegidos(TesteBot):
    def test_todo_loop_sobrevive_a_erro_de_banco(self):
        """Loop novo precisa de @erros.loop_resistente ou de um .error próprio (que o reinicie)."""
        import ast, glob, os
        from tests.base import RAIZ
        # tratam os próprios erros dentro do corpo
        conhecidos = {"pedidos_guilda"}
        sem = []
        for arq in glob.glob(os.path.join(RAIZ, "cogs", "*.py")):
            arv = ast.parse(open(arq, encoding="utf-8-sig").read())
            funcoes = [n for n in ast.walk(arv) if isinstance(n, ast.AsyncFunctionDef)]
            decos = {f.name: [ast.unparse(d) for d in f.decorator_list] for f in funcoes}
            com_handler = {d[:-6] for ds in decos.values() for d in ds if d.endswith(".error")}
            for nome, ds in decos.items():
                if any(d.startswith("tasks.loop") for d in ds) and "erros.loop_resistente" not in ds \
                        and nome not in com_handler | conhecidos:
                    sem.append(f"{os.path.basename(arq)}: {nome}")
        self.assertEqual(sem, [])
