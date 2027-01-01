"""Mensagens do Markov: sem autor nem canal, e com o texto criptografado."""
import importlib.util
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import mock

from cryptography.fernet import Fernet

from tests.base import GUILD, RAIZ, Canal, Pessoa, TesteBot, novo_cog, sql

from cogs.markov_cog import ORDEM, MarkovCog, ModeloMarkov
from utils.cripto import VARIAVEL, ChaveAusente, criptografar, descriptografar

SEGREDO = "frase muito particular da Ana"


def _migration():
    caminho = os.path.join(RAIZ, "migrations", "V039__criptografar_mensagens.py")
    spec = importlib.util.spec_from_file_location("v039", caminho)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


class ComChave(TesteBot):
    def setUp(self):
        super().setUp()
        self.usar_chave(Fernet.generate_key().decode())

    def usar_chave(self, chave: str):
        p = mock.patch.dict(os.environ, {VARIAVEL: chave})
        p.start()
        self.addCleanup(p.stop)

    def no_arquivo(self, texto: str) -> bool:
        """O texto aparece em algum lugar do banco, inclusive em espaço livre e no -wal?"""
        return any(texto.encode() in p.read_bytes() for p in Path(".").glob("usuarios.db*"))


class TestMarkovGuardaCriptografado(ComChave):
    def mensagem(self, texto):
        return NS(content=texto, author=Pessoa(), channel=Canal(), guild=NS(id=GUILD),
                  created_at=datetime(2026, 12, 27, tzinfo=timezone.utc))

    def lidas(self) -> int:
        modelo = ModeloMarkov(ordem=ORDEM)
        MarkovCog._carregar_historico(self.cog, GUILD, modelo)
        return modelo.total_treinadas

    def setUp(self):
        super().setUp()
        self.cog = novo_cog(MarkovCog, _modelos={})

    async def test_grava_criptografado_e_le_de_volta(self):
        await self.cog.on_message(self.mensagem(SEGREDO))
        (cifrado, data), = sql("SELECT mensagem, data_envio FROM mensagens")
        self.assertEqual((descriptografar(cifrado), data), (SEGREDO, "2026-12-27 00:00:00"))
        self.assertFalse(self.no_arquivo(SEGREDO))
        self.assertEqual(self.lidas(), 1)

    def test_sem_chave_nao_grava_texto_aberto(self):
        self.usar_chave("")
        self.cog._salvar(self.mensagem(SEGREDO))
        self.assertEqual(sql("SELECT * FROM mensagens"), [])

    def test_outra_chave_ignora_as_antigas_e_segue_com_as_novas(self):
        self.cog._salvar(self.mensagem(SEGREDO))
        self.usar_chave(Fernet.generate_key().decode())
        self.cog._salvar(self.mensagem("mensagem nova depois da troca"))
        self.assertEqual(self.lidas(), 1)

    async def test_markov_treinar_tambem_criptografa(self):
        from tests.base import Interacao
        canal = Canal()

        async def history(**_):
            yield self.mensagem(SEGREDO)
        canal.history = history
        await MarkovCog.markov_treinar.callback(self.cog, Interacao(), canal, 10)
        self.assertEqual([descriptografar(r[0]) for r in sql("SELECT mensagem FROM mensagens")], [SEGREDO])


class TestMigration(ComChave):
    def setUp(self):
        super().setUp()
        sql("DROP TABLE mensagens")
        sql("""CREATE TABLE mensagens (id INTEGER PRIMARY KEY AUTOINCREMENT, usuario_id INTEGER NOT NULL,
               mensagem TEXT NOT NULL, canal TEXT, data_envio TEXT, guild_id INTEGER,
               FOREIGN KEY (usuario_id) REFERENCES usuarios(id))""")
        sql("CREATE INDEX idx_mensagens_guild ON mensagens (guild_id)")
        with closing(sqlite3.connect("usuarios.db")) as conn, conn:
            conn.executemany(
                "INSERT INTO mensagens (usuario_id, mensagem, canal, data_envio, guild_id) VALUES (1, ?, ?, 'd', ?)",
                [(f"{SEGREDO} {i}", "canal-secreto", GUILD) for i in range(1, 301)])
        sql("DELETE FROM mensagens WHERE id <= 100")   # as apagadas continuam no espaço livre
        self.assertTrue(self.no_arquivo(SEGREDO))

    def migrar(self):
        with closing(sqlite3.connect("usuarios.db")) as conn:
            _migration().upgrade(conn)

    def test_converte_tudo_e_nao_deixa_texto_no_arquivo(self):
        sql("PRAGMA journal_mode=WAL")   # como no banco real
        self.migrar()
        self.assertEqual([r[1] for r in sql("PRAGMA table_info(mensagens)")],
                         ["id", "guild_id", "mensagem", "data_envio"])
        linhas = sql("SELECT id, mensagem, data_envio, guild_id FROM mensagens ORDER BY id")
        self.assertEqual([(i, descriptografar(m), d, g) for i, m, d, g in linhas],
                         [(i, f"{SEGREDO} {i}", "d", GUILD) for i in range(101, 301)])
        self.assertFalse(self.no_arquivo(SEGREDO) or self.no_arquivo("canal-secreto"))

    def test_sem_chave_para_sem_mudar_nada(self):
        self.usar_chave("")
        with self.assertRaises(ChaveAusente):
            self.migrar()
        self.assertEqual(sql("SELECT COUNT(*), MIN(mensagem) FROM mensagens WHERE usuario_id = 1"),
                         [(200, f"{SEGREDO} 101")])

    def test_repetir_nao_criptografa_duas_vezes(self):
        self.migrar(); self.migrar()
        self.assertEqual(descriptografar(sql("SELECT mensagem FROM mensagens WHERE id = 150")[0][0]), f"{SEGREDO} 150")


class TestChave(ComChave):
    def test_chave_invalida_nao_aparece_no_erro(self):
        self.usar_chave("chave-errada")
        with self.assertRaises(ChaveAusente) as erro:
            criptografar("oi")
        self.assertNotIn("chave-errada", str(erro.exception))

    def test_chave_e_mascarada_no_console(self):
        from utils.erros import ocultar_segredos
        self.assertNotIn(os.environ[VARIAVEL], ocultar_segredos(f"falhou com {os.environ[VARIAVEL]}"))
