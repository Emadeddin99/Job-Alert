"""Simple Discord job alert bot: Greenhouse + Lever -> filter -> dedupe -> Discord."""

import argparse
import asyncio
import html
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import discord
import httpx
import yaml
from discord import app_commands
from discord.ext import tasks
from dotenv import load_dotenv

log = logging.getLogger("jobbot")
PROJECT_DIR = Path(__file__).resolve().parent
GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/{}/jobs?content=true"
LEVER = "https://api.lever.co/v0/postings/{}?mode=json"


# ---------- fetching ----------

def clean(text):
    """Strip HTML (possibly entity-escaped) down to plain text."""
    text = html.unescape(text or "")
    text = re.sub(r"<[^>]+>", " ", text)
    return " ".join(html.unescape(text).split())


def valid_url(url):
    return isinstance(url, str) and re.match(r"https?://[^\s<>\"]+\.[^\s<>\"]+$", url) is not None


async def fetch_greenhouse(client, board):
    r = await client.get(GREENHOUSE.format(board))
    r.raise_for_status()
    return [
        {
            "uid": f"greenhouse:{board}:{j['id']}",
            "title": j.get("title") or "",
            "company": board,
            "location": (j.get("location") or {}).get("name") or "",
            "url": j.get("absolute_url"),
            "description": clean(j.get("content")),
            "source": "Greenhouse",
        }
        for j in r.json()["jobs"]
    ]


async def fetch_lever(client, board):
    r = await client.get(LEVER.format(board))
    r.raise_for_status()
    return [
        {
            "uid": f"lever:{board}:{j['id']}",
            "title": j.get("text") or "",
            "company": board,
            "location": (j.get("categories") or {}).get("location") or "",
            "url": j.get("hostedUrl") or j.get("applyUrl"),
            "description": clean(j.get("descriptionPlain") or j.get("description")),
            "source": "Lever",
            "remote": j.get("workplaceType") == "remote",
        }
        for j in r.json()
    ]


FETCHERS = {"greenhouse": fetch_greenhouse, "lever": fetch_lever}


# ---------- filtering ----------

def matches(job, f):
    """Case-insensitive. include = any hit; exclude = any hit rejects."""
    text = f"{job['title']} {job['description']}".lower()
    if any(k.lower() in text for k in f.get("exclude", [])):
        return False
    include = f.get("include", [])
    if include and not any(k.lower() in text for k in include):
        return False
    locations = f.get("locations", [])
    if locations and not any(loc.lower() in job["location"].lower() for loc in locations):
        return False
    if f.get("remote_only"):
        if not (job.get("remote") or "remote" in job["location"].lower()):
            return False
    return True


# ---------- storage ----------

def open_db(path):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(
        """CREATE TABLE IF NOT EXISTS jobs (
               uid TEXT PRIMARY KEY, source TEXT, company TEXT, title TEXT, location TEXT,
               url TEXT, description TEXT, discovered_at TEXT, announced INTEGER NOT NULL);
           CREATE TABLE IF NOT EXISTS boards (key TEXT PRIMARY KEY);"""
    )
    return db


def now():
    return datetime.now(timezone.utc).isoformat()


def store(db, job, announced):
    """Insert if unseen. Returns True only the first time a job is seen."""
    cur = db.execute(
        "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?,?,?)",
        (job["uid"], job["source"], job["company"], job["title"], job["location"],
         job["url"], job["description"][:500], now(), int(announced)),
    )
    return cur.rowcount == 1


# ---------- scanning ----------

async def scan(client, cfg, db, send=None):
    """Fetch, filter, dedupe, announce. `send` is an async fn(job); None = dry run."""
    stats = dict(fetched=0, new=0, matched=0, announced=0, errors=0)
    skip_first = cfg.get("skip_existing_on_first_scan", True)
    for provider, boards in cfg["sources"].items():
        for board in boards or []:
            key = f"{provider}:{board}"
            try:
                jobs = await FETCHERS[provider](client, board)
            except Exception as exc:  # one broken board must not stop the rest
                log.warning("%s failed: %s: %s", key, type(exc).__name__, exc)
                stats["errors"] += 1
                continue
            first_scan = send is not None and (
                db.execute("SELECT 1 FROM boards WHERE key=?", (key,)).fetchone() is None
            )
            for job in jobs:
                stats["fetched"] += 1
                if not valid_url(job["url"]) or not job["title"]:
                    continue
                match = matches(job, cfg.get("filters", {}))
                baseline = first_scan and skip_first
                # announced=1 means "nothing to send" (no match, baseline, or dry run)
                if send is None:
                    if match:
                        stats["matched"] += 1
                        log.info("DRY RUN match: %s | %s | %s", job["company"], job["title"], job["url"])
                    continue
                if store(db, job, announced=(not match) or baseline):
                    stats["new"] += 1
                    stats["matched"] += match
            if send is not None:
                db.execute("INSERT OR IGNORE INTO boards VALUES (?)", (key,))
                db.commit()
    if send is not None:
        limit = cfg.get("max_per_scan", 10)
        rows = db.execute(
            "SELECT uid, source, company, title, location, url, description FROM jobs "
            "WHERE announced=0 ORDER BY discovered_at LIMIT ?", (limit,)
        ).fetchall()
        for row in rows:
            job = dict(zip(("uid", "source", "company", "title", "location", "url", "description"), row))
            try:
                await send(job)
            except Exception as exc:
                log.warning("send failed for %s: %s (will retry next scan)", job["uid"], exc)
                break
            db.execute("UPDATE jobs SET announced=1 WHERE uid=?", (job["uid"],))
            db.commit()
            stats["announced"] += 1
    log.info("scan done: %s", stats)
    return stats


