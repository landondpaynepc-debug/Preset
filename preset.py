"""Preset Discord bot. Requires discord.py>=2.6,<3 and DISCORD_TOKEN."""
from pathlib import Path
import asyncio
from io import BytesIO
from datetime import timedelta
from html import escape
from base64 import b64encode
import re
from weakref import WeakValueDictionary
import json
import logging
import os
import sqlite3

import discord
from aiohttp import web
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
PANEL_CHANNEL = 1578295912323743886
WELCOME_CHANNEL = 1578460044524126300
TRANSCRIPT_CHANNEL = 1578540704571855039
JOIN_ROLE = 1578265503124824154
WELCOME_EMOJI = "<:Preset:1578152768911315015>"
TICKET_CATEGORY = 1578296306600779957
STAFF_ROLE = 1578290776729976882


def staff_role(guild):
    return guild.get_role(STAFF_ROLE)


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
    if i.channel_id != PANEL_CHANNEL:
        return await say(i, f"Open a case from the support panel in <#{PANEL_CHANNEL}>.")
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
        category = guild.get_channel(TICKET_CATEGORY)
        role = staff_role(guild)
        if not isinstance(category, discord.CategoryChannel) or not role or role.is_default():
            return await say(i, f"Preset needs access to ticket category {TICKET_CATEGORY} and staff role {STAFF_ROLE}.")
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
    box = discord.ui.Container(artwork("support.png"), discord.ui.TextDisplay(heading), discord.ui.Separator(),
        discord.ui.TextDisplay("\n\n".join(responses)))
    if files:
        box.add_item(discord.ui.File("attachment://case-intake.txt"))
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay("**Assigned to**  Unclaimed", id=101))
    box.add_item(discord.ui.TextDisplay("**Priority**  Standard", id=102))
    box.add_item(case_controls())
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    return view, [discord.File(ART / "support.png"), *files]


case_locks = WeakValueDictionary()


async def update_case(i, *, escalate):
    if not is_staff(i.user):
        return await say(i, "Only support staff can manage this case.")
    await i.response.defer(ephemeral=True, thinking=True)
    result = await change_case_status(i.channel, i.message.id, i.user, escalate=escalate)
    await say(i, result)


async def change_case_status(channel, message_id, member, *, escalate):
    lock = case_locks.setdefault(channel.id, asyncio.Lock())
    async with lock:
        active = db.execute("SELECT 1 FROM tickets WHERE guild=? AND channel=?",
                            (channel.guild.id, channel.id)).fetchone()
        if not active and channel.category_id != TICKET_CATEGORY:
            return "This ticket is no longer active."
        try:
            message = await channel.fetch_message(message_id)
            view = discord.ui.LayoutView.from_message(message, timeout=None)
            box = view.children[0]
            row = box.children[-1]
            claimed, escalated = (item.disabled for item in row.children[:2])
            if (escalated if escalate else claimed):
                return "This case has already been escalated." if escalate else "This case has already been claimed."
            status = view.find_item(102 if escalate else 101)
            status.content = (f"**Priority**  🟡 Escalated by {member.mention}" if escalate
                              else f"**Assigned to**  {member.mention}")
            box.remove_item(row)
            box.add_item(case_controls(claimed or not escalate, escalated or escalate))
            await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException as exc:
            return f"Could not update this case. {exc}"
        action = "escalated" if escalate else "claimed"
        await log(channel.guild, f"Ticket {action} · {channel.mention} · by {member.mention}")
        return "Ticket escalated." if escalate else "Ticket claimed."


async def claim_ticket(i):
    await update_case(i, escalate=False)


async def escalate_ticket(i):
    await update_case(i, escalate=True)


def html_text(value):
    return escape(str(value), quote=True)


