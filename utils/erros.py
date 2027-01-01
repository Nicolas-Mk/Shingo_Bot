"""
Tratamento central de erros do bot.

Todo erro sai no console no mesmo formato: categoria, onde (arquivo, linha, função e o
código daquela linha), o que o bot estava fazendo e o caminho das chamadas até lá.

Em um cog:

    from utils.erros import erros

    try:
        ...
    except Exception as e:
        erros.registrar(e, "ao publicar o pedido", guild=guild_id)

O que NÃO precisa de try/except para ser registrado (ver `instalar` e `HandlerConsole`):
comandos, botões/menus/modais, autocomplete, listeners, tasks.loop e tasks esquecidas.

Um `except` que trata uma situação prevista (mensagem já apagada, DM fechada, entrada
inválida do usuário) não deve chamar `registrar`: aquilo não é um erro do bot.
"""
import asyncio
import contextvars
import functools
import json
import linecache
import logging
import os
import re
import sqlite3
import sys
import threading
import time
import traceback
from dataclasses import dataclass
from datetime import datetime
from enum import Enum

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

RAIZ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Um erro igual (mesmo tipo e mesma linha) dentro desta janela sai resumido em uma linha.
JANELA_REPETICAO = 300  # segundos

# Quantos passos do caminho (só arquivos do bot) aparecem no console.
MAX_CAMINHO = 8


class Categoria(Enum):
    """(ícone, nome no console, mensagem para o usuário)"""
    USO        = ("🔹", "USO",        "Não foi possível usar esse comando.")
    INTERACAO  = ("🟠", "INTERAÇÃO",  "A resposta demorou demais e o Discord encerrou a interação.")
    PERMISSAO  = ("🟠", "PERMISSÃO",  "O bot não tem permissão para fazer isso neste canal ou servidor.")
    DISCORD    = ("🟠", "DISCORD",    "O Discord recusou a resposta do bot.")
    REDE       = ("🟡", "REDE",       "Um serviço externo não respondeu. Tente de novo em alguns minutos.")
    BANCO      = ("🔴", "BANCO",      "Houve um problema no banco de dados do bot.")
    ARQUIVO    = ("🔴", "ARQUIVO",    "O bot não conseguiu abrir um arquivo de que precisava.")
    CODIGO     = ("🔴", "CÓDIGO",     "Ocorreu um erro inesperado.")

    @property
    def icone(self) -> str:
        return self.value[0]

    @property
    def nome(self) -> str:
        return self.value[1]

    @property
    def mensagem(self) -> str:
        return self.value[2]


class ErroServicoExterno(RuntimeError):
    """Uma API externa (AniList, MAL...) falhou depois de todas as tentativas."""


# Códigos do Discord: interação expirada, webhook inexistente, interação já respondida e
# token de interação vencido (15 min).
_CODIGOS_INTERACAO = {10062, 10015, 40060, 50027}

# A primeira linha que casar decide a categoria (as mais específicas vêm antes).
_REGRAS: tuple[tuple[tuple[type[BaseException], ...], Categoria], ...] = (
    ((app_commands.CheckFailure, app_commands.TransformerError, app_commands.CommandNotFound), Categoria.USO),
    ((discord.InteractionResponded,), Categoria.INTERACAO),
    ((discord.Forbidden,), Categoria.PERMISSAO),
    ((sqlite3.Error,), Categoria.BANCO),
    ((ErroServicoExterno, aiohttp.ClientError, asyncio.TimeoutError, ConnectionError), Categoria.REDE),
    ((discord.DiscordException,), Categoria.DISCORD),
    ((json.JSONDecodeError,), Categoria.REDE),
    ((OSError,), Categoria.ARQUIVO),
)


def erro_original(erro: BaseException) -> BaseException:
    """Tira os embrulhos do discord.py (CommandInvokeError etc.) e devolve o erro de verdade."""
    while isinstance(getattr(erro, "original", None), BaseException):
        erro = erro.original
    return erro


def classificar(erro: BaseException) -> Categoria:
    erro = erro_original(erro)
    if isinstance(erro, discord.HTTPException) and erro.code in _CODIGOS_INTERACAO:
        return Categoria.INTERACAO
    for tipos, categoria in _REGRAS:
        if isinstance(erro, tipos):
            return categoria
    return Categoria.CODIGO


