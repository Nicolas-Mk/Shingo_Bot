import discord
from discord.ext import commands
from discord import app_commands

# ──────────────────────────────────────────────────────────────────
#  /ajuda — central de ajuda com menu de categorias
# ──────────────────────────────────────────────────────────────────
#
# Os nomes/descrições dos comandos são puxados AO VIVO da árvore de
# comandos do bot (bot.tree) — este arquivo só define o AGRUPAMENTO por
# categoria (lista de nomes) e um texto de contexto por categoria. Assim,
# se a descrição de um comando mudar no cog original, a ajuda atualiza
# sozinha, sem precisar editar duas vezes.
#
# Cada entrada de HELP_CATEGORIAS:
#   emoji    -> usado no título da categoria e na opção do menu
#   titulo   -> nome da categoria
#   resumo   -> uma linha, usada na página "Visão geral"
#   nota     -> texto opcional sobre recursos passivos dessa categoria
#               (coisas que acontecem sozinhas, sem comando — ex.: XP de
#               call, desafios de digitação automáticos)
#   comandos -> nomes dos slash commands, na ordem que devem aparecer
#               (comandos [Admin] ficam no fim da lista de cada categoria;
#               a tag [Admin] já vem embutida na própria descrição)
#
# Ao criar um comando novo, basta adicionar o nome na categoria certa aqui.
#
# Limites do Discord a ter em mente: um embed aceita no máximo 25 campos (um por
# comando) e o menu de categorias no máximo 25 opções.