async def transcript(channel, opener, closer, reason):
    rows = []
    claimed = "Unclaimed"
    inquiry = ""
    ref = str(channel.id)
    previous = None
    async for msg in channel.history(limit=None, oldest_first=True):
        body = html_text(msg.clean_content)
        bot_card = msg.author.id == bot.user.id
        for component in msg.components:
            parts = []
            for child in getattr(component, "children", []):
                content = getattr(child, "content", "")
                if not content:
                    continue
                if bot_card and "· Case details" in content:
                    match = re.search(r"PRE-[A-F0-9]+", content)
                    if match:
                        ref = match.group()
                if bot_card and content.startswith("**Assigned to**"):
                    claimed = content.removeprefix("**Assigned to**").strip()
                    match = re.fullmatch(r"<@(\d+)>", claimed)
                    if match:
                        user = channel.guild.get_member(int(match.group(1)))
                        claimed = str(user) if user else match.group(1)
                if bot_card and "**Additional context**" in content:
                    inquiry = content
                parts.append(html_text(content))
            if parts:
                body += '<div class="card">' + "\n\n".join(parts) + '</div>'
        for embed in msg.embeds:
            lines = [embed.title, embed.description, *(f"{f.name}: {f.value}" for f in embed.fields)]
            body += '<div class="card">' + '\n'.join(html_text(x) for x in lines if x) + '</div>'
        for attachment in msg.attachments:
            if bot_card and attachment.filename == "case-intake.txt":
                inquiry = (await attachment.read()).decode("utf-8", errors="replace")
            if attachment.url.startswith("https://"):
                body += f'\n<a href="{html_text(attachment.url)}">{html_text(attachment.filename)}</a>'
        stamp = msg.created_at.strftime("%Y-%m-%d %H:%M UTC")
        grouped = previous and previous.author.id == msg.author.id and (msg.created_at-previous.created_at).total_seconds()<300
        avatar = "" if grouped else f'<img class="avatar" alt="" src="{html_text(msg.author.display_avatar.url)}">'
        label = "" if grouped else f'<b>{html_text(msg.author.display_name)}</b> ' + ('<small>APP</small> ' if msg.author.bot else '')
        rows.append(f'<article><aside>{avatar}</aside><div>{label}<time>{stamp}</time><section>{body}</section></div></article>')
        previous = msg
    member = channel.guild.get_member(opener)
    metadata = {"Ticket": ref, "Channel": "#"+channel.name, "Opened by": f"{member or opener} ({opener})" if member else opener,
                "Claimed by": claimed, "Closed by": str(closer), "Reason": reason or "None provided",
                "Opened": channel.created_at.strftime("%Y-%m-%d %H:%M UTC"),
                "Closed": discord.utils.utcnow().strftime("%Y-%m-%d %H:%M UTC"), "Messages": len(rows)}
    grid = "".join(f'<div><label>{key}</label>{html_text(value)}</div>' for key,value in metadata.items())
    banner = b64encode((ART / "support.png").read_bytes()).decode("ascii")
    css = """*{box-sizing:border-box}body{margin:0;background:#313338;color:#dbdee1;font:15px/1.5 'Segoe UI',sans-serif}
main{max-width:1000px;margin:auto;padding:24px 16px 60px}.banner{width:100%;border-radius:8px}
h1,b{color:#fff}h1{margin-bottom:0}p,time,label,footer{color:#b6bac0}time{font-size:12px}
.grid,.card,.inquiry{background:#292b30;border-radius:8px;padding:14px;margin:8px 0}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px}
label{display:block;text-transform:uppercase;font-size:11px;font-weight:bold}.inquiry,section{white-space:pre-wrap;overflow-wrap:anywhere}
article{display:grid;grid-template-columns:40px 1fr;gap:14px;margin:12px 0}article>div{min-width:0}.avatar{width:40px;border-radius:50%}
a{color:#9dcfff}small{background:#5865f2;color:white;border-radius:4px;padding:2px 4px}footer{border-top:1px solid #525459;margin-top:30px;padding-top:12px}"""
    doc = (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">'
           f'<title>Preset transcript · {html_text(ref)}</title><style>{css}</style><main><img class="banner" alt="Preset Support" src="data:image/png;base64,{banner}">'
           f'<h1>Support · {html_text(ref)}</h1><p>{html_text(channel.guild.name)} · Ticket transcript</p><div class="grid">{grid}</div>'
           f'<div class="inquiry"><label>Intake</label>{html_text(inquiry or "No intake recorded.")}</div>{"".join(rows)}'
           '<footer>Preset HQ · End of transcript</footer></main></html>')
    return discord.File(BytesIO(doc.encode("utf-8")), filename=f"transcript-{channel.id}.html")


