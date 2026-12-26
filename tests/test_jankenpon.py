"""Pedra, papel e tesoura: aposta, prêmio único, empate, timeout e devolução."""
import asyncio

from tests.base import ANA, BIA, GUILD, Interacao, Pessoa, TesteBot, banco_travado, sql, tentar

import cogs.games as games
import views.jankenpon_view as jkp


class TestJankenpon(TesteBot):
    async def partida(self, valor=50, ana=(100, 0), bia=(30, 100)):
        self.ana, self.bia = self.jogador(ANA, *ana), self.jogador(BIA, *bia)
        self.cog = games.GamesCog(None)
        self.cog.ocupados |= {(GUILD, ANA), (GUILD, BIA)}
        desafio = jkp.DesafioView(self.cog, self.ana, self.bia, valor, GUILD)
        self.aceite = Interacao(self.bia)
        await tentar(desafio.aceitar.callback(self.aceite))
        return self.cog.partidas.get((GUILD, ANA))

    async def jogar(self, ana, bia, **k):
        await asyncio.gather(tentar(self.cog._escolher(Interacao(self.ana), ana)),
                             tentar(self.cog._escolher(Interacao(self.bia, **k), bia)))

    async def test_aposta_sai_da_carteira_e_depois_do_banco_do_desafiado(self):
        self.assertIsNotNone(await self.partida())
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((50, 0), (0, 80)))

    async def test_desafiante_sem_carteira_nao_debita_ninguem(self):
        self.assertIsNone(await self.partida(ana=(10, 9999)))
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((10, 9999), (30, 100)))
        self.assertFalse(self.cog.ocupados)

    async def test_desafiado_sem_saldo_devolve_ao_desafiante(self):
        self.assertIsNone(await self.partida(bia=(10, 10)))
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((100, 0), (10, 10)))

    async def test_quem_vence_quem(self):
        for ana, bia, vence in (("pedra", "tesoura", ANA), ("papel", "pedra", ANA), ("tesoura", "papel", ANA),
                                ("tesoura", "pedra", BIA)):
            with self.subTest(f"{ana} x {bia}"):
                sql("DELETE FROM usuarios"); await self.partida(ana=(50, 0), bia=(50, 0))
                await self.jogar(ana, bia)
                self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (100, 0) if vence == ANA else (0, 100))
                self.assertFalse(self.cog.ocupados)

    async def test_jogadas_simultaneas_pagam_uma_vez(self):
        await self.partida()
        await self.jogar("pedra", "tesoura")
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((150, 0), (0, 80)))

    async def test_empate_avanca_uma_rodada(self):
        p = await self.partida()
        await self.jogar("pedra", "pedra")
        self.assertEqual((p.rodada, len(p.empates), p.finalizada), (2, 1, False))
        await self.jogar("papel", "pedra")
        self.assertEqual(self.carteira(ANA), 150)

    async def test_nao_troca_a_escolha(self):
        p = await self.partida()
        await self.cog._escolher(Interacao(self.ana), "pedra"); await self.cog._escolher(Interacao(self.ana), "papel")
        self.assertEqual(p.escolhas[ANA], "pedra")

    async def test_resposta_que_falha_nao_trava_a_partida(self):
        await self.partida()
        await self.jogar("pedra", "tesoura", falhar=["send"])
        self.assertEqual(self.carteira(ANA), 150); self.assertFalse(self.cog.ocupados)

    async def test_timeout_devolve_carteira_e_banco(self):
        p = await self.partida()
        self.trocar(games, "TEMPO_RODADA", 0)
        await self.cog._timeout_partida(p)
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((100, 0), (30, 100)))
        self.assertFalse(self.cog.ocupados)

    async def test_descarregar_o_cog_devolve_as_apostas(self):
        await self.partida(); await self.cog.cog_unload()
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((100, 0), (30, 100)))

    async def test_banco_travado_no_premio(self):
        await self.partida()
        real, vezes = games.adicionar_flingers, []

        def trava_uma_vez(*a):
            vezes.append(1)
            banco_travado() if len(vezes) == 1 else real(*a)
        self.trocar(games, "adicionar_flingers", trava_uma_vez)
        await self.jogar("pedra", "tesoura")
        self.assertEqual(self.carteira(ANA), 150); self.assertFalse(self.cog.ocupados)

    async def test_banco_travado_no_aceite_solta_os_jogadores(self):
        self.trocar(jkp, "debitar_dupla", banco_travado)
        await self.partida()
        self.assertFalse(self.cog.ocupados)

    async def test_so_o_desafiado_aceita(self):
        ana, bia = self.jogador(ANA, 100), self.jogador(BIA, 100)
        desafio = jkp.DesafioView(games.GamesCog(None), ana, bia, 50, GUILD)
        await desafio.aceitar.callback(Interacao(Pessoa(3)))
        self.assertFalse(desafio.resolvido); self.assertEqual(self.carteira(ANA), 100)
