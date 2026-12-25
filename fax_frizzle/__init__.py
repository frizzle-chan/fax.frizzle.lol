import os
from datetime import datetime
from io import BytesIO

import arrow
import discord
from escpos.printer import Network

from fax_frizzle.faxes import convert_fax_to_preview, lock, send_fax
from fax_frizzle.health import DEFAULT_HEALTH_PORT, HealthServer, PrinterCheck
from fax_frizzle.util import is_owner


def make_bot(printer: Network) -> discord.Client:
    intents = discord.Intents.default()
    intents.message_content = True

    client = discord.Client(intents=intents)
    allowed_contexts = discord.app_commands.AppCommandContext(guild=True,
                                                              dm_channel=False,
                                                              private_channel=True)
    tree = discord.app_commands.CommandTree(client,
                                            allowed_contexts=allowed_contexts)
    health = HealthServer(client,
                          PrinterCheck(printer.host, printer.port, lock),
                          port=os.getenv('HEALTH_PORT') or DEFAULT_HEALTH_PORT)

    @client.event
    async def setup_hook():
        await health.start()

    @client.event
    async def on_ready():
        print(f'Logged in as {client.user}')

    async def _run_sync(message: discord.Message) -> None:
        if await is_owner(client, message.author):
            print("Syncing commands")
            await tree.sync()
            print("Commands synced")
            await message.reply("Commands synced")

    @client.event
    async def on_message(message: discord.Message) -> None:
        if message.author == client.user:
            return

        if not isinstance(message.channel, discord.DMChannel):
            return

        if message.content.startswith('$sync'):
            await _run_sync(message)
            return

        try:
            await message.add_reaction('🖨')
            fax_img = await send_fax(printer,
                                     user=message.author,
                                     ts=message.created_at,
                                     text=message.content,
                                     attachments=message.attachments)
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{timestamp}] Received fax DM from {message.author.name}")
            await message.add_reaction('✅')
            with BytesIO() as fax_stream:
                fax_img = convert_fax_to_preview(fax_img, ts=arrow.now().datetime)
                fax_img.save(fax_stream, "PNG")
                fax_stream.seek(0)
                discord_img = discord.File(fp=fax_stream, filename="fax.png")
                await message.channel.send(file=discord_img)
        except Exception as e:
            await message.add_reaction('❌')
            raise e

    @tree.command(description="Send a fax!")
    async def fax(interaction: discord.Interaction, text: str):
        try:
            await send_fax(printer,
                           user=interaction.user,
                           ts=interaction.created_at,
                           text=text)
            timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            print(f"[{timestamp}] Received fax command from {interaction.user.name}")
            await interaction.response.send_message("Fax sent ✅", ephemeral=True)
        except Exception as e:
            await interaction.response.send_message("Fax failed ❌. Go tell frizzle to fix it!!", ephemeral=True)
            raise e

    return client


def run(token: str, printer: Network) -> None:
    bot = make_bot(printer)
    bot.run(token)