async def close_ticket(i):
    if not is_staff(i.user):
        return await say(i, "Only support staff can close an active ticket.")
    row = db.execute("SELECT member FROM tickets WHERE guild=? AND channel=?", (i.guild_id,i.channel_id)).fetchone()
    if not row and i.channel.category_id == TICKET_CATEGORY and i.message.author.id == bot.user.id:
        match = re.fullmatch(r"ticket-(\d+)", i.channel.name)
        if match:
            row = (int(match.group(1)),)
    if not row:
        return await say(i, "This channel is not an active ticket.")
    async def confirm(event, values):
        if not is_staff(event.user):
            return await say(event, "Support staff access is required.")
        await event.response.defer(ephemeral=True)
        dest = event.guild.get_channel(TRANSCRIPT_CHANNEL)
        if not isinstance(dest, discord.TextChannel):
            return await say(event, "The transcript channel is unavailable. The ticket is still open.")
        async with case_locks.setdefault(event.channel_id, asyncio.Lock()):
            try:
                file = await transcript(event.channel, row[0], event.user, values[0])
                try:
                    archived = settings(event.guild_id).get("archive_retry", {})
                    key = str(event.channel_id)
                    summary = f"**Ticket transcript** · #{event.channel.name} · Closed by {event.user.mention}"
                    if key in archived:
                        try:
                            await dest.get_partial_message(archived[key]).edit(content=summary, attachments=[file])
                        except discord.NotFound:
                            file.reset(seek=True)
                            posted = await dest.send(summary, file=file)
                            archived[key] = posted.id
                    else:
                        posted = await dest.send(summary, file=file)
                        archived = settings(event.guild_id).get("archive_retry", {})
                        archived[key] = posted.id
                    save(event.guild_id, archive_retry=archived)
                finally:
                    file.close()
            except discord.HTTPException as exc:
                return await say(event, f"Transcript delivery failed. The ticket is still open. {exc}")
            try:
                await event.channel.delete(reason=f"Ticket closed by {event.user.id}")
            except discord.HTTPException as exc:
                return await say(event, f"Transcript saved, but channel deletion failed. {exc}")
            archived = settings(event.guild_id).get("archive_retry", {})
            archived.pop(key, None)
            save(event.guild_id, archive_retry=archived)
        with db:
            db.execute("DELETE FROM tickets WHERE channel=?", (event.channel_id,))
        await log(event.guild, f"Ticket closed · channel {event.channel_id} · <@{row[0]}> · by {event.user.mention}")
    form = Form("Archive and close ticket", [("Closure reason (optional)", None, 500, True)], confirm)
    form.fields[0].required = False
    await i.response.send_modal(form)


def public_panel(data):
    title = data.get("title", "Preset Support Desk")
    description = data.get("description", "Need help with Preset or your ER:LC community? Open a case and our support team will take it from there.")
    return branded(discord.ui.TextDisplay(f"### {title}\n{description}"),
        discord.ui.TextDisplay("**When you write in, please**\n- Keep each case focused on one issue.\n- Include your server name if it’s relevant.\n- Tell us what happened and what you expected to see."),
        discord.ui.Separator(), discord.ui.TextDisplay("Your draft is private. Support staff can see your answers once you submit the case."),
        discord.ui.ActionRow(button("Open a Case", open_picker, "preset:open")), timeout=None)


publish_locks = {}


async def publish_panel(member):
    if not is_staff(member):
        raise ValueError("Only members with the support staff role can publish the ticket panel.")
    guild = member.guild
    async with publish_locks.setdefault(guild.id, asyncio.Lock()):
        current = settings(guild.id)
        dest = guild.get_channel(PANEL_CHANNEL)
        if not isinstance(dest, discord.TextChannel):
            raise ValueError(f"Preset cannot access panel channel {PANEL_CHANNEL} in this server.")
        if not isinstance(guild.get_channel(TICKET_CATEGORY), discord.CategoryChannel):
            raise ValueError(f"Preset needs access to category {TICKET_CATEGORY} to create private tickets.")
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