HELP_CATEGORIAS: dict[str, dict] = {
    "economia": {
        "emoji": "💰",
        "titulo": "Economia",
        "resumo": "Flingers, trabalho, roubo e desafios de digitação.",
        "nota": (
            "O bot também posta desafios de digitação aleatórios no canal "
            "configurado (`/config_canal`) — quem digitar certo primeiro "
            "ganha flingers."
        ),
        "comandos": [
            "saldo", "trabalhar", "depositar", "sacar", "roubar",
            "transferir_flingers", "topflingers", "status_gerador",
            "admin_add_flingers", "admin_remove_flingers",
        ],
    },
    "loja": {
        "emoji": "🛍️",
        "titulo": "Loja",
        "resumo": "Navegue pela loja em categorias, compre e use itens com seus flingers.",
        "nota": (
            "A loja é organizada em **categorias e subcategorias**, tantas quanto os "
            "admins quiserem (ex.: *Mandar animes › Mandar anime pro Jaré › Filme de anime*). "
            "Use `/loja` para navegar pelo menu: escolha uma categoria para entrar, "
            "um item para ver os detalhes e comprar, e use os botões para voltar.\n\n"
            "• Itens comprados vão para o `/inventario` e são consumidos com `/usar_item`.\n"
            "• Nos comandos de item, o autocomplete mostra o caminho da categoria de cada um.\n"
            "• **Admins:** monte a estrutura com `/categoria_criar` (sem `pai` = raiz da "
            "loja), crie itens com `/adicionar_item` escolhendo a `categoria`, e use "
            "`/loja_arvore` para ver tudo de uma vez, com os IDs. Categorias e itens "
            "podem ser movidos depois com `/categoria_editar` e `/loja_editar_item`."
        ),
        "comandos": [
            "loja", "loja_comprar", "inventario", "usar_item",
            "adicionar_item", "loja_editar_item", "item_remover",
            "categoria_criar", "categoria_editar", "categoria_remover",
            "loja_arvore",
        ],
    },
    "perfil": {
        "emoji": "👤",
        "titulo": "Perfil & Nível",
        "resumo": "Registro, perfil e ranking de nível/XP.",
        "nota": (
            "XP de nível é ganho automaticamente ficando desmutado em "
            "calls de voz (a cada 15min válidos). O bot avisa no chat "
            "quando alguém sobe de nível."
        ),
        "comandos": ["registrar", "perfil", "editarperfil", "topnivel"],
    },
    "jogos": {
        "emoji": "🎲",
        "titulo": "Jogos",
        "resumo": "Blackjack apostando flingers.",
        "nota": None,
        "comandos": ["blackjack", "jankenpon", "pedra", "papel", "tesoura"],
    },
    "mal": {
        "emoji": "📺",
        "titulo": "MyAnimeList",
        "resumo": "Listas de anime/mangá do servidor, rankings e relatórios.",
        "nota": (
            "O bot monitora as listas dos usuários cadastrados com "
            "`/mal_entrar` e posta relatórios automáticos de atualizações "
            "no canal configurado, além de um resumo mensal todo dia 1º. "
            "Os estúdios dos animes novos também são buscados sozinhos "
            "na API do MAL, para alimentar o ranking de estúdios."
        ),
        "comandos": [
            "mal_entrar", "mal_sair", "mal_lista", "mal_avatar",
            "mal_anime", "mal_manga", "mal_top_servidor", "mal_top_servidor_manga",
            "mal_estudios",
            "mal_mensal", "resumo_mes",
            "mal_filtros", "mal_filtro_toggle", "mal_relatorio",
            "mal_forcar_favoritos", "mal_estudios_sync",
            "mal_status", "mal_mensal_forcar", "mal_mensal_status",
        ],
    },
    "quests": {
        "emoji": "📜",
        "titulo": "Quests de Anime",
        "resumo": "Anime sorteado que rende flingers, pedidos da guilda e mural de quests.",
        "nota": (
            "Peça uma quest com `/anime_aleatorio`: o bot sorteia um anime que você ainda "
            "não viu, e você ganha flingers ao marcá-lo como Completed no MAL dentro do "
            "prazo. Para participar é preciso estar registrado (`/registrar`) e ter o "
            "usuário do MAL cadastrado (`/mal_entrar`).\n\n"
            "• Animes de nota baixa pagam um bônus (cata-lixo), e a recompensa sobe a cada "
            "quest recusada no servidor, até alguém aceitar uma.\n"
            "• Gênero e década são filtros opcionais e pagos. Na oferta há um botão de "
            "reroll e, durante a espera entre pedidos, um botão para pular a espera — "
            "tudo isso custa flingers, e o valor aparece na hora.\n"
            "• De tempos em tempos o bot posta um **pedido da guilda** no canal do MAL "
            "Tracker (`/config_canal`): qualquer pessoa pode aceitar, e quem clicar "
            "primeiro leva. O aviso de quest concluída também sai nesse canal."
        ),
        "comandos": [
            "anime_aleatorio", "anime_quests", "anime_abandonar", "anime_mural",
            "anime_pedido_agora",
        ],
    },
    "utilidades": {
        "emoji": "🛠️",
        "titulo": "Utilidades",
        "resumo": "Clima, mensagens anônimas e diversão.",
        "nota": (
            "O bot também troca automaticamente links do X/Twitter por "
            "vxtwitter (pro preview aparecer direito) e avisa quando uma "
            "call de voz enche (módulo `call_cheia`, ativável em `/modulo`)."
        ),
        "comandos": ["clima", "anonimo", "lupagom"],
    },
    "chat": {
        "emoji": "💬",
        "titulo": "Chat Automático",
        "resumo": "O bot aprende com o chat e fala sozinho de vez em quando.",
        "nota": (
            "Depois de aprender o suficiente, o bot tem uma pequena chance "
            "por mensagem de soltar uma frase gerada a partir do histórico "
            "real do servidor."
        ),
        "comandos": ["markov", "markov_stats", "markov_treinar"],
    },
    "config": {
        "emoji": "⚙️",
        "titulo": "Configuração",
        "resumo": "Canais e módulos do bot (admin).",
        "nota": None,
        "comandos": ["config_canal", "config_ver", "modulo", "modulo_status"],
    },
}

COR_EMBED = 0x2E51A2


# ──────────────────────────────────────────────────────────────────
#  Helpers — puxam nome/descrição/parâmetros direto da árvore do bot
# ──────────────────────────────────────────────────────────────────

def _obter_comando(bot: commands.Bot, nome: str) -> app_commands.Command | None:
    for cmd in bot.tree.get_commands():
        if isinstance(cmd, app_commands.Command) and cmd.name == nome:
            return cmd
    return None


def _formatar_assinatura(cmd: app_commands.Command) -> str:
    partes = [f"<{p.name}>" if p.required else f"[{p.name}]" for p in cmd.parameters]
    sufixo = f" {' '.join(partes)}" if partes else ""
    return f"/{cmd.name}{sufixo}"


