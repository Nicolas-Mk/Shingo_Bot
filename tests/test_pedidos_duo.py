"""Pedidos da guilda (anime e mangá), duo e indicação da roleta."""
import threading
from types import SimpleNamespace as NS

from tests.base import ANA, BIA, CAIO, GUILD, Canal, Interacao, Pessoa, TesteBot, banco_travado, iso, nada, novo_cog, sql, tentar
from tests.midia import TIPOS, classe_com, modulo, na_lista, titulo, util

import cogs.utils.duo_utils as duo


class TestPedidos(TesteBot):
    def registrar(self, m, tipo, msg, mal_id=1):
        return m._registrar_pedido(GUILD, 10, msg, titulo(mal_id, tipo), 10, 100, 20)

    def test_so_um_pedido_aberto_e_so_uma_pessoa_aceita(self):
        self.jogador(ANA); self.jogador(BIA)
        for tipo in TIPOS:
            with self.subTest(tipo):
                m = modulo(tipo, "pedido")
                self.registrar(m, tipo, 1); self.assertEqual(self.registrar(m, tipo, 2, 5), [(10, 1)])
                self.assertEqual(m._aceitar_pedido_db(1, ANA, GUILD, "a")[0], "indisponivel")
                r = []
                ts = [threading.Thread(target=lambda u=u: r.append(m._aceitar_pedido_db(2, u, GUILD, "x")[0]))
                      for u in (ANA, BIA)]
                [t.start() for t in ts]; [t.join() for t in ts]
                self.assertEqual(sorted(r), ["indisponivel", "ok"])
                self.assertEqual(sql(f"SELECT origem, status FROM {tipo}_quests"), [("guilda", "aceita")])

    def _cog(self, tipo):
        m = modulo(tipo, "pedido"); canal = Canal()

        async def sortear(*_, **__):
            return titulo(7, tipo)

        async def achar(_):
            return canal
        self.trocar(m, "obter_modificadores", lambda g: None)
        cog = novo_cog(classe_com(m, "_publicar_pedido"), _cache_pedidos={}, _segurar_ate={}, bot=None,
                       util=util(sortear=sortear, canal=achar), _marcar_pedido_expirado=nada)
        return m, cog, canal

    async def test_publica_registra_e_agenda(self):
        for tipo in TIPOS:
            with self.subTest(tipo):
                m, cog, canal = self._cog(tipo)
                self.assertTrue(await cog._publicar_pedido(GUILD, 10))
                self.assertEqual((len(canal.enviadas), m._pedido_aberto(1)), (1, 7))
                self.assertGreater(sql(f"SELECT proximo_em FROM {tipo}_pedido_agenda")[0][0], iso(hours=1))

    async def test_sem_registro_apaga_a_mensagem(self):
        for tipo in TIPOS:
            with self.subTest(tipo):
                m, cog, canal = self._cog(tipo); self.trocar(m, "_registrar_pedido", banco_travado)
                self.assertFalse(await cog._publicar_pedido(GUILD, 10))
                self.assertEqual(canal.apagadas, [1])

    async def test_agenda_nao_gravada_nao_publica_de_novo(self):
        for tipo in TIPOS:
            with self.subTest(tipo):
                m, cog, canal = self._cog(tipo); self.trocar(m, "_reagendar_pedido", banco_travado)
                self.trocar(m, "_guildas_com_pedido_devido", lambda: [(GUILD, 10)])
                for _ in range(3):
                    await type(cog).pedidos_guilda.coro(cog)
                self.assertEqual(len(canal.enviadas), 1)