# ---------- Discord ----------

def make_embed(job):
    embed = discord.Embed(
        title=job["title"][:256], url=job["url"],
        description=(job["description"][:300] + "…") if len(job["description"]) > 300 else job["description"] or None,
    )
    embed.add_field(name="Company", value=job["company"][:1024], inline=True)
    embed.add_field(name="Location", value=(job["location"] or "Not specified")[:1024], inline=True)
    embed.set_footer(text=f"Source: {job['source']}")
    return embed


class JobBot(discord.Client):
    def __init__(self, cfg, db, channel_id, guild_id):
        super().__init__(intents=discord.Intents.default())
        self.cfg, self.db, self.channel_id, self.guild_id = cfg, db, channel_id, guild_id
        self.http_client = httpx.AsyncClient(timeout=20, follow_redirects=True)
        self.lock = asyncio.Lock()  # prevents overlapping scans
        self.last_scan = None
        self.tree = app_commands.CommandTree(self)
        self._register_commands()

    async def run_scan(self):
        if self.lock.locked():
            return None
        async with self.lock:
            channel = self.get_channel(self.channel_id) or await self.fetch_channel(self.channel_id)

            async def send(job):
                await channel.send(embed=make_embed(job))

            stats = await scan(self.http_client, self.cfg, self.db, send)
            self.last_scan = now()
            return stats

    def _register_commands(self):
        @self.tree.command(name="scan", description="Run a scan now (admins only)")
        @app_commands.default_permissions(administrator=True)
        async def scan_cmd(interaction: discord.Interaction):
            if not interaction.permissions.administrator:
                return await interaction.response.send_message("Admins only.", ephemeral=True)
            await interaction.response.defer(ephemeral=True)
            stats = await self.run_scan()
            await interaction.followup.send(
                "A scan is already running." if stats is None else f"Done: {stats}", ephemeral=True)

        @self.tree.command(name="status", description="Show bot status")
        async def status_cmd(interaction: discord.Interaction):
            await interaction.response.defer(ephemeral=True)
            total, pending = self.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(announced=0),0) FROM jobs").fetchone()
            boards = sum(len(b or []) for b in self.cfg["sources"].values())
            await interaction.followup.send(
                f"Boards: {boards} | Jobs stored: {total} | Waiting to post: {pending} | "
                f"Last scan: {self.last_scan or 'never'}", ephemeral=True)

    async def setup_hook(self):
        if self.guild_id:
            guild = discord.Object(self.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        interval = self.cfg.get("scan_interval_minutes", 10)
        self.scan_loop.change_interval(minutes=interval)
        self.scan_loop.start()

    @tasks.loop(minutes=10)  # first run happens at startup
    async def scan_loop(self):
        try:
            await self.run_scan()
        except Exception:
            log.exception("scan failed")

    @scan_loop.before_loop
    async def _wait(self):
        await self.wait_until_ready()

    async def on_ready(self):
        log.info("Logged in as %s", self.user)


# ---------- entry point ----------

def load_config(path):
    with open(path, encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("sources"), dict):
        raise SystemExit("config.yaml needs a 'sources' section")
    for provider in cfg["sources"]:
        if provider not in FETCHERS:
            raise SystemExit(f"Unknown source '{provider}' (use: {', '.join(FETCHERS)})")
    return cfg


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true", help="fetch and filter, don't post")
    parser.add_argument("--config", default=str(PROJECT_DIR / "config.yaml"))
    args = parser.parse_args()
    load_dotenv(PROJECT_DIR / ".env")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config(args.config)

    if args.dry_run:
        async def go():
            async with httpx.AsyncClient(timeout=20, follow_redirects=True) as client:
                await scan(client, cfg, None, send=None)
        return asyncio.run(go())

    token, channel = os.getenv("DISCORD_TOKEN"), os.getenv("DISCORD_CHANNEL_ID", "")
    if not token or not channel.isdigit():
        raise SystemExit("Set DISCORD_TOKEN and DISCORD_CHANNEL_ID in .env")
    guild = os.getenv("DISCORD_GUILD_ID", "")
    database_path = os.getenv("DATABASE_PATH", str(PROJECT_DIR / "data" / "jobs.db"))
    if not os.path.isabs(database_path):
        database_path = str(PROJECT_DIR / database_path)
    db = open_db(database_path)
    bot = JobBot(cfg, db, int(channel), int(guild) if guild.isdigit() else None)
    bot.run(token, log_handler=None)  # token is never logged


if __name__ == "__main__":
    main()
