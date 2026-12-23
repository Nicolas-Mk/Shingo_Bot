import math

import discord

from utils.ui_v2 import separador

# Caracteres invisíveis (braille em branco) que alargam o container.
# Aumente ou diminua o multiplicador para ajustar a largura.
LARGURA = "⠀" * 45


class RankingView(discord.ui.LayoutView):
    """View base de ranking paginado, com botões: primeira | < | > | última."""

    POR_PAGINA = 10
    TITULO = "Ranking"
    COR = discord.Colour.purple()
    SUBTITULO_TOTAL = "usuários"

    def __init__(self, autor_id: int, guild_id: int, pagina: int = 0):
        super().__init__(timeout=120)
        self.autor_id = autor_id
        self.guild_id = guild_id
        self.pagina = pagina
        self.message: discord.Message | None = None

        self.btn_primeira = discord.ui.Button(label="1", style=discord.ButtonStyle.secondary)
        self.btn_anterior = discord.ui.Button(label="<", style=discord.ButtonStyle.primary)
        self.btn_proxima = discord.ui.Button(label=">", style=discord.ButtonStyle.primary)
        self.btn_ultima = discord.ui.Button(label="1", style=discord.ButtonStyle.secondary)

        self.btn_primeira.callback = self.ir_primeira
        self.btn_anterior.callback = self.ir_anterior
        self.btn_proxima.callback = self.ir_proxima
        self.btn_ultima.callback = self.ir_ultima

        self.total_paginas = 1
        self.montar()

    # ── a implementar nas subclasses ─────────────────────────
    def total_usuarios(self) -> int:
        raise NotImplementedError

    def buscar_pagina(self) -> list:
        raise NotImplementedError

    def formatar_linha(self, posicao: int, row: tuple) -> str:
        raise NotImplementedError

    def vazio(self) -> bool:
        return self.total_usuarios() == 0

    # ── layout ───────────────────────────────────────────────
    def montar(self):
        self.clear_items()

        total = self.total_usuarios()
        self.total_paginas = max(1, math.ceil(total / self.POR_PAGINA))
        self.pagina = max(0, min(self.pagina, self.total_paginas - 1))
        linhas = self.buscar_pagina()

        container = discord.ui.Container(accent_colour=self.COR)
        container.add_item(discord.ui.TextDisplay(f"## {self.TITULO}"))
        container.add_item(
            discord.ui.TextDisplay(
                f"-# Página {self.pagina + 1} de {self.total_paginas}  ·  "
                f"{total} {self.SUBTITULO_TOTAL}\n-# {LARGURA}"
            )
        )
        container.add_item(separador())

        inicio = self.pagina * self.POR_PAGINA
        texto = "\n".join(
            self.formatar_linha(i, row) for i, row in enumerate(linhas, start=inicio + 1)
        )
        container.add_item(discord.ui.TextDisplay(texto))
        container.add_item(separador())

        self.btn_ultima.label = str(self.total_paginas)
        no_inicio = self.pagina <= 0
        no_fim = self.pagina >= self.total_paginas - 1
        self.btn_primeira.disabled = no_inicio
        self.btn_anterior.disabled = no_inicio
        self.btn_proxima.disabled = no_fim
        self.btn_ultima.disabled = no_fim

        container.add_item(
            discord.ui.ActionRow(
                self.btn_primeira, self.btn_anterior, self.btn_proxima, self.btn_ultima
            )
        )
        self.add_item(container)

    # ── interação ────────────────────────────────────────────
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.autor_id:
            await interaction.response.send_message(
                "Apenas quem usou o comando pode navegar pelo ranking.", ephemeral=True
            )
            return False
        return True

    async def _ir_para(self, interaction: discord.Interaction, pagina: int):
        self.pagina = pagina
        self.montar()
        await interaction.response.edit_message(view=self)

    async def ir_primeira(self, interaction: discord.Interaction):
        await self._ir_para(interaction, 0)

    async def ir_anterior(self, interaction: discord.Interaction):
        await self._ir_para(interaction, self.pagina - 1)

    async def ir_proxima(self, interaction: discord.Interaction):
        await self._ir_para(interaction, self.pagina + 1)

    async def ir_ultima(self, interaction: discord.Interaction):
        await self._ir_para(interaction, self.total_paginas - 1)

    async def on_timeout(self):
        for b in (self.btn_primeira, self.btn_anterior, self.btn_proxima, self.btn_ultima):
            b.disabled = True
        if self.message:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass