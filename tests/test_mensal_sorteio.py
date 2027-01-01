"""Relatório mensal, resumo do mês e modificadores da semana."""
import asyncio
import threading
from datetime import date, datetime, timedelta
from io import BytesIO
from types import SimpleNamespace as NS

from PIL import Image

from tests.base import GUILD, Canal, Interacao, TesteBot, banco_travado, erro_http, nada, novo_cog, sql, tentar
from tests.midia import na_lista, titulo

import cogs.mal_mensal as mensal
import cogs.utils.badges_utils as badges
import cogs.utils.modificadores as mods
from cogs.config_cog import set_config
from cogs.modificadores import ModificadoresCog
from cogs.utils.anime_utils import _contar_plan


class TestContas(TesteBot):
    def progresso(self, usuario, item, tipo="anime", ep=0, vol=0, cap=0, completou=0, duracao=24, mes="2026-01"):
        sql("INSERT INTO mal_progresso_historico (username, tipo, item_id, mes_referencia, episodios_mes, volumes_mes, "
            "capitulos_mes, completou_mes, duracao_ep_min) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            usuario, tipo, item, mes, ep, vol, cap, completou, duracao)

    def test_mes_digitado(self):
        agora = datetime(2026, 1, 5)
        for texto, esperado in {None: (2025, 12), "03/2025": (2025, 3), "3/2025": (2025, 3), "13/2025": None,
                                "0/2025": None, "abc": None, "2025": None, "1/25": None}.items():
            with self.subTest(texto):
                self.assertEqual(mensal.parse_mes_str(texto, agora), esperado)
        self.assertEqual(mensal.mes_anterior(datetime(2026, 3, 1)), (2026, 2))

    def test_episodio_curto_vale_menos(self):
        self.assertEqual([mensal._multiplicador_duracao(d) for d in (0, 24, 1, 40)], [1.0, 1.0, 0.05, 2.0])

    def test_ranking_ordena_e_ignora_quem_nao_fez_nada_e_outros_meses(self):
        for u in ("a", "b", "parado"):
            sql("INSERT INTO mal_usuarios (guild_id, username) VALUES (?, ?)", GUILD, u)
        self.progresso("a", "1", ep=100, duracao=1); self.progresso("b", "1", ep=12, completou=1)
        self.progresso("b", "2", tipo="manga", vol=2); self.progresso("parado", "1", ep=50, mes="2025-12")
        r = mensal.montar_ranking_guild(GUILD, "2026-01")
        self.assertEqual([u["username"] for u in r], ["b", "a"])
        self.assertEqual((r[0]["episodios"], r[0]["volumes"], r[0]["animes_completos"], r[1]["episodios"]), (12, 2, 1, 100))
        self.assertEqual([u["minutos"] for u in r], [12 * 24, 100])
        self.assertEqual(r[0]["pontuacao"], round(12 * mensal.PESO_EPISODIO + 2 * mensal.PESO_VOLUME))

    def test_capitulos_viram_volumes_so_quando_nao_ha_volume(self):
        for u in ("manhwa", "misto"):
            sql("INSERT INTO mal_usuarios (guild_id, username) VALUES (?, ?)", GUILD, u)
        self.progresso("manhwa", "1", tipo="manga", cap=20); self.progresso("manhwa", "2", tipo="manga", cap=25)
        self.progresso("misto", "1", tipo="manga", vol=1, cap=90); self.progresso("misto", "2", tipo="manga", cap=15)
        r = mensal.montar_ranking_guild(GUILD, "2026-01")
        self.assertEqual([(u["username"], u["capitulos"], u["volumes"], u["pontuacao"])
                          for u in r], [("manhwa", 45, 0, 6), ("misto", 105, 1, 4)])

    def test_novel_vale_mais_que_manga(self):
        for item, formato in (("1", "light_novel"), ("2", "novel"), ("3", "manhwa"), ("4", None)):
            sql("INSERT INTO mal_manga_info (manga_id, formato) VALUES (?, ?)", item, formato)
        for usuario, item, cap, vol, pontos in (("ln", "1", 9, 1, 10), ("web", "2", 30, 0, 15), ("manhwa", "3", 30, 0, 4),
                                                ("sem_formato", "4", 9, 1, 2), ("sem_linha", "5", 9, 1, 2)):
            with self.subTest(usuario):
                self.progresso(usuario, item, tipo="manga", cap=cap, vol=vol)
                self.assertEqual(mensal.calcular_estatisticas_usuario(usuario, "2026-01")["pontuacao"], pontos)

    def test_cards_sao_gerados(self):
        """Valores extremos: nome longo, números grandes, tudo zerado e posição de dois dígitos."""
        cheio = dict(username="n" * 60, episodios=12345, episodios_ponderados=23456.7, minutos=599999, capitulos=99999, animes_completos=999,
                     volumes=9999, mangas_completos=999, pontuacao=123456)
        vazio = dict.fromkeys(cheio, 0) | {"username": "ana"}
        for png in (mensal.gerar_cabecalho_mensal(1, 2026, 1, 0), mensal.gerar_cabecalho_mensal(9, 2026, 999, 9999999),
                    mensal.gerar_imagem_ranking([cheio, vazio], 9, 0, 1)):
            self.assertEqual(Image.open(BytesIO(png)).width, mensal._CARD_W)


class TestEnvio(TesteBot):
    def setUp(self):
        super().setUp()
        set_config(GUILD, "canal_mal", 10); self.canal = Canal()
        usuario = lambda n: dict(username=n, episodios=3, episodios_ponderados=3.0, minutos=72, animes_completos=1,  # noqa: E731
                                 capitulos=0, volumes=0, mangas_completos=0, pontuacao=30)
        self.trocar(mensal, "montar_ranking_guild",
                    lambda g, m: [usuario(f"u{n}") for n in range(mensal.USUARIOS_POR_IMAGEM + 1)])   # 2 páginas
        self.trocar(mensal, "gerar_cabecalho_mensal", lambda *a: b"x"); self.trocar(mensal, "gerar_imagem_ranking", lambda *a: b"x")
        self.cog = novo_cog(mensal.MalMensalCog, _enviadas={}, _lock_envio=asyncio.Lock(), bot=NS(
            guilds=[NS(id=GUILD, name="g", members=[NS(id=5, name="cinco")])], wait_until_ready=nada, get_channel=lambda c: self.canal))

    async def rodar(self, *quando):
        class Relogio(datetime):
            @classmethod
            def now(cls, tz=None):
                return datetime(*quando, tzinfo=tz)
        self.trocar(mensal, "datetime", Relogio)
        await mensal.MalMensalCog.monitorar_mensal_loop.coro(self.cog)

    async def test_janela_de_envio(self):
        await self.rodar(2026, 1, 1, 11); await self.rodar(2026, 1, 4, 12); self.assertEqual(self.canal.enviadas, [])
        await self.rodar(2026, 1, 2, 9); self.assertEqual(len(self.canal.enviadas), 3)     # bot desligado no dia 1º
        await self.rodar(2026, 1, 2, 10); self.assertEqual(len(self.canal.enviadas), 3)

    async def test_falha_no_meio_continua_de_onde_parou(self):
        self.canal.falhar = lambda k: erro_http() if len(self.canal.enviadas) == 1 else None
        await self.rodar(2026, 1, 1, 12); self.assertEqual(len(self.canal.enviadas), 1)
        self.canal.falhar = None; await self.rodar(2026, 1, 1, 13)
        self.assertEqual(len(self.canal.arquivos), 3); self.assertEqual(len(set(self.canal.arquivos)), 3)

    def ranking(self, *pontos):
        """Uma conta por pontuação: u1 é do Discord 1, u2 do 2..."""
        for n in range(1, len(pontos) + 1):
            sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, ?, ?)", GUILD, f"u{n}", n)
        self.trocar(mensal, "montar_ranking_guild",
                    lambda g, m: [{"username": f"u{n}", "pontuacao": p} for n, p in enumerate(pontos, 1)])

    def flingers(self):
        return dict(sql("SELECT id, flingers FROM usuarios WHERE guild_id = ?", GUILD))

    def medalhas(self):
        return sql("SELECT discord_id, tipo, referencia FROM perfil_badges ORDER BY tipo")

    async def test_loop_premia_o_top_10_uma_vez_so(self):
        self.ranking(*range(120, 0, -10)); self.jogador(1, flingers=7)      # 12 contas
        await self.rodar(2026, 1, 1, 12); await self.rodar(2026, 1, 1, 13); await self.rodar(2026, 1, 2, 12)
        esperado = {n: (11 - n) * 100 for n in range(1, 11)}; esperado[1] += 7
        self.assertEqual(self.flingers(), esperado)
        self.assertEqual(self.medalhas(), [(1, "mensal_1", "2025-12"), (2, "mensal_2", "2025-12"), (3, "mensal_3", "2025-12")])
        self.assertEqual(sql("SELECT nome FROM usuarios WHERE id = 5"), [("cinco",)])   # registrado com o nome do Discord
        avisos = [k for _, k in self.canal.enviadas if k.get("view")]
        self.assertEqual(len(avisos), 1); self.assertEqual(avisos[0]["allowed_mentions"].users, False)

    async def test_sem_discord_segunda_conta_e_zero_pontos_nao_ganham(self):
        self.ranking(50, 40, 30, 20, 0)
        sql("UPDATE mal_usuarios SET discord = NULL WHERE username = 'u2'")
        sql("UPDATE mal_usuarios SET discord = 1 WHERE username = 'u3'")
        await self.rodar(2026, 1, 1, 12)
        self.assertEqual((self.flingers(), self.medalhas()), ({1: 1000, 4: 700}, [(1, "mensal_1", "2025-12")]))

    async def test_pedido_do_usuario_e_forcar_nao_premiam(self):
        self.ranking(50); self.trocar(mensal, "parse_mes_str", lambda *a: (2025, 12))
        self.trocar(mensal, "mes_anterior", lambda a: (2025, 12))
        await mensal.MalMensalCog.mal_mensal.callback(self.cog, Interacao())
        await mensal.MalMensalCog.mal_mensal_forcar.callback(self.cog, Interacao())
        self.assertEqual((self.flingers(), self.medalhas()), ({}, []))
        enviadas = len(self.canal.arquivos); await self.rodar(2026, 1, 1, 12)     # o loop ainda premia, sem repetir o relatório
        self.assertEqual((self.flingers(), len(self.canal.arquivos)), ({1: 1000}, enviadas))

    async def test_banco_travado_paga_na_volta_seguinte(self):
        self.ranking(50)
        with self.subTest("travado"):
            from unittest import mock
            with mock.patch.object(mensal, "premiar_mes", banco_travado):
                await self.rodar(2026, 1, 1, 12)
            self.assertEqual(self.flingers(), {})
        await self.rodar(2026, 1, 1, 13); self.assertEqual(self.flingers(), {1: 1000})

    async def test_medalha_de_quem_mais_fez_quests(self):
        def quest(tabela, quem, recompensa=10, status="completa", quando="2025-12-10", guild=GUILD):
            medida = "minutos" if tabela == "anime_quests" else "volumes"
            sql(f"INSERT INTO {tabela} (discord_id, guild_id, mal_username, mal_id, titulo, {medida}, recompensa, prazo_dias, "
                "status, criada_em, concluida_em) VALUES (?, ?, 'x', 1, 't', 1, ?, 1, ?, '2025-12-01', ?)",
                quem, guild, recompensa, status, quando)
        self.ranking()
        quest("anime_quests", 1); quest("manga_quests", 1)
        quest("anime_quests", 2, 50); quest("anime_quests", 2, 50)          # empate: ganhou mais flingers
        for _ in range(3):
            quest("anime_quests", 3, status="vencida"); quest("anime_quests", 3, quando="2026-01-01"); quest("anime_quests", 3, guild=888)
        await self.rodar(2026, 1, 1, 12)
        self.assertEqual((self.medalhas(), self.flingers()), ([(2, "quests_mes", "2025-12")], {}))

    def test_badges_agrupam_as_repetidas(self):
        from contextlib import closing
        import sqlite3
        with closing(sqlite3.connect("usuarios.db")) as conn:
            for tipo, mes in (("quests_mes", "2026-01"), ("mensal_1", "2025-12"), ("mensal_1", "2026-02"), ("mensal_1", "2026-02")):
                badges.conceder(conn, 1, GUILD, tipo, mes)
            self.assertEqual([(b.badge.nome, b.vezes, b.ultima) for b in badges.ler_badges(conn, 1, GUILD)],
                             [("1º no mês", 2, "Fev/2026"), ("Mais quests", 1, "Jan/2026")])

    async def test_mes_invalido_avisa(self):
        i = Interacao(); await mensal.MalMensalCog.mal_mensal.callback(self.cog, i, "13/2025")
        self.assertIn("Mês inválido", i.texto)

    async def test_comando_gera_fora_do_loop_e_envia_tudo_em_ordem(self):
        threads = []
        self.trocar(mensal, "gerar_imagem_ranking", lambda *a: threads.append(threading.current_thread()) or b"x")
        i = Interacao(); await mensal.MalMensalCog.mal_mensal.callback(self.cog, i, "01/2026")
        self.assertEqual(i.respostas[-1][2]["file"].filename, "mal_mensal_cabecalho.png")
        self.assertEqual(i.channel.arquivos, ["mal_mensal_1.png", "mal_mensal_2.png"])
        self.assertNotIn(threading.main_thread(), threads)

    async def test_comando_sem_atividade(self):
        self.trocar(mensal, "montar_ranking_guild", lambda g, m: [])
        i = Interacao(); await mensal.MalMensalCog.mal_mensal.callback(self.cog, i, "01/2026")
        self.assertIn("Nenhuma atividade", i.texto)


