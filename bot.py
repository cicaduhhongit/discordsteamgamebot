# bot.py
import os
import re
import asyncio
import logging
from typing import Optional, List, Dict, Set

import aiohttp
import aiosqlite
import discord
from discord.ext import commands, tasks
from dotenv import load_dotenv

# -----------------------
# Load environment
# -----------------------
load_dotenv(dotenv_path="bot.env")
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
STEAM_API_KEY = os.getenv("STEAM_API_KEY")
DB_PATH = os.getenv("DB_PATH", "steam_games.db")
ENABLE_PERIODIC_REFRESH = os.getenv("ENABLE_PERIODIC_REFRESH", "false").lower() in ("1","true","yes")
REFRESH_INTERVAL_HOURS = int(os.getenv("REFRESH_INTERVAL_HOURS", "24"))

# -----------------------
# Logging
# -----------------------
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("steam-bot")

# -----------------------
# Bot setup
# -----------------------
intents = discord.Intents.default()
intents.message_content = True
intents.members = True
bot = commands.Bot(command_prefix="!", intents=intents)

VANITY_RE = re.compile(r"(?:https?://)?steamcommunity\.com/(?:id|profiles)/([^/]+)/?")

# -----------------------
# Database helpers
# -----------------------
async def init_db():
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                discord_id TEXT PRIMARY KEY,
                steam_id TEXT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS games (
                steam_id TEXT,
                appid INTEGER,
                name TEXT,
                PRIMARY KEY (steam_id, appid)
            )
        """)
        await db.commit()
    log.info("DB initialized")

async def upsert_user(discord_id: str, steam_id: str):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("INSERT OR REPLACE INTO users (discord_id, steam_id) VALUES (?, ?)",
                         (discord_id, steam_id))
        await db.commit()

async def remove_user(discord_id: str) -> Optional[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT steam_id FROM users WHERE discord_id=?", (discord_id,))
        row = await cur.fetchone()
        await db.execute("DELETE FROM users WHERE discord_id=?", (discord_id,))
        await db.commit()
    return row[0] if row else None

async def update_games_for_steamid(steam_id: str, games: List[Dict]):
    async with aiosqlite.connect(DB_PATH) as db:
        await db.execute("DELETE FROM games WHERE steam_id=?", (steam_id,))
        if games:
            await db.executemany(
                "INSERT OR REPLACE INTO games (steam_id, appid, name) VALUES (?, ?, ?)",
                [(steam_id, int(g["appid"]), g.get("name", "")) for g in games]
            )
        await db.commit()

async def get_games_for_steamid(steam_id: str) -> Set[str]:
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT name FROM games WHERE steam_id=?", (steam_id,))
        rows = await cur.fetchall()
    return {r[0] for r in rows}

# -----------------------
# Steam API helpers
# -----------------------
async def resolve_vanity_to_steamid(vanity: str) -> Optional[str]:
    url = f"https://api.steampowered.com/ISteamUser/ResolveVanityURL/v1/?key={STEAM_API_KEY}&vanityurl={vanity}"
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=20) as resp:
            data = await resp.json()
    resp = data.get("response", {})
    if resp.get("success") == 1:
        return resp.get("steamid")
    return None

async def fetch_owned_games(steamid: str) -> List[Dict]:
    url = (
        "https://api.steampowered.com/IPlayerService/GetOwnedGames/v1/"
        f"?key={STEAM_API_KEY}&steamid={steamid}&include_appinfo=1&include_played_free_games=1&format=json"
    )
    async with aiohttp.ClientSession() as session:
        async with session.get(url, timeout=30) as resp:
            data = await resp.json()
    return data.get("response", {}).get("games", [])

# -----------------------
# Input parsing
# -----------------------
async def parse_steam_identifier(raw: str) -> Optional[str]:
    raw = raw.strip()
    if re.fullmatch(r"\d{17}", raw):
        return raw
    m = VANITY_RE.search(raw)
    if m:
        candidate = m.group(1)
        if re.fullmatch(r"\d{17}", candidate):
            return candidate
        return await resolve_vanity_to_steamid(candidate)
    return await resolve_vanity_to_steamid(raw)

# -----------------------
# Helper: send txt file
# -----------------------
async def send_games_as_file(ctx, filename: str, games: List[str], description: str):
    with open(filename, "w", encoding="utf-8") as f:
        f.write("\n".join(sorted(games)))
    await ctx.send(f"{description} ({len(games)} games):", file=discord.File(filename))
    os.remove(filename)

# -----------------------
# Bot events
# -----------------------
@bot.event
async def on_ready():
    await init_db()
    log.info(f"Logged in as {bot.user} (id: {bot.user.id})")
    if ENABLE_PERIODIC_REFRESH:
        periodic_refresh.start()

# -----------------------
# Commands
# -----------------------
@bot.command(name="linksteam", help="Link your Steam account. Usage: !linksteam <steamid|profile_url|vanity>")
async def cmd_linksteam(ctx, *, steam_input: str):
    steamid = await parse_steam_identifier(steam_input)
    if not steamid:
        return await ctx.send("❌ Couldn't resolve that Steam ID / vanity. Try a full profile URL or numeric SteamID64.")
    await upsert_user(str(ctx.author.id), steamid)
    await ctx.send(f"🔗 Linked SteamID `{steamid}` — fetching library now... (may take a few seconds)")
    try:
        games = await fetch_owned_games(steamid)
        await update_games_for_steamid(steamid, games)
        await ctx.send(f"✅ Library updated. {len(games)} games stored. (If 0, check profile privacy settings.)")
    except Exception as e:
        log.exception("Error updating games")
        await ctx.send(f"⚠️ Error fetching games: {e}")

@bot.command(name="unlinksteam", help="Unlink your Steam account from the bot.")
async def cmd_unlinksteam(ctx):
    steamid = await remove_user(str(ctx.author.id))
    if steamid:
        async with aiosqlite.connect(DB_PATH) as db:
            await db.execute("DELETE FROM games WHERE steam_id=?", (steamid,))
            await db.commit()
        await ctx.send("🗑️ Unlinked and removed stored games.")
    else:
        await ctx.send("❌ You have no linked Steam account.")

@bot.command(name="refresh", help="Refresh your (or another member's) Steam library. Usage: !refresh [@member]")
@commands.has_permissions(send_messages=True)
async def cmd_refresh(ctx, member: discord.Member = None):
    target = member or ctx.author
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT steam_id FROM users WHERE discord_id=?", (str(target.id),))
        row = await cur.fetchone()
    if not row:
        return await ctx.send("❌ That user has not linked a Steam account.")
    steamid = row[0]
    await ctx.send(f"🔁 Refreshing {target.display_name}'s library...")
    games = await fetch_owned_games(steamid)
    await update_games_for_steamid(steamid, games)
    await ctx.send(f"✅ Refreshed. {len(games)} games stored.")

@bot.command(name="listgames", help="List your linked games. Usage: !listgames")
async def cmd_listgames(ctx):
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT steam_id FROM users WHERE discord_id=?", (str(ctx.author.id),))
        row = await cur.fetchone()
    if not row:
        return await ctx.send("❌ You haven't linked a Steam account. Use `!linksteam`.")
    steamid = row[0]
    games = await get_games_for_steamid(steamid)
    if not games:
        return await ctx.send("No games stored for you (maybe private profile or you need to `!refresh`).")
    await send_games_as_file(ctx, f"{ctx.author.id}_games.txt", list(games), f"🎮 Games for <@{ctx.author.id}>")

@bot.command(name="compare", help="Compare your games with other members. Usage: !compare @member1 @member2 ...")
async def cmd_compare(ctx, *members: discord.Member):
    if not members:
        return await ctx.send("❌ You must mention at least one other member to compare.")

    user_ids = [str(ctx.author.id)] + [str(m.id) for m in members]

    async with aiosqlite.connect(DB_PATH) as db:
        q = f"SELECT discord_id, steam_id FROM users WHERE discord_id IN ({','.join('?' for _ in user_ids)})"
        cur = await db.execute(q, tuple(user_ids))
        rows = await cur.fetchall()
    steam_map = {row[0]: row[1] for row in rows}

    missing = [ctx.guild.get_member(int(uid)).display_name for uid in user_ids if uid not in steam_map]
    if missing:
        return await ctx.send(f"❌ The following users haven't linked Steam accounts: {', '.join(missing)}")

    sets = [await get_games_for_steamid(steam_map[uid]) for uid in user_ids]
    common = set.intersection(*sets)
    if not common:
        return await ctx.send("❌ No games in common among the selected users.")

    mentions = ", ".join(f"<@{uid}>" for uid in user_ids)
    await send_games_as_file(ctx, f"common_{ctx.author.id}.txt", list(common), f"🎮 Games in common between {mentions}")

@bot.command(name="compareall", help="Show games that everyone in this server (who linked) shares.")
async def cmd_compareall(ctx):
    guild = ctx.guild
    if not guild:
        return await ctx.send("❌ This command must be used in a server.")
    member_ids = [str(m.id) for m in guild.members]
    async with aiosqlite.connect(DB_PATH) as db:
        q = f"SELECT steam_id FROM users WHERE discord_id IN ({','.join('?' for _ in member_ids)})"
        cur = await db.execute(q, tuple(member_ids))
        rows = await cur.fetchall()
    steam_ids = [r[0] for r in rows]
    if not steam_ids:
        return await ctx.send("No linked users in this server.")
    sets = [await get_games_for_steamid(sid) for sid in steam_ids]
    if not sets:
        return await ctx.send("No games found.")
    common = set.intersection(*sets)
    if not common:
        return await ctx.send("❌ No single game is owned by everyone.")
    await send_games_as_file(ctx, f"{guild.id}_common.txt", list(common), f"🎮 Games owned by *everyone who linked*")

# -----------------------
# Periodic refresh
# -----------------------
@tasks.loop(hours=REFRESH_INTERVAL_HOURS)
async def periodic_refresh():
    log.info("Periodic refresh starting")
    async with aiosqlite.connect(DB_PATH) as db:
        cur = await db.execute("SELECT DISTINCT steam_id FROM users")
        rows = await cur.fetchall()
        steam_ids = [r[0] for r in rows]
    for sid in steam_ids:
        try:
            log.info(f"Refreshing {sid}")
            games = await fetch_owned_games(sid)
            await update_games_for_steamid(sid, games)
            await asyncio.sleep(1)
        except Exception as e:
            log.exception("Error during periodic refresh")

# -----------------------
# Run bot
# -----------------------
if __name__ == "__main__":
    if not DISCORD_TOKEN or not STEAM_API_KEY:
        log.error("Missing DISCORD_TOKEN or STEAM_API_KEY in environment")
        raise SystemExit("Set DISCORD_TOKEN and STEAM_API_KEY in .env or environment variables")
    bot.run(DISCORD_TOKEN)