# ──────────────────────────────────────────────
#  Segredos
# ──────────────────────────────────────────────

_PARAMETRO_SECRETO = re.compile(r"(?i)\b(appid|api_?key|key|token|client_id|client_secret|secret)=[^&\s'\")]+")
_NOME_SECRETO = re.compile(r"(?i)TOKEN|SECRET|CHAVE|PASSWORD|API|KEY|CLIENT_ID")
_TOKEN_WEBHOOK = re.compile(r"(/webhooks/\d+/)[\w\-.]+")


def ocultar_segredos(texto: str) -> str:
    """Mascara chaves de API: erros HTTP costumam trazer a URL inteira na mensagem."""
    texto = _PARAMETRO_SECRETO.sub(r"\1=***", texto)
    texto = _TOKEN_WEBHOOK.sub(r"\1***", texto)
    for nome, valor in os.environ.items():
        if len(valor) >= 16 and _NOME_SECRETO.search(nome) and valor in texto:
            texto = texto.replace(valor, "***")
    return texto


# ──────────────────────────────────────────────
#  Localização
# ──────────────────────────────────────────────

@dataclass(frozen=True)
class Local:
    arquivo: str
    linha: int
    funcao: str
    codigo: str
    do_bot: bool

    def __str__(self) -> str:
        return f"{self.arquivo}:{self.linha} em {self.funcao}()"


def _local(arquivo: str, linha: int, funcao: str) -> Local:
    completo = os.path.abspath(arquivo)
    do_bot = (
        completo.startswith(RAIZ + os.sep)
        and "site-packages" not in completo
        and not completo.startswith(sys.prefix)
        and completo != os.path.abspath(__file__)
    )
    nome = os.path.relpath(completo, RAIZ).replace("\\", "/") if do_bot else os.path.basename(arquivo)
    return Local(nome, linha, funcao, linecache.getline(completo, linha).strip(), do_bot)


def _caminho(erro: BaseException) -> list[Local]:
    """Chamadas até o erro, da mais externa para a mais interna."""
    return [
        _local(q.f_code.co_filename, linha, q.f_code.co_name)
        for q, linha in traceback.walk_tb(erro.__traceback__)
    ]


def _quem_chamou() -> Local:
    quadro = sys._getframe(1)
    while quadro.f_back and os.path.abspath(quadro.f_code.co_filename) == os.path.abspath(__file__):
        quadro = quadro.f_back
    return _local(quadro.f_code.co_filename, quadro.f_lineno, quadro.f_code.co_name)


# ──────────────────────────────────────────────
#  Contexto da interação
# ──────────────────────────────────────────────

# Comando em execução: preenchido na entrada de cada comando, para um `except` lá no fundo
# (ex.: em anime_utils) também mostrar qual comando estava rodando.
_contexto_atual: contextvars.ContextVar[dict] = contextvars.ContextVar("contexto_erro", default={})


def contexto_da_interacao(interaction: discord.Interaction) -> dict:
    contexto = {}
    comando = interaction.command
    if comando is not None:
        contexto["comando"] = f"/{comando.qualified_name}"
    contexto["usuário"] = f"{interaction.user} ({interaction.user.id})"
    if interaction.guild_id is None:
        contexto["servidor"] = "mensagem direta"
    else:
        nome = interaction.guild.name if interaction.guild else "?"
        contexto["servidor"] = f"{nome} ({interaction.guild_id})"
    return contexto