class Preset(commands.Bot):
    health_runner = None
    banners_checked = False

    async def refresh_panel_wording(self, channel):
        async for message in channel.history(limit=100):
            if message.author.id != self.user.id or not message.components:
                continue
            view = discord.ui.LayoutView.from_message(message, timeout=None)
            opener = next((item for item in view.walk_children()
                           if getattr(item, "custom_id", None) == "preset:open"), None)
            if opener is None:
                continue
            opener.callback = open_picker
            for item in view.walk_children():
                if isinstance(item, discord.ui.TextDisplay) and "server name or ER:LC join code" in item.content:
                    item.content = item.content.replace("server name or ER:LC join code", "server name")
                    await message.edit(view=view, allowed_mentions=discord.AllowedMentions.none())
                    logging.getLogger("discord.client").info("Updated server-name wording on support panel %s", message.id)
                    break

    async def refresh_case_banners(self, category):
        updated = 0
        for channel in category.text_channels:
            if not channel.name.startswith("ticket-"):
                continue
            try:
                async with case_locks.setdefault(channel.id, asyncio.Lock()):
                    async for message in channel.history(limit=3, oldest_first=True):
                        if message.author.id != self.user.id or not message.components:
                            continue
                        view = discord.ui.LayoutView.from_message(message, timeout=None)
                        box = view.children[0]
                        if not isinstance(box, discord.ui.Container) or not view.find_item(101):
                            continue
                        items = list(box.children)
                        if isinstance(items[0], discord.ui.MediaGallery):
                            break
                        row = items[-1]
                        if [getattr(b, "custom_id", None) for b in row.children] != [
                                "preset:claim", "preset:escalate", "preset:close"]:
                            continue
                        box.clear_items()
                        box.add_item(artwork("support.png"))
                        for item in items[:-1]:
                            box.add_item(item)
                        box.add_item(case_controls(row.children[0].disabled, row.children[1].disabled))
                        banner = discord.File(ART / "support.png")
                        try:
                            await message.edit(view=view, attachments=[*message.attachments, banner],
                                               allowed_mentions=discord.AllowedMentions.none())
                        finally:
                            banner.close()
                        updated += 1
                        break
            except discord.HTTPException:
                logging.getLogger("discord.client").exception("Could not refresh case banner in %s", channel.id)
        logging.getLogger("discord.client").info("Existing case cards updated with support banner: %s", updated)

    async def health(self, request):
        ready = self.is_ready()
        return web.Response(text="ready" if ready else "connecting", status=200 if ready else 503)

    async def on_ready(self):
        if self.health_runner is None and (os.getenv("RENDER") or os.getenv("PORT")):
            app = web.Application()
            app.router.add_get("/", self.health)
            app.router.add_get("/health", self.health)
            runner = web.AppRunner(app)
            await runner.setup()
            await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()
            self.health_runner = runner
        panel_channel = self.get_channel(PANEL_CHANNEL)
        archive = self.get_channel(TRANSCRIPT_CHANNEL)
        if isinstance(archive, discord.TextChannel):
            perms = archive.permissions_for(archive.guild.me)
            logging.getLogger("discord.client").info("Transcript channel ready=%s",
                perms.view_channel and perms.send_messages and perms.attach_files)
        category = self.get_channel(TICKET_CATEGORY)
        welcome = self.get_channel(WELCOME_CHANNEL)
        if isinstance(welcome, discord.TextChannel):
            me = welcome.guild.me
            permissions = welcome.permissions_for(me)
            role = welcome.guild.get_role(JOIN_ROLE)
            emoji = self.get_emoji(1578152768911315015)
            logging.getLogger("discord.client").info(
                "Welcome checks: channel writable=%s, join role assignable=%s, Preset emoji available=%s",
                permissions.view_channel and permissions.send_messages,
                bool(role and me.guild_permissions.manage_roles and role.is_assignable()),
                bool(emoji and emoji.is_usable()))
        logging.getLogger("discord.client").info(
            "Preset ready as %s. Panel text channel=%s, ticket category=%s, staff role=%s",
            self.user, isinstance(panel_channel, discord.TextChannel),
            isinstance(category, discord.CategoryChannel),
            bool(panel_channel and panel_channel.guild.get_role(STAFF_ROLE)))
        if isinstance(category, discord.CategoryChannel) and not self.banners_checked:
            self.banners_checked = True
            await self.refresh_case_banners(category)
            if isinstance(panel_channel, discord.TextChannel):
                await self.refresh_panel_wording(panel_channel)

    async def close(self):
        if self.health_runner:
            await self.health_runner.cleanup()
            self.health_runner = None
        await super().close()

    async def setup_hook(self):
        self.add_view(public_panel({}))
        self.add_view(affiliates_panel({}))
        controls = discord.ui.LayoutView(timeout=None)
        controls.add_item(case_controls())
        self.add_view(controls)