class TestContagemDePlan(TesteBot):
    def test_conta_por_titulo_tipo_e_status(self):
        for usuario, tipo, item, status in (("a", "anime", 1, "plan_to_watch"), ("b", "anime", 1, "plan_to_watch"),
                                            ("c", "anime", 1, "completed"), ("a", "anime", 2, "completed"),
                                            ("a", "anime", 3, "plan_to_watch"), ("a", "manga", 1, "plan_to_read")):
            na_lista(tipo, item, status, usuario=usuario)
        self.assertEqual(_contar_plan([1, 2], "anime", "plan_to_watch"), {1: 2})   # chaves int; o 3 não foi pedido
        self.assertEqual(_contar_plan([1], "manga", "plan_to_read"), {1: 1})
        self.assertEqual(_contar_plan([], "anime", "plan_to_watch"), {})


class TestModificadores(TesteBot):
    def semana(self, n):
        self.trocar(mods, "_indice_semana", lambda: n)

    def test_genero_nao_repete_dentro_do_ciclo_e_muda_por_servidor(self):
        total = len(mods.GENEROS); vistos, outro = [], []
        for n in range(total):
            self.semana(n); vistos.append(mods.genero_da_semana(GUILD)); outro.append(mods.genero_da_semana(888))
        self.assertEqual(len(set(vistos)), total); self.assertNotEqual(vistos, outro)

    def test_semana_vira_na_segunda(self):
        self.assertEqual(mods.EPOCA.weekday(), 0)
        self.assertEqual((date(2026, 1, 4) - mods.EPOCA).days // 7 + 1, (date(2026, 1, 5) - mods.EPOCA).days // 7)

    def test_pesos_se_multiplicam(self):
        m = mods.Modificadores(genero="Action", decada="2010", temas=("Isekai", "School", "Magic"))
        tudo = titulo(1, genres=["Action"], tags=[{"name": "Isekai", "rank": 90}])
        self.assertEqual(m.peso(tudo), mods.MULT_GENERO_SEMANA * mods.MULT_TEMA_SEMANA * mods.MULT_DECADA_SAZONAL)
        self.assertEqual(m.peso(titulo(1, startDate={"year": None})), 1.0)
        self.assertEqual(m.peso(titulo(1, startDate={"year": 2020}, tags=[{"name": "Isekai", "rank": 10}])), 1.0)

    def test_varios_temas_dao_um_bonus_so(self):
        m = mods.Modificadores(temas=("Isekai", "School", "Magic"))
        dois = titulo(1, tags=[{"name": "School", "rank": 90}, {"name": "Magic", "rank": 70}, {"name": "Isekai", "rank": 10}])
        self.assertEqual(m.peso(dois), mods.MULT_TEMA_SEMANA)
        self.assertEqual(len(m.avisos(dois)), 1); self.assertIn("(Escola, Magia)", m.avisos(dois)[0])

    def test_temas_da_semana_dois_gerais_e_tres_especificos(self):
        gerais = sorted(mods.TEMAS_GERAIS)
        nomes = gerais + [f"T{n:03}" for n in range(100)]; self.trocar(mods, "temas_disponiveis", lambda: nomes)
        vistos = set()
        for n in range(len(nomes)):
            self.semana(n); temas = mods.temas_da_semana(GUILD); vistos.update(temas)
            self.assertEqual([t in mods.TEMAS_GERAIS for t in temas], [True] * 2 + [False] * 3)
            self.assertEqual(len(set(temas)), 5)
        self.assertEqual(vistos, set(nomes))
        for poucos in ([], ["Magic"], ["T1", "T2"]):     # lista de tags incompleta ou indisponível
            self.trocar(mods, "temas_disponiveis", lambda p=poucos: p)
            self.assertEqual(sorted(mods.temas_da_semana(GUILD)), poucos)

    async def test_comando_mostra_todos_os_temas(self):
        self.trocar(mods, "temas_disponiveis", lambda: ["Magic", "School", "Badminton"])
        enviados = []

        async def enviar(*a, embed=None, **k):
            enviados.append(embed)
        i = NS(guild_id=GUILD, response=NS(send_message=enviar))
        await ModificadoresCog.modificadores.callback(NS(), i)
        campo = next(f for f in enviados[0].fields if "Temas" in f.name)
        for nome in ("Badminton", "Magia", "Escola"):
            self.assertIn(f"**{nome}**", campo.value)

    def test_limites_das_decadas(self):
        for chave, dentro, fora in (("60", 1969, 1970), ("70", 1970, 1980), ("2010", 2019, 2020), ("2020", 2020, 2019)):
            m = mods.Modificadores(decada=chave)
            self.assertTrue(m._decada_bate(titulo(1, startDate={"year": dentro})), chave)
            self.assertFalse(m._decada_bate(titulo(1, startDate={"year": fora})), chave)

    def test_tags_adultas_e_spoiler_nao_viram_tema(self):
        self.assertEqual(mods._filtrar_tags([{"name": "A"}, {"name": "B", "isAdult": True},
                                             {"name": "C", "isGeneralSpoiler": True}, {"name": None}]), ["A"])
