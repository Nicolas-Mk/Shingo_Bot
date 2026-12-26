"""Telas (Components V2) dos comandos /mal_*: cadastro, remoção, filtros, lista, status e relatório."""
import discord

from cogs.config_cog import get_config
from database.mal_repo import (
    carregar_filtros, carregar_fontes, carregar_snapshots, carregar_todos_usuarios,
    carregar_usuarios, remover_usuario, toggle_filtro,
)
from utils.erros import erros
from utils.mal_comum import (
    FONTE_MAL, ROTULOS_ANIME, ROTULOS_MANGA, nome_fonte, url_perfil,
)


class MalEntradaView(discord.ui.LayoutView):
    """Resposta visual V2 para o cadastro de um perfil do MyAnimeList."""

    def __init__(self, username: str, titulo: str, descricao: str, sucesso: bool, sincronizando: bool = False, fonte: str = FONTE_MAL, discord_id: int | None = None):
        super().__init__(timeout=180)
        link_perfil = url_perfil(username, fonte)
        nome_plataforma = nome_fonte(fonte)
        cor = 0x2E9D62 if sucesso else 0xD64545
        container = discord.ui.Container(
            discord.ui.TextDisplay(f"# {'✅' if sucesso else '⚠️'} {titulo}"),
            discord.ui.TextDisplay(descricao),
            accent_color=cor,
        )
        container.add_item(discord.ui.Separator())
        container.add_item(discord.ui.TextDisplay(f"**Perfil ({nome_plataforma}):** [{username}]({link_perfil})"))
        if sucesso:
            if discord_id:
                container.add_item(discord.ui.TextDisplay(
                    f"**Dono da conta:** <@{discord_id}>"
                ))
            if sincronizando:
                container.add_item(discord.ui.TextDisplay(
                    "🔄 **Sincronização inicial em andamento**\n"
                    "A lista completa está sendo importada em segundo plano. "
                    "As notificações começam depois que essa sincronização terminar."
                ))
            else:
                container.add_item(discord.ui.TextDisplay(
                    "📡 Este perfil já possuía dados sincronizados e será incluído "
                    "nas próximas verificações do monitoramento."
                ))
            container.add_item(discord.ui.TextDisplay(
                "🖼️ Para personalizar a foto exibida nos cards, use `/mal_avatar`."
            ))
            linha = discord.ui.ActionRow()
            linha.add_item(discord.ui.Button(
                label=f"Abrir perfil no {nome_plataforma}",
                style=discord.ButtonStyle.link,
                url=link_perfil,
                emoji="🔗",
            ))
            container.add_item(linha)
        self.add_item(container)




class MalSairConfirmView(discord.ui.LayoutView):
    """Confirmação V2 para remover um perfil do monitoramento da guild."""

    def __init__(self, cog, guild_id: int, username: str, owner_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.guild_id = guild_id
        self.username = username
        self.owner_id = owner_id
        container = discord.ui.Container(
            discord.ui.TextDisplay("# ⚠️ Confirmar remoção"),
            discord.ui.TextDisplay(
                f"Você está prestes a remover **{username}** da lista de monitoramento deste servidor.\n"
                "Essa ação interrompe o acompanhamento nesta guild. Os dados compartilhados e snapshots "
                "só são removidos conforme as regras de persistência já existentes."
            ),
            accent_color=0xD69E36,
        )
        container.add_item(discord.ui.Separator())
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(label="Confirmar remoção", style=discord.ButtonStyle.danger, emoji="🗑️")
        cancelar = discord.ui.Button(label="Cancelar", style=discord.ButtonStyle.secondary, emoji="↩️")
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem iniciou esta remoção pode confirmar ou cancelar.", ephemeral=True
            )
            return False
        return True

    async def _confirmar(self, interaction: discord.Interaction):
        # Revalida a associação antes de excluir: o perfil pode ter sido removido
        # por outro administrador enquanto esta confirmação estava aberta.
        usuarios_atuais = carregar_usuarios(self.guild_id)
        username_atual = next(
            (u for u in usuarios_atuais if u.lower() == self.username.lower()),
            None,
        )
        if username_atual is None:
            resultado = discord.ui.LayoutView(timeout=60)
            resultado.add_item(discord.ui.Container(
                discord.ui.TextDisplay("# ⚠️ Perfil não encontrado"),
                discord.ui.TextDisplay(
                    "Este perfil já não está cadastrado no monitoramento desta guild."
                ),
                accent_color=0xD69E36,
            ))
            await interaction.response.edit_message(view=resultado)
            return

        remover_usuario(self.guild_id, username_atual)
        if username_atual not in carregar_todos_usuarios():
            self.cog.cancelar_sync(username_atual)
        resultado = discord.ui.LayoutView(timeout=60)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# ✅ Perfil removido"),
            discord.ui.TextDisplay(
                f"**{self.username}** não faz mais parte do monitoramento deste servidor."
            ),
            accent_color=0x2E9D62,
        )
        resultado.add_item(container)
        await interaction.response.edit_message(view=resultado)
        print(f"[MAL Tracker] '{self.username}' removido por {interaction.user} na guild {self.guild_id}.")

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Remoção cancelada"),
            discord.ui.TextDisplay(f"**{self.username}** continua na lista de monitoramento."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)