intents = discord.Intents.default()
intents.members = True
intents.message_content = True
bot = Preset(command_prefix=".",help_command=None,intents=intents,allowed_mentions=discord.AllowedMentions.none())


@bot.command(ignore_extra=False)
@commands.guild_only()
async def ticketpanel(ctx):
    """Publish or refresh the Preset Support Desk."""
    try:
        result = await publish_panel(ctx.author)
    except (ValueError, discord.HTTPException) as exc:
        return await ctx.send(str(exc)[:1500], delete_after=15)
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass
    if ctx.channel.id != PANEL_CHANNEL:
        await ctx.send(result, delete_after=10)


@bot.event
async def on_member_join(member):
    if member.bot:
        return
    guild = member.guild
    role = guild.get_role(JOIN_ROLE)
    channel = guild.get_channel(WELCOME_CHANNEL)
    if role and role not in member.roles:
        try:
            await member.add_roles(role, reason="Preset HQ member joined")
        except discord.HTTPException:
            logging.getLogger("discord.client").exception("Could not grant join role to %s", member.id)
    if isinstance(channel, discord.TextChannel):
        view = panel(f"{WELCOME_EMOJI} Welcome to Preset HQ!",
                     f"Glad you’re here, {member.mention}. If you need help with Preset, open a case in <#{PANEL_CHANNEL}>.")
        await channel.send(view=view, allowed_mentions=discord.AllowedMentions(
            users=[member], roles=False, everyone=False, replied_user=False))


@bot.event
async def on_guild_channel_delete(channel):
    with db:
        db.execute("DELETE FROM tickets WHERE channel=?", (channel.id,))


INFO_TEXT = """## Hey! Welcome to Preset.

We’re glad you’re here. Our team is working behind the scenes on **moderation tools for ER:LC communities**. We’re asking for **a couple of weeks** to finish the next update, test the commands, and make sure each panel is easy to use during a live session.

Our goal is simple. When a staff call comes in, your moderators should be able to find what they need, take action, and get back to the session. That’s the experience we’re building with Preset.

**Thank you for your patience and support.** Whether you’ve been following Preset from the start or just found us, we appreciate you giving us the time to get this right.

**Keep an eye on this channel for our next update.** We’re looking forward to showing you what we’ve been working on and how your staff can put it to use."""


@bot.command(ignore_extra=False)
@commands.guild_only()
async def info(ctx):
    if not is_staff(ctx.author):
        return await ctx.send("Only support staff can post the information panel.",
                              nonce=ctx.message.id, delete_after=10)
    banner = discord.File(ART / "information.webp")
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(artwork("information.webp"),
        discord.ui.TextDisplay(INFO_TEXT), discord.ui.Separator(),
        discord.ui.TextDisplay("**See you soon!**\n*The Core Team - Preset*")))
    try:
        await ctx.send(view=view, file=banner, nonce=ctx.message.id)
    finally:
        banner.close()
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


RULES_TEXT = """**1. Common Sense**
Exercise good judgment when communicating and sharing media. Avoid disruptive or inappropriate behavior.

**2. Be Respectful**
Treat all members, staff, and developers with courtesy and professionalism at all times.

**3. No Spamming**
Do not flood channels with repetitive messages, tickets, reactions, or unnecessary pings.

**4. No Harassment or Hate Speech**
Harassment, discrimination, bullying, or the use of offensive language will not be tolerated under any circumstances.

**5. Use Forums Properly**
Support forums and channels are to be used solely for legitimate questions, issues, or feedback.

**6. No Advertising or Self-Promotion**
Promotion of external servers, services, products, or social media accounts is prohibited without prior staff approval."""