class TratadorErros:
    """Classifica, localiza e mostra os erros. Use a instância `erros` deste módulo."""

    def __init__(self):
        self._vistos: dict[tuple, tuple[float, int]] = {}
        self._trava = threading.Lock()   # o registro também é chamado de asyncio.to_thread

    # ── Registro ──────────────────────────────

    def registrar(self, erro: BaseException, acao: str = "", **contexto) -> Categoria:
        """
        Mostra o erro no console. `acao` diz o que o bot estava fazendo e `contexto` traz os
        dados úteis para investigar (guild=..., usuario=..., item=...). Nunca lança exceção.
        """
        erro = erro_original(erro)
        categoria = classificar(erro)
        # O mesmo erro pode subir por mais de um caminho (handler do cog, log da lib, task).
        if getattr(erro, "_ja_registrado", False):
            return categoria
        try:
            erro._ja_registrado = True
        except AttributeError:
            pass
        try:
            texto = self._formatar(erro, categoria, acao, {**_contexto_atual.get(), **contexto})
        except Exception as falha:
            texto = f"🔴 [CÓDIGO] {type(erro).__name__}: {erro} (e o tratador falhou ao formatar: {falha!r})"
        print(ocultar_segredos(texto), flush=True)
        return categoria

    def _formatar(self, erro: BaseException, categoria: Categoria, acao: str, contexto: dict) -> str:
        caminho = _caminho(erro)
        do_bot = [l for l in caminho if l.do_bot]
        # Onde o CÓDIGO DO BOT falhou; um erro só de biblioteca aponta para quem registrou.
        onde = do_bot[-1] if do_bot else _quem_chamou()
        if not onde.do_bot and caminho:
            onde = caminho[-1]

        mensagem = str(erro).strip() or "(sem mensagem)"
        titulo = f"{categoria.icone} [{categoria.nome}] {datetime.now():%d/%m %H:%M:%S} · {type(erro).__name__}: {mensagem}"
        detalhes = " · ".join(f"{k}={v}" for k, v in contexto.items() if v is not None)

        vezes = self._contar((type(erro), onde.arquivo, onde.linha))
        if vezes > 1:
            partes = [f"{titulo} — {onde} (repetido, {vezes}ª vez)", acao, detalhes]
            return " | ".join(p for p in partes if p)

        linhas = [titulo, f"   Onde:     {onde}"]
        if onde.codigo:
            linhas.append(f"   Código:   {onde.codigo}")
        if acao:
            linhas.append(f"   Ação:     {acao}")
        if detalhes:
            linhas.append(f"   Contexto: {detalhes}")
        if caminho and not caminho[-1].do_bot:
            linhas.append(f"   Lançado:  {caminho[-1]} (biblioteca)")
        if len(do_bot) > 1:
            passos = [f"{l.arquivo}:{l.linha} {l.funcao}()" for l in do_bot[-MAX_CAMINHO:]]
            linhas.append("   Caminho:  " + " → ".join(passos))
        causa = erro.__cause__ or (None if erro.__suppress_context__ else erro.__context__)
        if causa is not None and causa is not erro:
            origem = next((f" em {l}" for l in reversed(_caminho(causa)) if l.do_bot), "")
            linhas.append(f"   Causa:    {type(causa).__name__}: {causa}{origem}")
        return "\n".join(linhas)

    def _contar(self, chave: tuple) -> int:
        """Quantas vezes seguidas o erro apareceu, cada uma a menos de JANELA_REPETICAO da anterior."""
        agora = time.monotonic()
        with self._trava:
            self._vistos = {k: v for k, v in self._vistos.items() if agora - v[0] < JANELA_REPETICAO}
            vezes = self._vistos.get(chave, (0, 0))[1] + 1
            self._vistos[chave] = (agora, vezes)
        return vezes

    # ── Tasks soltas ──────────────────────────

    def loop_resistente(self, func):
        """
        Mantém um tasks.loop vivo: registra o erro do ciclo e deixa o próximo rodar no horário.
        Sem isso, um único "database is locked" encerra o loop até o bot reiniciar.

            @tasks.loop(minutes=5)
            @erros.loop_resistente
            async def meu_loop(self): ...
        """
        @functools.wraps(func)
        async def ciclo(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except Exception as e:
                self.registrar(e, f"Erro em um ciclo de {func.__name__} (o loop continua no próximo)")
        return ciclo

    def vigiar(self, task: asyncio.Task, acao: str) -> asyncio.Task:
        """Registra o erro de uma task de asyncio.create_task, que senão morreria calada."""
        def ao_terminar(t: asyncio.Task):
            if not t.cancelled() and t.exception():
                self.registrar(t.exception(), acao)
        task.add_done_callback(ao_terminar)
        return task

    # ── Resposta ao usuário ───────────────────

    @staticmethod
    def mensagem_usuario(erro: BaseException) -> str:
        """Texto para o usuário. Nunca inclui o texto do erro, que pode ter dados internos."""
        erro = erro_original(erro)
        if isinstance(erro, app_commands.CommandOnCooldown):
            return f"⏳ Aguarde {erro.retry_after:.0f}s para usar de novo."
        if isinstance(erro, app_commands.MissingPermissions):
            return "❌ Você não tem permissão para usar este comando."
        if isinstance(erro, app_commands.NoPrivateMessage):
            return "❌ Este comando só pode ser usado dentro de um servidor."
        if isinstance(erro, app_commands.TransformerError):
            return "❌ Não encontrei o que você informou (a pessoa ainda está no servidor?)."
        if isinstance(erro, app_commands.CommandNotFound):
            return "❌ Este comando não existe mais. Reinicie o Discord para atualizar a lista."
        return f"❌ {classificar(erro).mensagem} O erro foi registrado."

    async def responder(self, interaction: discord.Interaction, texto: str):
        """Avisa quem usou o comando ou botão, tenha a interação sido respondida ou não."""
        try:
            if interaction.response.is_done():
                await interaction.followup.send(texto, ephemeral=True)
            else:
                await interaction.response.send_message(texto, ephemeral=True)
        except (discord.HTTPException, aiohttp.ClientError):
            pass   # interação expirada ou sem rede: o erro original já está no console

    async def tratar_interacao(self, interaction: discord.Interaction, erro: BaseException, acao: str = ""):
        """Registra (se for erro do bot) e avisa o usuário."""
        if classificar(erro) is Categoria.USO:
            # Uso indevido, não defeito. Só a falta de permissão deixa rastro no console.
            if isinstance(erro, app_commands.MissingPermissions):
                c = contexto_da_interacao(interaction)
                print(f"🔹 [USO] Sem permissão para {c.get('comando')}: {c['usuário']} em {c['servidor']}")
        else:
            self.registrar(erro, acao, **contexto_da_interacao(interaction))
        await self.responder(interaction, self.mensagem_usuario(erro))

    # ── Instalação ────────────────────────────

    def instalar(self, bot):
        """Liga o tratador aos comandos, componentes e listeners do bot."""
        async def ao_entrar(interaction: discord.Interaction) -> bool:
            _contexto_atual.set(contexto_da_interacao(interaction))
            return True

        async def erro_comando(interaction: discord.Interaction, erro: app_commands.AppCommandError):
            await self.tratar_interacao(interaction, erro)

        async def erro_view(view, interaction: discord.Interaction, erro: Exception, item):
            rotulo = getattr(item, "label", None) or getattr(item, "placeholder", None) or type(item).__name__
            await self.tratar_interacao(interaction, erro, f"componente '{rotulo}' de {type(view).__name__}")

        async def erro_modal(modal, interaction: discord.Interaction, erro: Exception):
            await self.tratar_interacao(interaction, erro, f"formulário {type(modal).__name__}")

        async def erro_evento(evento: str, *args, **kwargs):
            self.registrar(sys.exc_info()[1], f"evento {evento}")

        iniciar_loop = tasks.Loop.start

        def iniciar_vigiado(loop: tasks.Loop, *args, **kwargs):
            # A task do loop fica guardada nele, então um erro no before_loop (que não passa
            # pelo .error) nem viraria aviso do asyncio: o loop morreria calado.
            return self.vigiar(
                iniciar_loop(loop, *args, **kwargs), f"LOOP PAROU: {loop.coro.__name__}"
            )

        tasks.Loop.start = iniciar_vigiado
        bot.tree.interaction_check = ao_entrar
        bot.tree.error(erro_comando)
        bot.on_error = erro_evento
        # Padrão de todas as views e modais; uma subclasse ainda pode definir o seu on_error.
        discord.ui.View.on_error = erro_view
        discord.ui.LayoutView.on_error = erro_view
        discord.ui.Modal.on_error = erro_modal


class HandlerConsole(logging.StreamHandler):
    """
    Handler de log do bot.run: todo registro com exceção vira um erro padronizado. É por aqui
    que chegam os que só a biblioteca vê: tasks.loop, autocomplete, on_timeout de views e
    tasks esquecidas ("Task exception was never retrieved"). O resto sai como log normal.
    """

    def emit(self, record: logging.LogRecord):
        if record.exc_info and record.exc_info[1] is not None:
            erros.registrar(record.exc_info[1], self._acao(record))
        else:
            super().emit(record)

    @staticmethod
    def _acao(record: logging.LogRecord) -> str:
        texto = record.getMessage().splitlines()[0]
        if texto.startswith("Unhandled exception in internal background task"):
            return f"LOOP PAROU: {record.args[0]} não roda mais até reiniciar (a menos que o cog o reinicie)"
        return texto


erros = TratadorErros()
