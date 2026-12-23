import discord


def formatar_nome(nome: str, discriminator: str | None) -> str:
    """Esconde o discriminator quando ele é o '0' do novo sistema de usernames."""
    if discriminator and discriminator != "0":
        return f"{nome}#{discriminator}"
    return nome


def separador(visivel: bool = True) -> discord.ui.Separator:
    """Separador com espaçamento grande. Com visivel=False vira só um respiro."""
    return discord.ui.Separator(
        visible=visivel,
        spacing=discord.SeparatorSpacing.large,
    )


def criar_aviso(titulo: str, texto: str, cor: discord.Colour | None = None) -> discord.ui.LayoutView:
    """Mensagem simples e limpa: título + texto dentro de um container."""
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_colour=cor or discord.Colour.blurple())
    container.add_item(discord.ui.TextDisplay(f"### {titulo}"))
    container.add_item(discord.ui.TextDisplay(texto))
    view.add_item(container)
    return view