@bot.command(ignore_extra=False)
@commands.guild_only()
async def rules(ctx):
    if not is_staff(ctx.author):
        return await ctx.send("Only support staff can post the rules panel.", nonce=ctx.message.id, delete_after=10)
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        artwork("guidelines.webp"),
        discord.ui.TextDisplay(RULES_TEXT),
        discord.ui.Separator(),
        discord.ui.TextDisplay("All members are expected to comply with Discord’s Terms of Service and Roblox’s Terms of Use. "
                               "Staff reserve the right to take moderation action at their discretion, including for behavior not explicitly listed above."),
        artwork("support-footer.png"),
    ))
    files = [discord.File(ART / name) for name in ("guidelines.webp", "support-footer.png")]
    try:
        await ctx.send(view=view, files=files, nonce=ctx.message.id)
    finally:
        for file in files:
            file.close()
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


class AffiliateSelect(discord.ui.Select):
    def __init__(self, partners):
        super().__init__(
            custom_id="preset:affiliate", placeholder="Choose an affiliate",
            options=[discord.SelectOption(label=name, value=key) for key, (name, _) in partners.items()]
                    or [discord.SelectOption(label="No affiliates yet", value="empty")],
            disabled=not partners,
        )

    async def callback(self, interaction):
        partners = settings(interaction.guild_id).get("affiliates", {})
        partner = partners.get(self.values[0])
        await interaction.response.edit_message(view=affiliates_panel(partners))
        if partner is None:
            return await say(interaction, "That affiliate is no longer available.")
        name, url = partner
        view = discord.ui.View()
        view.add_item(discord.ui.Button(label="Join Discord server", url=url))
        await interaction.followup.send(f"**{discord.utils.escape_markdown(name)}**",
                                        view=view, ephemeral=True)


def affiliates_panel(partners):
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.Container(
        artwork("affiliates.webp"),
        discord.ui.TextDisplay("## Preset Affiliates\nSelect a community below to get its Discord invite."
                               if partners else "## Preset Affiliates\nNo affiliates have been added yet."),
        discord.ui.ActionRow(AffiliateSelect(partners)),
        artwork("support-footer.png"),
    ))
    return view


@bot.command(name="parters", aliases=["partners"], ignore_extra=False)
@commands.guild_only()
async def post_affiliates(ctx):
    if not is_staff(ctx.author):
        return await ctx.send("Only support staff can post the affiliates panel.", nonce=ctx.message.id, delete_after=10)
    view = affiliates_panel(settings(ctx.guild.id).get("affiliates", {}))
    files = [discord.File(ART / name) for name in ("affiliates.webp", "support-footer.png")]
    try:
        message = await ctx.send(view=view, files=files, nonce=ctx.message.id)
    finally:
        for file in files:
            file.close()
    save(ctx.guild.id, affiliates_panel=[ctx.channel.id, message.id])
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


@bot.command(ignore_extra=False)
@commands.guild_only()
async def addpartner(ctx):
    if not is_staff(ctx.author):
        return await ctx.send("Only support staff can add affiliates.", nonce=ctx.message.id, delete_after=10)

    async def submit(interaction, values):
        if interaction.user.id != ctx.author.id or not is_staff(interaction.user):
            return await say(interaction, "Only the staff member who opened this form can submit it.")
        name, invite = values
        match = re.fullmatch(r"(?:https?://)?(?:www\.)?(?:discord\.gg/|discord(?:app)?\.com/invite/)([A-Za-z0-9-]{2,100})/?", invite, re.IGNORECASE)
        if not name or match is None:
            return await say(interaction, "Enter a partner name and a Discord invite link.")
        key = name.casefold()
        data = settings(ctx.guild.id)
        partners = data.get("affiliates", {})
        if key not in partners and len(partners) >= 25:
            return await say(interaction, "The dropdown can hold up to 25 affiliates.")
        partners[key] = [name, "https://discord.gg/" + match.group(1)]
        save(ctx.guild.id, affiliates=partners)
        await interaction.response.defer(ephemeral=True, thinking=True)
        posted = data.get("affiliates_panel")
        channel = ctx.guild.get_channel(posted[0]) if posted else None
        if channel:
            try:
                message = channel.get_partial_message(posted[1])
                await message.edit(view=affiliates_panel(settings(ctx.guild.id)["affiliates"]))
            except discord.HTTPException:
                return await say(interaction, "Affiliate saved. Run .parters to post the updated list.")
        await say(interaction, "Affiliate saved.")

    async def open_form(interaction):
        if interaction.user.id != ctx.author.id or not is_staff(interaction.user):
            return await say(interaction, "Only the staff member who ran .addpartner can use this form.")
        await interaction.response.send_modal(Form(
            "Add an affiliate", [("Partner name", None, 50, False),
                                  ("Discord invite link", None, 135, False)], submit))

    await ctx.send(view=panel("Add an affiliate", "Enter the community name and Discord invite.",
                              button("Add partner", open_form)), nonce=ctx.message.id)


