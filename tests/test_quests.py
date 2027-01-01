"""Quests de anime e mangá: cobrança, limites, reroll, cooldown e pagamento."""
import asyncio

from discord import app_commands

from tests.base import ANA, GUILD, Interacao, TesteBot, banco_travado, iso, novo_cog, sql, tentar
from tests.midia import TIPOS, classe_com, modulo, na_lista, quantidade, titulo, util


class TestRegras(TesteBot):
    def test_recompensa_do_anime(self):
        from cogs.utils import anime_utils as a
        minutos, premio, prazo, mult = a._calcular_oferta(titulo(1), 0)
        self.assertEqual((minutos, premio, prazo, mult), (288, 288 * a.FLINGERS_POR_MINUTO, 24, 1.0))
        self.assertEqual(a._calcular_oferta(titulo(1, episodes=2), 0)[2], a.PRAZO_MINIMO_DIAS)
        self.assertGreater(a._calcular_oferta(titulo(1), 5)[1], premio)        # recusas aumentam o prêmio
        self.assertEqual(a._mult_nota(None), 1.0); self.assertAlmostEqual(a._mult_nota(55), 1.5)

    def test_bonus_mar_de_lama_exige_titulo_longo_fantasia_e_isekai(self):
        from cogs.utils import anime_utils as a
        lama = dict(title={"english": " ".join(["x"] * 11), "romaji": "r"}, genres=["Fantasy"],
                    tags=[{"name": "Isekai", "rank": 90}])
        self.assertEqual(a._mult_mar_de_lama(titulo(1, **lama)), a.MULT_MAR_DE_LAMA)
        for falta in ({"title": {"english": "curto"}}, {"genres": []}, {"tags": []}):
            self.assertEqual(a._mult_mar_de_lama(titulo(1, **{**lama, **falta})), 1.0)

    def test_recompensa_do_manga(self):
        from cogs.utils import manga_utils as m
        self.assertEqual(m._calcular_oferta_manga(titulo(1, "manga"), 0)[1], 5 * m.FLINGERS_POR_VOLUME)
        self.assertEqual(m._calcular_oferta_manga(titulo(1, "manga", format=m.ONE_SHOT, volumes=None), 0)[1],
                         m.FLINGERS_ONE_SHOT)

    def test_conta_de_outra_pessoa_e_recusada(self):
        from cogs.utils.anime_utils import _resolver_conta
        for nome, dono in (("Minha", ANA), ("Alheia", 99), ("Livre", None)):
            sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, ?, ?)", GUILD, nome, dono)
        self.assertEqual(_resolver_conta(ANA, GUILD, None), ("Minha", None))
        self.assertEqual(_resolver_conta(ANA, GUILD, "minha")[0], "Minha")
        self.assertEqual(_resolver_conta(ANA, GUILD, "Livre")[0], "Livre")
        self.assertIsNone(_resolver_conta(ANA, GUILD, "Alheia")[0])
        self.assertIsNone(_resolver_conta(50, GUILD, None)[0])

    def test_lista_e_achada_com_qualquer_grafia_e_pelo_indice(self):
        """Nome digitado em outra caixa não pode dar lista vazia (sortearia algo já visto)."""
        from cogs.utils.anime_utils import SQL_GRAFIAS_DA_CONTA, _ids_vistos
        from cogs.utils.manga_utils import _ids_lidos
        for guild in (GUILD, 888):   # a mesma conta em dois servidores não duplica nada
            sql("INSERT INTO mal_usuarios (guild_id, username) VALUES (?, 'Conta')", guild)
        for tipo, plan, ler in (("anime", "plan_to_watch", _ids_vistos), ("manga", "plan_to_read", _ids_lidos)):
            na_lista(tipo, 1, "completed", usuario="Conta"); na_lista(tipo, 2, plan, usuario="Conta")
            na_lista(tipo, 3, "completed", usuario="outra")
            for nome in ("Conta", "conta", "CONTA"):
                with self.subTest(tipo=tipo, nome=nome):
                    self.assertEqual(ler(nome)[:2], ([1], 2))
            self.assertEqual(ler("outra")[:2], ([3], 1))     # não cadastrada: vale o nome exato
            self.assertEqual(ler("ninguem"), ([], 0, None))
        plano = sql(f"EXPLAIN QUERY PLAN SELECT item_id FROM mal_snapshots WHERE username IN ({SQL_GRAFIAS_DA_CONTA}) "
                    "AND tipo = 'anime'", "x", "x")
        self.assertTrue(any("mal_snapshots" in l[3] and "username=?" in l[3] for l in plano), plano)


