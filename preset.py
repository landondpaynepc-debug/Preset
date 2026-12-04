"""Preset Discord bot. Requires discord.py>=2.6,<3 and DISCORD_TOKEN."""
from pathlib import Path
import asyncio
from io import BytesIO
from weakref import WeakValueDictionary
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
STAFF_ROLE = 1578290776729976882


def staff_role(guild):
    return guild.get_role(STAFF_ROLE) or guild.get_role(settings(guild.id).get("staff"))


def is_staff(member):
    role = staff_role(member.guild)
    return bool(role and not role.is_default() and role in member.roles)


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
    if len(types) == 1:
        name, entry = next(iter(types.items()))
        draft = CaseDraft(i, name, entry)
        return await i.response.send_message(view=draft.view(), files=art_files(), ephemeral=True)
    menu = discord.ui.Select(placeholder="Choose a ticket type", options=[
        discord.SelectOption(label=k, value=k, description=v["description"]) for k,v in types.items()])

    async def choose(event):
        name = menu.values[0]
        draft = CaseDraft(event, name, types[name])
        await event.response.edit_message(view=draft.view(), attachments=art_files())

    menu.callback = choose
    await i.response.send_message(view=panel("Open a ticket", "Select the team you need.", menu), ephemeral=True)


opening = set()


ART = Path(__file__).resolve().parent / "assets"


def art_files():
    return [discord.File(ART / filename) for filename in ("support.png", "support-footer.png")]


def artwork(filename):
    return discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{filename}"))


def branded(*items, timeout=900):
    view = discord.ui.LayoutView(timeout=timeout)
    view.add_item(discord.ui.Container(artwork("support.png"), *items, artwork("support-footer.png")))
    return view


DRAFT_FIELDS = {
    "greeting": ("Greeting (use {member} for their name)", "👋 Hey, {member}. Let's open a case.", 120),
    "instructions": ("Instructions", "Tell the Preset team what happened. You can review your answers before submitting.", 400),
    "issue": ("Required section title", "What do you need help with?", 45),
    "notes": ("Optional section title", "Additional details", 45),
    "continue": ("Submit button label", "Continue", 40),
}


def draft_copy(data):
    return {key: data.get("draft_text", {}).get(key, default)
            for key, (_, default, _) in DRAFT_FIELDS.items()}


class CaseDraft:
    def __init__(self, interaction, name, entry):
        self.name = name
        self.entry = entry
        self.member = discord.utils.escape_markdown(interaction.user.display_name)
        self.copy = draft_copy(settings(interaction.guild_id))
        self.reference = f"PRE-{interaction.id:X}"
        self.answers = []
        self.notes = ""
        self.finished = False

    async def edit(self, i, view):
        await i.response.edit_message(view=view)

    def field(self, title, hint, value, action, empty_label="Fill in", edit_label="Edit"):
        control = button(edit_label if value else empty_label, action)
        if value:
            control.style = discord.ButtonStyle.success
        preview = discord.utils.escape_markdown(value[:340]) + ("…" if len(value)>340 else "")
        return discord.ui.Section(f"**{title}**\n{preview or hint}", accessory=control)

    def view(self):
        go = button(self.copy["continue"], self.continue_case)
        go.disabled = not all(self.answers) or not self.answers or self.finished
        if not go.disabled:
            go.style = discord.ButtonStyle.success
        greeting = self.copy["greeting"].replace("{member}", self.member)
        server_button = discord.ui.Button(label="Choose", disabled=True)
        return branded(
            discord.ui.TextDisplay(f"### {greeting}\n`{self.reference}`\n\n{self.copy['instructions']}"),
            discord.ui.Separator(),
            self.field(self.copy["issue"] + " ⭐", "*Describe what happened.*", " · ".join(self.answers), self.issue),
            discord.ui.Section("**Your server**\n*Server selection is paused while we build the Preset website.*", accessory=server_button),
            self.field(self.copy["notes"], "*Optional · Links, screenshots, or steps to reproduce.*", self.notes, self.more),
            discord.ui.ActionRow(go))

    async def issue(self, i):
        async def submit(event, values):
            if not all(values):
                return await say(event, "Please answer each required question.")
            self.answers = values
            await self.edit(event, self.view())
        fields = [(q, self.answers[n] if self.answers else None, 750, True)
                  for n, q in enumerate(self.entry["questions"])]
        await i.response.send_modal(Form(self.copy["issue"], fields, submit))

    async def more(self, i):
        async def submit(event, values):
            self.notes = values[0]
            await self.edit(event, self.view())
        form = Form(self.copy["notes"], [(self.copy["notes"], self.notes or None, 750, True)], submit)
        form.fields[0].required = False
        await i.response.send_modal(form)

    async def continue_case(self, i):
        if self.finished or not self.answers or not all(self.answers):
            return await say(i, "Complete the required fields in an active draft.")
        channel = await create_ticket(i, self)
        if channel:
            self.finished = True
            await i.edit_original_response(view=branded(discord.ui.TextDisplay(
                f"### Case submitted\n`{self.reference}` · Continue in {channel.mention}.")))