def can_moderate():
    async def check(ctx):
        if not is_staff(ctx.author):
            raise commands.CheckFailure("Only Preset staff can run moderation commands.")
        return True
    return commands.check(check)


def check_target(ctx, member):
    guild = ctx.guild
    if member.id in (guild.owner_id, ctx.author.id, guild.me.id):
        raise commands.BadArgument("Choose a member other than yourself, the server owner, or Preset.")
    if (ctx.author.id != guild.owner_id and member.top_role >= ctx.author.top_role) or member.top_role >= guild.me.top_role:
        raise commands.BadArgument("The target must be below both your role and Preset’s role.")


def audit_reason(ctx, reason):
    return f"{ctx.author} ({ctx.author.id}) | {reason}"[:512]


@bot.command(name="cmds", aliases=["commands"], ignore_extra=False)
@commands.guild_only()
async def command_list(ctx):
    await ctx.send(view=panel("Preset Commands",
        "**Moderation · Staff with the matching Discord permission**\n"
        "`.kick @member [reason]` — Remove a member.\n"
        "`.ban @member [reason]` — Ban a member.\n"
        "`.unban user_id [reason]` — Lift a ban.\n"
        "`.timeout @member minutes [reason]` — Time out a member for up to 28 days.\n"
        "`.untimeout @member [reason]` — Remove a timeout.\n"
        "`.purge amount` — Delete up to 100 recent messages from this channel.\n\n"
        "**Ticket support · Staff**\n"
        "`.claim` Assign to yourself · `.escalate` Raise priority · `.close` Archive and close\n\n"
        "**Staff tools**\n"
        "`.say message` — Post a message as Preset.\n"
        "`.ticketpanel` Support · `.info` Information · `.rules` Guidelines · "
        "`.parters` Affiliates · `.addpartner` Add an affiliate"), nonce=ctx.message.id)


@bot.command()
@commands.guild_only()
@can_moderate()
@commands.has_guild_permissions(kick_members=True)
@commands.bot_has_guild_permissions(kick_members=True)
async def kick(ctx, member: discord.Member, *, reason="No reason provided"):
    check_target(ctx, member)
    await member.kick(reason=audit_reason(ctx, reason))
    await ctx.send(f"Kicked **{discord.utils.escape_markdown(member.display_name)}**.", nonce=ctx.message.id)


@bot.command()
@commands.guild_only()
@can_moderate()
@commands.has_guild_permissions(ban_members=True)
@commands.bot_has_guild_permissions(ban_members=True)
async def ban(ctx, member: discord.Member, *, reason="No reason provided"):
    check_target(ctx, member)
    await member.ban(reason=audit_reason(ctx, reason), delete_message_seconds=0)
    await ctx.send(f"Banned **{discord.utils.escape_markdown(member.display_name)}**.", nonce=ctx.message.id)


@bot.command()
@commands.guild_only()
@can_moderate()
@commands.has_guild_permissions(ban_members=True)
@commands.bot_has_guild_permissions(ban_members=True)
async def unban(ctx, user_id: commands.Range[int, 1, 2**64-1], *, reason="No reason provided"):
    await ctx.guild.unban(discord.Object(id=user_id), reason=audit_reason(ctx, reason))
    await ctx.send(f"Unbanned user `{user_id}`.", nonce=ctx.message.id)


@bot.command()
@commands.guild_only()
@can_moderate()
@commands.has_guild_permissions(moderate_members=True)
@commands.bot_has_guild_permissions(moderate_members=True)
async def timeout(ctx, member: discord.Member, minutes: commands.Range[int, 1, 40320], *, reason="No reason provided"):
    check_target(ctx, member)
    await member.timeout(timedelta(minutes=minutes), reason=audit_reason(ctx, reason))
    await ctx.send(f"Timed out **{discord.utils.escape_markdown(member.display_name)}** for {minutes} minute(s).",
                   nonce=ctx.message.id)


