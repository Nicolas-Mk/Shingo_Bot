"""
Base dos testes: banco temporário por teste, internet bloqueada e objetos falsos do Discord.

O bot abre "usuarios.db" pela pasta atual. Por isso cada teste entra em uma pasta temporária
com um banco novo, criado pelas migrations de verdade. O banco real nunca é aberto.
"""
import asyncio
import atexit
import gc
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest import mock

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if RAIZ not in sys.path:
    sys.path.insert(0, RAIZ)

import discord  # noqa: E402

GUILD = 777
ANA, BIA, CAIO = 1, 2, 3   # ids de jogadores

_modelo: str | None = None   # banco vazio já migrado, copiado para cada teste


def _banco_modelo() -> str:
    global _modelo
    if _modelo is None:
        from migrations.runner import rodar_migrations
        pasta = tempfile.mkdtemp(prefix="shingo_modelo_")
        antes = os.getcwd()
        os.chdir(pasta)
        try:
            rodar_migrations()
        finally:
            os.chdir(antes)
        gc.collect()
        _modelo = os.path.join(pasta, "usuarios.db")
        atexit.register(shutil.rmtree, pasta, True)
    return _modelo


def _sem_internet(*_, **__):
    raise AssertionError("O teste tentou acessar a internet. Simule essa chamada.")


def sql(comando: str, *args) -> list[tuple]:
    """Roda um comando no banco do teste e devolve as linhas."""
    conn = sqlite3.connect("usuarios.db")
    try:
        linhas = conn.execute(comando, args).fetchall()
        conn.commit()
        return linhas
    finally:
        conn.close()


def iso(**delta) -> str:
    """Data UTC em ISO, deslocada de agora. Ex.: iso(days=-1)."""
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat(timespec="seconds")


def erro_http(codigo: int = 0, status: int = 500) -> discord.HTTPException:
    classe = {403: discord.Forbidden, 404: discord.NotFound}.get(status, discord.HTTPException)
    return classe(NS(status=status, reason="teste"), {"code": codigo, "message": "teste"})


def banco_travado(*_, **__):
    raise sqlite3.OperationalError("database is locked")


async def nada(*_, **__):
    return None


class Pessoa:
    """Membro do Discord."""

    def __init__(self, uid: int = ANA, bot: bool = False):
        self.id, self.bot = uid, bot
        self.name = self.display_name = f"pessoa{uid}"
        self.discriminator = "0"
        self.mention = f"<@{uid}>"
        self.display_avatar = NS(url="https://exemplo/avatar.png")
        self.guild_permissions = NS(administrator=True)
        self.dms: list = []
        self.dm_fechada = False

    def __eq__(self, outro):
        return getattr(outro, "id", None) == self.id

    def __hash__(self):
        return self.id

    def __str__(self):
        return self.name

    async def send(self, *args, **kwargs):
        if self.dm_fechada:
            raise erro_http(50007, 403)
        self.dms.append((args, kwargs))


class Canal:
    """Canal de texto: guarda o que foi enviado. `falhar` recebe os kwargs e devolve um erro ou None."""

    def __init__(self, cid: int = 10, falhar=None):
        self.id, self.mention, self.falhar = cid, f"<#{cid}>", falhar
        self.enviadas: list[tuple[tuple, dict]] = []
        self.apagadas: list[int] = []

    async def send(self, *args, **kwargs):
        erro = self.falhar(kwargs) if self.falhar else None
        if erro:
            raise erro
        self.enviadas.append((args, kwargs))
        mid = len(self.enviadas)

        async def apagar():
            self.apagadas.append(mid)
        return NS(id=mid, delete=apagar, edit=nada, channel=self)

    @property
    def arquivos(self) -> list[str]:
        return [k["file"].filename for _, k in self.enviadas if k.get("file")]