async def create_ticket(i, draft):
    guild = i.guild
    name, entry = draft.name, draft.entry
    key = (guild.id, i.user.id)
    if key in opening:
        return await say(i, "Your ticket is being created.")
    opening.add(key)
    try:
        await i.response.defer()
        data = settings(guild.id)
        if ticket_types(data).get(name) != entry:
            return await say(i, "The form changed. Please open it again.")
        row = db.execute("SELECT channel FROM tickets WHERE guild=? AND member=?", key).fetchone()
        if row:
            return await say(i, f"You already have a ticket in <#{row[0]}>.")
        category = guild.get_channel(data.get("category"))
        role = staff_role(guild)
        if not isinstance(category, discord.CategoryChannel) or not role or role.is_default():
            return await say(i, "Staff must configure a ticket category and support role in .ticketpanel settings.")
        access = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        channel = await guild.create_text_channel(f"ticket-{i.user.id}", category=category,
            overwrites={guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        role: access, i.user: access, guild.me: access}, reason="Preset support ticket")
        with db:
            db.execute("INSERT INTO tickets VALUES (?,?,?)", (*key, channel.id))
        card, files = case_card(i.user, role, draft)
        try:
            await channel.send(view=card, files=files, allowed_mentions=discord.AllowedMentions(
                roles=[role], users=False, everyone=False, replied_user=False))
        except discord.HTTPException:
            try:
                await channel.delete(reason="Could not deliver the opening case card")
            except discord.HTTPException:
                await say(i, f"Your channel {channel.mention} was created, but Preset could not post your answers. Contact staff.")
                return
            with db:
                db.execute("DELETE FROM tickets WHERE channel=?", (channel.id,))
            raise
        await log(guild, f"Ticket opened · {draft.reference} · {name} · {channel.mention} · {i.user.mention}")
        return channel
    except discord.HTTPException as exc:
        await say(i, f"Discord could not finish opening the ticket. {exc}")
    finally:
        opening.discard(key)


def case_controls(claimed=False, escalated=False):
    claim = button("Claimed" if claimed else "Claim", claim_ticket, "preset:claim")
    claim.style = discord.ButtonStyle.success
    claim.disabled = claimed
    escalate = button("Escalated" if escalated else "Escalate", escalate_ticket, "preset:escalate")
    escalate.emoji = "🟡"
    escalate.disabled = escalated
    close = button("Close", close_ticket, "preset:close")
    close.style = discord.ButtonStyle.danger
    return discord.ui.ActionRow(claim, escalate, close)