@bot.command()
@commands.guild_only()
@can_moderate()
@commands.has_guild_permissions(moderate_members=True)
@commands.bot_has_guild_permissions(moderate_members=True)
async def untimeout(ctx, member: discord.Member, *, reason="No reason provided"):
    check_target(ctx, member)
    await member.timeout(None, reason=audit_reason(ctx, reason))
    await ctx.send(f"Removed the timeout for **{discord.utils.escape_markdown(member.display_name)}**.",
                   nonce=ctx.message.id)


@bot.command(ignore_extra=False)
@commands.guild_only()
@can_moderate()
@commands.has_permissions(manage_messages=True)
@commands.bot_has_permissions(manage_messages=True, read_message_history=True)
async def purge(ctx, amount: commands.Range[int, 1, 100]):
    deleted = await ctx.channel.purge(limit=amount, before=ctx.message, reason=audit_reason(ctx, "Channel cleanup"))
    await ctx.send(f"Deleted {len(deleted)} message(s).", nonce=ctx.message.id, delete_after=5)


@bot.command(name="say")
@commands.guild_only()
@can_moderate()
async def say_command(ctx, *, message: commands.Range[str, 1, 2000]):
    await ctx.send(message, nonce=ctx.message.id, allowed_mentions=discord.AllowedMentions.none())
    try:
        await ctx.message.delete()
    except discord.HTTPException:
        pass


async def run_ticket_command(ctx, action):
    channel = ctx.channel
    if not isinstance(channel, discord.TextChannel) or channel.category_id != TICKET_CATEGORY:
        return await ctx.send("Run this command inside a Preset ticket.", nonce=ctx.message.id, delete_after=10)
    async for message in channel.history(limit=10, oldest_first=True):
        if message.author.id != bot.user.id or not message.components:
            continue
        view = discord.ui.LayoutView.from_message(message)
        if view.find_item(101) is None or view.find_item(102) is None:
            continue
        if action == "close":
            async def open_close_form(interaction):
                if interaction.user.id != ctx.author.id:
                    return await say(interaction, "Only the staff member who ran .close can use this button.")
                await close_ticket(interaction)

            return await ctx.send(view=panel("Close this ticket?", "Add a closure reason and archive the transcript.",
                                             button("Archive and close", open_close_form)), nonce=ctx.message.id)
        result = await change_case_status(channel, message.id, ctx.author, escalate=action == "escalate")
        return await ctx.send(result, nonce=ctx.message.id, delete_after=10)
    await ctx.send("Preset couldn’t find the ticket case card.", nonce=ctx.message.id, delete_after=10)


@bot.command(ignore_extra=False)
@commands.guild_only()
@can_moderate()
async def claim(ctx):
    await run_ticket_command(ctx, "claim")


@bot.command(ignore_extra=False)
@commands.guild_only()
@can_moderate()
async def escalate(ctx):
    await run_ticket_command(ctx, "escalate")


@bot.command(ignore_extra=False)
@commands.guild_only()
@can_moderate()
async def close(ctx):
    await run_ticket_command(ctx, "close")


@bot.event
async def on_command_error(ctx, error):
    if ctx.command is None or ctx.command.has_error_handler():
        return
    error = getattr(error, "original", error)
    if isinstance(error, commands.UserInputError):
        reply = f"{error}\nUsage: `.{ctx.command.qualified_name} {ctx.command.signature}`"
    elif isinstance(error, commands.CheckFailure):
        reply = str(error)
    elif isinstance(error, discord.NotFound):
        reply = "Discord could not find the requested member, ban, or message."
    elif isinstance(error, discord.HTTPException):
        reply = "Discord could not complete this action. Check Preset’s permissions and role position."
    else:
        logging.getLogger("discord.client").error("Command failed: %s", ctx.command, exc_info=error)
        return
    await ctx.send(reply[:1900], nonce=ctx.message.id, delete_after=15)


if __name__ == "__main__":
    bot.run(os.environ["DISCORD_TOKEN"])