def _texto_visao_geral() -> str:
    # Formato compacto para que todas as categorias caibam melhor em uma tela.
    linhas = [
        "# 📖 Central de Ajuda",
        "Resumo das funcionalidades. Escolha uma categoria no menu abaixo.",
        "",
        "**Moeda do servidor:** flingers 💵 — ganhos trabalhando, "
        "respondendo desafios de digitação ou roubando de outros membros.",
        "",
    ]
    for dados in HELP_CATEGORIAS.values():
        linhas.append(f"{dados['emoji']} **{dados['titulo']}** — {dados['resumo']}")
    linhas.extend([
        "",
        "-# Comandos marcados [Admin] exigem permissão de administrador.",
    ])
    return "\\n".join(linhas)


def _texto_categoria(bot: commands.Bot, categoria: str) -> str:
    if categoria not in HELP_CATEGORIAS:
        return _texto_visao_geral()

    dados = HELP_CATEGORIAS[categoria]
    linhas = [f"# {dados['emoji']} {dados['titulo']}"]
    if dados["nota"]:
        linhas.extend(["", dados["nota"]])

    comandos_encontrados = []
    for nome in dados["comandos"]:
        cmd = _obter_comando(bot, nome)
        if cmd is None:
            # Comando não encontrado na árvore (cog desativado ou nome
            # desatualizado) — pula sem quebrar a central de ajuda.
            continue
        comandos_encontrados.append(
            f"**`{_formatar_assinatura(cmd)}`**\n{cmd.description or 'Sem descrição.'}"
        )

    if comandos_encontrados:
        linhas.extend(["", "## Comandos", ""])
        linhas.append("\n\n".join(comandos_encontrados))
    else:
        linhas.extend(["", "_Nenhum comando desta categoria está disponível no momento._"])

    linhas.extend([
        "",
        "-# Os nomes, descrições e parâmetros são atualizados diretamente da árvore de comandos do bot.",
    ])
    return "\n".join(linhas)


# ──────────────────────────────────────────────────────────────────
#  Components V2 — seletor de categorias e painel de ajuda
# ──────────────────────────────────────────────────────────────────

class AjudaSelect(discord.ui.Select):
    def __init__(self, bot: commands.Bot, categoria_atual: str = "geral"):
        self.bot = bot
        options = [
            discord.SelectOption(
                label="Visão geral",
                value="geral",
                emoji="📖",
                default=categoria_atual == "geral",
                description="Veja um resumo de todas as funcionalidades.",
            ),
        ]
        options.extend(
            discord.SelectOption(
                label=dados["titulo"][:100],
                value=chave,
                emoji=dados["emoji"],
                default=categoria_atual == chave,
                description=dados["resumo"][:100],
            )
            for chave, dados in HELP_CATEGORIAS.items()
        )
        super().__init__(
            placeholder="Escolha uma categoria para explorar...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        categoria = self.values[0]
        await interaction.response.edit_message(
            view=AjudaView(self.bot, categoria)
        )


class AjudaView(discord.ui.LayoutView):
    """Central de ajuda V2; a resposta é ephemeral no comando /ajuda."""

    def __init__(self, bot: commands.Bot, categoria: str = "geral"):
        super().__init__(timeout=180)
        self.bot = bot
        self.categoria = categoria

        texto = (
            _texto_visao_geral()
            if categoria == "geral"
            else _texto_categoria(bot, categoria)
        )

        container = discord.ui.Container(
            discord.ui.TextDisplay(texto),
            discord.ui.Separator(),
            discord.ui.ActionRow(AjudaSelect(bot, categoria)),
            accent_color=COR_EMBED,
        )
        self.add_item(container)


# ──────────────────────────────────────────────────────────────────
#  Cog
# ──────────────────────────────────────────────────────────────────

class HelpCog(commands.Cog):
    """Central de ajuda do bot — lista as principais funcionalidades por categoria."""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="ajuda",
        description="Mostra as principais funcionalidades do bot, por categoria."
    )
    async def ajuda(self, interaction: discord.Interaction):
        await interaction.response.send_message(
            view=AjudaView(self.bot),
            ephemeral=True,
        )


async def setup(bot: commands.Bot):
    await bot.add_cog(HelpCog(bot))