class QuestsBase:
    """Os mesmos testes valem para anime e mangá (ver as duas classes no fim do arquivo)."""
    tipo: str

    def setUp(self):
        super().setUp()
        self.m = modulo(self.tipo, "quest"); self.tabela = f"{self.tipo}_quests"

    def criar(self, mal_id=1, custo=0, premio=100):
        return self.m._criar_quest(ANA, GUILD, "conta", titulo(mal_id, self.tipo), 10, premio, 20, custo)

    def aceita(self, mal_id=1, **k):
        qid = self.criar(mal_id, **k); self.assertIsNotNone(self.m._aceitar_quest(qid)[0]); return qid

    def status(self, qid):
        linha = sql(f"SELECT status FROM {self.tabela} WHERE id = ?", qid); return linha[0][0] if linha else None

    # ── cobrança e limites ──
    def test_filtro_cobra_na_criacao_e_sem_saldo_nao_cria(self):
        self.jogador(flingers=150)
        self.assertIsNotNone(self.criar(custo=100)); self.assertEqual(self.carteira(), 50)
        self.assertIsNone(self.criar(custo=100)); self.assertEqual(self.carteira(), 50)

    def test_limite_de_quests_e_duplicada(self):
        self.jogador()
        limite = (self.m._max_quests if self.tipo == "anime" else self.m._max_quests_manga)(ANA, GUILD)
        for n in range(limite - 1):
            self.aceita(n + 1)
        self.assertEqual(self.m._aceitar_quest(self.criar(1))[1], "duplicada")
        self.aceita(50)
        self.assertEqual(self.m._aceitar_quest(self.criar(51))[1], "limite")
        self.assertIsNotNone(self.m._abandonar_quest(ANA, GUILD, sql(f"SELECT MIN(id) FROM {self.tabela}")[0][0]))
        self.aceita(52)

    def test_aceitar_duas_vezes(self):
        self.jogador(); qid = self.aceita()
        self.assertEqual(self.m._aceitar_quest(qid)[1], "indisponivel")

    def test_recusas_sobem_o_preco_e_o_aceite_zera(self):
        self.jogador()
        for n in range(3):
            self.assertTrue(self.m._fechar_quest(self.criar(n + 1), "recusada"))
        self.assertEqual(self.m._recusas_seguidas(GUILD), 3)
        self.m._fechar_quest(self.criar(8), "expirada"); self.assertEqual(self.m._recusas_seguidas(GUILD), 3)
        self.aceita(9); self.assertEqual(self.m._recusas_seguidas(GUILD), 0)

    def test_reroll_sem_saldo_nao_troca(self):
        self.jogador(flingers=199); qid = self.criar()
        self.assertFalse(self.m._trocar_quest(qid, ANA, GUILD, titulo(2, self.tipo), 1, 1, 1, 200))
        self.assertEqual((sql(f"SELECT mal_id FROM {self.tabela}"), self.carteira()), ([(1,)], 199))

    async def test_pular_espera_cobra_uma_vez_com_cliques_juntos(self):
        self.jogador(flingers=5000); self.criar()
        self.assertGreater(self.m._segundos_ate_liberar(ANA, GUILD), 0)
        r = await asyncio.gather(*[asyncio.to_thread(self.m._comprar_cooldown, ANA, GUILD) for _ in range(6)])
        self.assertEqual((r.count("ok"), self.carteira()), (1, 5000 - self.m.CUSTO_COMPRAR_COOLDOWN))
        self.assertEqual(self.m._segundos_ate_liberar(ANA, GUILD), 0)

    async def test_pular_espera_com_interacao_expirada_nao_cobra(self):
        self.jogador(flingers=5000); self.criar()
        View = self.m.ComprarCooldownView if self.tipo == "anime" else self.m.MangaComprarCooldownView
        await tentar(View(ANA, GUILD).comprar.callback(Interacao(falhar=["defer"])))
        self.assertEqual(self.carteira(), 5000)

    # ── pagamento ──
    def test_completar_paga_uma_vez(self):
        self.jogador(); qid = self.aceita(premio=300); na_lista(self.tipo, 1, "completed", iso(minutes=1))
        pagas, _, _ = self.m._verificar_quests()
        self.assertEqual((len(pagas), self.carteira(), self.status(qid)), (1, 300, "completa"))
        self.assertEqual(self.m._verificar_quests(), ([], [], [])); self.assertEqual(self.carteira(), 300)

    def test_o_que_nao_paga(self):
        self.jogador()
        vencer = f"UPDATE {self.tabela} SET aceita_em = '{iso(days=-30)}', expira_em = '{iso(days=-1)}'"
        for nome, status, quando, antes, final in (
            ("ainda assistindo", "watching", iso(minutes=1), None, "aceita"),
            ("completo antes de aceitar", "completed", iso(days=-2), None, "aceita"),
            ("completo depois do prazo", "completed", iso(), vencer, "vencida"),
            ("dropado", "dropped", iso(minutes=1), None, "abandonada"),
        ):
            with self.subTest(nome):
                sql(f"DELETE FROM {self.tabela}"); qid = self.aceita()
                if antes:
                    sql(antes)
                na_lista(self.tipo, 1, status, quando)
                self.m._verificar_quests()
                self.assertEqual((self.carteira(), self.status(qid)), (0, final))

    def test_completo_no_prazo_paga_mesmo_conferido_depois(self):
        self.jogador(); self.aceita(premio=70); na_lista(self.tipo, 1, "completed", iso(days=-2))
        sql(f"UPDATE {self.tabela} SET aceita_em = ?, expira_em = ?", iso(days=-30), iso(days=-1))
        self.m._verificar_quests(); self.assertEqual(self.carteira(), 70)

    def test_usuario_sem_registro_espera_em_vez_de_perder(self):
        qid = self.aceita(premio=70); na_lista(self.tipo, 1, "completed", iso(minutes=1))
        self.assertEqual(self.m._verificar_quests()[0], []); self.assertEqual(self.status(qid), "aceita")
        self.jogador(); self.m._verificar_quests(); self.assertEqual(self.carteira(), 70)

    def test_erro_em_uma_quest_nao_perde_o_aviso_das_pagas(self):
        self.jogador()
        for n in (1, 2):
            self.aceita(n, premio=10); na_lista(self.tipo, n, "completed", iso(minutes=1))
        real, vezes = self.m._status_do_snapshot, []

        def falha_na_segunda(s):
            vezes.append(1)
            return banco_travado() if len(vezes) == 2 else real(s)
        self.trocar(self.m, "_status_do_snapshot", falha_na_segunda)
        self.assertEqual((len(self.m._verificar_quests()[0]), self.carteira()), (1, 10))
        self.assertEqual((len(self.m._verificar_quests()[0]), self.carteira()), (1, 20))

    # ── comando e reroll ──
    async def _pedir(self, i):
        self.sorteados = getattr(self, "sorteados", 100)

        async def sortear(*_, **k):
            self.dropados = k["dropados"]; self.sorteados += 1; return titulo(self.sorteados, self.tipo)
        Cog = classe_com(self.m, f"quest_{self.tipo}"); cog = novo_cog(Cog, _sortear=sortear, util=util())
        self.trocar(self.m, "obter_modificadores", lambda g: None)
        sql("INSERT OR IGNORE INTO mal_usuarios (guild_id, username, discord) VALUES (?, 'conta', ?)", GUILD, ANA)
        na_lista(self.tipo, 999, "completed")
        escolha = lambda v: app_commands.Choice(name=v, value=v)  # noqa: E731
        await tentar(getattr(Cog, f"quest_{self.tipo}").callback(
            cog, i, escolha("TV" if self.tipo == "anime" else "MANGA"),
            escolha("one_cour" if self.tipo == "anime" else "curto"), escolha("Action")))
        return i.view

    async def test_card_que_nao_aparece_devolve_filtro_e_cooldown(self):
        self.jogador(flingers=1000)
        i = Interacao(falhar=["followup"]); await self._pedir(i)
        self.assertEqual((self.carteira(), self.m._segundos_ate_liberar(ANA, GUILD)), (1000, 0))
        self.assertIn("Nada foi cobrado", i.texto)

    async def test_pedido_e_reroll(self):
        self.jogador(flingers=1000); na_lista(self.tipo, 77, "dropped"); view = await self._pedir(Interacao())
        self.assertEqual(self.dropados, {77}); self.dropados = None      # o reroll tem de mandar de novo
        saldo = 1000 - self.m.CUSTO_FILTRO_GENERO; self.assertEqual(self.carteira(), saldo)
        oferta = lambda: sql(f"SELECT mal_id, titulo FROM {self.tabela} WHERE id = ?", view.quest_id)  # noqa: E731
        antes = oferta()
        await tentar(view._cb_reroll(Interacao(falhar=["original"])))
        self.assertEqual((self.carteira(), oferta(), view.rerolls, view.ocupado), (saldo, antes, 0, False))
        await view._cb_reroll(Interacao())
        self.assertEqual((self.carteira(), view.rerolls), (saldo - self.m.CUSTOS_REROLL[0], 1))
        self.assertEqual(self.dropados, {77})
        self.assertNotEqual(oferta(), antes)


    async def test_nao_sorteia_sequencia_do_que_foi_dropado(self):
        from cogs.utils.anime_utils import AnimeUtils, _ids_dropados, _ids_vistos
        from cogs.utils.manga_utils import MangaUtils, _ids_lidos
        Util, ler = (AnimeUtils, _ids_vistos) if self.tipo == "anime" else (MangaUtils, _ids_lidos)
        sequencia = titulo(2, self.tipo, relations={"edges": [
            {"relationType": "PREQUEL", "node": {"type": self.tipo.upper(), "idMal": 1}}]})
        buscas = []

        async def consulta(variaveis):
            buscas.append(variaveis["ids"]); return {"media": [sequencia], "pageInfo": {"hasNextPage": False}}
        util_ = Util(None); util_.consulta = consulta
        for status, sai in (("completed", 2), ("dropped", None)):
            with self.subTest(status):
                na_lista(self.tipo, 1, status)
                sorteado = await util_.sortear(ler("conta")[0], sequencia["format"], 1, 50,
                                               dropados=_ids_dropados("conta", self.tipo))
                self.assertEqual(sorteado and sorteado["idMal"], sai)
                self.assertEqual(buscas[-1], [1])      # o próprio dropado continua fora da busca


class TestQuestsAnime(QuestsBase, TesteBot):
    tipo = "anime"

    def test_roleta_nao_ocupa_vaga(self):
        self.jogador(); self.aceita(1)
        sql("UPDATE anime_quests SET origem = 'roleta'")
        for n in range(self.m._max_quests(ANA, GUILD)):
            self.aceita(n + 10)


class TestQuestsManga(QuestsBase, TesteBot):
    tipo = "manga"
