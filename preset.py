"""Preset Discord bot. Requires discord.py>=2.6,<3 and DISCORD_TOKEN."""
import asyncio
import json
import logging
import os
import sqlite3

import discord
from discord.ext import commands

db = sqlite3.connect(os.getenv("PRESET_DB", "preset.sqlite3"))
db.execute("CREATE TABLE IF NOT EXISTS settings (guild INTEGER PRIMARY KEY, data TEXT NOT NULL)")
db.execute("""CREATE TABLE IF NOT EXISTS tickets (
    guild INTEGER, member INTEGER, channel INTEGER UNIQUE,
    PRIMARY KEY(guild, member))""")


def settings(guild):
    row = db.execute("SELECT data FROM settings WHERE guild=?", (guild,)).fetchone()
    return json.loads(row[0]) if row else {}


def save(guild, **changes):
    data = settings(guild)
    data.update(changes)
    with db:
        db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (guild, json.dumps(data)))


DEFAULT_TYPES = {"Support": {"description": "Get help from staff.", "questions": ["How can we help?"]}}


def ticket_types(data):
    return data.get("types", DEFAULT_TYPES)


def panel(title, body, *controls, timeout=300):
    view = discord.ui.LayoutView(timeout=timeout)
    box = discord.ui.Container(discord.ui.TextDisplay(f"## {title}\n{body}"))
    for item in controls:
        box.add_item(discord.ui.ActionRow(item))
    view.add_item(box)
    return view


async def say(i, message):
    if i.response.is_done():
        await i.followup.send(message, ephemeral=True)
    else:
        await i.response.send_message(message, ephemeral=True)


async def log(guild, message):
    dest = guild.get_channel(settings(guild.id).get("logs"))
    if dest:
        try:
            await dest.send(message)
        except discord.HTTPException:
            logging.exception("Could not deliver log to guild %s", guild.id)


def managed(action):
    async def run(i):
        if not i.guild or not i.user.guild_permissions.manage_guild:
            return await say(i, "Manage Server permission is required.")
        try:
            await action(i)
        except (ValueError, discord.HTTPException) as exc:
            await say(i, str(exc)[:1500])
    return run


class Form(discord.ui.Modal):
    def __init__(self, title, fields, submit):
        super().__init__(title=title)
        self.fields = []
        self.submit = submit
        for label, value, limit, multiline in fields:
            field = discord.ui.TextInput(label=label, default=value, max_length=limit,
                style=discord.TextStyle.paragraph if multiline else discord.TextStyle.short)
            self.fields.append(field)
            self.add_item(field)

    async def on_submit(self, i):
        await self.submit(i, [f.value.strip() for f in self.fields])


def button(label, action, custom_id=None):
    item = discord.ui.Button(label=label, custom_id=custom_id, style=discord.ButtonStyle.secondary)
    item.callback = action
    return item


async def open_picker(i):
    types = ticket_types(settings(i.guild_id))
    menu = discord.ui.Select(placeholder="Choose a ticket type", options=[
        discord.SelectOption(label=k, value=k, description=v["description"]) for k,v in types.items()])

    async def choose(event):
        name = menu.values[0]
        entry = types[name]
        async def submit(interaction, values):
            await create_ticket(interaction, name, entry, values)
        fields = [(q, None, 750, True) for q in entry["questions"]]
        await event.response.send_modal(Form(name, fields, submit))

    menu.callback = choose
    await i.response.send_message(view=panel("Open a ticket", "Select the team you need.", menu), ephemeral=True)


opening = set()


async def create_ticket(i, name, entry, values):
    guild = i.guild
    key = (guild.id, i.user.id)
    if key in opening:
        return await say(i, "Your ticket is being created.")
    opening.add(key)
    try:
        await i.response.defer(ephemeral=True)
        data = settings(guild.id)
        if ticket_types(data).get(name) != entry:
            return await say(i, "The form changed. Please open it again.")
        row = db.execute("SELECT channel FROM tickets WHERE guild=? AND member=?", key).fetchone()
        if row:
            return await say(i, f"You already have a ticket in <#{row[0]}>.")
        category = guild.get_channel(data.get("category"))
        role = guild.get_role(data.get("staff"))
        if not isinstance(category, discord.CategoryChannel) or not role or role.is_default():
            return await say(i, "Staff must configure a ticket category and support role in .setup.")
        access = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        channel = await guild.create_text_channel(f"ticket-{i.user.id}", category=category,
            overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        role: access, i.user: access, guild.me: access}, reason="Preset support ticket")
        with db:
            db.execute("INSERT INTO tickets VALUES (?,?,?)", (*key, channel.id))
        await say(i, f"Your ticket is ready in {channel.mention}.")
        answers = "\n\n".join(f"**{q}**\n{v}" for q,v in zip(entry["questions"], values))
        await channel.send(view=panel(name, f"Opened by {i.user.mention}\n\n{answers}",
            button("Close ticket", close_ticket, "preset:close"), timeout=None))
        await log(guild, f"Ticket opened · {name} · {channel.mention} · {i.user.mention}")
    except discord.HTTPException as exc:
        await say(i, f"Discord could not finish opening the ticket. {exc}")
    finally:
        opening.discard(key)