class TestDuo(TesteBot):
    def oferta(self):
        return modulo("anime", "quest")._criar_quest(ANA, GUILD, "a", titulo(1), 10, 100, 20)

    def test_duo_cria_as_duas_quests_sem_cooldown_para_o_convidado(self):
        q = modulo("anime", "quest"); qid = self.oferta()
        self.assertIsNone(duo.aceitar_duo_quest(qid, 1, BIA, "b")[1])
        self.assertEqual(sql("SELECT discord_id, status, origem FROM anime_quests ORDER BY discord_id"),
                         [(ANA, "aceita", "pessoal"), (BIA, "aceita", "guilda")])
        self.assertEqual(q._segundos_ate_liberar(BIA, GUILD), 0)
        self.assertIsNotNone(duo.aceitar_duo_quest(qid, 1, CAIO, "c")[1])

    def test_convite_antigo_nao_vale_depois_do_reroll(self):
        self.assertIsNotNone(duo.aceitar_duo_quest(self.oferta(), 2, BIA, "b")[1])
        self.assertEqual(sql("SELECT status FROM anime_quests"), [("oferecida",)])

    def test_se_o_convidado_nao_tem_vaga_nada_muda(self):
        sql("INSERT INTO anime_quests (discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
            "recompensa, status, criada_em) VALUES (?, ?, 'b', 1, 't', 'TV', 1, 1, 'aceita', ?)", BIA, GUILD, iso())
        qid = self.oferta()
        self.assertIsNotNone(duo.aceitar_duo_quest(qid, 1, BIA, "b")[1])
        self.assertEqual(sql("SELECT status FROM anime_quests WHERE id = ?", qid), [("oferecida",)])

    def test_duo_no_pedido_da_guilda_e_tudo_ou_nada(self):
        m = modulo("anime", "pedido"); m._registrar_pedido(GUILD, 10, 5, titulo(1), 10, 100, 20)
        aceitar = lambda: duo.aceitar_duo_pedido(5, GUILD, ANA, "a", BIA, "b")  # noqa: E731
        sql("INSERT INTO anime_quests (discord_id, guild_id, mal_username, mal_id, titulo, formato, minutos, "
            "recompensa, status, criada_em) VALUES (?, ?, 'b', 1, 't', 'TV', 1, 1, 'aceita', ?)", BIA, GUILD, iso())
        self.assertIsNotNone(aceitar()[1])
        self.assertEqual(sql("SELECT status FROM anime_pedidos_guilda"), [("aberto",)])
        sql("DELETE FROM anime_quests")
        self.assertIsNone(aceitar()[1]); self.assertIsNotNone(aceitar()[1])
        self.assertEqual(sql("SELECT discord_id, status, origem FROM anime_quests ORDER BY discord_id"),
                         [(ANA, "aceita", "guilda"), (BIA, "aceita", "guilda")])

    async def test_validar_parceiro(self):
        ana, bia = Pessoa(ANA), self.jogador(BIA)
        self.assertIsNotNone((await duo.validar_parceiro(ana, bia, GUILD, 1))[1])          # sem conta
        sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, 'bia', ?)", GUILD, BIA)
        na_lista("anime", 2, "completed", usuario="bia"); na_lista("anime", 3, "plan_to_watch", usuario="bia")
        for parceiro, mal_id, pode in ((bia, 1, True), (bia, 3, True), (bia, 2, False), (ana, 1, False),
                                       (Pessoa(9, bot=True), 1, False), (Pessoa(8), 1, False)):
            with self.subTest(parceiro=parceiro.id, mal_id=mal_id):
                usuario, erro = await duo.validar_parceiro(ana, parceiro, GUILD, mal_id)
                self.assertEqual((usuario == "bia", erro is None), (pode, pode))


class TestRoleta(TesteBot):
    async def _indicar(self, **mudar):
        import cogs.anime_roleta as r

        async def buscar(_):
            return titulo(5, **mudar)
        cog = novo_cog(classe_com(r, "adicionar_roleta"), _buscar_por_id=buscar, _rotulo=lambda m: "T")
        i = Interacao(Pessoa(ANA))
        self.assertIsNone(await tentar(type(cog).adicionar_roleta.callback(cog, i, Pessoa(BIA), "5")))
        return i

    async def test_indicar(self):
        self.jogador(BIA); sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, 'bia', ?)", GUILD, BIA)
        self.assertIn("não informa", (await self._indicar(duration=None)).texto)
        self.assertIn("ainda não terminou", (await self._indicar(status="RELEASING")).texto)
        self.assertEqual(sql("SELECT COUNT(*) FROM anime_quests"), [(0,)])
        self.assertIn("enviada", (await self._indicar()).texto)
        self.assertIn("já tem essa indicação", (await self._indicar()).texto)
        self.assertEqual(sql("SELECT discord_id, origem, status FROM anime_quests"), [(BIA, "roleta", "aceita")])
