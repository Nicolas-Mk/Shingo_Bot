"""MAL Tracker: sync, detecção de mudanças, fila de cards e reenvio."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

from tests.base import ANA, BIA, CAIO, GUILD, Canal, Interacao, Pessoa, TesteBot, erro_http, nada, sql

import cogs.mal_tracker as mt
import database.mal_repo as repo
import views.mal_views as telas
from cogs.config_cog import set_config
from cogs.mal_mensal import calcular_estatisticas_usuario
from utils.mal_comum import formato_do_anilist

OUTRA = 888


def entrada(item, horas=0.0, visto=5, status="watching", tipo="anime"):
    """Item da lista do MAL, alterado há `horas`."""
    ls = {"status": status, "score": 0, "updated_at": (datetime.now(timezone.utc) - timedelta(hours=horas)).isoformat()}
    ls.update({"num_episodes_watched": visto, "is_rewatching": False} if tipo == "anime"
              else {"num_chapters_read": visto, "num_volumes_read": 0, "is_rereading": False})
    return {"node": {"id": item, "title": f"T{item}"}, "list_status": ls}


class TestTracker(TesteBot):
    def setUp(self):
        super().setUp()
        self.canal, self.canal2, self.eventos = Canal(10), Canal(20), []
        set_config(GUILD, "canal_mal", 10); set_config(OUTRA, "canal_mal", 20)
        self.trocar(mt, "gerar_imagem_lote", lambda *a: b"x"); self.trocar(mt, "gerar_imagem_cabecalho", lambda *a: b"x")
        self.trocar(mt, "PAUSA_PAGINACAO", 0)
        self.bot = NS(guilds=[NS(id=GUILD, name="g1"), NS(id=OUTRA, name="g2")], wait_until_ready=nada, dispatch=self.eventos.append,
                      get_channel=lambda c: {10: self.canal, 20: self.canal2}.get(c), get_cog=lambda n: None)
        self.listas, self.falha = {}, set()
        self.cog = self.novo_tracker()

    def novo_tracker(self):
        from unittest import mock
        with mock.patch("discord.ext.tasks.Loop.start", lambda *a, **k: None):
            cog = mt.MalTrackerCog(self.bot)

        async def buscar(usuario, tipo, limite=30, offset=0, fonte=None):
            await asyncio.sleep(0)
            if (usuario, tipo) in self.falha or (usuario, tipo, offset) in self.falha:
                return None
            return self.listas.get((usuario, tipo), [])[offset:offset + limite]
        cog._buscar_lista, cog._obter_capa_bytes, cog._obter_ultimo_capitulo = buscar, nada, nada
        return cog

    async def sincronizar(self, itens, *guilds):
        self.listas["zz", "anime"] = itens
        for g in guilds or (GUILD,):
            repo.salvar_usuario(g, "zz", "mal")
        self.cog._iniciar_sync("zz"); await self.esperar_sync()

    async def esperar_sync(self):
        for _ in range(300):
            await asyncio.sleep(0.01)
            if not self.cog._sync_em_andamento:
                return
        self.fail("o sync não terminou")

    def fila(self):
        return sql("SELECT COUNT(*) FROM mal_cards_pendentes")[0][0]

    def episodios(self):
        return sql("SELECT COALESCE(SUM(episodios_mes), 0) FROM mal_progresso_mensal WHERE username = 'zz'")[0][0]

    async def test_primeiro_sync_nao_gera_cards_nem_progresso(self):
        await self.sincronizar([entrada(n, 100 + n) for n in range(250)])
        self.assertEqual((len(repo.carregar_snapshots("zz", "anime")), self.episodios()), (250, 0))
        self.assertEqual(await self.cog.verificar_guild(GUILD), 0); self.assertEqual(self.canal.enviadas, [])

    async def test_sync_interrompido_e_retomado(self):
        self.falha.add(("zz", "anime", 100)); await self.sincronizar([entrada(n, 100 + n) for n in range(250)])
        self.assertNotIn("anime", repo.carregar_estado_sync("zz"))
        self.falha.clear(); await self.cog.verificar_guild(GUILD); await self.esperar_sync()
        self.assertEqual(set(repo.carregar_estado_sync("zz")), {"anime", "manga"})
        self.assertEqual((len(repo.carregar_snapshots("zz", "anime")), self.episodios()), (250, 0))

    async def test_mudanca_vira_card_uma_vez_em_cada_servidor(self):
        await self.sincronizar([entrada(1, 100)], GUILD, OUTRA)
        self.listas["zz", "anime"] = [entrada(1, visto=8)]
        self.assertEqual(await self.cog.verificar_guild(GUILD), 1)
        enviados = len(self.canal.arquivos); self.assertEqual((enviados, len(self.canal2.arquivos)), (2, 2))
        self.assertEqual((self.episodios(), self.eventos), (3, ["mal_ciclo_concluido"]))
        self.assertEqual(await self.cog.verificar_guild(GUILD), 0); self.assertEqual(len(self.canal.arquivos), enviados)

    async def test_dois_itens_por_imagem(self):
        await self.sincronizar([entrada(n, 100) for n in range(5)])
        self.listas["zz", "anime"] = [entrada(n, visto=9) for n in range(3)] + [entrada(n, 100) for n in (3, 4)]
        self.assertEqual(await self.cog.verificar_guild(GUILD), 3)
        self.assertEqual(len([a for a in self.canal.arquivos if "zz" in a]), 2)

    async def test_card_que_falha_fica_na_fila_e_sai_depois(self):
        await self.sincronizar([entrada(1, 100)], GUILD, OUTRA)
        self.listas["zz", "anime"] = [entrada(1, visto=9)]; self.canal.falhar = lambda k: erro_http()
        self.assertIsNone(await self.cog.verificar_guild(GUILD))
        self.assertEqual(self.fila(), 1); self.assertTrue(self.canal2.arquivos)
        self.canal.falhar = None; self.cog = self.novo_tracker()      # como se o bot tivesse reiniciado
        self.assertEqual(await self.cog.verificar_guild(GUILD), 1); self.assertEqual(self.fila(), 0)

    async def test_card_velho_e_descartado(self):
        repo.enfileirar_cards("zz", {GUILD: [{"tipo": "anime"}], OUTRA: [{"tipo": "anime"}]})
        sql("UPDATE mal_cards_pendentes SET criado_em = '2020-01-01T00:00:00+00:00' WHERE guild_id = ?", OUTRA)
        repo.descartar_cards_vencidos(); self.assertEqual(self.fila(), 1)

    async def test_fontes_em_paralelo_e_um_usuario_por_vez_em_cada(self):
        contas = {"m1": "mal", "m2": "mal", "m3": "mal", "a1": "anilist", "a2": "anilist"}
        for nome, fonte in contas.items():
            repo.salvar_usuario(GUILD, nome, fonte)
            for tipo in ("anime", "manga"):
                repo.marcar_sync_concluido(nome, tipo, datetime.now(timezone.utc))
        ativos, juntos, vistos = set(), set(), []

        async def buscar(usuario, tipo, limite=30, offset=0, fonte=None):
            self.assertEqual(fonte, contas[usuario])
            vistos.append((usuario, tipo)); ativos.add(usuario)
            da_fonte = {u for u in ativos if contas[u] == fonte}
            self.assertEqual(da_fonte, {usuario})
            await asyncio.sleep(0.02)
            juntos.update(contas[u] for u in ativos) if len({contas[u] for u in ativos}) == 2 else None
            await asyncio.sleep(0.01 if tipo == "anime" else 0)
            if tipo == "anime":
                ativos.discard(usuario)
            if usuario == "m1":
                raise RuntimeError("falhou")    # não pode parar os outros
            return []
        self.cog._buscar_lista = buscar
        self.trocar(mt, "PAUSA_USUARIO", 0.05)
        await self.cog.verificar_guild(GUILD)
        self.assertEqual({u for u, _ in vistos}, set(contas)); self.assertEqual(len(vistos), 10)
        self.assertEqual(juntos, {"mal", "anilist"})

    async def test_mal_pendurado_desiste_rapido_no_ciclo_e_tenta_de_novo(self):
        esperas = []

        class Resposta:
            status = 200

            async def __aenter__(self):
                if len(esperas) == 1:
                    raise asyncio.TimeoutError
                return self

            async def __aexit__(self, *_):
                return False

            async def json(self):
                return {"data": ["ok"]}

        class Sessao:
            def get(self, url, params, timeout, allow_redirects):
                esperas.append(timeout.total); return Resposta()

        async def sessao():
            return Sessao()
        self.cog._get_session = sessao
        buscar = mt.MalTrackerCog._buscar_lista
        self.trocar(mt, "asyncio", NS(sleep=nada, TimeoutError=asyncio.TimeoutError))
        self.assertEqual(await buscar(self.cog, "zz", "anime", fonte="mal"), ["ok"])
        self.assertEqual(await buscar(self.cog, "zz", "anime", limite=mt.LIMITE_PAGINA, fonte="mal"), ["ok"])
        self.assertEqual(esperas, [mt.TIMEOUT_MAL_CICLO] * 2 + [mt.TIMEOUT_MAL_SYNC])

    async def test_anilist_no_limite_espera_e_tenta_de_novo(self):
        respostas, esperas = [], []

        class Sessao:
            async def post(self, *a, **k):
                r = NS(status=429 if not respostas else 200, headers={"Retry-After": "7"}, release=lambda: None)
                respostas.append(r); return r

        async def dormir(s):
            esperas.append(s)
        self.trocar(mt, "asyncio", NS(sleep=dormir))
        self.assertEqual((await self.cog._post_anilist(Sessao(), {})).status, 200)
        self.assertEqual((len(respostas), esperas), (2, [7]))

    async def test_filtro_do_servidor(self):
        await self.sincronizar([entrada(1, 100)]); repo.toggle_filtro(GUILD, "anime", "watching")
        self.listas["zz", "anime"] = [entrada(1, visto=9)]
        self.assertEqual((await self.cog.verificar_guild(GUILD), self.fila()), (0, 0))

    async def test_manga_privado_nao_bloqueia_o_anime(self):
        self.falha.add(("zz", "manga")); await self.sincronizar([entrada(1, 100)])
        self.listas["zz", "anime"] = [entrada(1, visto=9)]
        self.assertEqual(await self.cog.verificar_guild(GUILD), 1); await self.esperar_sync()

    async def test_sair_limpa_os_dados_mas_preserva_o_progresso_do_mes(self):
        await self.sincronizar([entrada(1, 100)]); self.listas["zz", "anime"] = [entrada(1, visto=8)]
        await self.cog.verificar_guild(GUILD); repo.enfileirar_cards("zz", {GUILD: [{"tipo": "anime"}]})
        repo.remover_usuario(GUILD, "zz")
        self.assertEqual((repo.carregar_snapshots("zz", "anime"), self.fila()), ({}, 0))
        await self.sincronizar(self.listas["zz", "anime"]); self.assertEqual(self.episodios(), 3)

    async def test_continuar_em_outro_mes_nao_apaga_o_anterior(self):
        """A tabela do acumulador recomeça a cada mês; o histórico guarda todos."""
        await self.sincronizar([entrada(1, 24 * 100)])
        for horas, visto in ((24 * 40, 8), (24 * 40 - 1, 9), (0, 11)):
            self.listas["zz", "anime"] = [entrada(1, horas, visto=visto)]; await self.cog.verificar_guild(GUILD)
        meses = sql("SELECT mes_referencia, episodios_mes FROM mal_progresso_historico ORDER BY 1")
        self.assertEqual(([ep for _, ep in meses], self.episodios()), ([4, 2], 2))
        self.assertEqual([calcular_estatisticas_usuario("zz", mes)["episodios"] for mes, _ in meses], [4, 2])

    async def test_guarda_o_formato_dos_mangas(self):
        def manga(item, formato, visto=5):
            e = entrada(item, 100 if visto == 5 else 0, visto, "reading", "manga")
            e["node"]["media_type"] = formato
            return e
        sql("INSERT INTO mal_manga_info (manga_id, ano) VALUES ('1', 2010)")
        self.listas["zz", "manga"] = [manga(1, "manga"), manga(2, None)]
        await self.sincronizar([])
        consulta = "SELECT manga_id, ano, formato FROM mal_manga_info ORDER BY 1"
        self.assertEqual(sql(consulta), [("1", 2010, "manga")])
        self.listas["zz", "manga"] = [manga(3, "light_novel", 7), manga(1, None), manga(2, "manhwa")]
        await self.cog.verificar_guild(GUILD)
        self.assertEqual(sql(consulta), [("1", 2010, "manga"), ("2", None, "manhwa"), ("3", None, "light_novel")])

    def test_formato_do_anilist_usa_os_nomes_do_mal(self):
        for entra, sai in {("NOVEL", "JP"): "light_novel", ("NOVEL", "KR"): "novel", ("MANGA", "JP"): "manga",
                           ("MANGA", "KR"): "manhwa", ("MANGA", "CN"): "manhua", ("ONE_SHOT", "JP"): "one_shot",
                           (None, None): None}.items():
            with self.subTest(entra):
                self.assertEqual(formato_do_anilist(*entra), sai)

    def test_tirar_da_lista_apaga_so_o_ultimo_mes(self):
        for mes, ep in (("2025-11", 5), ("2025-12", 7)):
            repo.salvar_progresso_mensal_em_lote("zz", "anime", [(i, "", mes, ep, 0, 0, 0, 24) for i in ("1", "2")])
        repo.salvar_progresso_mensal_em_lote("zz", "anime", [("3", "", "", 0, 0, 0, 0, 24)])   # baseline: sem mês
        repo.remover_itens("zz", "anime", ["1"])
        self.assertEqual(sql("SELECT item_id, mes_referencia, episodios_mes FROM mal_progresso_historico ORDER BY 1, 2"),
                         [("1", "2025-11", 5), ("2", "2025-11", 5), ("2", "2025-12", 7)])

    async def entrar(self, conta, quem=ANA, dono=None):
        i = Interacao(Pessoa(quem))
        await mt.MalTrackerCog.mal_entrar.callback(self.cog, i, conta, usuario=dono and Pessoa(dono))
        return i.texto

    async def vincular(self, conta, novo):
        i = Interacao(Pessoa(CAIO))
        await mt.MalTrackerCog.mal_vincular.callback(self.cog, i, conta, novo)
        return i.texto

    def donos(self):
        return dict(sql("SELECT username, discord FROM mal_usuarios WHERE guild_id = ?", GUILD))

    async def test_uma_conta_por_pessoa(self):
        self.trocar(self.cog, "_iniciar_sync", lambda u: None); self.trocar(self.cog, "_avatar_padrao_do_discord", nada)
        self.assertIn("adicionado", await self.entrar("ana"))
        texto = await self.entrar("bia")                       # esqueceu de preencher `usuario`
        self.assertIn("uma conta por pessoa", texto); self.assertIn("**ana**", texto); self.assertIn("`usuario`", texto)
        self.assertIn("adicionado", await self.entrar("bia", dono=BIA))
        self.assertIn("já tem a conta **bia**", await self.entrar("bia2", dono=BIA))
        self.assertEqual(self.donos(), {"ana": ANA, "bia": BIA})
        self.assertTrue(repo.salvar_usuario(OUTRA, "ana2", "mal", ANA))    # o limite é por servidor

    async def test_dois_cadastros_ao_mesmo_tempo(self):
        self.trocar(self.cog, "_iniciar_sync", lambda u: None); self.trocar(self.cog, "_avatar_padrao_do_discord", nada)
        textos = await asyncio.gather(self.entrar("c1"), self.entrar("c2"))
        self.assertEqual(sorted("adicionado" in t for t in textos), [False, True]); self.assertEqual(len(self.donos()), 1)

    async def test_admin_troca_o_dono(self):
        repo.salvar_usuario(GUILD, "Zz", "mal", ANA); repo.salvar_usuario(OUTRA, "Zz", "mal", ANA)
        self.assertIn("agora está vinculada", await self.vincular("zz", Pessoa(BIA)))
        self.assertEqual(self.donos(), {"Zz": BIA})
        self.assertEqual(repo.dono_da_conta(OUTRA, "Zz"), ANA)
        repo.salvar_usuario(GUILD, "ana", "mal", ANA)
        for conta, novo, esperado in (("zz", Pessoa(ANA), "já tem a conta **ana**"), ("zz", Pessoa(BIA), "já está vinculada"),
                                      ("nada", Pessoa(BIA), "não está cadastrado"), ("zz", Pessoa(9, bot=True), "bot")):
            self.assertIn(esperado, await self.vincular(conta, novo))
        self.assertEqual(self.donos(), {"Zz": BIA, "ana": ANA})
        self.assertTrue(mt.MalTrackerCog.mal_vincular.checks)      # só administradores

    async def test_admin_separa_duas_contas_antigas(self):
        for conta in ("a1", "a2"):
            sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, ?, ?)", GUILD, conta, ANA)
        await self.vincular("a2", Pessoa(BIA)); self.assertEqual(self.donos(), {"a1": ANA, "a2": BIA})


class TestTelas(TesteBot):
    def setUp(self):
        super().setUp()
        self.canceladas = []
        self.cog = NS(_sync_em_andamento=set(), cancelar_sync=self.canceladas.append,
                      monitorar_loop=NS(next_iteration=None, is_running=lambda: True))

    async def test_todas_abrem_com_e_sem_usuarios(self):
        for _ in range(2):
            for tela in (telas.MalEntradaView("zz", "T", "d", True, True, "anilist", ANA), telas.MalFiltrosView(GUILD, ANA),
                         telas.MalSairConfirmView(self.cog, GUILD, "zz", ANA), telas.MalListaView(GUILD),
                         telas.MalStatusView(self.cog, GUILD, ANA), telas.MalRelatorioConfirmView(self.cog, GUILD, ANA),
                         telas.MalFiltroToggleConfirmView(GUILD, ANA, "anime", "watching", "Assistindo")):
                with self.subTest(type(tela).__name__):
                    self.assertTrue(tela.to_components())
            repo.salvar_usuario(GUILD, "zz")

    async def test_confirmar_remocao_e_filtro(self):
        repo.salvar_usuario(GUILD, "zz")
        i = Interacao(); await telas.MalSairConfirmView(self.cog, GUILD, "ZZ", ANA)._confirmar(i)
        self.assertEqual((repo.carregar_usuarios(GUILD), self.canceladas), ([], ["zz"]))
        self.assertIn("Perfil removido", i.texto)
        await telas.MalFiltroToggleConfirmView(GUILD, ANA, "anime", "watching", "Assistindo")._confirmar(Interacao())
        self.assertNotIn("watching", repo.carregar_filtros(GUILD)["anime"])
