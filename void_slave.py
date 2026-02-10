import json
import re
import datetime
from typing import Optional, List, Tuple

import discord
from discord import app_commands
from discord.ext import commands
import aiosqlite


# =========================
# Config
# =========================

with open("config.json", "r", encoding="utf-8") as f:
    CONFIG = json.load(f)

TOKEN = CONFIG["token"]
GUILD_ID = int(CONFIG["guild_id"])
SUPPORT_ROLE_ID = int(CONFIG["support_role_id"])
TICKET_CATEGORY_ID = int(CONFIG["ticket_category_id"])

EXPOSED_CHANNEL_ID = int(CONFIG.get("exposed_channel_id", 0))
EXPOSED_CHANNEL_NAME = str(CONFIG.get("exposed_channel_name", "exposed"))

AUTO_BAN_ON_BLACKLIST = bool(CONFIG.get("auto_ban_on_blacklist", True))


# =========================
# Utilities
# =========================

def utc_now_str() -> str:
    return datetime.datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S UTC")


def sanitize_channel_name(name: str) -> str:
    name = name.lower()
    name = re.sub(r"[^a-z0-9\-]", "-", name)
    name = re.sub(r"-+", "-", name).strip("-")
    return name[:90] if name else "ticket"


async def get_support_role(guild: discord.Guild) -> Optional[discord.Role]:
    return guild.get_role(SUPPORT_ROLE_ID)


async def get_exposed_channel(guild: discord.Guild) -> Optional[discord.TextChannel]:
    if EXPOSED_CHANNEL_ID and EXPOSED_CHANNEL_ID != 0:
        ch = guild.get_channel(EXPOSED_CHANNEL_ID)
        return ch if isinstance(ch, discord.TextChannel) else None

    target = EXPOSED_CHANNEL_NAME.lower()
    for ch in guild.text_channels:
        if ch.name.lower() == target:
            return ch
    return None


# =========================
# Database
# =========================

DB_PATH = "void_slave.db"

CREATE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS blacklist (
    user_id INTEGER PRIMARY KEY,
    reason TEXT,
    evidence TEXT,
    added_by INTEGER,
    added_at TEXT
);

CREATE TABLE IF NOT EXISTS tickets (
    channel_id INTEGER PRIMARY KEY,
    owner_id INTEGER,
    ticket_type TEXT,
    created_at TEXT,
    status TEXT
);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: Optional[aiosqlite.Connection] = None

    async def init(self):
        self.conn = await aiosqlite.connect(self.path)
        await self.conn.executescript(CREATE_TABLES_SQL)
        await self.conn.commit()

    async def bl_add(self, user_id: int, reason: str, evidence: str, added_by: int):
        assert self.conn
        await self.conn.execute(
            "INSERT OR REPLACE INTO blacklist(user_id, reason, evidence, added_by, added_at) VALUES(?,?,?,?,?)",
            (user_id, reason, evidence, added_by, utc_now_str()),
        )
        await self.conn.commit()

    async def bl_remove(self, user_id: int):
        assert self.conn
        await self.conn.execute("DELETE FROM blacklist WHERE user_id=?", (user_id,))
        await self.conn.commit()

    async def bl_get(self, user_id: int):
        assert self.conn
        cur = await self.conn.execute(
            "SELECT user_id, reason, evidence, added_by, added_at FROM blacklist WHERE user_id=?",
            (user_id,),
        )
        return await cur.fetchone()

    async def bl_list(self, limit: int = 50):
        assert self.conn
        cur = await self.conn.execute(
            "SELECT user_id, reason, evidence, added_by, added_at FROM blacklist ORDER BY added_at DESC LIMIT ?",
            (limit,),
        )
        return await cur.fetchall()

    async def ticket_add(self, channel_id: int, owner_id: int, ticket_type: str):
        assert self.conn
        await self.conn.execute(
            "INSERT OR REPLACE INTO tickets(channel_id, owner_id, ticket_type, created_at, status) VALUES(?,?,?,?,?)",
            (channel_id, owner_id, ticket_type, utc_now_str(), "open"),
        )
        await self.conn.commit()

    async def ticket_close(self, channel_id: int):
        assert self.conn
        await self.conn.execute("UPDATE tickets SET status=? WHERE channel_id=?", ("closed", channel_id))
        await self.conn.commit()

    async def ticket_get(self, channel_id: int):
        assert self.conn
        cur = await self.conn.execute(
            "SELECT channel_id, owner_id, ticket_type, created_at, status FROM tickets WHERE channel_id=?",
            (channel_id,),
        )
        return await cur.fetchone()


db = DB(DB_PATH)


# =========================
# Bot setup
# =========================

