"""Carteira, banco, roubo, trabalho, transferência e desafio de digitação."""
import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from tests.base import ANA, BIA, GUILD, Canal, Interacao, Pessoa, TesteBot, banco_travado, erro_http, nada, sql, tentar

import cogs.economy as economy
from cogs.config_cog import modulo_ativo, set_config, set_modulo_ativo
from cogs.economy import EconomyCog
from cogs.loja import LojaCog


class TestQuantidade(TesteBot):
    def test_ler_quantidade(self):
        for texto, esperado in {"10": 10, " 7 ": 7, "tudo": "tudo", "TUDO": "tudo", "0": None,
                                "-5": None, "abc": None, "1.5": None, "": None}.items():
            with self.subTest(texto):
                self.assertEqual(economy._ler_quantidade(texto), esperado)


class TestTransacao(TesteBot):
    def test_erro_no_meio_desfaz_tudo(self):
        self.jogador(flingers=100)
        with self.assertRaises(RuntimeError):
            with economy.transacao() as conn:
                conn.execute("UPDATE usuarios SET flingers = 0")
                raise RuntimeError
        self.assertEqual(self.carteira(), 100)

    async def test_gravacao_tenta_de_novo_com_banco_travado(self):
        vezes = []

        def grava():
            vezes.append(1)
            if len(vezes) < 3:
                banco_travado()
        self.assertTrue(await self.banco.gravar_com_retentativa("teste", grava))
        self.assertEqual(len(vezes), 3)
        self.assertFalse(await self.banco.gravar_com_retentativa("teste", banco_travado))


class TestBancoDoUsuario(TesteBot):
    async def _usar(self, comando, quantidade):
        i = Interacao()
        await getattr(EconomyCog, comando).callback(NS(), i, quantidade)
        return i

    async def test_depositar_e_sacar(self):
        self.jogador(flingers=100, banco=20)
        await self._usar("depositar", "30")
        self.assertEqual(self.saldo(), (70, 50))
        await self._usar("depositar", "tudo")
        self.assertEqual(self.saldo(), (0, 120))
        await self._usar("sacar", "20")
        self.assertEqual(self.saldo(), (20, 100))
        await self._usar("sacar", "tudo")
        self.assertEqual(self.saldo(), (120, 0))

    async def test_nao_passa_do_saldo(self):
        self.jogador(flingers=100, banco=20)
        for comando, valor in (("depositar", "101"), ("sacar", "21"), ("depositar", "-1"), ("sacar", "0")):
            with self.subTest(comando=comando, valor=valor):
                await self._usar(comando, valor)
                self.assertEqual(self.saldo(), (100, 20))

    async def test_carteira_negativa_nao_deposita(self):
        self.jogador(flingers=-50, banco=20)
        await self._usar("depositar", "tudo")
        self.assertEqual(self.saldo(), (-50, 20))


class TestRoubo(TesteBot):
    def _roubar(self, *sorteios):
        fila = list(sorteios)
        self.trocar(economy.random, "randint", lambda a, b: fila.pop(0) if fila else b)
        return economy._executar_roubo(ANA, BIA, "@bia", GUILD)

    def test_sucesso_transfere_sem_criar_dinheiro(self):
        self.jogador(ANA, 10); self.jogador(BIA, 1000, 5000)
        erro, resultado, d = self._roubar(1)
        self.assertEqual((erro, resultado, d["valor"]), (None, "sucesso", 100))   # teto: 10% da carteira
        self.assertEqual((self.saldo(ANA), self.saldo(BIA)), ((110, 0), (900, 5000)))

    def test_vitima_com_pouco_nao_fica_negativa(self):
        self.jogador(ANA); self.jogador(BIA, 30)
        self._roubar(1)
        self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (30, 0))

    def test_falha_paga_multa_e_pode_ficar_devendo(self):
        self.jogador(ANA, 40); self.jogador(BIA, 1000)
        self.assertEqual(self._roubar(economy.ROUBO_CHANCE_SUCESSO + 1)[1], "falha")
        self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (40 - economy.ROUBO_PENALIDADE_FALHA, 1000))

    def test_prisao_tira_dez_por_cento_de_tudo(self):
        self.jogador(ANA, 200, 1000); self.jogador(BIA, 1000)
        self.assertEqual(self._roubar(100)[1], "preso")
        self.assertEqual(self.saldo(ANA), (180, 900))

    def test_nao_rouba_de_carteira_vazia_nem_de_quem_nao_existe(self):
        self.jogador(ANA, 10)
        self.assertIsNotNone(self._roubar(1)[0])
        self.jogador(BIA, 0, 9999)
        self.assertIsNotNone(self._roubar(1)[0])
        self.assertEqual(self.saldo(BIA), (0, 9999))

    def test_roubos_ao_mesmo_tempo_nao_gastam_o_mesmo_dinheiro(self):
        self.jogador(ANA); self.jogador(BIA, 60)
        erros = []

        def sorteio_lento(a, b):
            time.sleep(0.02)   # dá tempo de as transações se cruzarem
            return a

        def roubar():
            try:
                economy._executar_roubo(ANA, BIA, "@", GUILD)
            except Exception as e:
                erros.append(e)
        self.trocar(economy.random, "randint", sorteio_lento)
        ts = [threading.Thread(target=roubar) for _ in range(6)]
        [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(erros, [])
        self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (60, 0))


