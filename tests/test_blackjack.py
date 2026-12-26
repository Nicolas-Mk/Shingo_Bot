"""Blackjack: pontuação, prêmios e pagamento único."""
import asyncio

from tests.base import Interacao, Pessoa, TesteBot, banco_travado, sql, tentar

import views.blackjack_view as bj
from cogs.games import GamesCog


class TestBlackjack(TesteBot):
    def mesa(self, jogador, dealer, baralho=("2♣",) * 20, aposta=10):
        view = bj.BlackjackView(Interacao(), aposta, 777)
        view.player_hand, view.dealer_hand, view.baralho = list(jogador), list(dealer), list(baralho)
        return view

    def test_pontuacao(self):
        view = self.mesa([], [])
        for mao, pontos in ((["A♠", "K♠"], 21), (["A♠", "A♥"], 12), (["A♠", "A♥", "9♣"], 21),
                            (["10♠", "Q♥", "5♣"], 25), (["A♠", "K♥", "5♣"], 16)):
            with self.subTest(mao):
                self.assertEqual(view.calcular_pontuacao(mao), pontos)
        self.assertTrue(bj.is_blackjack_natural(["A♠", "10♥"]))
        self.assertFalse(bj.is_blackjack_natural(["7♠", "7♥", "7♣"]))

    async def test_premio_de_cada_resultado(self):
        casos = {
            "vitória":        (["10♠", "9♠"], ["10♥", "8♥"], 20),
            "empate":         (["10♠", "8♠"], ["10♥", "8♥"], 10),
            "derrota":        (["10♠", "7♠"], ["10♥", "8♥"], 0),
            "dealer estoura": (["10♠", "2♠"], ["10♥", "6♥"], 20),
        }
        for nome, (jogador, dealer, premio) in casos.items():
            with self.subTest(nome):
                sql("DELETE FROM usuarios"); self.jogador()
                view = self.mesa(jogador, dealer, ["10♣"] * 5)
                await view.stand.callback(Interacao())
                self.assertEqual(self.carteira(), premio)

    async def test_estourar_encerra_sem_premio(self):
        self.jogador()
        view = self.mesa(["10♠", "9♠"], ["10♥", "8♥"], ["10♣"])
        await view.hit.callback(Interacao())
        self.assertTrue(view.finished); self.assertEqual(self.carteira(), 0)

    async def test_cliques_simultaneos_pagam_uma_vez(self):
        self.jogador()
        view = self.mesa(["10♠", "9♠"], ["10♥", "8♥"])
        await asyncio.gather(*[view.stand.callback(Interacao()) for _ in range(4)])
        self.assertEqual(self.carteira(), 20)

    async def test_hit_e_stand_juntos_pagam_uma_vez(self):
        self.jogador()
        view = self.mesa(["10♠", "9♠"], ["10♥", "8♥"])
        await asyncio.gather(view.hit.callback(Interacao()), view.stand.callback(Interacao()))
        self.assertEqual(self.carteira(), 20)

    async def test_mensagem_que_nao_edita_nao_deixa_pagar_de_novo(self):
        self.jogador()
        view = self.mesa(["10♠", "9♠"], ["10♥", "8♥"])
        await tentar(view.stand.callback(Interacao(falhar=["mensagem"])))
        await tentar(view.stand.callback(Interacao()))
        self.assertEqual(self.carteira(), 20)

    async def test_outra_pessoa_nao_joga(self):
        view = self.mesa(["10♠", "9♠"], ["10♥", "8♥"])
        await view.stand.callback(Interacao(Pessoa(2)))
        self.assertFalse(view.finished)

    async def test_premio_nao_gravado_avisa_o_jogador(self):
        self.trocar(bj, "adicionar_flingers", banco_travado)
        i = Interacao()
        await self.mesa(["10♠", "9♠"], ["10♥", "8♥"]).stand.callback(i)
        self.assertIn("Avise um admin", i.texto)


class TestComandoBlackjack(TesteBot):
    async def jogar(self, *interacoes, valor=50, maos=(["9♠", "8♠"], ["9♥", "8♥"])):
        entregues = iter(maos * len(interacoes))
        self.trocar(bj.BlackjackView, "draw_hand", lambda s: list(next(entregues)))
        cog = GamesCog(None)
        await asyncio.gather(*[tentar(GamesCog.blackjack.callback(cog, i, valor)) for i in interacoes])
        return cog

    async def test_debita_a_aposta(self):
        self.jogador(flingers=100)
        await self.jogar(Interacao())
        self.assertEqual(self.carteira(), 50)

    async def test_sem_saldo_ou_aposta_invalida(self):
        self.jogador(flingers=10)
        for valor in (50, 0, -5):
            cog = await self.jogar(Interacao(), valor=valor)
            self.assertEqual(self.carteira(), 10); self.assertFalse(cog.ultimo_blackjack)

    async def test_interacao_expirada_nao_perde_a_aposta(self):
        self.jogador(flingers=100)
        cog = await self.jogar(Interacao(falhar=["defer"]))
        self.assertEqual(self.carteira(), 100); self.assertFalse(cog.ultimo_blackjack)

    async def test_dois_comandos_juntos_abrem_uma_partida(self):
        self.jogador(flingers=100)
        await self.jogar(Interacao(), Interacao())
        self.assertEqual(self.carteira(), 50)

    async def test_natural(self):
        natural, comum = ["A♠", "K♠"], ["9♥", "8♥"]
        for nome, maos, falhar, final in (
            ("jogador ganha 2,5x", (natural, comum), (), 175), ("empate devolve", (natural, natural), (), 100),
            ("dealer ganha", (comum, natural), (), 50), ("envio falho só devolve", (natural, comum), ["followup"], 100),
        ):
            with self.subTest(nome):
                sql("DELETE FROM usuarios"); self.jogador(flingers=100)
                i = Interacao(falhar=falhar)
                if falhar:   # o natural é enviado sem view: faz qualquer followup falhar
                    async def quebra(*a, **k):
                        raise RuntimeError
                    i.followup.send = quebra
                await self.jogar(i, maos=maos)
                self.assertEqual(self.carteira(), final)