class MalFiltrosView(discord.ui.LayoutView):
    """Painel V2 para alternar filtros sem alterar o esquema do SQLite."""

    def __init__(self, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Este painel foi aberto por outro administrador. Use `/mal_filtros` para abrir o seu.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        filtros = carregar_filtros(self.guild_id)
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 🎛️ Filtros de status — MAL Tracker"),
            discord.ui.TextDisplay(
                "Clique nos botões para ativar ou desativar os status que entram "
                "nos relatórios desta guild. Verde indica ativo; cinza indica inativo."
            ),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        configuracoes = (
            ("anime", "🎬 Anime", ROTULOS_ANIME),
            ("manga", "📚 Mangá", ROTULOS_MANGA),
        )

        for tipo, titulo, rotulos in configuracoes:
            container.add_item(discord.ui.TextDisplay(f"## {titulo}"))
            linha = discord.ui.ActionRow()

            for status, label in rotulos.items():
                ativo = status in filtros[tipo]
                botao = discord.ui.Button(
                    label=label,
                    style=discord.ButtonStyle.success if ativo else discord.ButtonStyle.secondary,
                    emoji="🟢" if ativo else "⚪",
                    custom_id=f"mal:filtro:{self.guild_id}:{tipo}:{status}",
                )

                async def alternar(
                    interaction: discord.Interaction,
                    tipo_atual=tipo,
                    status_atual=status,
                ):
                    toggle_filtro(self.guild_id, tipo_atual, status_atual)
                    await interaction.response.edit_message(
                        view=MalFiltrosView(self.guild_id, self.owner_id)
                    )

                botao.callback = alternar
                linha.add_item(botao)

            container.add_item(linha)
            container.add_item(discord.ui.Separator())

        container.add_item(
            discord.ui.TextDisplay(
                "-# As alterações são gravadas imediatamente no banco atual. "
                "O comando `/mal_filtro_toggle` continua disponível."
            )
        )
        self.add_item(container)



class MalListaView(discord.ui.LayoutView):
    """Lista pública e paginada dos usuários MAL monitorados nesta guild."""

    ITENS_POR_PAGINA = 10

    def __init__(self, guild_id: int, pagina: int = 0):
        super().__init__(timeout=300)
        self.guild_id = guild_id
        self.pagina = max(0, pagina)
        self._montar()

    def _montar(self):
        usuarios = carregar_usuarios(self.guild_id)
        total = len(usuarios)
        total_paginas = max(1, (total + self.ITENS_POR_PAGINA - 1) // self.ITENS_POR_PAGINA)
        self.pagina = min(self.pagina, total_paginas - 1)

        inicio = self.pagina * self.ITENS_POR_PAGINA
        fim = inicio + self.ITENS_POR_PAGINA
        usuarios_pagina = usuarios[inicio:fim]
        fontes = carregar_fontes(self.guild_id)

        if usuarios_pagina:
            linhas = [
                f"**{indice}.** [{username}]({url_perfil(username, fontes.get(username, FONTE_MAL))})"
                f" · {nome_fonte(fontes.get(username, FONTE_MAL))}"
                for indice, username in enumerate(usuarios_pagina, start=inicio + 1)
            ]
            descricao = "\n".join(linhas)
        else:
            descricao = "Nenhum usuário está sendo monitorado nesta guild. Use `/mal_entrar` para adicionar um perfil."

        container = discord.ui.Container(
            discord.ui.TextDisplay("# 📋 Usuários monitorados"),
            discord.ui.TextDisplay(descricao),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        if total:
            rodape = (
                f"**{total}** usuário(s) monitorado(s) · "
                f"Página **{self.pagina + 1}/{total_paginas}**"
            )
        else:
            rodape = "Nenhum usuário cadastrado"

        container.add_item(discord.ui.TextDisplay(f"-# {rodape}"))

        controles = discord.ui.ActionRow()

        anterior = discord.ui.Button(
            label="Anterior",
            emoji="◀️",
            style=discord.ButtonStyle.secondary,
            disabled=(self.pagina == 0 or total == 0),
            custom_id=f"mal:lista:anterior:{self.guild_id}:{self.pagina}",
        )

        async def ir_anterior(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina - 1)
            )

        anterior.callback = ir_anterior
        controles.add_item(anterior)

        indicador = discord.ui.Button(
            label=f"{self.pagina + 1}/{total_paginas}",
            style=discord.ButtonStyle.secondary,
            disabled=True,
        )
        controles.add_item(indicador)

        proximo = discord.ui.Button(
            label="Próxima",
            emoji="▶️",
            style=discord.ButtonStyle.secondary,
            disabled=(self.pagina >= total_paginas - 1 or total == 0),
            custom_id=f"mal:lista:proxima:{self.guild_id}:{self.pagina}",
        )

        async def ir_proxima(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina + 1)
            )

        proximo.callback = ir_proxima
        controles.add_item(proximo)

        atualizar = discord.ui.Button(
            label="Atualizar",
            emoji="🔄",
            style=discord.ButtonStyle.primary,
            custom_id=f"mal:lista:atualizar:{self.guild_id}:{self.pagina}",
        )

        async def atualizar_lista(interaction: discord.Interaction):
            # Reconsulta o banco para refletir entradas e remoções recentes.
            await interaction.response.edit_message(
                view=MalListaView(self.guild_id, self.pagina)
            )

        atualizar.callback = atualizar_lista
        controles.add_item(atualizar)

        container.add_item(controles)
        self.add_item(container)


class MalStatusView(discord.ui.LayoutView):
    """Painel V2 de diagnóstico do monitoramento MAL."""

    def __init__(self, cog, guild_id: int, owner_id: int):
        super().__init__(timeout=300)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Este painel foi aberto por outro administrador. Use `/mal_status` para abrir o seu.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        usuarios = carregar_usuarios(self.guild_id)
        total_anime = 0
        total_manga = 0
        linhas_usuarios = []
        fontes = carregar_fontes(self.guild_id)

        for username in usuarios:
            snaps_anime = carregar_snapshots(username, "anime")
            snaps_manga = carregar_snapshots(username, "manga")
            total_anime += len(snaps_anime)
            total_manga += len(snaps_manga)

            if username in self.cog._sync_em_andamento:
                situacao = "⏳ sincronizando lista completa"
            else:
                situacao = f"🎬 {len(snaps_anime)} animes · 📚 {len(snaps_manga)} mangás"
            plataforma = nome_fonte(fontes.get(username, FONTE_MAL))
            linhas_usuarios.append(f"• **{username}** ({plataforma}) — {situacao}")

        proxima = self.cog.monitorar_loop.next_iteration
        proxima_str = f"<t:{int(proxima.timestamp())}:R>" if proxima else "Não agendado"
        loop_status = "🟢 Em execução" if self.cog.monitorar_loop.is_running() else "🔴 Parado"

        canal_id = get_config(self.guild_id, "canal_mal")
        canal_str = f"<#{canal_id}>" if canal_id else "Não configurado"

        if linhas_usuarios:
            limite = 12
            usuarios_str = "\n".join(linhas_usuarios[:limite])
            if len(linhas_usuarios) > limite:
                usuarios_str += f"\n-# E mais {len(linhas_usuarios) - limite} usuário(s)."
        else:
            usuarios_str = "Nenhum usuário monitorado nesta guild."

        texto = (
            "# 📊 MAL Tracker — Status administrativo\n"
            f"**Monitoramento:** {loop_status}\n"
            f"**Próxima verificação:** {proxima_str}\n"
            f"**Canal de relatórios:** {canal_str}\n\n"
            "## Visão geral\n"
            f"**Usuários monitorados:** {len(usuarios)}\n"
            f"**Snapshots de anime:** {total_anime}\n"
            f"**Snapshots de mangá:** {total_manga}\n"
            f"**Sincronizações em andamento:** {len(self.cog._sync_em_andamento)}\n\n"
            "## Usuários desta guild\n"
            f"{usuarios_str}"
        )

        container = discord.ui.Container(
            discord.ui.TextDisplay(texto),
            accent_color=0x2E51A2,
        )
        container.add_item(discord.ui.Separator())

        linha = discord.ui.ActionRow()
        atualizar = discord.ui.Button(
            label="Atualizar painel",
            style=discord.ButtonStyle.primary,
            emoji="🔄",
            custom_id=f"mal:status:atualizar:{self.guild_id}",
        )

        async def atualizar_painel(interaction: discord.Interaction):
            await interaction.response.edit_message(
                view=MalStatusView(self.cog, self.guild_id, self.owner_id)
            )

        atualizar.callback = atualizar_painel
        linha.add_item(atualizar)
        container.add_item(linha)
        container.add_item(
            discord.ui.TextDisplay(
                "-# Os números de snapshots são lidos do banco existente; "
                "nenhuma tabela ou registro é criado por este painel."
            )
        )
        self.add_item(container)



class MalRelatorioConfirmView(discord.ui.LayoutView):
    """Confirmação V2 para executar manualmente a coleta e o envio do relatório."""

    def __init__(self, cog, guild_id: int, owner_id: int):
        super().__init__(timeout=120)
        self.cog = cog
        self.guild_id = guild_id
        self.owner_id = owner_id
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem abriu este painel pode confirmar ou cancelar o relatório.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 📊 Gerar relatório MAL"),
            discord.ui.TextDisplay(
                "Esta ação executará uma verificação manual dos perfis desta guild "
                "e enviará as atualizações encontradas no canal configurado."
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "**O que vai acontecer?**\n"
                "- Consultar as listas monitoradas desta guild.\n"
                "- Comparar os dados com os snapshots existentes.\n"
                "- Enviar os cards e imagens PNG pelo fluxo atual.\n\n"
                "Perfis que também estão em outros servidores têm as atualizações enviadas lá também. "
                "O horário da fiscalização automática não muda."
            ),
            accent_color=0x2E51A2,
        )
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(
            label="Executar relatório",
            style=discord.ButtonStyle.success,
            emoji="📨",
        )
        cancelar = discord.ui.Button(
            label="Cancelar",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def _confirmar(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)

        # O canal é conferido ANTES da verificação: ela atualiza os snapshots, então
        # sem ter para onde enviar as mudanças seriam perdidas.
        canal_id = get_config(self.guild_id, "canal_mal")
        canal = self.cog.bot.get_channel(canal_id) if canal_id else None
        if canal is None:
            await self._responder(
                interaction,
                "# ⚠️ Canal não configurado",
                "Não encontrei o canal de relatórios desta guild. "
                "Configure-o usando `/config_canal` e tente novamente.",
                0xD69E36,
            )
            return

        if self.cog.ciclo_em_andamento:
            await self._responder(
                interaction,
                "# ⏳ Verificação em andamento",
                "Já há uma verificação rodando agora. As atualizações encontradas "
                "serão enviadas no canal quando ela terminar.",
                0xD69E36,
            )
            return

        try:
            total = await self.cog.verificar_guild(self.guild_id)
        except Exception as e:
            erros.registrar(e, f"Erro no relatório manual da guild {self.guild_id}")
            total = None

        if total is None:
            titulo, cor = "# ❌ Falha no relatório", 0xC0392B
            texto = (
                "Ocorreu um erro ao gerar ou enviar o relatório (veja o console do bot). "
                "O que já foi detectado será reenviado na próxima verificação."
            )
        elif total == 0:
            titulo, cor = "# ✅ Verificação concluída", 0x2E9D62
            texto = "Nenhuma atualização nova foi encontrada desde a última verificação."
        else:
            titulo, cor = "# ✅ Relatório enviado", 0x2E9D62
            texto = f"Foram enviadas **{total} atualização(ões)** para {canal.mention}."
        await self._responder(interaction, titulo, texto, cor)

    async def _responder(self, interaction: discord.Interaction, titulo: str, texto: str, cor: int):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay(titulo),
            discord.ui.TextDisplay(texto),
            accent_color=cor,
        ))
        try:
            await interaction.followup.send(view=resultado, ephemeral=True)
        except discord.HTTPException as e:
            # O token da interação vale 15 min; com a API lenta a verificação pode passar disso.
            erros.registrar(e, "Não consegui responder ao /mal_relatorio")

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Relatório cancelado"),
            discord.ui.TextDisplay("Nenhuma verificação manual foi iniciada."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)