async def close_ticket(i):
    row = db.execute("SELECT member FROM tickets WHERE guild=? AND channel=?", (i.guild_id,i.channel_id)).fetchone()
    role = settings(i.guild_id).get("staff")
    if not row or not (i.user.guild_permissions.manage_guild or any(r.id == role for r in i.user.roles)):
        return await say(i, "Only support staff can close an active ticket.")
    async def confirm(event):
        if not (event.user.guild_permissions.manage_guild or any(
                r.id == settings(event.guild_id).get("staff") for r in event.user.roles)):
            return await say(event, "Support staff access is required.")
        await event.response.defer(ephemeral=True)
        try:
            await event.channel.delete(reason=f"Ticket closed by {event.user.id}")
        except discord.HTTPException as exc:
            return await say(event, f"Could not close ticket. {exc}")
        with db:
            db.execute("DELETE FROM tickets WHERE channel=?", (event.channel_id,))
        await log(event.guild, f"Ticket closed · channel {event.channel_id} · <@{row[0]}> · by {event.user.mention}")
    await i.response.send_message(view=panel("Close ticket?", "This deletes the ticket channel and its messages.",
        button("Delete ticket channel", confirm)), ephemeral=True)


def public_panel(data):
    return panel(data.get("title", "Preset Support"), data.get("description", "Open a private ticket to contact staff."),
        button("Open ticket", open_picker, "preset:open"), timeout=None)


DESTINATIONS = {"category":"Ticket category", "staff":"Support role", "tickets":"Ticket panel channel",
                "logs":"Log channel", "welcome":"Welcome channel"}


