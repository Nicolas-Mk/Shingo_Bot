"""Raids de anime e mangá: votação, custos, ciclo, apuração única e pagamento."""
import asyncio
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from tests.base import ANA, BIA, GUILD, Canal, TesteBot, banco_travado, iso, nada, novo_cog, sql, tentar
from tests.midia import classe_com, modulo, na_lista, titulo, util

from cogs.mal_tracker import COG_ANUNCIANTE
from cogs.utils import raid_base


class RaidsBase:
    tipo: str

    def setUp(self):
        super().setUp()
        self.m = modulo(self.tipo, "raid"); self.raids = f"{self.tipo}_raids"
        self.b, self.cfg = self.m.BANCO, self.m.CFG
        self.classe = classe_com(self.m, "cfg")

    def item(self, mal_id, origem="bot", por=None):
        return novo_cog(self.classe)._item(titulo(mal_id, self.tipo), origem, por)

    def pool(self, *ids, fim=None):
        return self.b.criar_pool(GUILD, 10, "2026-01", fim or iso(days=5), [self.item(i) for i in ids])

    def votar(self, uid, item_id, esperado=None):
        return self.b.votar(GUILD, uid, item_id, esperado)

    # ── ciclo e votação ──
    def test_ciclo_vira_na_hora_certa(self):
        tz = ZoneInfo(raid_base.RAID_TZ); d, h = self.cfg.dia_inicio, self.cfg.hora_inicio
        self.assertEqual(self.cfg.chave_ciclo(datetime(2026, 1, d, h - 1, 59, tzinfo=tz)), "2025-12")
        self.assertEqual(self.cfg.chave_ciclo(datetime(2026, 1, d, h, 0, tzinfo=tz)), "2026-01")
        self.assertEqual(self.cfg.limites_ciclo("2025-12")[1], datetime(2026, 1, d, h, tzinfo=tz))

    def test_uma_pool_por_ciclo_e_busca_pelo_servidor(self):
        """_pool_aberta recebe o servidor e devolve a pool (não confundir com _pool_por_apurar)."""
        pid = self.pool(1, 2)
        self.assertIsNone(self.pool(3))
        self.assertEqual(self.b.pool_aberta(GUILD)["id"], pid)
        self.assertIsNone(self.b.pool_aberta(GUILD + 1))
        self.assertTrue(self.b.pool_por_apurar(pid))
        self.b.marcar_pool_encerrada(pid)
        self.assertIsNone(self.b.pool_aberta(GUILD)); self.assertFalse(self.b.pool_por_apurar(pid))

    def test_preco_dos_votos(self):
        self.assertEqual([self.cfg.custo_voto(n) for n in range(1, 6)], [0, 1000, 5000, 25000, 125000])

    def test_votar_cobra_e_respeita_o_saldo(self):
        self.jogador(flingers=1500); pid = self.pool(1, 2); a, b = (i["id"] for i in self.b.itens_pool(pid))
        self.assertEqual(self.votar(ANA, a)[0], "ok"); self.assertEqual(self.carteira(), 1500)
        self.assertEqual(self.votar(ANA, a, 0)[0], "custo_mudou"); self.assertEqual(self.carteira(), 1500)
        self.assertEqual(self.votar(ANA, b, 1000)[0], "ok"); self.assertEqual(self.carteira(), 500)
        self.assertEqual(self.votar(ANA, a, 5000)[0], "sem_saldo"); self.assertEqual(self.carteira(), 500)
        self.assertEqual(self.votar(ANA, 9999)[0], "item_invalido")
        self.assertEqual([i["votos"] for i in self.b.itens_pool(pid)], [1, 1])

    def test_votacao_encerrada_nao_aceita_voto_nem_sugestao(self):
        self.jogador(flingers=9999); pid = self.pool(1, fim=iso(days=-1)); item = self.b.itens_pool(pid)[0]["id"]
        self.assertEqual(self.votar(ANA, item)[0], "sem_pool")
        self.assertEqual(self.b.adicionar_item(GUILD, ANA, self.item(5, "usuario", ANA), 3000), "sem_pool")
        self.assertEqual(self.carteira(), 9999)

    def test_sugerir_cobra_so_se_entrar(self):
        self.jogador(flingers=4000); self.pool(1)
        sugerir = lambda n: self.b.adicionar_item(GUILD, ANA, self.item(n, "usuario", ANA), 3000)  # noqa: E731
        self.assertEqual([sugerir(1), sugerir(2), sugerir(3)], ["duplicado", "ok", "sem_saldo"])
        self.assertEqual(self.carteira(), 1000)

    def test_vencedor_e_o_mais_votado_e_o_empate_e_estavel(self):
        itens = [{"id": 1, "votos": 2}, {"id": 2, "votos": 5}, {"id": 3, "votos": 1}]
        self.assertEqual(raid_base.escolher_vencedor(1, itens)["id"], 2)
        empate = [{"id": n, "votos": 0} for n in range(5)]
        self.assertEqual(len({raid_base.escolher_vencedor(7, empate)["id"] for _ in range(10)}), 1)

    # ── referência do servidor ──
    def test_contagem_de_vistos(self):
        self.trocar(self.cfg, "min_entries", 2)
        plan = "plan_to_watch" if self.tipo == "anime" else "plan_to_read"
        outro = "manga" if self.tipo == "anime" else "anime"
        for u in ("a", "b", "pouco", "sem_lista"):
            sql("INSERT INTO mal_usuarios (guild_id, username) VALUES (?, ?)", GUILD, u)
        for u, item, status in (("a", 1, "completed"), ("a", 2, "dropped"), ("a", 3, plan), ("b", 1, "on_hold"),
                                ("b", 4, "completed"), ("pouco", 1, "completed"), ("de_fora", 1, "completed"),
                                ("de_fora", 2, "completed")):
            na_lista(self.tipo, item, status, usuario=u)
        na_lista(outro, 9, "completed", usuario="a")
        self.assertEqual(self.b.contagem_vistos(GUILD), ({1: 2, 2: 1, 4: 1}, 2, 1))

    def test_contagem_de_vistos_usa_o_indice_por_usuario(self):
        """Com COLLATE NOCASE no username, a consulta lia a tabela toda para cada usuário (12 s no banco real)."""
        consultas = []
        conectar = sqlite3.connect

        def espiar(*args, **kwargs):
            conn = conectar(*args, **kwargs)
            conn.set_trace_callback(consultas.append)
            return conn
        sql("INSERT INTO mal_usuarios (guild_id, username) VALUES (?, 'a')", GUILD)
        self.trocar("sqlite3.connect", espiar)
        self.b.contagem_vistos(GUILD)
        lista = next(c for c in consultas if "mal_snapshots" in c)
        plano = " ".join(str(linha[3]) for linha in sql(f"EXPLAIN QUERY PLAN {lista}"))
        self.assertIn("username=?", plano)

    # ── apuração ──
    def cog(self, **mudar):
        canal = Canal()

        async def achar(_):
            return canal

        async def anilist(mal_id):
            return titulo(mal_id, self.tipo, **mudar)
        self.trocar(self.b, "contagem_vistos", lambda g: (__import__("collections").Counter(), 1, 0))
        cog = novo_cog(self.classe, bot=None, util=util(canal=achar), _raid_retry={},
                       _lock_apuracao=asyncio.Lock(), _lock_msg_pool=asyncio.Lock(), _pools_publicadas=set(),
                       _encerrar_msg_pool=nada, _marcar_raid_encerrada=nada,
                       _buscar_midia=anilist)
        return cog, canal

    async def test_loop_e_comando_juntos_publicam_uma_raid(self):
        self.pool(1); cog, canal = self.cog(); pool = self.b.pool_aberta(GUILD)
        r = await asyncio.gather(cog._fechar_pool(pool, 10), cog._fechar_pool(pool, 10, manual=True))
        self.assertEqual((sorted(r), len(canal.enviadas)), (["ja_apurada", "ok"], 1))
        self.assertEqual(sql(f"SELECT COUNT(*) FROM {self.raids} WHERE status = 'aberta'"), [(1,)])

    async def test_falha_ao_fechar_a_pool_nao_publica_outra_raid(self):
        self.pool(1); cog, canal = self.cog(); pool = self.b.pool_aberta(GUILD); real = self.b.marcar_pool_encerrada
        self.b.marcar_pool_encerrada = banco_travado
        try:
            await tentar(cog._fechar_pool(pool, 10))
        finally:
            self.b.marcar_pool_encerrada = real
        await cog._fechar_pool(pool, 10)
        self.assertEqual(len(canal.enviadas), 1); self.assertFalse(self.b.pool_por_apurar(pool["id"]))

    async def test_raid_sem_registro_apaga_a_mensagem_e_tenta_depois(self):
        self.pool(1); cog, canal = self.cog(); self.trocar(self.b, "registrar_raid", banco_travado)
        self.assertEqual(await cog._fechar_pool(self.b.pool_aberta(GUILD), 10), "falhou")
        self.assertEqual(canal.apagadas, [1]); self.assertIsNotNone(self.b.pool_aberta(GUILD))

    async def test_dados_que_sumiram_do_anilist_nao_travam_a_raid(self):
        self.pool(1); cog, _ = self.cog(episodes=None, duration=None, volumes=None)
        self.assertEqual(await cog._fechar_pool(self.b.pool_aberta(GUILD), 10), "ok")
        coluna, valor = ("minutos", 12 * 24) if self.tipo == "anime" else ("volumes", 5)
        self.assertEqual(sql(f"SELECT {coluna} FROM {self.raids}"), [(valor,)])

    # ── participação ──
    def raid(self, msg=1, fim=None, premio=500):
        return self.b.registrar_raid(GUILD, 10, msg, "2026-01", titulo(1, self.tipo), 10, premio, 20, fim or iso(days=2))

    def test_participar_uma_vez_e_so_com_inscricoes_abertas(self):
        self.raid(); entrar = lambda msg: self.b.participar(msg, ANA, GUILD, "conta")[0]  # noqa: E731
        self.assertEqual([entrar(1), entrar(1)], ["ok", "repetida"])
        self.assertEqual(self.raid(2), [(10, 1)])                       # a raid nova encerra a anterior
        self.assertEqual(self.b.participar(1, BIA, GUILD, "b")[0], "indisponivel")
        self.raid(3, fim=iso(days=-1)); self.assertEqual(entrar(3), "indisponivel")
        self.assertEqual(self.b.raids_para_encerrar(), [(10, 3)]); self.assertEqual(self.b.raids_para_encerrar(), [])

    def test_completar_paga_uma_vez_mesmo_com_a_raid_encerrada(self):
        self.jogador(); self.raid(); self.b.participar(1, ANA, GUILD, "conta"); self.raid(2)
        na_lista(self.tipo, 1, "completed", iso(minutes=1))
        self.assertEqual(len(self.b.verificar_raids()[0]), 1); self.assertEqual(self.b.verificar_raids()[0], [])
        self.assertEqual(self.carteira(), 500)

    def test_quem_ja_tinha_completado_nao_recebe(self):
        self.jogador(); self.raid(); na_lista(self.tipo, 1, "completed", iso(days=-3))
        self.b.participar(1, ANA, GUILD, "conta"); self.b.verificar_raids()
        self.assertEqual(self.carteira(), 0)

    # ── o que não pode mudar de nome ──
    async def test_ids_dos_botoes_e_nome_do_cog(self):
        """Mensagens já publicadas acham os botões pelo custom_id; o tracker acha o cog pelo nome."""
        cog = novo_cog(self.classe); item = {"id": 1, "titulo": "T", "votos": 0, "tamanho": 12, "nota": None}
        ids = [c.custom_id for v in (cog._view_raid({"titulo": "R"}, [], ""), cog._view_pool({"fim_em": iso()}, [item]))
               for c in v.walk_children() if getattr(c, "custom_id", None)]
        self.assertEqual(ids, [f"{self.tipo}_raid:participar", f"{self.tipo}_raid_pool:votar",
                               f"{self.tipo}_raid_pool:meus_votos"])
        self.assertEqual(COG_ANUNCIANTE[(self.tipo, True)], self.classe.__cog_name__)

    def test_sugestao_fora_das_regras_e_recusada(self):
        cog = novo_cog(self.classe, util=self.cfg.utils); campo = self.cfg.campo_tamanho
        recusa = lambda **k: cog._validar_para_pool(titulo(1, self.tipo, **{"countryOfOrigin": "JP", **k}))  # noqa: E731
        self.assertIsNone(recusa())
        prequel = {"edges": [{"relationType": "PREQUEL", "node": {"type": self.tipo.upper(), "idMal": 9}}]}
        for ruim in ({"isAdult": True}, {"idMal": None}, {"format": "NOVEL"}, {"status": "RELEASING"},
                     {campo: None}, {campo: self.cfg.tam_max + 1}, {"relations": prequel}):
            with self.subTest(ruim):
                self.assertTrue(recusa(**ruim))


class TestRaidAnime(RaidsBase, TesteBot):
    tipo = "anime"


class TestRaidManga(RaidsBase, TesteBot):
    tipo = "manga"