class MalFiltroToggleConfirmView(discord.ui.LayoutView):
    """Confirma uma alteração individual de filtro, mantendo a função SQLite original."""

    def __init__(
        self,
        guild_id: int,
        owner_id: int,
        tipo: str,
        status_real: str,
        label: str,
    ):
        super().__init__(timeout=120)
        self.guild_id = guild_id
        self.owner_id = owner_id
        self.tipo = tipo
        self.status_real = status_real
        self.label = label
        self._montar()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                "Somente quem abriu este painel pode alterar este filtro.",
                ephemeral=True,
            )
            return False
        return True

    def _montar(self):
        filtros = carregar_filtros(self.guild_id)
        ativo = self.status_real in filtros[self.tipo]
        estado = "ATIVO" if ativo else "INATIVO"
        acao = "desativar" if ativo else "ativar"
        container = discord.ui.Container(
            discord.ui.TextDisplay("# 🎛️ Alterar filtro de monitoramento"),
            discord.ui.TextDisplay(
                f"**Categoria:** {'Anime' if self.tipo == 'anime' else 'Mangá'}\n"
                f"**Status:** {self.label}\n"
                f"**Estado atual:** {'🟢' if ativo else '⚪'} {estado}"
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                f"Confirme para **{acao}** este status nos relatórios desta guild. "
                "A alteração será salva imediatamente."
            ),
            accent_color=0x2E51A2,
        )
        row = discord.ui.ActionRow()
        confirmar = discord.ui.Button(
            label=f"Confirmar {'desativação' if ativo else 'ativação'}",
            style=discord.ButtonStyle.success,
            emoji="✔️",
        )
        cancelar = discord.ui.Button(
            label="Cancelar",
            style=discord.ButtonStyle.secondary,
            emoji="✖️",
        )
        confirmar.callback = self._confirmar
        cancelar.callback = self._cancelar
        row.add_item(confirmar)
        row.add_item(cancelar)
        container.add_item(row)
        self.add_item(container)

    async def _confirmar(self, interaction: discord.Interaction):
        habilitado = toggle_filtro(self.guild_id, self.tipo, self.status_real)
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay(
                "# ✅ Filtro ativado" if habilitado else "# ⚪ Filtro desativado"
            ),
            discord.ui.TextDisplay(
                f"O status **{self.label}** de "
                f"**{'Anime' if self.tipo == 'anime' else 'Mangá'}** foi "
                f"{'habilitado' if habilitado else 'desabilitado'} nesta guild."
            ),
            accent_color=0x2E9D62 if habilitado else 0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)
        print(
            f"[MAL Tracker] Status '{self.status_real}' ({self.tipo}) "
            f"{'habilitado' if habilitado else 'desabilitado'} por "
            f"{interaction.user} na guild {self.guild_id}."
        )

    async def _cancelar(self, interaction: discord.Interaction):
        resultado = discord.ui.LayoutView(timeout=60)
        resultado.add_item(discord.ui.Container(
            discord.ui.TextDisplay("# ↩️ Alteração cancelada"),
            discord.ui.TextDisplay("O filtro permaneceu com a configuração anterior."),
            accent_color=0x5865F2,
        ))
        await interaction.response.edit_message(view=resultado)