intents = discord.Intents.default()
intents.members = False  # needed for auto-ban on join
bot = commands.Bot(command_prefix="!", intents=intents)

GUILD_OBJ = discord.Object(id=GUILD_ID)


# =========================
# Ticket Types (Dropdown)
# =========================

TICKET_OPTIONS: List[Tuple[str, str, str]] = [
    ("Purchase", "Purchase 💵", "Orders, payments, product questions."),
    ("Support", "Support 💻", "Help, issues, troubleshooting."),
    ("Partnership", "Partnership 🤝", "Business / collabs."),
    ("Report", "Report 🚨", "Report a user or incident."),
]


# =========================
# Transcript
# =========================

async def build_transcript(channel: discord.TextChannel, limit: int = 250) -> bytes:
    lines: List[str] = []
    lines.append(f"Transcript for #{channel.name} ({channel.id})")
    lines.append(f"Generated: {utc_now_str()}")
    lines.append("-" * 70)

    async for msg in channel.history(limit=limit, oldest_first=True):
        ts = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        author = f"{msg.author} ({msg.author.id})"
        content = msg.content.replace("\n", "\\n")
        lines.append(f"[{ts}] {author}: {content}")

    return "\n".join(lines).encode("utf-8")


# =========================
# Ticket Creation
# =========================

async def create_ticket(interaction: discord.Interaction, ticket_type: str):
    guild = interaction.guild
    if not guild:
        return await interaction.response.send_message("Server only.", ephemeral=True)

    category = guild.get_channel(TICKET_CATEGORY_ID)
    if not isinstance(category, discord.CategoryChannel):
        return await interaction.response.send_message("Ticket category is not set correctly.", ephemeral=True)

    staff_role = await get_support_role(guild)
    if not staff_role:
        return await interaction.response.send_message("Support role is not set correctly.", ephemeral=True)

    base_name = sanitize_channel_name(f"{ticket_type}-{interaction.user.name}")
    name = base_name
    n = 2
    while discord.utils.get(guild.text_channels, name=name):
        name = f"{base_name}-{n}"
        n += 1

    overwrites = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        staff_role: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True),
        guild.me: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True, manage_channels=True),
    }

    channel = await guild.create_text_channel(
        name=name,
        category=category,
        overwrites=overwrites,
        reason=f"Void Slave ticket opened by {interaction.user} ({interaction.user.id})",
    )

    await db.ticket_add(channel.id, interaction.user.id, ticket_type)

    embed = discord.Embed(
        title=f"🎫 {ticket_type}",
        description=(
            f"{interaction.user.mention} — drop your details here.\n\n"
            f"**Keep it clear:** what you need, what you tried, and any proof/screenshots if relevant."
        ),
        color=0x2B2D31
    )
    embed.add_field(name="Opened", value=utc_now_str(), inline=True)
    embed.add_field(name="Owner", value=f"{interaction.user} ({interaction.user.id})", inline=False)
    embed.set_footer(text="Void Slave • Ticket System")

    await channel.send(content=f"{staff_role.mention}", embed=embed, view=TicketChannelControls())

    await interaction.response.send_message(f"✅ Created: {channel.mention}", ephemeral=True)


# =========================
# UI: Ticket Dropdown View
# =========================

class TicketTypeSelect(discord.ui.Select):
    def __init__(self):
        options = []
        for label, value, desc in TICKET_OPTIONS:
            emoji = None
            if "💵" in value:
                emoji = "💵"
            elif "💻" in value:
                emoji = "💻"
            elif "🤝" in value:
                emoji = "🤝"
            elif "🚨" in value:
                emoji = "🚨"

            options.append(
                discord.SelectOption(
                    label=label,
                    value=value,
                    description=desc,
                    emoji=emoji
                )
            )

        super().__init__(
            placeholder="Choose your ticket type…",
            min_values=1,
            max_values=1,
            options=options,
            custom_id="voidslave_ticket_select"
        )

    async def callback(self, interaction: discord.Interaction):
        await create_ticket(interaction, self.values[0])


class TicketDropdownView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(TicketTypeSelect())


# =========================
# UI: Ticket Channel Controls
# =========================

