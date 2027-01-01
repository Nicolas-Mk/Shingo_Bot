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
# Nomes que não existem na árvore são ignorados sem erro.
#
# Limites do Discord a ter em mente: um embed aceita no máximo 25 campos (um por
# comando), o menu de categorias no máximo 25 opções e uma mensagem Components V2
# no máximo 4000 caracteres de texto no total.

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
            "• O **Slot extra de quest** da loja aumenta em 1 o limite de quests ativas "
            "(vale para anime e mangá).\n"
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
            "XP de nível é ganho conversando no chat (a cada 5min) e "
            "ficando desmutado em calls de voz (a cada 15min válidos). "
            "Cada nível novo paga flingers: quanto mais alto, mais paga.\n\n"
            "Para ver o perfil de outra pessoa, escolha-a no campo `usuario` do `/perfil`.\n\n"
            "Com o item **Background de perfil**, da `/loja`, você coloca uma imagem de fundo "
            "no seu `/perfil`. Troque a imagem e a descrição em `/editarperfil`. "
            "Com a lista do MAL/AniList vinculada (`/mal_entrar`), o perfil mostra um gráfico dela."
        ),
        "comandos": ["registrar", "perfil", "editarperfil", "topnivel"],
    },
    "jogos": {
        "emoji": "🎲",
        "titulo": "Jogos",
        "resumo": "Blackjack e jankenpon apostando flingers.",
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
            "no canal configurado, além de um resumo mensal todo dia 1º, que "
            "premia o top 10 com flingers (1000 para o 1º, 100 para o 10º) e dá medalhas "
            "no `/perfil` para o top 3 e para quem mais fez quests. "
            "Os estúdios dos animes novos também são buscados sozinhos "
            "na API do MAL, para alimentar o ranking de estúdios.\n\n"
            "Ao entrar, a conta do MAL/AniList fica **vinculada ao seu Discord**. "
            "Se você estiver cadastrando a conta de outra pessoa, mencione-a no "
            "campo `usuario`; se deixar vazio, a conta é sua. "
            "O limite é de **uma conta por pessoa** em cada servidor."
        ),
        "comandos": [
            "mal_entrar", "mal_sair", "mal_lista", "mal_avatar",
            "mal_anime", "mal_manga", "mal_top_servidor", "mal_top_servidor_manga",
            "mal_estudios",
            "mal_mensal", "resumo_mes",
            "mal_filtros", "mal_filtro_toggle", "mal_relatorio",
            "mal_estudios_sync", "mal_vincular", "mal_corrigir",
            "mal_status", "mal_mensal_forcar", "mal_mensal_status",
        ],
    },
    "quests": {
        "emoji": "📜",
        "titulo": "Quests de Anime e Mangá",
        "resumo": "Anime/mangá sorteado que rende flingers, pedidos da guilda e mural.",
        "nota": (
            "Peça uma quest com `/quest_anime` ou `/quest_manga`: o bot sorteia um título "
            "que você ainda não consumiu, e você ganha flingers ao marcá-lo como Completed "
            "no MAL dentro do prazo. É preciso estar registrado (`/registrar`) e ter o "
            "usuário do MAL cadastrado (`/mal_entrar`).\n\n"
            "• **Anime e mangá são independentes:** cada um tem seu próprio limite de "
            "quests ativas e seu próprio cooldown de 12h entre pedidos.\n"
            "• Títulos de nota baixa pagam um bônus (cata-lixo), e a recompensa sobe a "
            "cada quest recusada no servidor, até alguém aceitar uma.\n"
            "• Gênero e década são filtros opcionais (100 flingers cada). Na oferta há um "
            "botão de reroll (200, 300 e 400) e, durante a espera entre pedidos, um botão "
            "para pular a espera (500). Os valores aparecem na hora.\n"
            "• De tempos em tempos o bot posta um **pedido da guilda** no canal do MAL "
            "Tracker (`/config_canal`): qualquer pessoa pode aceitar, e quem clicar "
            "primeiro leva. Aceitar um pedido da guilda não inicia o cooldown. O aviso de "
            "quest concluída também sai nesse canal.\n"
            "• **Duo:** nas quests e nos pedidos de anime, o botão Duo convida alguém para "
            "assistir junto. Se a pessoa aceitar, cada um recebe a própria recompensa.\n"
            "• **Modificadores:** toda segunda-feira mudam o gênero e os temas da semana, que "
            "têm mais chance de sair nos sorteios de quests e pedidos. A década sazonal é "
            "escolhida pela staff. Veja os atuais em `/modificadores`.\n"
            "• Use `/minhas_quests` para ver as suas quests e `/mural` para ver as "
            "quests ativas de todo o servidor."
        ),
        "comandos": [
            "quest_anime", "quest_manga",
            "anime_abandonar", "manga_abandonar",
            "minhas_quests", "mural", "modificadores",
            "anime_pedido_agora", "manga_pedido_agora", "config_decada_sazonal",
        ],
    },
    "raids": {
        "emoji": "⚔️",
        "titulo": "Raids do Mês",
        "resumo": "O servidor vota em um anime e um mangá para todos consumirem juntos.",
        "nota": (
            "Todo mês há uma raid de anime e uma de mangá, independentes. A votação sai todo "
            "dia no canal do MAL Tracker (`/config_canal`).\n\n"
            "• **Votação:** escolha um título no menu da mensagem. O primeiro voto do mês é "
            "grátis; os seguintes custam flingers, cada vez mais.\n"
            "• **Sugestões:** o bot sorteia alguns títulos, e qualquer pessoa pode pagar para "
            "sugerir outro.\n"
            "• **Raid:** na virada do mês, o mais votado vira a raid. As inscrições ficam "
            "abertas por poucos dias, no botão da mensagem.\n"
            "• **Recompensa:** maior que a de uma quest comum, para cada inscrito que "
            "completar o título no MAL dentro do prazo.\n"
            "• A raid **não ocupa vaga** de quest nem inicia cooldown. Quem já tem o título na "
            "lista (fora do plan to watch/read) não pode participar."
        ),
        "comandos": [
            "raid_anime_adicionar", "raid_manga_adicionar",
            "anime_raid_agora", "manga_raid_agora",
            "anime_raid_teste", "manga_raid_teste",
            "anime_raid_limpar", "manga_raid_limpar",
        ],
    },
    "roleta": {
        "emoji": "🎰",
        "titulo": "Roleta de Animes",
        "resumo": "Indique animes para outras pessoas e ganhe flingers ao completar.",
        "nota": (
            "Use `/adicionar_roleta` para indicar um anime a alguém do servidor. "
            "Procure pelo nome e escolha na lista; se não aparecer, informe o **ID do "
            "MyAnimeList** (o número na URL: `myanimelist.net/anime/`**`ID`**).\n\n"
            "• Quem recebe a indicação precisa estar registrado (`/registrar`) e ter a "
            "conta vinculada com `/mal_entrar`.\n"
            "• A indicação vira uma quest particular: ao marcar o anime como Completed no "
            "MAL dentro do prazo, a pessoa ganha flingers na próxima verificação do bot, "
            "com a mesma fórmula das quests.\n"
            "• A roleta **não ocupa vaga** de quest ativa e **não inicia cooldown**. "
            "Cada pessoa pode ter até 3 indicações pendentes, que saem pelo prazo "
            "(não aparecem no `/anime_abandonar`).\n"
            "• Só vale para animes já finalizados que a pessoa ainda não completou.\n"
            "• Use `/mural_roleta` para ver as indicações do servidor e o progresso de "
            "cada pessoa (assistindo, completou, nota...)."
        ),
        "comandos": ["adicionar_roleta", "mural_roleta"],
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
        "respondendo desafios de digitação, completando quests ou roubando de outros membros.",
        "",
    ]
    for dados in HELP_CATEGORIAS.values():
        linhas.append(f"{dados['emoji']} **{dados['titulo']}** — {dados['resumo']}")
    linhas.extend([
        "",
        "-# Comandos marcados [Admin] exigem permissão de administrador.",
    ])
    return "\n".join(linhas)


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