import asyncio
import discord
from discord import app_commands
from discord.ext import commands
from views.blackjack_view import BlackjackView, is_blackjack_natural, adicionar_flingers
from views.jankenpon_view import (
    ESCOLHAS, TEMPO_RODADA, PartidaJankenpon, DesafioView,
    obter_saldo, obter_saldos, reembolsar_dupla, embed_vitoria, embed_desafio, embed_partida, embed_final, embed_cancelada,
)
import sqlite3
import time
from utils.banco import gravar_com_retentativa
from utils.erros import erros

# Quem vence quem: a chave vence o valor
VENCE = {
    "pedra":   "tesoura",
    "papel":   "pedra",
    "tesoura": "papel",
}


class GamesCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.ultimo_blackjack = {}

        # Pedra, Papel e Tesoura
        self.ocupados = set()   # {(guild_id, user_id)} com desafio pendente ou partida ativa
        self.partidas = {}      # {(guild_id, user_id): PartidaJankenpon}

    # ════════════════════════════ BLACKJACK ════════════════════════════

    @app_commands.command(name="blackjack", description="Jogue blackjack contra o bot apostando flingers!")
    @app_commands.describe(valor="Quantidade de flingers para apostar")
    async def blackjack(self, interaction: discord.Interaction, valor: int):
        user_id  = interaction.user.id
        guild_id = interaction.guild_id
        agora    = time.time()

        key    = (user_id, guild_id)
        ultimo = self.ultimo_blackjack.get(key)
        if ultimo and agora - ultimo < 300:
            restante = int(300 - (agora - ultimo))
            minutos  = restante // 60
            segundos = restante % 60
            await interaction.response.send_message(
                f"⏳ Espere {minutos}m{segundos}s antes de jogar novamente.",
                ephemeral=True
            )
            return

        if valor <= 0:
            await interaction.response.send_message("❌ Aposta inválida. Escolha um valor maior que zero.", ephemeral=True)
            return

        # Pré-checagem só para responder no privado (o débito abaixo confere de novo)
        if obter_saldo(user_id, guild_id) < valor:
            await interaction.response.send_message("❌ Você não tem flingers suficientes para essa aposta.", ephemeral=True)
            return

        # Marcado antes de qualquer espera: dois /blackjack juntos não abrem duas partidas
        self.ultimo_blackjack[key] = agora

        try:
            # Confirma a interação ANTES de debitar: se ela expirou, a aposta não some
            await interaction.response.defer()

            # Verificação e débito na mesma transação — evita race condition
            with sqlite3.connect("usuarios.db") as conn:
                c = conn.cursor()
                c.execute(
                    "UPDATE usuarios SET flingers = flingers - ? WHERE id = ? AND guild_id = ? AND flingers >= ?",
                    (valor, user_id, guild_id, valor)
                )
                atualizado = c.rowcount
                conn.commit()
        except Exception:
            self.ultimo_blackjack.pop(key, None)
            raise

        if atualizado == 0:
            self.ultimo_blackjack.pop(key, None)
            await interaction.followup.send("❌ Você não tem flingers suficientes para essa aposta.", ephemeral=True)
            return

        view = BlackjackView(interaction, aposta=valor, guild_id=guild_id)

        # Resolução imediata: se qualquer lado tem blackjack natural, encerra sem mostrar botões
        if is_blackjack_natural(view.player_hand) or is_blackjack_natural(view.dealer_hand):
            view.finished = True
            # dealer_jogar não é necessário — resultado já decidido pelas naturais
            player_total   = view.calcular_pontuacao(view.player_hand)
            dealer_total   = view.calcular_pontuacao(view.dealer_hand)
            player_natural = is_blackjack_natural(view.player_hand)
            dealer_natural = is_blackjack_natural(view.dealer_hand)

            if player_natural and dealer_natural:
                ganho     = valor
                resultado = f"🤝 Ambos com blackjack natural! Empate — você recuperou {valor} flingers."
            elif player_natural:
                ganho     = int(valor * 2.5)
                resultado = f"🃏 Blackjack natural! Você ganhou {ganho} flingers!"
            else:
                ganho     = 0
                resultado = f"❌ Dealer tem blackjack natural! Você perdeu {valor} flingers."

            embed = discord.Embed(title="🃏 Blackjack Finalizado")
            embed.add_field(
                name="Sua mão",
                value=f"{' | '.join(view.player_hand)}\n**Total: {player_total}**{'  🃏' if player_natural else ''}",
                inline=True
            )
            embed.add_field(
                name="Dealer",
                value=f"{' | '.join(view.dealer_hand)}\n**Total: {dealer_total}**{'  🃏' if dealer_natural else ''}",
                inline=True
            )
            embed.set_footer(text=resultado)

            try:
                await interaction.followup.send(
                    f"🎲 Apostando **{valor} flingers**...",
                    embed=embed,
                )
            except Exception as e:
                with sqlite3.connect("usuarios.db") as conn:
                    c = conn.cursor()
                    c.execute(
                        "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                        (valor, user_id, guild_id)
                    )
                    conn.commit()
                self.ultimo_blackjack.pop(key, None)
                erros.registrar(e, f"Erro ao enviar mensagem (natural), flingers devolvidos para {interaction.user}")
                return

            # Paga só depois de mostrar o resultado: se o envio falha, vale a devolução acima
            # (antes o jogador recebia o prêmio E a aposta de volta)
            if ganho > 0:
                pago = await gravar_com_retentativa(
                    f"Prêmio do blackjack natural ({ganho} flingers para {user_id})",
                    adicionar_flingers, user_id, guild_id, ganho
                )
                if not pago:
                    await interaction.followup.send("⚠️ Não consegui creditar o valor. Avise um admin.")
            return

        # Jogo normal — exibe mão inicial com botões
        player_total = view.calcular_pontuacao(view.player_hand)

        embed = discord.Embed(title="🃏 Blackjack")
        embed.add_field(
            name="Sua mão",
            value=f"{' | '.join(view.player_hand)}\n**Total: {player_total}**",
            inline=True
        )
        embed.add_field(
            name="Dealer",
            value=f"{view.dealer_hand[0]} | ❓\n*({len(view.dealer_hand)} cartas)*",
            inline=True
        )

        try:
            await interaction.followup.send(
                f"🎲 Apostando **{valor} flingers**...\nBoa sorte!",
                embed=embed,
                view=view,
            )
        except Exception as e:
            with sqlite3.connect("usuarios.db") as conn:
                c = conn.cursor()
                c.execute(
                    "UPDATE usuarios SET flingers = flingers + ? WHERE id = ? AND guild_id = ?",
                    (valor, user_id, guild_id)
                )
                conn.commit()
            self.ultimo_blackjack.pop(key, None)
            erros.registrar(e, f"Erro ao enviar mensagem, flingers devolvidos para {interaction.user}")

    # ════════════════════════ PEDRA, PAPEL E TESOURA ════════════════════════

    def liberar(self, guild_id: int, *user_ids: int):
        """Libera os jogadores para novos desafios/partidas."""
        for uid in user_ids:
            self.ocupados.discard((guild_id, uid))
            self.partidas.pop((guild_id, uid), None)

    @app_commands.command(name="jankenpon", description="Desafie alguém para Pedra, Papel e Tesoura valendo flingers!")
    @app_commands.describe(
        oponente="Quem você quer desafiar",
        valor="Quantidade de flingers que cada um aposta"
    )
    @app_commands.guild_only()
    async def jankenpon(self, interaction: discord.Interaction, oponente: discord.Member, valor: int):
        desafiante = interaction.user
        guild_id   = interaction.guild_id

        if oponente.bot:
            await interaction.response.send_message("❌ Bots não sabem jogar pedra, papel e tesoura.", ephemeral=True)
            return

        if oponente.id == desafiante.id:
            await interaction.response.send_message("❌ Você não pode desafiar a si mesmo.", ephemeral=True)
            return

        if valor <= 0:
            await interaction.response.send_message("❌ Aposta inválida. Escolha um valor maior que zero.", ephemeral=True)
            return

        if (guild_id, desafiante.id) in self.ocupados:
            await interaction.response.send_message(
                "❌ Você já tem um desafio pendente ou uma partida em andamento.", ephemeral=True
            )
            return

        if (guild_id, oponente.id) in self.ocupados:
            await interaction.response.send_message(
                f"❌ {oponente.display_name} já está em um desafio ou partida.", ephemeral=True
            )
            return

        # Pré-checagem de saldo (o débito real acontece quando o desafio é aceito)
        # Desafiante: precisa ter o valor na mão (banco não conta)
        if obter_saldo(desafiante.id, guild_id) < valor:
            await interaction.response.send_message(
                f"❌ Para desafiar você precisa ter **{valor} flingers na mão** (o banco não conta).",
                ephemeral=True
            )
            return

        # Desafiado: mão + banco
        mao, banco = obter_saldos(oponente.id, guild_id)
        if mao + banco < valor:
            await interaction.response.send_message(
                f"❌ {oponente.display_name} não tem flingers suficientes para essa aposta.", ephemeral=True
            )
            return

        self.ocupados.add((guild_id, desafiante.id))
        self.ocupados.add((guild_id, oponente.id))

        view = DesafioView(self, desafiante, oponente, valor, guild_id)

        try:
            await interaction.response.send_message(
                content=oponente.mention,
                embed=embed_desafio(desafiante, oponente, valor),
                view=view,
            )
            view.message = await interaction.original_response()
        except Exception as e:
            view.resolvido = True   # se a mensagem chegou a sair, os botões não valem mais
            view.stop()
            self.liberar(guild_id, desafiante.id, oponente.id)
            erros.registrar(e, "Erro ao enviar desafio")

    async def iniciar_partida(self, interaction: discord.Interaction, desafio: DesafioView):
        """Chamado pela DesafioView quando o desafio é aceito e os flingers já foram debitados."""
        partida = PartidaJankenpon(desafio.desafiante, desafio.desafiado, desafio.valor, desafio.guild_id)
        partida.do_banco = desafio.do_banco

        for jogador in partida.jogadores:
            self.partidas[(partida.guild_id, jogador.id)] = partida

        try:
            await interaction.response.edit_message(
                content=None,
                embed=embed_partida(partida),
                view=None
            )
            partida.message = interaction.message
        except Exception as e:
            # Não conseguiu abrir a partida: devolve tudo
            partida.finalizada = True
            erros.registrar(e, "Erro ao iniciar partida, devolvendo as apostas")
            await self._reembolsar_e_liberar(partida)
            return

        self._agendar_timeout(partida)

    # ---------- Jogadas (/pedra, /papel, /tesoura) ----------

    @app_commands.command(name="pedra", description="Escolha PEDRA na sua partida de pedra, papel e tesoura")
    @app_commands.guild_only()
    async def pedra(self, interaction: discord.Interaction):
        await self._escolher(interaction, "pedra")

    @app_commands.command(name="papel", description="Escolha PAPEL na sua partida de pedra, papel e tesoura")
    @app_commands.guild_only()
    async def papel(self, interaction: discord.Interaction):
        await self._escolher(interaction, "papel")

    @app_commands.command(name="tesoura", description="Escolha TESOURA na sua partida de pedra, papel e tesoura")
    @app_commands.guild_only()
    async def tesoura(self, interaction: discord.Interaction):
        await self._escolher(interaction, "tesoura")

    async def _escolher(self, interaction: discord.Interaction, escolha: str):
        user_id = interaction.user.id
        partida = self.partidas.get((interaction.guild_id, user_id))

        if partida is None or partida.finalizada:
            await interaction.response.send_message(
                "❌ Você não está em nenhuma partida de pedra, papel e tesoura.", ephemeral=True
            )
            return

        if partida.escolhas[user_id] is not None:
            await interaction.response.send_message(
                "⏳ Você já escolheu nesta rodada. Aguarde seu oponente.", ephemeral=True
            )
            return

        partida.escolhas[user_id] = escolha

        # Decidido ANTES de qualquer await: só quem completou a rodada resolve. Conferir depois
        # do envio deixava as duas jogadas simultâneas resolverem (e pagarem) a mesma partida.
        rodada    = partida.rodada
        completou = all(e is not None for e in partida.escolhas.values())

        # Resposta privada: o oponente não vê a sua escolha
        try:
            await interaction.response.send_message(
                f"Você escolheu {ESCOLHAS[escolha]} **{escolha.capitalize()}**! "
                f"{'Rodada completa!' if completou else 'Aguardando o oponente...'}",
                ephemeral=True
            )
        except discord.HTTPException as e:
            # A escolha já está valendo: a rodada segue mesmo sem a confirmação
            erros.registrar(e, "Erro ao confirmar a jogada do jankenpon")

        # A partida pode ter acabado ou mudado de rodada enquanto a resposta era enviada
        if partida.finalizada or partida.rodada != rodada:
            return

        if completou:
            await self._resolver_rodada(partida)
        else:
            self._agendar_timeout(partida)
            await self._atualizar_mensagem(partida)

    # ---------- Lógica da rodada ----------

    async def _resolver_rodada(self, partida: PartidaJankenpon):
        a, b = partida.jogadores
        ea, eb = partida.escolhas[a.id], partida.escolhas[b.id]

        # Empate: zera as escolhas e joga de novo
        if ea == eb:
            partida.empates.append((ea, eb))
            partida.rodada += 1
            partida.escolhas = {a.id: None, b.id: None}
            self._agendar_timeout(partida)
            await self._atualizar_mensagem(
                partida,
                aviso=f"🤝 Empate! Os dois escolheram {ESCOLHAS[ea]} **{ea.capitalize()}**. Jogando de novo!"
            )
            return

        # Vitória: o vencedor leva o prêmio inteiro
        if VENCE[ea] == eb:
            vencedor, perdedor, ev, ep = a, b, ea, eb
        else:
            vencedor, perdedor, ev, ep = b, a, eb, ea

        partida.finalizada = True
        if partida.timeout_task:
            partida.timeout_task.cancel()

        try:
            pago = await gravar_com_retentativa(
                f"Prêmio do jankenpon ({partida.premio} flingers para {vencedor.id})",
                adicionar_flingers, vencedor.id, partida.guild_id, partida.premio
            )
        finally:
            self.liberar(partida.guild_id, a.id, b.id)

        if not pago:
            await self._editar_mensagem(partida, discord.Embed(
                title="✊ Pedra, Papel e Tesoura",
                description=(
                    f"🏆 {vencedor.mention} venceu, mas não consegui creditar os "
                    f"**{partida.premio} flingers**. Avise um admin."
                ),
                color=discord.Color.red()
            ))
            return

        await self._editar_mensagem(partida, embed_final(partida, vencedor, perdedor, ev, ep))
        await self._anunciar_vencedor(partida, vencedor, perdedor)

    # ---------- Auxiliares ----------

    async def _atualizar_mensagem(self, partida: PartidaJankenpon, aviso: str = None):
        await self._editar_mensagem(partida, embed_partida(partida, aviso))

    async def _editar_mensagem(self, partida: PartidaJankenpon, embed: discord.Embed):
        try:
            await partida.message.edit(embed=embed, view=None)
        except Exception as e:
            erros.registrar(e, "Erro ao editar mensagem da partida")

    async def _anunciar_vencedor(self, partida: PartidaJankenpon, vencedor, perdedor):
        """Envia uma NOVA mensagem no canal destacando o ganhador (menciona ele)."""
        try:
            await partida.message.channel.send(
                content=vencedor.mention,
                embed=embed_vitoria(partida, vencedor, perdedor)
            )
        except Exception as e:
            erros.registrar(e, "Erro ao anunciar vencedor")

    def _reembolsar(self, partida: PartidaJankenpon):
        """Devolve as apostas: o desafiado recupera no banco a parte que saiu de lá."""
        desafiante, desafiado = partida.jogadores
        reembolsar_dupla(
            desafiante.id, desafiado.id, partida.guild_id, partida.valor, partida.do_banco
        )

    async def _reembolsar_e_liberar(self, partida: PartidaJankenpon) -> bool:
        """Devolve as apostas e solta os jogadores, mesmo que a devolução falhe."""
        ids = [j.id for j in partida.jogadores]
        try:
            return await gravar_com_retentativa(
                f"Devolução do jankenpon ({partida.valor} flingers para cada um de {ids})",
                self._reembolsar, partida
            )
        finally:
            self.liberar(partida.guild_id, *ids)

    def _agendar_timeout(self, partida: PartidaJankenpon):
        """(Re)inicia o relógio de inatividade da rodada."""
        if partida.timeout_task:
            partida.timeout_task.cancel()
        partida.timeout_task = erros.vigiar(
            asyncio.create_task(self._timeout_partida(partida)), "timeout da partida de jankenpon"
        )

    async def _timeout_partida(self, partida: PartidaJankenpon):
        try:
            await asyncio.sleep(TEMPO_RODADA)
        except asyncio.CancelledError:
            return

        if partida.finalizada:
            return

        partida.finalizada = True
        embed = embed_cancelada(partida)
        if not await self._reembolsar_e_liberar(partida):
            embed.description = (
                "⏰ A partida foi cancelada por inatividade, mas não consegui devolver os "
                f"**{partida.valor} flingers** de cada um. Avise um admin."
            )
        await self._editar_mensagem(partida, embed)

    async def cog_unload(self):
        # Se o cog for recarregado/desligado no meio de partidas, devolve as apostas
        vistas = set()
        for partida in list(self.partidas.values()):
            if id(partida) in vistas or partida.finalizada:
                continue
            vistas.add(id(partida))
            partida.finalizada = True
            if partida.timeout_task:
                partida.timeout_task.cancel()
            try:
                self._reembolsar(partida)
            except Exception as e:
                erros.registrar(e, "Erro ao devolver apostas ao descarregar o cog")
        self.partidas.clear()
        self.ocupados.clear()


async def setup(bot):
    await bot.add_cog(GamesCog(bot))