async def configure(i):
    data = settings(i.guild_id)
    choices = {**DESTINATIONS, "copy":"Ticket panel text", "type":"Add or edit ticket type",
               "remove":"Remove ticket type", "greeting":"Welcome message", "forum":"Create forum channel",
               "publish":"Publish ticket panel"}
    menu = discord.ui.Select(placeholder="Choose a setting", options=[
        discord.SelectOption(label=v,value=k) for k,v in choices.items()])

    async def select(event):
        key = menu.values[0]
        current = settings(event.guild_id)
        if key in DESTINATIONS:
            picker = discord.ui.RoleSelect() if key == "staff" else discord.ui.ChannelSelect(channel_types=[
                discord.ChannelType.category if key == "category" else discord.ChannelType.text])
            async def picked(ev):
                target = picker.values[0]
                if key == "staff" and target.id == ev.guild_id:
                    raise ValueError("Choose a support role other than @everyone.")
                save(ev.guild_id, **{key:target.id})
                await say(ev, f"{choices[key]} saved as {target.mention}.")
            picker.callback = managed(picked)
            return await event.response.send_message(view=panel(choices[key], "Choose a destination.", picker), ephemeral=True)
        if key == "publish":
            dest = event.guild.get_channel(current.get("tickets"))
            if not dest or not event.guild.get_role(current.get("staff")) or not event.guild.get_channel(current.get("category")):
                raise ValueError("Set the ticket panel channel, support role, and ticket category first.")
            await event.response.defer(ephemeral=True)
            view = public_panel(current)
            old = current.get("published", [])
            if old and old[0] == dest.id:
                try:
                    await dest.get_partial_message(old[1]).edit(view=view)
                    return await say(event, f"Panel updated in {dest.mention}.")
                except discord.NotFound:
                    pass
            msg = await dest.send(view=view)
            save(event.guild_id, published=[dest.id,msg.id])
            return await say(event, f"Panel published in {dest.mention}.")
        types = ticket_types(current)
        if key == "remove":
            picker = discord.ui.Select(options=[discord.SelectOption(label=n) for n in types])
            async def remove(ev):
                entries = ticket_types(settings(ev.guild_id))
                if len(entries) < 2:
                    raise ValueError("Keep at least one ticket type.")
                entries.pop(picker.values[0], None)
                save(ev.guild_id, types=entries)
                await say(ev, "Ticket types updated.")
            picker.callback = managed(remove)
            return await event.response.send_message(view=panel("Remove ticket type","Choose a type.", picker), ephemeral=True)
        fields = {
            "copy":[("Panel title",current.get("title","Preset Support"),100,False),
                    ("Panel description",current.get("description","Open a private ticket to contact staff."),1500,True)],
            "type":[("Type name (reuse a name to edit)",None,45,False),("Menu description",None,100,False),
                    ("Questions (1–5 lines, max 45 characters each)",None,229,True)],
            "greeting":[("Welcome text ({member}, {server}, {count})",current.get("greeting","Welcome {member} to {server}!"),1000,True)],
            "forum":[("Forum name",None,100,False),("Posting guidelines",None,2000,True)]}
        async def submitted(ev, values):
            async def apply(interaction):
                if any(not v for v in values):
                    raise ValueError("Each field needs a value.")
                if key == "type":
                    name, desc, raw = values
                    questions = [q.strip() for q in raw.splitlines() if q.strip()]
                    entries = ticket_types(settings(ev.guild_id))
                    if not 1 <= len(questions) <= 5 or any(len(q)>45 for q in questions):
                        raise ValueError("Use 1–5 questions, each up to 45 characters.")
                    if name not in entries and len(entries)>=25:
                        raise ValueError("Discord supports up to 25 ticket types.")
                    entries[name] = dict(description=desc,questions=questions)
                    save(ev.guild_id,types=entries)
                elif key == "copy":
                    save(ev.guild_id,title=values[0],description=values[1])
                elif key == "greeting":
                    save(ev.guild_id,greeting=values[0])
                elif key == "forum":
                    if not ev.user.guild_permissions.manage_channels:
                        raise ValueError("Manage Channels permission is required.")
                    await ev.response.defer(ephemeral=True)
                    forum = await ev.guild.create_forum(values[0],topic=values[1],reason=f"Preset setup by {ev.user.id}")
                    return await say(ev,f"Created {forum.mention}.")
                await say(ev,"Saved." + (" Choose Publish ticket panel to update the public message." if key=="copy" else ""))
            await managed(apply)(ev)
        await event.response.send_modal(Form(choices[key],fields[key],submitted))
    menu.callback = managed(select)
    lines = [f"**{label}**  " + (f"<{'@&' if key=='staff' else '#'}{data[key]}>" if data.get(key) else "Unset")
             for key,label in DESTINATIONS.items()]
    lines.append("**Ticket types**  " + ", ".join(ticket_types(data)))
    await i.response.send_message(view=panel("Preset setup","\n".join(lines),menu),ephemeral=True)


class Preset(commands.Bot):
    async def setup_hook(self):
        self.add_view(public_panel({}))
        self.add_view(panel("Ticket", "Support", button("Close ticket", close_ticket, "preset:close"),timeout=None))


intents = discord.Intents.default()
intents.members = intents.message_content = True
bot = Preset(command_prefix=".",intents=intents,allowed_mentions=discord.AllowedMentions.none())


@bot.command()
@commands.guild_only()
@commands.has_guild_permissions(manage_guild=True)
async def setup(ctx):
    await ctx.send(view=panel("Preset setup","Manage this server’s tickets, forums, logs, and welcomes.",
                              button("Open settings", managed(configure))))
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@setup.error
async def setup_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.send("Run .setup in a server where you have Manage Server permission.",delete_after=10)
    else:
        raise error


@bot.event
async def on_member_join(member):
    data = settings(member.guild.id)
    await log(member.guild,f"Member joined · {member.mention}")
    dest = member.guild.get_channel(data.get("welcome"))
    if dest:
        message = data.get("greeting","Welcome {member} to {server}!")
        await dest.send(message.replace("{server}",member.guild.name).replace("{count}",str(member.guild.member_count))
                        .replace("{member}",member.mention)[:2000],
                        allowed_mentions=discord.AllowedMentions(users=[member]))


@bot.event
async def on_member_remove(member):
    await log(member.guild,f"Member left · {member.mention}")


@bot.event
async def on_guild_channel_delete(channel):
    with db:
        db.execute("DELETE FROM tickets WHERE channel=?", (channel.id,))


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"])
