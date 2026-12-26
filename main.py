import os
import discord
from discord.ext import commands
from dotenv import load_dotenv
from migrations.runner import rodar_migrations
from utils.erros import HandlerConsole, erros

from cogs.config_cog import ConfigCog
from cogs.economy import EconomyCog
from cogs.user_profile import UserProfileCog
from cogs.games import GamesCog
from cogs.voice_xp import VoiceXPCog
from cogs.utility import UtilityCog
from cogs.mal_tracker import MalTrackerCog
from cogs.loja import LojaCog
from cogs.mal_lookup import MalLookupCog
from cogs.markov_cog import MarkovCog
# from cogs.insult_cog import InsultCog
from cogs.mal_mensal import MalMensalCog
from cogs.mal_top_anime import MalTopCog
from cogs.mal_top_manga import MalTopMangaCog
from cogs.resumo_mes import ResumoMesCog
from cogs.help_cog import HelpCog
from cogs.anime_quest import QuestCog
from cogs.anime_pedido import PedidoGuildaCog
from cogs.anime_raid import RaidCog
from cogs.manga_quest import MangaQuestCog
from cogs.manga_pedido import MangaPedidoCog
from cogs.manga_raid import MangaRaidCog
from cogs.mal_estudios_cog import MalEstudiosCog
from cogs.modificadores import ModificadoresCog
from cogs.mural import MuralCog
from cogs.anime_roleta import RoletaCog
from cogs.manutencao import ManutencaoCog

load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True
intents.guilds = True
intents.members = True


class CustomBot(commands.Bot):
    async def setup_hook(self):
        rodar_migrations()

        await self.add_cog(ConfigCog(self))
        await self.add_cog(EconomyCog(self))
        await self.add_cog(UserProfileCog(self))
        await self.add_cog(GamesCog(self))
        await self.add_cog(VoiceXPCog(self))
        await self.add_cog(UtilityCog(self))
        await self.add_cog(MalTrackerCog(self))
        await self.add_cog(MalLookupCog(self))
        await self.add_cog(MalTopCog(self))
        await self.add_cog(LojaCog(self))
        await self.add_cog(MarkovCog(self))
        # await self.add_cog(InsultCog(self))
        await self.add_cog(MalMensalCog(self))
        await self.add_cog(MalTopMangaCog(self))
        await self.add_cog(ResumoMesCog(self))
        await self.add_cog(HelpCog(self))
        await self.add_cog(QuestCog(self))
        await self.add_cog(PedidoGuildaCog(self))
        await self.add_cog(RaidCog(self))
        await self.add_cog(MangaQuestCog(self))
        await self.add_cog(MangaPedidoCog(self))
        await self.add_cog(MangaRaidCog(self))
        await self.add_cog(MalEstudiosCog(self))
        await self.add_cog(ModificadoresCog(self))
        await self.add_cog(MuralCog(self))
        await self.add_cog(RoletaCog(self))
        await self.add_cog(ManutencaoCog(self))
        synced = await self.tree.sync()
        print(f"✅ {len(synced)} comandos sincronizados.")


bot = CustomBot(command_prefix='!', intents=intents)


erros.instalar(bot)


@bot.event
async def on_ready():
    print(f'🤖 Bot conectado como {bot.user}')

# root_logger: também recebe os avisos do asyncio e dos cogs que usam logging
bot.run(TOKEN, log_handler=HandlerConsole(), root_logger=True)