class Interacao:
    """
    Interação falsa. `falhar` lista as respostas que dão erro:
    "defer", "send", "edit", "followup" (só com view), "original" e "mensagem".
    `validar(kwargs)` pode levantar um erro para imitar uma recusa do Discord.
    """

    def __init__(self, usuario: Pessoa | None = None, falhar=(), validar=None):
        self.user = usuario or Pessoa()
        self.guild_id, self.guild = GUILD, NS(id=GUILD, name="Servidor")
        self.falhar, self.validar = set(falhar), validar
        self.respostas: list[tuple[str, tuple, dict]] = []
        self.channel = Canal()
        self.response = NS(defer=self._r("defer"), send_message=self._r("send"),
                           edit_message=self._r("edit"), send_modal=self._r("modal"))
        self.followup = NS(send=self._r("followup"))
        self.edit_original_response = self._r("original")
        self.message = NS(id=5, edit=self._r("mensagem"), channel=self.channel)

    def _r(self, nome):
        async def responder(*args, **kwargs):
            await asyncio.sleep(0)   # dá a vez, como uma chamada de rede de verdade
            if nome in self.falhar and not (nome == "followup" and "view" not in kwargs):
                raise erro_http(10062, 404)
            if self.validar:
                self.validar(kwargs)
            self.respostas.append((nome, args, kwargs))
            return self.message
        return responder

    async def original_response(self):
        return self.message

    @property
    def texto(self) -> str:
        """Tudo que o usuário leu: textos, embeds e componentes."""
        partes = []
        for _, args, k in self.respostas:
            partes += [str(a) for a in args] + [str(k.get("content") or "")]
            for e in k.get("embeds") or ([k["embed"]] if k.get("embed") else []):
                partes += [e.title or "", e.description or "", e.footer.text or ""]
                partes += [f"{f.name} {f.value}" for f in e.fields]
            view = k.get("view")
            if isinstance(view, discord.ui.LayoutView):
                partes += [c.content for c in view.walk_children() if hasattr(c, "content")]
        return "\n".join(partes)

    @property
    def view(self):
        return next((k["view"] for _, _, k in reversed(self.respostas) if k.get("view")), None)


async def tentar(coro):
    """Roda como o discord.py faz: um erro no comando não derruba o resto. Devolve o erro."""
    try:
        return await coro
    except Exception as e:
        return e


def novo_cog(classe, **atributos):
    """Cog sem __init__ (que iniciaria loops e sessões), só com os atributos do teste."""
    cog = classe.__new__(classe)
    for nome, valor in atributos.items():
        setattr(cog, nome, valor)
    return cog


class TesteBot(unittest.IsolatedAsyncioTestCase):
    """Cada teste começa com um banco vazio, já migrado."""

    def setUp(self):
        self._pasta_antiga = os.getcwd()
        pasta = tempfile.mkdtemp(prefix="shingo_teste_")
        shutil.copy(_banco_modelo(), os.path.join(pasta, "usuarios.db"))
        os.chdir(pasta)
        self.addCleanup(self._limpar, pasta)

        self.trocar("aiohttp.ClientSession._request", _sem_internet)
        self.trocar("urllib.request.urlopen", _sem_internet)

        # sem esperas reais entre as tentativas de gravação
        from utils import banco
        dormir = asyncio.sleep
        self.trocar("utils.banco.asyncio", NS(sleep=lambda s: dormir(0), to_thread=asyncio.to_thread))
        self.banco = banco

    def _limpar(self, pasta):
        os.chdir(self._pasta_antiga)
        gc.collect()   # o Windows não apaga o banco enquanto houver conexão aberta
        shutil.rmtree(pasta, ignore_errors=True)

    def trocar(self, alvo, novo, *resto):
        """mock.patch até o fim do teste: trocar("modulo.nome", valor) ou trocar(objeto, "nome", valor)."""
        p = mock.patch(alvo, novo) if not resto else mock.patch.object(alvo, novo, *resto)
        self.addCleanup(p.stop)
        return p.start()

    # ── jogadores ──
    def jogador(self, uid: int = ANA, flingers: int = 0, banco: int = 0, **colunas) -> Pessoa:
        campos = {"id": uid, "guild_id": GUILD, "nome": f"pessoa{uid}", "discriminator": "0",
                  "data_registro": "2025-01-01", "flingers": flingers, "banco": banco, **colunas}
        sql(f"INSERT INTO usuarios ({', '.join(campos)}) VALUES ({', '.join('?' * len(campos))})",
            *campos.values())
        return Pessoa(uid)

    def saldo(self, uid: int = ANA) -> tuple[int, int]:
        """(carteira, banco)"""
        return sql("SELECT flingers, banco FROM usuarios WHERE id = ? AND guild_id = ?", uid, GUILD)[0]

    def carteira(self, uid: int = ANA) -> int:
        return self.saldo(uid)[0]