def case_card(member, role, draft):
    clean = discord.utils.escape_markdown
    fields = [*zip(draft.entry["questions"], draft.answers),
              ("Additional context", draft.notes or "None provided.")]
    heading = (f"## {clean(draft.name)} · Case details\n`{draft.reference}`\n\n"
               f"**Opened by**  {member.mention}\n"
               f"**Support team**  {role.mention}")
    responses = [f"**{clean(q)}**\n{clean(a)}" for q,a in fields]
    files = []
    # Discord limits combined Components V2 text to 4,000 characters.
    if sum(len(t.encode("utf-16-le")) // 2 for t in [heading, *responses]) > 3550:
        full = "\n\n".join(f"{q}\n{a}" for q,a in fields)
        files.append(discord.File(BytesIO(full.encode("utf-8")), filename="case-intake.txt"))
        responses = [f"**{clean(q)[:100]}**\n{clean(a)[:115]}{'…' if len(clean(a)) > 115 else ''}" for q,a in fields]
    box = discord.ui.Container(discord.ui.TextDisplay(heading), discord.ui.Separator(),
        discord.ui.TextDisplay("\n\n".join(responses)))
    if files:
        box.add_item(discord.ui.File("attachment://case-intake.txt"))
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay("**Assigned to**  Unclaimed", id=101))
    box.add_item(discord.ui.TextDisplay("**Priority**  Standard", id=102))
    box.add_item(case_controls())
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    return view, files


case_locks = WeakValueDictionary()


async def update_case(i, *, escalate):
    if not is_staff(i.user):
        return await say(i, "Only support staff can manage this case.")
    await i.response.defer()
    lock = case_locks.setdefault(i.channel_id, asyncio.Lock())
    async with lock:
        if not db.execute("SELECT 1 FROM tickets WHERE guild=? AND channel=?", (i.guild_id,i.channel_id)).fetchone():
            return await say(i, "This ticket is no longer active.")
        try:
            message = await i.channel.fetch_message(i.message.id)
            view = discord.ui.LayoutView.from_message(message, timeout=None)
            box = view.children[0]
            row = box.children[-1]
            claimed, escalated = (item.disabled for item in row.children[:2])
            if (escalated if escalate else claimed):
                return await say(i, "This case has already been escalated." if escalate else "This case has already been claimed.")
            status = view.find_item(102 if escalate else 101)
            status.content = (f"**Priority**  🟡 Escalated by {i.user.mention}" if escalate
                              else f"**Assigned to**  {i.user.mention}")
            box.remove_item(row)
            box.add_item(case_controls(claimed or not escalate, escalated or escalate))
            await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            return await say(i, f"Could not update this case. {exc}")
        action = "escalated" if escalate else "claimed"
        await log(i.guild, f"Ticket {action} · {i.channel.mention} · by {i.user.mention}")


async def claim_ticket(i):
    await update_case(i, escalate=False)


async def escalate_ticket(i):
    await update_case(i, escalate=True)


async def close_ticket(i):
    row = db.execute("SELECT member FROM tickets WHERE guild=? AND channel=?", (i.guild_id,i.channel_id)).fetchone()
    if not row or not is_staff(i.user):
        return await say(i, "Only support staff can close an active ticket.")
    async def confirm(event):
        if not is_staff(event.user):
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
    title = data.get("title", "Preset Support Desk")
    description = data.get("description", "Need help with Preset or your ER:LC community? Open a case and our support team will take it from there.")
    return branded(discord.ui.TextDisplay(f"### {title}\n{description}"),
        discord.ui.TextDisplay("**When you write in, please**\n- Keep each case focused on one issue.\n- Include your server name or ER:LC join code if it’s relevant.\n- Tell us what happened and what you expected to see."),
        discord.ui.Separator(), discord.ui.TextDisplay("Your draft is private. Support staff can see your answers once you submit the case."),
        discord.ui.ActionRow(button("Open a Case", open_picker, "preset:open")), timeout=None)


DESTINATIONS = {"category":"Ticket category", "staff":"Support role", "tickets":"Ticket panel channel",
                "logs":"Log channel", "welcome":"Welcome channel"}

publish_locks = {}