class TicketChannelControls(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Close Ticket", style=discord.ButtonStyle.danger, emoji="🔒", custom_id="voidslave_ticket_close")
    async def close_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not isinstance(interaction.channel, discord.TextChannel):
            return await interaction.response.send_message("Not here.", ephemeral=True)

        row = await db.ticket_get(interaction.channel.id)
        if not row:
            return await interaction.response.send_message("This channel isn’t a ticket.", ephemeral=True)

        _, owner_id, ticket_type, created_at, status = row
        staff_role = await get_support_role(interaction.guild) if interaction.guild else None
        is_staff = staff_role in interaction.user.roles if staff_role else False
        is_owner = interaction.user.id == owner_id

        if not (is_staff or is_owner):
            return await interaction.response.send_message("No permission.", ephemeral=True)

        await db.ticket_close(interaction.channel.id)

        await interaction.response.send_message("Closing ticket…", ephemeral=True)

        exposed = await get_exposed_channel(interaction.guild)
        transcript_bytes = await build_transcript(interaction.channel)

        if exposed:
            file = discord.File(fp=transcript_bytes, filename=f"transcript-{interaction.channel.id}.txt")
            embed = discord.Embed(
                title="✅ Ticket Closed",
                description=(
                    f"**Channel:** {interaction.channel.mention}\n"
                    f"**Type:** {ticket_type}\n"
                    f"**Owner:** <@{owner_id}>\n"
                    f"**Closed by:** {interaction.user.mention}"
                ),
                color=0x2B2D31
            )
            embed.set_footer(text=f"Void Slave • {utc_now_str()}")
            await exposed.send(embed=embed, file=file)

        try:
            await interaction.channel.edit(locked=True, reason="Void Slave: ticket closed")
        except Exception:
            pass

        await interaction.channel.send("🔒 **Closed.** Staff will archive or delete this channel.")


# =========================
# UI: Blacklist Modals
# =========================

class BLAddModal(discord.ui.Modal, title="Void Slave • Add to Blacklist"):
    user_id = discord.ui.TextInput(label="User ID", placeholder="123456789012345678", required=True, max_length=25)
    reason = discord.ui.TextInput(label="Reason", placeholder="Why are they blacklisted?", required=True, max_length=200)
    evidence = discord.ui.TextInput(label="Evidence (optional)", placeholder="Link / note", required=False, max_length=300)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            uid = int(str(self.user_id.value).strip())
        except ValueError:
            return await interaction.response.send_message("Invalid User ID.", ephemeral=True)

        await db.bl_add(uid, str(self.reason.value).strip(), str(self.evidence.value).strip(), interaction.user.id)
        await interaction.response.send_message(f"✅ Blacklisted `{uid}`.", ephemeral=True)


class BLRemoveModal(discord.ui.Modal, title="Void Slave • Remove from Blacklist"):
    user_id = discord.ui.TextInput(label="User ID", placeholder="123456789012345678", required=True, max_length=25)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            uid = int(str(self.user_id.value).strip())
        except ValueError:
            return await interaction.response.send_message("Invalid User ID.", ephemeral=True)

        await db.bl_remove(uid)
        await interaction.response.send_message(f"🗑️ Removed `{uid}` (if it existed).", ephemeral=True)


class BLCheckModal(discord.ui.Modal, title="Void Slave • Check Blacklist"):
    user_id = discord.ui.TextInput(label="User ID", placeholder="123456789012345678", required=True, max_length=25)

    async def on_submit(self, interaction: discord.Interaction):
        try:
            uid = int(str(self.user_id.value).strip())
        except ValueError:
            return await interaction.response.send_message("Invalid User ID.", ephemeral=True)

        row = await db.bl_get(uid)
        if not row:
            return await interaction.response.send_message(f"✅ `{uid}` is not blacklisted.", ephemeral=True)

        user_id, reason, evidence, added_by, added_at = row
        embed = discord.Embed(
            title="⛔ Blacklist Entry",
            description=f"**User ID:** `{user_id}`\n**Reason:** {reason}\n**Evidence:** {evidence or '—'}",
            color=0x2B2D31
        )
        embed.add_field(name="Added by", value=f"<@{added_by}>", inline=True)
        embed.add_field(name="Added at", value=added_at, inline=True)
        await interaction.response.send_message(embed=embed, ephemeral=True)


# =========================
# UI: Main Panel
# =========================

class VoidSlavePanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    async def staff_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            await interaction.response.send_message("Server only.", ephemeral=True)
            return False
        staff_role = await get_support_role(interaction.guild)
        if not staff_role or staff_role not in interaction.user.roles:
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Open Ticket", style=discord.ButtonStyle.success, emoji="🎫", custom_id="voidslave_panel_open_ticket")
    async def open_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="🎫 Ticket Menu",
            description="Choose what you need from the dropdown.",
            color=0x2B2D31
        )
        await interaction.response.send_message(embed=embed, ephemeral=True, view=TicketDropdownView())

    @discord.ui.button(label="Blacklist", style=discord.ButtonStyle.secondary, emoji="⛔", custom_id="voidslave_panel_blacklist")
    async def blacklist(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.staff_check(interaction):
            return

        embed = discord.Embed(
            title="⛔ Blacklist Menu",
            description="Pick an action below.",
            color=0x2B2D31
        )
        await interaction.response.send_message(embed=embed, ephemeral=True, view=BlacklistMenuView())

    @discord.ui.button(label="Blacklist List", style=discord.ButtonStyle.secondary, emoji="📄", custom_id="voidslave_panel_blacklist_list")
    async def blacklist_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.staff_check(interaction):
            return

        rows = await db.bl_list(limit=25)
        if not rows:
            return await interaction.response.send_message("Blacklist is empty.", ephemeral=True)

        lines = []
        for user_id, reason, evidence, added_by, added_at in rows:
            reason_short = (reason[:60] + "…") if len(reason) > 60 else reason
            lines.append(f"• `{user_id}` — {reason_short} (by <@{added_by}>)")

        embed = discord.Embed(
            title="📄 Blacklist (latest 25)",
            description="\n".join(lines)[:3900],
            color=0x2B2D31
        )
        embed.set_footer(text="Void Slave")
        await interaction.response.send_message(embed=embed, ephemeral=True)


class BlacklistMenuView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    async def staff_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.guild:
            await interaction.response.send_message("Server only.", ephemeral=True)
            return False
        staff_role = await get_support_role(interaction.guild)
        if not staff_role or staff_role not in interaction.user.roles:
            await interaction.response.send_message("Staff only.", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="Add", style=discord.ButtonStyle.danger, emoji="➕", custom_id="voidslave_bl_add")
    async def add(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.staff_check(interaction):
            return
        await interaction.response.send_modal(BLAddModal())

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.secondary, emoji="🗑️", custom_id="voidslave_bl_remove")
    async def remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.staff_check(interaction):
            return
        await interaction.response.send_modal(BLRemoveModal())

    @discord.ui.button(label="Check", style=discord.ButtonStyle.secondary, emoji="🔎", custom_id="voidslave_bl_check")
    async def check(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self.staff_check(interaction):
            return
        await interaction.response.send_modal(BLCheckModal())


# =========================
# Slash Command: /panel
# =========================

@bot.tree.command(name="panel", description="Post the Void Slave panel (admin).", guild=GUILD_OBJ)
@app_commands.checks.has_permissions(administrator=True)
async def panel(interaction: discord.Interaction):
    embed = discord.Embed(
        title="VOID SLAVE • CONTROL PANEL",
        description=(
            "**Tickets**\n"
            "Open a private ticket using the dropdown:\n"
            "• Purchase 💵\n"
            "• Support 💻\n"
            "• Partnership 🤝\n"
            "• Report 🚨\n\n"
            "**Blacklist**\n"
            "Staff-only blacklist tools.\n\n"
            "Use the buttons below."
        ),
        color=0x2B2D31
    )
    embed.set_footer(text="Void Slave • Ticket & Blacklist System")
    await interaction.channel.send(embed=embed, view=VoidSlavePanel())
    await interaction.response.send_message("✅ Panel posted.", ephemeral=True)


# =========================
# Auto-ban on join (blacklist)
# =========================

@bot.event
async def on_member_join(member: discord.Member):
    row = await db.bl_get(member.id)
    if not row:
        return

    exposed = await get_exposed_channel(member.guild)
    if exposed:
        user_id, reason, evidence, added_by, added_at = row
        embed = discord.Embed(
            title="🚫 Blacklisted User Joined",
            description=(
                f"**User:** {member.mention}\n"
                f"**Tag/Name:** `{member}`\n"
                f"**ID:** `{member.id}`\n"
                f"**Account Created:** {discord.utils.format_dt(member.created_at, style='F')}"
            ),
            color=0x2B2D31
        )
        embed.add_field(name="Reason", value=reason, inline=False)
        embed.add_field(name="Evidence", value=evidence or "—", inline=False)
        embed.add_field(name="Blacklisted by", value=f"<@{added_by}>", inline=True)
        embed.add_field(name="Blacklisted at", value=added_at, inline=True)
        embed.set_thumbnail(url=member.display_avatar.url)
        embed.set_footer(text="Void Slave")
        await exposed.send(embed=embed)

    if AUTO_BAN_ON_BLACKLIST:
        try:
            await member.guild.ban(member, reason="Void Slave: blacklisted user", delete_message_days=0)
        except Exception:
            pass


# =========================
# Startup
# =========================

@bot.event
async def on_ready():
    await db.init()

    # Persistent views so buttons keep working after restart
    bot.add_view(VoidSlavePanel())
    bot.add_view(TicketChannelControls())

    # Try sync to the configured guild (fast), fall back to global sync if needed
    try:
        await bot.tree.sync(guild=GUILD_OBJ)
    except Exception:
        try:
            await bot.tree.sync()
        except Exception:
            pass

    print(f"Void Slave online as {bot.user} ({bot.user.id})")


bot.run(TOKEN)