class TestTrabalhoETransferencia(TesteBot):
    async def test_trabalhar_paga_uma_vez_por_cooldown(self):
        self.jogador(nivel=11)
        cog = NS(ultimo_trabalho={})
        self.trocar(economy.random, "random", lambda: 0.9)   # sem hora extra
        await EconomyCog.trabalhar.callback(cog, Interacao())
        ganho = self.carteira()
        self.assertTrue(7 <= ganho <= 11, ganho)
        await EconomyCog.trabalhar.callback(cog, Interacao())
        self.assertEqual(self.carteira(), ganho)

    async def test_transferir(self):
        a, b = self.jogador(ANA, 100), self.jogador(BIA, 5)

        async def enviar(para, valor):
            await LojaCog.transferir_flingers.callback(NS(), Interacao(a), para, valor)
        await enviar(b, 40)
        self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (60, 45))
        for para, valor in ((b, 61), (b, -10), (b, 0), (a, 10), (Pessoa(99), 10), (Pessoa(9, bot=True), 10)):
            await enviar(para, valor)
        self.assertEqual((self.carteira(ANA), self.carteira(BIA)), (60, 45))


class TestModulos(TesteBot):
    def test_modulo_comeca_ligado_e_e_por_servidor(self):
        self.assertTrue(modulo_ativo(GUILD, "gerador"))
        set_modulo_ativo(GUILD, "gerador", False)
        self.assertFalse(modulo_ativo(GUILD, "gerador"))
        self.assertTrue(modulo_ativo(GUILD + 1, "gerador"))


class TestDesafioDigitacao(TesteBot):
    def setUp(self):
        super().setUp()
        self.trocar(economy, "criar_imagem_texto", lambda t: None)
        self.canal, self.outro = Canal(10), Canal(20)
        set_config(GUILD, "canal_economia", 10); set_config(888, "canal_economia", 20)
        self.cog = EconomyCog.__new__(EconomyCog)
        self.cog.guilds_estado, self.cog._loop_task = {}, None
        self.cog.bot = NS(guilds=[NS(id=GUILD), NS(id=888)], wait_until_ready=nada,
                          get_channel=lambda c: {10: self.canal, 20: self.outro}.get(c))

    def _mensagem(self, texto):
        return NS(author=Pessoa(), guild=NS(id=GUILD), channel=self.canal, content=texto)

    async def test_paga_so_o_primeiro_acerto(self):
        self.jogador()
        await self.cog._postar_desafio(NS(id=GUILD))
        estado = self.cog._estado(GUILD); texto, premio = estado["texto"], estado["reward"]
        await self.cog.on_message(self._mensagem("errado"))
        self.assertEqual(self.carteira(), 0)
        await self.cog.on_message(self._mensagem(texto)); await self.cog.on_message(self._mensagem(texto))
        self.assertEqual(self.carteira(), premio)

    async def test_banco_travado_nao_consome_o_desafio(self):
        await self.cog._postar_desafio(NS(id=GUILD))
        self.trocar(economy.UserManager, "adicionar_flingers", banco_travado)
        await tentar(self.cog.on_message(self._mensagem(self.cog._estado(GUILD)["texto"])))
        self.assertTrue(self.cog._estado(GUILD)["can_win"])

    async def test_canal_com_erro_nao_para_o_gerador_nem_os_outros_servidores(self):
        self.canal.falhar = lambda k: erro_http(50013, 403)
        self.trocar(economy, "GERADOR_INTERVALO_SEGUNDOS", (0, 0))
        tarefa = asyncio.create_task(self.cog.contador_economia_loop())
        await asyncio.sleep(0.1)
        viva = not tarefa.done(); tarefa.cancel()
        self.assertTrue(viva)
        self.assertEqual(len(self.outro.enviadas), 1)
        self.assertFalse(self.cog._estado(GUILD)["can_win"])

    async def test_desafio_expira_e_entra_em_cooldown(self):
        await self.cog._postar_desafio(NS(id=GUILD))
        estado = self.cog._estado(GUILD)
        estado["posted_at"] = datetime.now(timezone.utc) - timedelta(
            seconds=economy.GERADOR_TEMPO_RESPOSTA_SEGUNDOS + 1)
        await EconomyCog.verificar_expiracao_loop.coro(self.cog)
        self.assertFalse(estado["can_win"]); self.assertIsNotNone(estado["cooldown_ate"])
        antes = len(self.canal.enviadas)
        await self.cog._postar_desafio(NS(id=GUILD))
        self.assertEqual(len(self.canal.enviadas), antes)