async def publish_panel(member, fallback=None):
    if not is_staff(member):
        raise ValueError("Only members with the support staff role can publish the ticket panel.")
    guild = member.guild
    async with publish_locks.setdefault(guild.id, asyncio.Lock()):
        current = settings(guild.id)
        dest = guild.get_channel(current.get("tickets")) if current.get("tickets") else fallback
        if not isinstance(dest, discord.TextChannel):
            raise ValueError("Choose a ticket panel text channel in .ticketpanel settings.")
        if not guild.get_channel(current.get("category")):
            raise ValueError("Set the support role and ticket category in .ticketpanel settings first.")
        view = public_panel(current)
        old = current.get("published", [])
        if old and old[0] == dest.id:
            try:
                await dest.get_partial_message(old[1]).edit(view=view, attachments=art_files())
                return f"Panel updated in {dest.mention}."
            except discord.NotFound:
                pass
        msg = await dest.send(view=view, files=art_files())
        save(guild.id, tickets=dest.id, published=[dest.id, msg.id])
        return f"Panel published in {dest.mention}."


async def configure(i):
    data = settings(i.guild_id)
    choices = {**DESTINATIONS, "copy":"Ticket panel text", "draft":"Ticket draft text", "type":"Add or edit ticket type",
               "remove":"Remove ticket type", "greeting":"Welcome message", "forum":"Create forum channel",
               "publish":"Publish ticket panel"}
    menu = discord.ui.Select(placeholder="Choose a setting", options=[
        discord.SelectOption(label=v,value=k) for k,v in choices.items()])

    async def select(event):
        key = menu.values[0]
        current = settings(event.guild_id)
        if key in DESTINATIONS:
            if key == "staff" and event.guild.get_role(STAFF_ROLE):
                return await say(event, f"Preset uses <@&{STAFF_ROLE}> for support in this server.")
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
            await event.response.defer(ephemeral=True)
            return await say(event, await publish_panel(event.user))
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
            "draft":[(label, draft_copy(current)[field], limit, field == "instructions")
                     for field, (label, _, limit) in DRAFT_FIELDS.items()],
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
                elif key == "draft":
                    save(ev.guild_id, draft_text=dict(zip(DRAFT_FIELDS, values)))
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
    role = staff_role(i.guild)
    if role:
        data["staff"] = role.id
    lines = [f"**{label}**  " + (f"<{'@&' if key=='staff' else '#'}{data[key]}>" if data.get(key) else "Unset")
             for key,label in DESTINATIONS.items()]
    lines.append("**Ticket types**  " + ", ".join(ticket_types(data)))
    await i.response.send_message(view=panel("Preset settings","\n".join(lines),menu),ephemeral=True)


class Preset(commands.Bot):
    async def setup_hook(self):
        self.add_view(public_panel({}))
        controls = discord.ui.LayoutView(timeout=None)
        controls.add_item(case_controls())
        self.add_view(controls)


intents = discord.Intents.default()
intents.members = intents.message_content = True
bot = Preset(command_prefix=".",intents=intents,allowed_mentions=discord.AllowedMentions.none())


@bot.group(invoke_without_command=True)
@commands.guild_only()
async def ticketpanel(ctx):
    """Publish or refresh the Preset Support Desk."""
    try:
        result = await publish_panel(ctx.author, ctx.channel)
    except (ValueError, discord.HTTPException) as exc:
        return await ctx.send(str(exc)[:1500], delete_after=15)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    if settings(ctx.guild.id).get("tickets") != ctx.channel.id:
        await ctx.send(result, delete_after=10)


@ticketpanel.command(name="settings")
@commands.guild_only()
@commands.has_guild_permissions(manage_guild=True)
async def ticket_settings(ctx):
    await ctx.send(view=panel("Preset settings","Manage this server’s tickets, forums, logs, and welcomes.",
                              button("Open settings", managed(configure))))
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@ticket_settings.error
async def settings_error(ctx, error):
    if isinstance(error, commands.CheckFailure):
        await ctx.send("Run .ticketpanel settings in a server where you have Manage Server permission.",delete_after=10)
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
