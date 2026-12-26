"""Controle de ritmo da API do MAL: limite por minuto, reserva para comandos e bloqueio."""
import asyncio
import glob
import os
import re
from types import SimpleNamespace as NS

from tests.base import RAIZ, TesteBot

import utils.mal_api as api
from utils.erros import ErroServicoExterno


class TestRitmo(TesteBot):
    def setUp(self):
        super().setUp()
        self.agora, self.feitas, self.status = 1000.0, [], lambda n: 200

        async def dormir(s):
            self.agora += s
        self.trocar(api, "asyncio", NS(sleep=dormir))
        self.trocar(api, "time", NS(monotonic=lambda: self.agora))
        self.trocar(api, "ritmo", api.Ritmo())
        teste = self

        class Resposta:
            async def __aenter__(self):
                teste.feitas.append(teste.agora)
                self.status = teste.status(len(teste.feitas))
                return self

            async def __aexit__(self, *_):
                return False

        class Sessao:
            def get(self, url, *, params, timeout, allow_redirects):
                assert allow_redirects is False
                return Resposta()
        self.sessao = Sessao()

    async def pedir(self, comando=False):
        async with api.mal_get(self.sessao, "u", params={}, timeout=None, comando=comando) as r:
            return r.status

    async def test_nunca_passa_do_limite_em_nenhuma_janela(self):
        for _ in range(api.LIMITE * 3):
            await self.pedir()
        for t in self.feitas:
            self.assertLessEqual(sum(t <= x < t + api.JANELA for x in self.feitas), api.LIMITE)

    async def test_comando_tem_reserva_e_nao_espera(self):
        for _ in range(api.LIMITE - api.RESERVA_COMANDOS):
            await self.pedir()
        inicio = self.agora
        for _ in range(api.RESERVA_COMANDOS):
            self.assertEqual(await self.pedir(comando=True), 200)
        with self.assertRaises(ErroServicoExterno):
            await self.pedir(comando=True)
        self.assertEqual(self.agora, inicio)

    async def test_bloqueio_pausa_todos_e_tenta_de_novo(self):
        self.status = lambda n: 307 if n <= 3 else 200
        self.assertEqual(await self.pedir(), 200)
        self.assertEqual(len(self.feitas), 4)
        self.assertGreaterEqual(self.feitas[-1] - self.feitas[0], 3 * api.PAUSA_BLOQUEIO)

    async def test_bloqueio_sem_fim_desiste(self):
        self.status = lambda n: 307
        with self.assertRaises(ErroServicoExterno):
            await self.pedir()
        self.assertEqual(len(self.feitas), api.TENTATIVAS_BLOQUEIO)

    async def test_erro_de_quem_chama_passa_direto(self):
        with self.assertRaises(ValueError):
            async with api.mal_get(self.sessao, "u", params={}, timeout=None):
                raise ValueError

    def test_ninguem_consulta_o_mal_por_fora(self):
        for arq in glob.glob(os.path.join(RAIZ, "cogs", "**", "*.py"), recursive=True):
            fonte = open(arq, encoding="utf-8-sig").read()
            if "MAL_API_BASE}" in fonte:
                for trecho in re.findall(r"session\.get\((.{0,80})", fonte, re.S):
                    self.assertNotIn("MAL_API_BASE", trecho, arq)
                self.assertIn("mal_get(", fonte, arq)
