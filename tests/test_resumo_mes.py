"""Resumo do mês: dados do card e imagem."""
import json
from io import BytesIO

from PIL import Image

from tests.base import ANA, BIA, CAIO, GUILD, Interacao, TesteBot, nada, sql

import cogs.mal_visual as v
import cogs.resumo_mes as resumo

MES = "2026-01"


class TestResumo(TesteBot):
    def setUp(self):
        super().setUp()
        for nome, dono in (("ana", ANA), ("ana2", ANA), ("bia", BIA), ("caio", CAIO)):
            sql("INSERT INTO mal_usuarios (guild_id, username, discord) VALUES (?, ?, ?)", GUILD, nome, dono)

    def nota(self, usuario, item, nota, tipo="anime"):
        sql("INSERT INTO mal_snapshots (username, tipo, item_id, snapshot) VALUES (?, ?, ?, ?)",
            usuario, tipo, item, json.dumps({"status": "completed", "score": nota}))

    def item(self, item, nota=0, tipo="anime", ep=0, cap=0, duracao=24, mes=MES):
        sql("INSERT INTO mal_progresso_historico (username, tipo, item_id, mes_referencia, episodios_mes, capitulos_mes, "
            "duracao_ep_min) VALUES ('ana', ?, ?, ?, ?, ?, ?)", tipo, item, mes, ep, cap, duracao)
        self.nota("ana", item, nota, tipo)

    def dados(self):
        return resumo._coletar_dados("ana", MES, GUILD)

    def test_tempo_assistido(self):
        self.item("1", ep=5); self.item("2", ep=1, duracao=100); self.item("3", ep=9, duracao=0)
        self.item("4", ep=50, mes="2025-12"); self.item("5", tipo="manga", cap=9)
        self.assertEqual(self.dados()["minutos"], 220)
        self.assertEqual([resumo._formatar_tempo(m) for m in (0, 45, 120, 220)], ["0min", "45min", "2h", "3h 40min"])

    def test_generos_contam_titulos_com_atividade(self):
        for gid, nome in ((901, "GenA"), (902, "GenB")):
            sql("INSERT INTO mal_generos (id, nome) VALUES (?, ?)", gid, nome)
        self.trocar(resumo, "ROTULO_GENERO", {"GenA": "Gênero A"})   # GenB não tem rótulo, como Hentai
        self.item("1", ep=1); self.item("2", ep=1); self.item("3", nota=8); self.item("4", ep=1)
        self.item("1", tipo="manga", cap=3)
        for tipo, item, gid in (("anime", "1", 901), ("anime", "1", 902), ("anime", "2", 902), ("anime", "3", 901),
                                ("manga", "1", 901)):
            sql(f"INSERT INTO mal_{tipo}_generos ({tipo}_id, genero_id) VALUES (?, ?)", item, gid)
        self.assertEqual(self.dados()["generos"], [("Gênero A", 67)])   # 2 de 3; o item 4 não tem gênero

    def test_quests_do_mes_e_do_servidor(self):
        self.item("1", ep=1)
        for guild, usuario, status, quando in ((GUILD, "ana", "completa", "2026-01-31T10:00:00+00:00"),
                                               (GUILD, "ana", "completa", "2026-02-01T10:00:00+00:00"),
                                               (GUILD, "ana", "aceita", None), (GUILD, "bia", "completa", "2026-01-05"),
                                               (888, "ana", "completa", "2026-01-05")):
            for tabela, medida in (("anime_quests", "minutos"), ("manga_quests", "volumes")):
                sql(f"INSERT INTO {tabela} (discord_id, guild_id, mal_username, mal_id, titulo, {medida}, recompensa, "
                    "prazo_dias, status, criada_em, concluida_em) VALUES (1, ?, ?, 1, 't', 1, 1500, 1, ?, '2026-01-01', ?)",
                    guild, usuario, status, quando)
        d = self.dados()
        self.assertEqual((d["quests"], d["flingers_quests"]), (2, 3000))

    def test_nota_mais_diferente(self):
        self.item("1", nota=9, ep=1); self.item("2", nota=3, ep=1); self.item("3", nota=1, ep=1)
        self.item("4", nota=1)   # só trocou a nota: não conta
        for u in ("bia", "caio"):
            self.nota(u, "1", 8); self.nota(u, "2", 8); self.nota(u, "4", 10)
        self.nota("ana2", "3", 10); self.nota("bia", "3", 10)   # outra conta da Ana não vale: sobra uma nota só
        d = self.dados()["nota_diferente"]
        self.assertEqual((d["item_id"], d["score"], d["media"]), ("2", 3, 8))

    def test_sem_comparacao_ou_atividade(self):
        self.item("1", nota=9)
        self.assertIsNone(self.dados())
        self.item("2", nota=9, ep=1)
        self.assertIsNone(self.dados()["nota_diferente"])

    async def test_comando_gera_o_card(self):
        async def titulos(tipo, ids):
            return {i: "Título " * 30 for i in ids}
        self.trocar(resumo, "_buscar_info_mal", nada); self.trocar(resumo, "obter_titulos", titulos)
        self.item("1", nota=9, ep=1); self.item("2", nota=8, ep=1); self.item("3", nota=8, ep=1)
        self.item("4", nota=2, ep=1)   # fora do top 3
        for u in ("bia", "caio"):
            self.nota(u, "4", 9)
        i = Interacao()
        await resumo.ResumoMesCog.resumo_mes.callback(None, i, "ANA", "01/2026")
        arquivo = i.respostas[-1][2]["file"]
        self.assertEqual(Image.open(BytesIO(arquivo.fp.read())).width, v._CARD_W)

    def test_card_sem_notas_nem_generos(self):
        self.item("1", ep=1)
        self.assertTrue(resumo.gerar_imagem_resumo("ana", None, 1, 2026, self.dados()))
